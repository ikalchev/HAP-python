"""Upload of recorded clips to a publishing point over HTTP/2 (internal).

A camera that uploads its own recordings sends every object of a clip, the
playlists, the initialization segments and the media segments, with one
``PUT`` each to the publishing point the hub provisioned. :class:`IngestClient`
is that connection.

The client speaks HTTP/2 only and authenticates with the client certificate
(mutual TLS). It sends to the host of the publishing point and nowhere else:
it follows no redirect and uses no proxy from the environment. An object is
sent again, on a new connection, after a ``5xx`` answer or a failed
connection, at least :data:`MIN_RETRIES` times; any other answer is final.

The publishing point address is a credential. It never reaches a log line,
a result or an exception of this module; what is logged is the path below it.
The HTTP/2 header compression is not this module's: its loggers, ``hpack``,
write every header of a request at debug level, the address among them. Keep
them above debug level where logs are shared.

Needs the ``Recording`` extra (``httpx`` with HTTP/2).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import re
import secrets
import ssl
import tempfile
import time
import traceback
from typing import TYPE_CHECKING, Any
import urllib.parse

from cryptography import x509
from cryptography.hazmat.primitives import serialization

from pyhap.media import MediaError

if TYPE_CHECKING:
    from .credentials import UploadCredentials

logger = logging.getLogger(__name__)

# How often an object is sent again at least after a ``5xx`` answer or a
# failed connection.
MIN_RETRIES = 2
DEFAULT_TIMEOUT = 30.0
# Bits per second. An attempt gets the time its body takes at this rate on
# top of the client's timeout: a fragment of some megabytes does not fit
# into a fixed time on a slow uplink.
SLOW_UPLINK = 1_000_000
DEFAULT_CONNECT_TIMEOUT = 10.0
DEFAULT_RETRY_DELAY = 1.0
# The delay doubles with every retry up to this.
MAX_RETRY_DELAY = 8.0
# Seconds an object is sent again for. A refused connection fails at once,
# and a router that restarts refuses them for a while. What is recorded
# meanwhile waits in the clip buffer.
DEFAULT_RETRY_TIME = 30.0
# The time between two segments of a clip is a few seconds; keep the
# connection for the next one.
KEEPALIVE = 30.0
# Bytes of an object handed to the HTTP client at once. It copies what is
# left of them with every frame it sends, 16 KiB each.
PIECE = 65536
# An answer's body is read and dropped up to this size, then cut off.
MAX_ANSWER = 65536
_HTTP_2 = b"HTTP/2"
_SERVER_ERROR = 500
# Waiting for data over TLS raises the last two every time.
_SAY_NOTHING = (OSError, ssl.SSLWantReadError, ssl.SSLWantWriteError)

_SOFTWARE = re.compile(r"[^A-Za-z0-9_.\-/]")


class IngestError(MediaError):
    """The ingest client cannot do what was asked."""


def user_agent(software: str, vendor: str, model: str, firmware: str) -> str:
    """Return the ``User-Agent`` a publishing point expects.

    The form is ``HKSV/3.0 <software> (<vendor>; <model>; <firmware>)``, for
    example ``HKSV/3.0 ExampleCam/1.2.0 (Example; Model One; 4.5.6)``. A
    request with another form is refused. Characters that would break the
    form are replaced, an empty field reads ``unknown``.

    :param software: The software and optionally its version, one token.
    :param vendor: The manufacturer of the accessory.
    :param model: The model of the accessory.
    :param firmware: The firmware revision of the accessory.
    """

    def field(value: str) -> str:
        cleaned = "".join(
            char if " " <= char <= "~" and char not in ":;()" else " " for char in value
        )
        return " ".join(cleaned.split()) or "unknown"

    token = _SOFTWARE.sub("-", software).strip("/") or "unknown"
    return f"HKSV/3.0 {token} ({field(vendor)}; {field(model)}; {field(firmware)})"


@dataclass(frozen=True)
class PutResult:
    """The outcome of one :meth:`IngestClient.put`.

    :ivar status: The HTTP status of the last answer, ``0`` when the last
        attempt got none.
    :ivar attempts: How often the object was sent.
    :ivar error: Why the last attempt got no answer: the name of the error
        and of its cause, ``None`` when it was answered.
    """

    status: int
    attempts: int = 1
    error: str | None = None

    @property
    def ok(self) -> bool:
        """Whether the publishing point holds the object.

        True for every ``2xx`` status. ``201`` is the answer to a new object,
        ``208`` to one the session already holds.
        """
        return 200 <= self.status < 300


def _httpx() -> Any:
    """Return the ``httpx`` module, with HTTP/2 support."""
    try:
        import h2  # noqa: F401, PLC0415
        import httpx  # noqa: PLC0415
    except ImportError as err:
        raise ImportError(
            "Uploading clips needs the Recording extra: "
            "pip install HAP-python[Recording]"
        ) from err
    return httpx


def require_http2() -> None:
    """Make sure clips can be uploaded.

    :raises ImportError: If the ``Recording`` extra is not installed.
    """
    _httpx()


def _prepare(credentials: UploadCredentials) -> ssl.SSLContext:
    """Import the HTTP client and build the TLS context.

    Imports modules and reads and writes files: call it off the loop.
    """
    _httpx()
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    if credentials.server_authorities:
        context.load_verify_locations(cadata=b"".join(credentials.server_authorities))
        # An authority the hub names is trusted as it is, a root or not.
        context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    else:
        context.load_default_certs()
    chain = b"".join(
        x509.load_der_x509_certificate(der).public_bytes(serialization.Encoding.PEM)
        for der in (credentials.certificate, credentials.authority)
        if der is not None
    )
    # ssl loads a client certificate from files only. The key is written
    # encrypted under a password that never leaves this call, into a
    # directory only this user can read, and removed before returning.
    password = secrets.token_bytes(32).hex().encode()
    key = credentials.client_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.BestAvailableEncryption(password),
    )
    with tempfile.TemporaryDirectory(prefix="pyhap-ingest-") as folder:
        path = Path(folder) / "client.pem"
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as file:
            file.write(chain + key)
        context.load_cert_chain(str(path), password=password)
    return context


class IngestClient:
    """Sends the objects of one clip to its publishing point, one after another.

    It holds one HTTP/2 connection, made by the first :meth:`put` and made anew
    after an exchange that did not come to its end.
    """

    def __init__(
        self,
        credentials: UploadCredentials,
        user_agent: str,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        retry_delay: float = DEFAULT_RETRY_DELAY,
        retry_time: float = DEFAULT_RETRY_TIME,
    ) -> None:
        """Initialize the client; nothing is sent yet.

        :param credentials: What the hub provisioned, checked when it was
            written. Every object goes below the path of the publishing
            point, a query is kept.
        :param user_agent: The ``User-Agent`` of every request, see
            :func:`user_agent`.
        :param timeout: Seconds one attempt to send an object may take, on
            top of the time its body takes at 1 Mbit/s.
        :param retry_delay: Seconds to wait before an object is sent again,
            doubled with every retry up to 8.
        :param retry_time: Seconds after its first attempt an object is
            still sent again. :data:`MIN_RETRIES` retries are made in any
            case.
        """
        self._credentials = credentials
        self._url = urllib.parse.urlsplit(credentials.publishing_point)
        self._user_agent = user_agent
        self._timeout = timeout
        self._retry_delay = retry_delay
        self._retry_time = retry_time
        self._context: ssl.SSLContext | None = None
        self._transport: Any = None

    async def put(self, path: str, body: bytes, content_type: str) -> PutResult:
        """Send one object and return the publishing point's answer.

        The object is sent again, on a new connection, after a ``5xx``
        answer, a timeout or a failed connection: at least
        :data:`MIN_RETRIES` times, and for as long as the client's
        ``retry_time`` lasts. Any other answer is returned as it came,
        a redirect included. A failed certificate check is not retried.

        :param path: Where the object goes below the publishing point, for
            example ``session_7/video/segment_1001.m4s``.
        :raises IngestError: If the client certificate and its key cannot be
            loaded, for example because the directory for temporary files
            cannot be used.
        """
        url = self._url._replace(
            path=f"{self._url.path.removesuffix('/')}/{path}"
        ).geturl()
        headers = {
            "content-type": content_type,
            "content-length": str(len(body)),
            "user-agent": self._user_agent,
        }
        attempt = 0
        delay = self._retry_delay
        give_up = time.monotonic() + self._retry_time
        while True:
            attempt += 1
            started = time.monotonic()
            status, error, final = await self._attempt(url, body, headers)
            logger.debug(
                "PUT %s (%d bytes, attempt %d): %s in %.0f ms",
                path,
                len(body),
                attempt,
                status or error,
                (time.monotonic() - started) * 1000,
            )
            if final or (attempt > MIN_RETRIES and time.monotonic() + delay > give_up):
                return PutResult(status, attempt, error)
            await asyncio.sleep(delay)
            delay = min(delay * 2, MAX_RETRY_DELAY)

    async def close(self) -> None:
        """Close the connection."""
        transport, self._transport = self._transport, None
        if transport is None:
            return
        try:
            await transport.aclose()
        except Exception:
            logger.debug("Closing an ingest connection failed", exc_info=True)

    async def _attempt(
        self, url: str, body: bytes, headers: dict[str, str]
    ) -> tuple[int, str | None, bool]:
        """Send once; return the status, the error and whether that is final."""
        httpx = _httpx()
        transport = await self._connect()
        status, error, final = 0, None, False
        # Whether the exchange came to its end: only then is the connection
        # good for the next object.
        complete = False
        try:
            request = httpx.Request(
                "PUT",
                url,
                headers=headers,
                content=_Body(body),
                extensions={
                    "timeout": httpx.Timeout(
                        self._timeout, connect=DEFAULT_CONNECT_TIMEOUT
                    ).as_dict()
                },
            )
            async with asyncio.timeout(self._timeout + len(body) * 8 / SLOW_UPLINK):
                response = await transport.handle_async_request(request)
                try:
                    if response.extensions.get("http_version") == _HTTP_2:
                        status = int(response.status_code)
                    else:
                        # Never the case with HTTP/1.1 turned off; do not
                        # trust an answer that came another way.
                        error = "NotHttp2"
                    # Reading the body keeps the connection's flow control
                    # window open for the next answer.
                    received = 0
                    async for chunk in response.aiter_raw():
                        received += len(chunk)
                        if received > MAX_ANSWER:
                            break
                finally:
                    await response.aclose()
            complete = True
        except httpx.InvalidURL:
            # A publishing point whose path or query no request can carry.
            status, error, final = 0, "InvalidURL", True
        except Exception as err:  # noqa: BLE001
            # Any: httpx does not wrap all that a connection that broke off
            # raises. Errors of anyio, h2 and httpcore come as they are.
            if not status:
                error, final = _describe(err)
                # Where it came from, in case it is a bug and no connection
                # that broke off. Not its message, which may have the address.
                logger.debug(
                    "%s while sending an object, from\n%s",
                    error,
                    "".join(traceback.format_tb(err.__traceback__)),
                )
            # Else the answer is there, only its body broke off.
        finally:
            if not complete or not 0 < status < _SERVER_ERROR:
                # Also after a cancellation: it leaves the stream open and
                # may have cut off a write, the connection cannot be trusted.
                await self.close()
        return status, error, final or 0 < status < _SERVER_ERROR

    async def _connect(self) -> Any:
        """Return the connection for the next request."""
        if self._context is None:
            try:
                self._context = await asyncio.to_thread(_prepare, self._credentials)
            except (OSError, ValueError) as err:
                # ssl.SSLError is an OSError, as is a temporary directory
                # that cannot be used.
                raise IngestError("the TLS credentials cannot be loaded") from err
        if self._transport is None:
            httpx = _httpx()
            self._transport = httpx.AsyncHTTPTransport(
                verify=self._context,
                trust_env=False,
                http1=False,
                http2=True,
                limits=httpx.Limits(max_connections=1, keepalive_expiry=KEEPALIVE),
            )
        return self._transport


class _Body:
    """A request body in pieces.

    No generator: httpcore reads the body again when the connection it chose
    takes no more requests, and a generator can be read only once.
    """

    def __init__(self, data: bytes) -> None:
        self._data = data

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for start in range(0, len(self._data), PIECE):
            yield self._data[start : start + PIECE]


def _describe(err: BaseException) -> tuple[str, bool]:
    """Name an error and the one of the system or of TLS behind it.

    Never their messages, which may have the address.

    :return: The names, and whether the publishing point's certificate did
        not verify.
    """
    chain = [err]
    while len(chain) < 8:
        cause = chain[-1].__cause__ or chain[-1].__context__
        if isinstance(cause, BaseExceptionGroup):
            # One for each address of the host.
            cause = cause.exceptions[0]
        if cause is None:
            break
        chain.append(cause)
    name = type(err).__name__
    for cause in reversed(chain):
        if isinstance(cause, OSError) and type(cause) not in (*_SAY_NOTHING, type(err)):
            name += f" ({type(cause).__name__})"
            break
    refused = any(isinstance(cause, ssl.SSLCertVerificationError) for cause in chain)
    return name, refused
