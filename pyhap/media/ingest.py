"""Upload of recorded clips to a publishing point over HTTP/2.

A camera that uploads its own recordings sends every object of a clip, the
playlists, the initialization segments and the media segments, with one
``PUT`` each to the publishing point the hub provisioned. :class:`IngestClient`
is that connection::

    client = IngestClient(
        publishing_point,
        client_key,
        client_certificate,
        certificate_chain=[issuer],
        server_authorities=authorities,
        user_agent=user_agent("ExampleCam/1.2.0", "Example", "Model One", "4.5.6"),
    )
    result = await client.put(
        "session_7/index.m3u8", playlist, "application/vnd.apple.mpegurl"
    )
    if not result.ok:
        ...
    await client.close()

Developer Preview: HomeKit Secure Video 17.99 is a preview, so this client
is experimental and may change.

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
from collections.abc import Mapping, Sequence
import contextlib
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
    from types import TracebackType

    from cryptography.hazmat.primitives.asymmetric import ec

logger = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_CONNECT_TIMEOUT",
    "DEFAULT_RETRY_DELAY",
    "DEFAULT_RETRY_TIME",
    "DEFAULT_TIMEOUT",
    "KEEPALIVE",
    "MIN_RETRIES",
    "SLOW_UPLINK",
    "IngestClient",
    "IngestError",
    "PutResult",
    "require_http2",
    "user_agent",
]

#: How often an object is sent again at least after a ``5xx`` answer or a
#: failed connection.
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
#: Seconds an object is sent again for. A refused connection fails at once,
#: and a router that restarts refuses them for a while. What is recorded
#: meanwhile waits in the clip buffer.
DEFAULT_RETRY_TIME = 30.0
# The time between two segments of a clip is a few seconds; keep the
# connection for the next one.
KEEPALIVE = 30.0
# An answer's body is read and dropped up to this size, then cut off.
MAX_ANSWER = 65536
_HTTP_2 = b"HTTP/2"
_SERVER_ERROR = 500

_SOFTWARE = re.compile(r"[^A-Za-z0-9_.\-/]")
_SEGMENT = re.compile(r"[A-Za-z0-9_.\-]+")
_HEADER_NAME = re.compile(r"[a-z0-9!#$%&'*+.^_`|~\-]+")
_HEADER_VALUE = re.compile(r"[\t\x20-\x7e]*")
_FORBIDDEN_HEADERS = frozenset(
    {"content-length", "content-type", "host", "transfer-encoding", "user-agent"}
)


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
    :ivar error: Why the last attempt got no answer: the name of the error,
        ``None`` when it was answered.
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


class _Connection:
    """One HTTP/2 transport and the requests on it."""

    def __init__(self, transport: Any) -> None:
        self.transport = transport
        self.active = 0
        self.retired = False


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


def _public_bytes(key: Any) -> bytes:
    """Return a public key in the one encoding two equal keys share."""
    encoded: bytes = key.public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return encoded


def _prepare(
    client_key: ec.EllipticCurvePrivateKey,
    certificates: Sequence[bytes],
    server_authorities: Sequence[bytes],
) -> ssl.SSLContext:
    """Import the HTTP client and build the TLS context.

    Imports modules and reads and writes files: call it off the loop.
    """
    _httpx()
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    if server_authorities:
        context.load_verify_locations(cadata=b"".join(server_authorities))
        # An authority the hub names is trusted as it is, a root or not.
        context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    else:
        context.load_default_certs()
    chain = b"".join(
        x509.load_der_x509_certificate(der).public_bytes(serialization.Encoding.PEM)
        for der in certificates
    )
    # ssl loads a client certificate from files only. The key is written
    # encrypted under a password that never leaves this call, into a
    # directory only this user can read, and removed before returning.
    password = secrets.token_bytes(32).hex().encode()
    key = client_key.private_bytes(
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
    """Sends the objects of recorded clips to one publishing point.

    One client holds one HTTP/2 connection and may send several objects at
    once on it. The connection is made by the first :meth:`put`. Close the
    client with :meth:`close`, or use it as an async context manager.
    """

    def __init__(
        self,
        publishing_point: str,
        client_key: ec.EllipticCurvePrivateKey,
        client_certificate: bytes,
        *,
        user_agent: str,
        certificate_chain: Sequence[bytes] = (),
        server_authorities: Sequence[bytes] = (),
        timeout: float = DEFAULT_TIMEOUT,
        connect_timeout: float = DEFAULT_CONNECT_TIMEOUT,
        retry_delay: float = DEFAULT_RETRY_DELAY,
        retry_time: float = DEFAULT_RETRY_TIME,
    ) -> None:
        """Initialize the client; nothing is sent yet.

        :param publishing_point: The ``https`` address the hub provisioned.
            Every object goes below its path, a query is kept on every
            request.
        :param client_key: The private key the client certificate was issued
            for.
        :param client_certificate: The client certificate, DER.
        :param user_agent: The ``User-Agent`` of every request, see
            :func:`user_agent`.
        :param certificate_chain: The certificates that issued the client
            certificate, DER, sent along with it.
        :param server_authorities: The certificate authorities the publishing
            point is verified against, DER. Empty: the system's.
        :param timeout: Seconds one attempt to send an object may take, on
            top of the time its body takes at 1 Mbit/s. Also the longest
            wait for the publishing point while the object is sent and for
            its answer.
        :param connect_timeout: Seconds connecting may take.
        :param retry_delay: Seconds to wait before an object is sent again,
            doubled with every retry up to 8.
        :param retry_time: Seconds after its first attempt an object is
            still sent again. :data:`MIN_RETRIES` retries are made in any
            case.
        :raises ValueError: If the publishing point is not a plain ``https``
            address, a certificate cannot be read or the client certificate
            is not for the client key.
        """
        try:
            parts = urllib.parse.urlsplit(publishing_point)
            host, port = parts.hostname, parts.port
        except ValueError:
            host, port, parts = None, None, None
        if (
            parts is None
            or parts.scheme != "https"
            or not host
            or parts.username is not None
            or parts.password is not None
            or parts.fragment
        ):
            # The address is a credential: do not put it into the message.
            raise ValueError("the publishing point must be a plain https address")
        self._host = host
        authority = f"[{host}]" if ":" in host else host
        if port is not None and port != 443:
            authority += f":{port}"
        path = parts.path if parts.path.endswith("/") else f"{parts.path}/"
        self._base = f"https://{authority}{path}"
        self._query = f"?{parts.query}" if parts.query else ""
        self._client_key = client_key
        self._certificates = (client_certificate, *certificate_chain)
        self._server_authorities = tuple(server_authorities)
        for der in (*self._certificates, *self._server_authorities):
            x509.load_der_x509_certificate(der)
        # By their encoding: older releases of cryptography compare keys by
        # identity.
        if _public_bytes(
            x509.load_der_x509_certificate(client_certificate).public_key()
        ) != _public_bytes(client_key.public_key()):
            raise ValueError("the client certificate is not for the client key")
        self._user_agent = user_agent
        self._timeout = timeout
        self._connect_timeout = connect_timeout
        self._retry_delay = retry_delay
        self._retry_time = retry_time
        self._context: ssl.SSLContext | None = None
        self._connection: _Connection | None = None
        self._attempts: set[asyncio.Task[tuple[int, str | None, bool]]] = set()
        self._lock = asyncio.Lock()
        self._closed = False
        # Wakes the objects that wait to be sent again.
        self._closing = asyncio.Event()

    @property
    def host(self) -> str:
        """The host every request goes to."""
        return self._host

    async def __aenter__(self) -> IngestClient:
        """Return the client."""
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the client."""
        await self.close()

    async def put(
        self,
        path: str,
        body: bytes,
        content_type: str,
        *,
        headers: Mapping[str, str] | None = None,
    ) -> PutResult:
        """Send one object and return the publishing point's answer.

        The object is sent again, on a new connection, after a ``5xx``
        answer, a timeout or a failed connection: at least
        :data:`MIN_RETRIES` times, and for as long as the client's
        ``retry_time`` lasts. Any other answer is returned as it came,
        a redirect included. A failed certificate check is not retried.

        A publishing point that refuses an object before it has all of it
        can go unnoticed until the timeout: the attempts then end without a
        status.

        A call that is cancelled takes its connection along: objects that
        are on it are finished there, the next one makes a new connection.

        :param path: Where the object goes below the publishing point, for
            example ``session_7/high/segment_1001.m4s``. Segments of
            letters, digits, ``.``, ``_`` and ``-``, separated by ``/``.
        :param body: The object.
        :param content_type: Its ``Content-Type``.
        :param headers: Further request headers.
        :raises ValueError: If the path or a header is not acceptable.
        :raises IngestError: If the client is closed, or the client
            certificate and its key cannot be loaded, for example because
            the directory for temporary files cannot be used.
        :raises ImportError: If the ``Recording`` extra is not installed.
        """
        if self._closed:
            raise IngestError("the ingest client is closed")
        if not all(
            _SEGMENT.fullmatch(segment) and segment.strip(".")
            for segment in path.split("/")
        ):
            raise ValueError(f"not a path below the publishing point: {path!r}")
        request_headers = {"content-type": content_type, "user-agent": self._user_agent}
        for name, value in (headers or {}).items():
            lowered = name.lower()
            if lowered in _FORBIDDEN_HEADERS:
                raise ValueError(f"the header {name} is set by the client")
            if not _HEADER_NAME.fullmatch(lowered):
                raise ValueError(f"not a header name: {name!r}")
            request_headers[lowered] = value
        for name, value in request_headers.items():
            if not _HEADER_VALUE.fullmatch(value):
                raise ValueError(f"the header {name} has characters it cannot carry")
        url = f"{self._base}{path}{self._query}"
        attempt = 0
        delay = self._retry_delay
        give_up = time.monotonic() + self._retry_time
        while True:
            attempt += 1
            started = time.monotonic()
            status, error, final = await self._send(url, body, request_headers)
            logger.debug(
                "PUT %s (%d bytes, attempt %d): %s in %.0f ms",
                path,
                len(body),
                attempt,
                status or error,
                (time.monotonic() - started) * 1000,
            )
            if (
                final
                or self._closed
                or (attempt > MIN_RETRIES and time.monotonic() + delay > give_up)
            ):
                return PutResult(status, attempt, error)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._closing.wait(), delay)
            delay = min(delay * 2, MAX_RETRY_DELAY)

    async def close(self) -> None:
        """Close the connection.

        An object on its way ends without a status. A closed client sends
        nothing anymore.
        """
        self._closed = True
        self._closing.set()
        # Wherever they are: connecting, or on a connection that a failed
        # object has left behind.
        attempts = [attempt for attempt in self._attempts if not attempt.done()]
        for attempt in attempts:
            attempt.cancel()
        if attempts:
            await asyncio.gather(*attempts, return_exceptions=True)
        async with self._lock:
            connection, self._connection = self._connection, None
        if connection is not None:
            connection.retired = True
            await connection.transport.aclose()

    async def _send(
        self, url: str, body: bytes, headers: dict[str, str]
    ) -> tuple[int, str | None, bool]:
        """Send once; return the status, the error and whether that is final."""
        # In a task of its own, which close() ends wherever it is.
        attempt = asyncio.get_running_loop().create_task(
            self._attempt(url, body, headers)
        )
        self._attempts.add(attempt)
        attempt.add_done_callback(self._attempts.discard)
        try:
            return await attempt
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if (
                self._closed
                and attempt.cancelled()
                and not (task is not None and task.cancelling())
            ):
                # Ended by close(), nobody cancelled the caller.
                return 0, "Closed", True
            raise

    async def _attempt(
        self, url: str, body: bytes, headers: dict[str, str]
    ) -> tuple[int, str | None, bool]:
        """Send once, on the connection of the moment."""
        connection = await self._connect()
        if connection is None:
            return 0, "Closed", True
        httpx = _httpx()
        status, error, final = 0, None, False
        # Whether the exchange came to its end: only then is the connection
        # good for the next object.
        complete = False
        connection.active += 1
        try:
            request = httpx.Request(
                "PUT",
                url,
                headers=headers,
                content=body,
                extensions={
                    "timeout": httpx.Timeout(
                        self._timeout, connect=self._connect_timeout
                    ).as_dict()
                },
            )
            async with asyncio.timeout(self._timeout + len(body) * 8 / SLOW_UPLINK):
                response = await connection.transport.handle_async_request(request)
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
                error = str(type(err).__name__)
                final = _certificate_refused(err)
                # Where it came from, in case it is a bug and no connection
                # that broke off. Not its message, which may have the address.
                logger.debug(
                    "%s while sending an object, from\n%s",
                    error,
                    "".join(traceback.format_tb(err.__traceback__)),
                )
            # Else the answer is there, only its body broke off.
        finally:
            connection.active -= 1
            if not complete or not 0 < status < _SERVER_ERROR:
                # Also after a cancellation: it leaves the stream open and
                # may have cut off a write, the connection cannot be trusted.
                self._retire(connection)
            if connection.retired and not connection.active:
                await _close(connection)
        return status, error, final or 0 < status < _SERVER_ERROR

    async def _connect(self) -> _Connection | None:
        """Return the connection for the next request, None when closed."""
        async with self._lock:
            if self._closed:
                return None
            if self._connection is None:
                if self._context is None:
                    try:
                        self._context = await asyncio.to_thread(
                            _prepare,
                            self._client_key,
                            self._certificates,
                            self._server_authorities,
                        )
                    except (OSError, ValueError) as err:
                        # ssl.SSLError is an OSError, as is a temporary
                        # directory that cannot be used.
                        raise IngestError(
                            "the TLS credentials cannot be loaded"
                        ) from err
                    if self._closed:
                        return None
                httpx = _httpx()
                self._connection = _Connection(
                    httpx.AsyncHTTPTransport(
                        verify=self._context,
                        trust_env=False,
                        http1=False,
                        http2=True,
                        limits=httpx.Limits(
                            max_connections=1, keepalive_expiry=KEEPALIVE
                        ),
                    )
                )
            return self._connection

    def _retire(self, connection: _Connection) -> None:
        """Let the next request make a new connection."""
        connection.retired = True
        if self._connection is connection:
            self._connection = None


async def _close(connection: _Connection) -> None:
    """Close a retired connection that no request uses anymore."""
    try:
        await connection.transport.aclose()
    except Exception:
        logger.debug("Closing an ingest connection failed", exc_info=True)


def _certificate_refused(err: BaseException) -> bool:
    """Whether the publishing point's certificate did not verify."""
    cause: BaseException | None = err
    for _ in range(8):
        if cause is None:
            break
        if isinstance(cause, ssl.SSLCertVerificationError):
            return True
        cause = cause.__cause__ or cause.__context__
    return False
