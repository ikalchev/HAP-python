"""Tests for the ingest client against a local HTTP/2 server with mutual TLS."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import ipaddress
import logging
import os
from pathlib import Path
import socket
import ssl
import stat
import sys
import tempfile
from typing import Any, cast
from unittest.mock import AsyncMock

from cryptography import x509
from cryptography.hazmat.primitives import serialization
import pytest

from pyhap.media import _cmaf as cmaf
from pyhap.media._clip_upload import ingest as ingest_module
from pyhap.media._clip_upload.controller import ClipUploadController
from pyhap.media._clip_upload.ingest import (
    DEFAULT_RETRY_DELAY,
    DEFAULT_RETRY_TIME,
    DEFAULT_TIMEOUT,
    MAX_ANSWER,
    MAX_RETRY_DELAY,
    MIN_RETRIES,
    IngestClient,
    IngestError,
    PutResult,
    user_agent,
)
from pyhap.media._clip_upload.uploader import ClipUploader
from pyhap.media.clip_buffer import ClipBuffer
from tests.clip_media import INIT, T0, unseal
from tests.media_peer import wait_until

from .bench import (
    AGENT,
    CAMERA_KEY,
    KEY,
    Controller,
    media_playlist,
    payload,
    recording_of,
    start_clip,
    start_time,
    stopped_clip,
    upload_of,
)
from .pki import Authority, der
from .server import (
    DROP,
    GOAWAY,
    HANG,
    PATH_SECRET,
    QUERY_SECRET,
    IngestServer,
    Pki,
    serve,
)

anyio = pytest.importorskip("anyio")
httpx = pytest.importorskip("httpx")
h2_exceptions = pytest.importorskip("h2.exceptions")

pytestmark = pytest.mark.timeout(30)

PLAYLIST = "application/vnd.apple.mpegurl"
LOCALHOST = x509.DNSName("localhost")


class Clock:
    """Moves the clock of the event loop ahead, so a timer is due at once."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._monkeypatch = monkeypatch
        self._ahead = 0.0

    def advance(self, seconds: float) -> None:
        """Let ``seconds`` pass. Timers that are due run as the loop goes on."""
        if not self._ahead:
            loop = asyncio.get_running_loop()
            real = loop.time
            self._monkeypatch.setattr(loop, "time", lambda: real() + self._ahead)
        self._ahead += seconds


@pytest.fixture(name="clock")
def clock_fixture(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return Clock(monkeypatch)


@pytest.fixture(name="pki", scope="module")
def pki_fixture() -> Pki:
    return Pki()


@pytest.fixture(name="server")
async def server_fixture(pki: Pki) -> AsyncIterator[IngestServer]:
    address = x509.IPAddress(ipaddress.ip_address("127.0.0.1"))
    async with serve(pki.server_context(LOCALHOST, address)) as server:
        yield server


@pytest.fixture(name="client")
async def client_fixture(pki: Pki, server: IngestServer) -> AsyncIterator[IngestClient]:
    async with pki.client(server.url()) as client:
        yield client


async def test_put_sends_object_over_http2(
    pki: Pki, server: IngestServer, client: IngestClient
) -> None:
    """Test a PUT reaches the publishing point as HTTP/2 with the certificate."""
    body = bytes(range(256)) * 4096
    result = await client.put("session_7/high/segment_1001.m4s", body, "video/mp4")
    assert result == PutResult(201, 1, None)
    assert result.ok
    (request,) = server.requests
    assert request.method == "PUT"
    assert request.path == (
        f"/v1/{PATH_SECRET}/session_7/high/segment_1001.m4s?auth={QUERY_SECRET}"
    )
    assert request.alpn == "h2"
    assert request.body == body
    assert request.headers["content-type"] == "video/mp4"
    assert request.headers["user-agent"] == AGENT
    assert request.headers["content-length"] == str(len(body))
    assert request.client_certificate == pki.client_certificate


async def test_large_object_is_sent_in_pieces(pki: Pki, server: IngestServer) -> None:
    """Test a segment is handed on in pieces.

    httpcore copies what is left of a piece with every frame it sends.
    """
    sizes: list[int] = []

    async def handle(request: Any) -> Any:
        sizes.extend([len(piece) async for piece in request.stream])
        return httpx.Response(
            201, stream=httpx.ByteStream(b""), extensions={"http_version": b"HTTP/2"}
        )

    async with pki.client(server.url()) as client:
        connection = await client._connect()
        connection.handle_async_request = handle
        assert (await client.put("s/a.m4s", bytes(150_000), "video/mp4")).ok
    assert sizes == [65536, 65536, 150_000 - 2 * 65536]


async def test_address_keeps_its_path(pki: Pki, server: IngestServer) -> None:
    """Test one slash joins the object to the path, whatever the path is."""
    for path in ("", "/", "/a", "/a/", "/a//"):
        async with pki.client(f"https://localhost:{server.port}{path}") as client:
            assert (await client.put("s/index.m3u8", b"#EXTM3U\n", PLAYLIST)).ok
    assert [request.path for request in server.requests] == [
        "/s/index.m3u8",
        "/s/index.m3u8",
        "/a/s/index.m3u8",
        "/a/s/index.m3u8",
        "/a//s/index.m3u8",
    ]


async def test_already_held_is_ok(server: IngestServer, client: IngestClient) -> None:
    """Test 208, the answer to an object the session holds, counts as taken."""
    server.statuses["index.m3u8"] = [208]
    result = await client.put("session_7/index.m3u8", b"#EXTM3U\n", PLAYLIST)
    assert (result.status, result.ok, result.attempts) == (208, True, 1)


async def test_server_error_is_retried_on_new_connection(
    server: IngestServer, client: IngestClient
) -> None:
    """Test a 5xx answer sends the object again over a new connection."""
    server.statuses["segment_1001"] = [503, 201]
    result = await client.put("s/segment_1001.m4s", b"data", "video/iso.segment")
    assert (result.status, result.attempts, result.error) == (201, 2, None)
    assert [request.body for request in server.requests] == [b"data", b"data"]
    assert server.connections == 2
    # The next object stays on the second connection.
    assert (await client.put("s/segment_1002.m4s", b"data", "video/mp4")).ok
    assert server.connections == 2


async def test_connection_the_server_gives_up_costs_no_attempt(
    server: IngestServer, client: IngestClient
) -> None:
    """Test an object on its way as the server ends an idle connection.

    httpcore sends it again on a new one itself, and reads the body again.
    """
    server.statuses["segment_1002"] = [GOAWAY, 201]
    assert (await client.put("s/segment_1001.m4s", b"one", "video/mp4")).ok
    result = await client.put("s/segment_1002.m4s", b"two", "video/mp4")
    assert result == PutResult(201, 1, None)
    assert [request.body for request in server.requests] == [b"one", b"two", b"two"]
    assert server.connections == 2


async def test_gives_up_after_retries(
    server: IngestServer, client: IngestClient
) -> None:
    """Test a lasting 5xx is returned after the retries."""
    server.statuses["segment"] = [500]
    result = await client.put("s/segment_1001.m4s", b"data", "video/mp4")
    assert (result.status, result.ok) == (500, False)
    assert result.attempts == MIN_RETRIES + 1 == len(server.requests)


async def test_retries_go_on_for_the_retry_time(pki: Pki, server: IngestServer) -> None:
    """Test an outage longer than the least number of retries is waited out."""
    server.statuses["segment"] = [503] * (MIN_RETRIES + 4) + [201]
    async with pki.client(server.url(), retry_time=60.0) as client:
        result = await client.put("s/segment_1001.m4s", b"data", "video/mp4")
    assert (result.status, result.attempts) == (201, MIN_RETRIES + 5)


async def test_retry_delay_doubles_up_to_a_bound(
    pki: Pki, server: IngestServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test the waits between the attempts, and that they fill the retry time."""
    server.statuses["segment"] = [503]
    now = 1000.0
    waits: list[float] = []

    async def sleep(delay: float) -> None:
        nonlocal now
        waits.append(delay)
        now += delay

    async with pki.client(server.url(), retry_delay=1.0, retry_time=30.0) as client:
        monkeypatch.setattr(ingest_module.asyncio, "sleep", sleep)
        monkeypatch.setattr(
            "pyhap.media._clip_upload.ingest.time.monotonic", lambda: now
        )
        result = await client.put("s/segment_1001.m4s", b"data", "video/mp4")
        monkeypatch.undo()
    assert waits == [1.0, 2.0, 4.0, MAX_RETRY_DELAY, MAX_RETRY_DELAY]
    assert (result.status, result.attempts) == (503, len(waits) + 1)


async def test_default_retries(pki: Pki, server: IngestServer) -> None:
    """Test a client waits between its attempts without being told to."""
    client = IngestClient(pki.credentials(server.url()), AGENT)
    assert client._retry_delay == DEFAULT_RETRY_DELAY > 0
    assert client._retry_time == DEFAULT_RETRY_TIME > 10 * DEFAULT_RETRY_DELAY


@pytest.mark.parametrize("status", [400, 401, 404, 413, 426])
async def test_client_error_is_final(
    server: IngestServer, client: IngestClient, status: int
) -> None:
    """Test a 4xx answer is not retried."""
    server.statuses["segment"] = [status]
    result = await client.put("s/segment_1001.m4s", b"data", "video/mp4")
    assert (result.status, result.ok, result.attempts) == (status, False, 1)
    assert len(server.requests) == 1


async def test_connection_is_kept_after_client_error(
    server: IngestServer, client: IngestClient
) -> None:
    """Test answers with a body leave the connection usable."""
    server.statuses["refused"] = [400]
    for _ in range(20):
        assert (await client.put("s/refused.m4s", b"data", "video/mp4")).status == 400
    assert (await client.put("s/taken.m4s", b"data", "video/mp4")).ok
    assert server.connections == 1


async def test_publishing_point_no_request_can_carry(
    pki: Pki, server: IngestServer
) -> None:
    """Test an address with characters a request cannot carry ends at once."""
    url = f"https://localhost:{server.port}/a\x00b/"
    async with pki.client(url) as client:
        result = await client.put("s/index.m3u8", b"#EXTM3U\n", PLAYLIST)
    assert (result.status, result.attempts, result.error) == (0, 1, "InvalidURL")
    assert not server.requests


async def test_redirect_is_not_followed(
    server: IngestServer, client: IngestClient
) -> None:
    """Test a redirect to another host is returned, not followed."""
    server.statuses["index"] = [307]
    result = await client.put("s/index.m3u8", b"#EXTM3U\n", PLAYLIST)
    assert (result.status, result.ok, result.attempts) == (307, False, 1)
    assert len(server.requests) == 1


async def test_dropped_connection_is_retried(
    server: IngestServer, client: IngestClient
) -> None:
    """Test an object whose connection dropped is sent again."""
    server.statuses["segment"] = [DROP, 201]
    result = await client.put("s/segment_1001.m4s", b"data", "video/mp4")
    assert (result.status, result.attempts) == (201, 2)
    assert server.connections == 2


@pytest.mark.parametrize(
    "error",
    [
        anyio.EndOfStream(),
        h2_exceptions.ProtocolError("a stream that is gone"),
        ValueError("semaphore released too many times"),
    ],
    ids=lambda error: type(error).__name__,
)
async def test_error_httpx_does_not_wrap_is_retried(
    server: IngestServer,
    client: IngestClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
) -> None:
    """Test an error of the layers below costs a retry, not the object."""
    caplog.set_level(logging.DEBUG, logger="pyhap.media._clip_upload.ingest")
    handle = httpx.AsyncHTTPTransport.handle_async_request
    errors = [error]

    async def broken(transport: Any, request: Any) -> Any:
        response = await handle(transport, request)
        if errors:
            await response.aclose()
            raise errors.pop()
        return response

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", broken)
    result = await client.put("s/segment_1001.m4s", b"data", "video/mp4")
    assert (result.status, result.attempts, result.error) == (201, 2, None)
    assert server.connections == 2
    # The log says where it came from, for one that is a bug.
    assert f"{type(error).__name__} while sending an object" in caplog.text
    assert "in broken" in caplog.text


@pytest.mark.parametrize(
    ("status", "attempts"), [(201, 1), (400, 1), (503, MIN_RETRIES + 1)]
)
async def test_answer_counts_without_its_body(
    server: IngestServer,
    client: IngestClient,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    attempts: int,
) -> None:
    """Test an answer whose body breaks off counts, its connection does not."""
    server.statuses["segment"] = [status]

    async def broken(response: Any) -> AsyncIterator[bytes]:
        yield b"<"
        raise anyio.EndOfStream

    with monkeypatch.context() as patch:
        patch.setattr(httpx.Response, "aiter_raw", broken)
        result = await client.put("s/segment_1001.m4s", b"data", "video/mp4")
    assert (result.status, result.attempts, result.error) == (status, attempts, None)
    assert (await client.put("s/index.m3u8", b"#EXTM3U\n", PLAYLIST)).ok
    assert server.connections == attempts + 1


async def test_dropped_connection_gives_up(
    server: IngestServer, client: IngestClient
) -> None:
    """Test a connection that always drops ends without a status."""
    server.statuses["segment"] = [DROP]
    result = await client.put("s/segment_1001.m4s", b"data", "video/mp4")
    assert (result.status, result.ok, result.attempts) == (0, False, MIN_RETRIES + 1)
    assert result.error


async def test_timeout_is_retried(pki: Pki, server: IngestServer, clock: Clock) -> None:
    """Test an object that gets no answer in time is sent again."""
    server.statuses["segment"] = [HANG, HANG, 201]
    async with pki.client(server.url()) as client:
        sending = asyncio.ensure_future(
            client.put("s/segment_1001.m4s", b"data", "video/mp4")
        )
        for attempt in (1, 2):
            await wait_until(lambda: len(server.requests) == attempt)  # noqa: B023
            clock.advance(DEFAULT_TIMEOUT + 1)
        result = await sending
    assert (result.status, result.attempts) == (201, 3)
    assert server.connections == 3


async def test_time_for_an_object_grows_with_its_size(
    server: IngestServer, client: IngestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test a large object gets the time its body takes on a slow uplink."""
    budgets: list[float] = []
    timeout = asyncio.timeout

    def recorded(delay: float | None) -> asyncio.Timeout:
        assert delay is not None
        budgets.append(delay)
        return timeout(delay)

    monkeypatch.setattr(asyncio, "timeout", recorded)
    megabyte = bytes(1_000_000)
    assert (await client.put("s/index.m3u8", b"#EXTM3U\n", PLAYLIST)).ok
    assert (await client.put("s/segment_1001.m4s", megabyte, "video/mp4")).ok
    monkeypatch.undo()
    # 8 s for a megabyte at 1 Mbit/s, next to nothing for a playlist.
    assert budgets == [
        pytest.approx(DEFAULT_TIMEOUT, abs=0.001),
        pytest.approx(DEFAULT_TIMEOUT + 8.0),
    ]
    assert budgets[0] >= DEFAULT_TIMEOUT


async def test_no_answer_in_time(pki: Pki, server: IngestServer) -> None:
    """Test an object that never gets an answer ends with the error's name."""
    server.statuses["segment"] = [HANG]
    async with pki.client(server.url(), timeout=0.1) as client:
        result = await client.put("s/segment_1001.m4s", b"data", "video/mp4")
    assert (result.status, result.attempts) == (0, MIN_RETRIES + 1)
    assert result.error is not None
    assert "Timeout" in result.error
    # Which waiting for data over TLS always raises.
    assert "SSL" not in result.error


async def test_cancelled_object_takes_its_connection_along(
    server: IngestServer, client: IngestClient
) -> None:
    """Test the connection of a cancelled object is not used again.

    The request is not reset when it is cancelled, and a cancellation in
    the middle of a write leaves a connection that fails the next object.
    """
    server.statuses["slow"] = [HANG]
    assert (await client.put("first.m4s", b"x", "video/mp4")).ok
    slow = asyncio.ensure_future(client.put("slow.m4s", b"s", "video/mp4"))
    await wait_until(lambda: len(server.requests) == 2)
    slow.cancel()
    with pytest.raises(asyncio.CancelledError):
        await slow
    result = await client.put("next.m4s", b"x", "video/mp4")
    assert (result.status, result.attempts) == (201, 1)
    assert server.connections == 2
    # The connection that was left is closed, not kept half used.
    await wait_until(server.transports[0].is_closing)


async def test_answer_over_another_protocol_is_not_trusted(
    server: IngestServer, client: IngestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test an answer that did not come over HTTP/2 does not count."""
    handle = httpx.AsyncHTTPTransport.handle_async_request

    async def downgraded(transport: Any, request: Any) -> Any:
        response = await handle(transport, request)
        response.extensions["http_version"] = b"HTTP/1.1"
        return response

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", downgraded)
    result = await client.put("s/index.m3u8", b"#EXTM3U\n", PLAYLIST)
    assert result == PutResult(0, MIN_RETRIES + 1, "NotHttp2")
    assert not result.ok
    # Each attempt went over a connection of its own.
    assert server.connections == MIN_RETRIES + 1


async def test_environment_proxy_is_not_used(
    pki: Pki, server: IngestServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test the objects go to the publishing point, whatever the environment says."""
    for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    for name in ("SSL_CERT_FILE", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    created: list[dict[str, Any]] = []
    transport = httpx.AsyncHTTPTransport

    def create(**options: Any) -> httpx.AsyncHTTPTransport:
        created.append(options)
        return transport(**options)

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", create)
    async with pki.client(server.url()) as client:
        assert (await client.put("s/index.m3u8", b"#EXTM3U\n", PLAYLIST)).ok
    (options,) = created
    assert options["trust_env"] is False
    assert (options["http1"], options["http2"]) == (False, True)
    # One connection, whose loss retires it, for all objects of the client.
    assert options["limits"].max_connections == 1


async def test_tls_version_floor(pki: Pki, server: IngestServer) -> None:
    """Test the client offers no TLS version before 1.2."""
    async with pki.client(server.url()) as client:
        assert (await client.put("s/index.m3u8", b"#EXTM3U\n", PLAYLIST)).ok
        assert client._context is not None
        assert client._context.minimum_version == ssl.TLSVersion.TLSv1_2
        assert client._context.verify_mode == ssl.CERT_REQUIRED
        assert client._context.check_hostname


async def test_client_key_file(
    pki: Pki, server: IngestServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test the key ssl reads from a file is encrypted, private and gone after."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    seen: list[tuple[int, int, bytes]] = []
    load = ssl.SSLContext.load_cert_chain

    def load_cert_chain(context: ssl.SSLContext, path: str, **options: Any) -> None:
        file = Path(path)
        seen.append(
            (
                stat.S_IMODE(file.stat().st_mode),
                stat.S_IMODE(file.parent.stat().st_mode),
                file.read_bytes(),
            )
        )
        load(context, path, **options)

    monkeypatch.setattr(ssl.SSLContext, "load_cert_chain", load_cert_chain)
    async with pki.client(server.url()) as client:
        assert (await client.put("s/index.m3u8", b"#EXTM3U\n", PLAYLIST)).ok
    ((mode, folder_mode, content),) = seen
    if os.name == "posix":
        assert (mode, folder_mode) == (0o600, 0o700)
    assert b"BEGIN ENCRYPTED PRIVATE KEY" in content
    assert b"BEGIN PRIVATE KEY" not in content
    # The certificate and its authority.
    assert content.count(b"BEGIN CERTIFICATE") == 2
    assert not list(tmp_path.iterdir())


async def test_long_answer_is_cut_off(pki: Pki, server: IngestServer) -> None:
    """Test an answer that does not end is read up to a bound only."""
    size = 1000
    read = 0

    async def body() -> AsyncIterator[bytes]:
        nonlocal read
        while True:
            read += size
            yield b"x" * size

    async def handle(request: Any) -> Any:
        return httpx.Response(
            400, content=body(), extensions={"http_version": b"HTTP/2"}
        )

    async with pki.client(server.url()) as client:
        connection = await client._connect()
        assert connection is not None
        connection.handle_async_request = handle
        result = await client.put("s/segment_1001.m4s", b"data", "video/mp4")
    assert (result.status, result.attempts) == (400, 1)
    assert MAX_ANSWER < read <= MAX_ANSWER + size


async def test_server_authority_that_is_no_root(pki: Pki) -> None:
    """Test an intermediate authority the hub names is enough on its own."""
    between = Authority("Test Between", Authority("Test Root"))
    async with serve(pki.server_context(LOCALHOST, authority=between)) as server:
        for authority, status in ((between, 201), (pki.server_authority, 0)):
            named = {"server_authorities": (authority.der,)}
            async with pki.client(server.url(), named) as client:
                result = await client.put("s/index.m3u8", b"#EXTM3U\n", PLAYLIST)
            assert (result.status, result.attempts) == (status, 1)


async def test_wrong_host_in_certificate(pki: Pki) -> None:
    """Test a server whose certificate names another host gets nothing."""
    context = pki.server_context(x509.DNSName("other.invalid"))
    async with serve(context) as server, pki.client(server.url()) as client:
        result = await client.put("s/index.m3u8", b"#EXTM3U\n", PLAYLIST)
        assert (result.status, result.ok, result.attempts) == (0, False, 1)
        assert result.error == "ConnectError (SSLCertVerificationError)"
        assert not server.requests


async def test_unknown_server_authority(pki: Pki, server: IngestServer) -> None:
    """Test a server of an authority the client was not given gets nothing."""
    for authorities in ((Authority("Other").der,), ()):
        named = {"server_authorities": authorities}
        async with pki.client(server.url(), named) as client:
            result = await client.put("s/index.m3u8", b"#EXTM3U\n", PLAYLIST)
        assert (result.status, result.attempts) == (0, 1)
    assert not server.requests


async def test_error_names_its_cause(pki: Pki, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test a host without an address can be told from other failures."""
    monkeypatch.setattr(
        asyncio.get_running_loop(),
        "getaddrinfo",
        AsyncMock(side_effect=socket.gaierror(-2, "ingest.invalid is unknown")),
    )
    async with pki.client(f"https://ingest.invalid/{PATH_SECRET}") as client:
        result = await client.put("s/index.m3u8", b"#EXTM3U\n", PLAYLIST)
    assert result.error == "ConnectError (gaierror)"


def test_causes_end_in_a_loop_of_errors() -> None:
    """Test errors that name each other as their cause do not hang a retry."""
    first, second = OSError("first"), ConnectionResetError("second")
    first.__context__, second.__context__ = second, first
    assert ingest_module._describe(first) == ("OSError (ConnectionResetError)", False)
    second.__cause__ = ssl.SSLCertVerificationError()
    assert ingest_module._describe(first) == (
        "OSError (SSLCertVerificationError)",
        True,
    )


def test_cause_of_a_host_with_several_addresses() -> None:
    """Test the cause is found when every address failed."""
    error = OSError("All connection attempts failed")
    error.__cause__ = ExceptionGroup("", [ConnectionRefusedError(), OSError()])
    assert ingest_module._describe(error) == ("OSError (ConnectionRefusedError)", False)


async def test_client_certificate_is_required(pki: Pki, server: IngestServer) -> None:
    """Test a certificate of another authority is refused by the server."""
    certificate = Authority("Other Hub").issue(pki.client_key.public_key())
    other = {"certificate": der(certificate)}
    async with pki.client(server.url(), other) as client:
        result = await client.put("s/index.m3u8", b"#EXTM3U\n", PLAYLIST)
    assert (result.status, result.ok) == (0, False)
    assert not server.requests


async def test_secrets_stay_out_of_logs_and_results(
    pki: Pki,
    server: IngestServer,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test the address, its query and the key reach no log and no file.

    The header compression's own debug records show the address, as the
    module documents; every other logger must not.
    """
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    caplog.set_level(logging.DEBUG)
    server.statuses["retried"] = [503, 201]
    server.statuses["refused"] = [400]
    server.statuses["dropped"] = [DROP]
    results = []
    async with pki.client(server.url()) as client:
        for name in ("taken", "retried", "refused", "dropped"):
            results.append(await client.put(f"s/{name}.m4s", b"data", "video/mp4"))
    assert [result.status for result in results] == [201, 201, 400, 0]
    records = [r for r in caplog.records if not r.name.startswith("hpack")]
    assert {record.name.split(".")[0] for record in records} >= {"pyhap", "httpcore"}
    logged = "\n".join(record.getMessage() for record in records)
    assert "s/taken.m4s" in logged
    key = pki.client_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    shown = logged + "".join(repr(result) for result in results) + repr(client)
    for secret in (PATH_SECRET, QUERY_SECRET, key.splitlines()[1]):
        assert secret not in shown
    assert not list(tmp_path.iterdir())


async def test_connection_that_does_not_close(
    pki: Pki, server: IngestServer, caplog: pytest.LogCaptureFixture
) -> None:
    """Test a retired connection that fails to close does not fail the object."""
    caplog.set_level(logging.DEBUG)
    server.statuses["segment"] = [503, 201]
    async with pki.client(server.url()) as client:
        connection = await client._connect()
        assert connection is not None
        aclose = connection.aclose

        async def fail() -> None:
            await aclose()
            raise OSError("gone")

        connection.aclose = fail
        assert (await client.put("s/segment_1001.m4s", b"x", "video/mp4")).attempts == 2
    assert "Closing an ingest connection failed" in caplog.text


async def test_credentials_that_do_not_load(
    pki: Pki, server: IngestServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test a TLS context that cannot be built is an IngestError."""

    def fail(*_: Any) -> ssl.SSLContext:
        raise ssl.SSLError("no")

    monkeypatch.setattr("pyhap.media._clip_upload.ingest._prepare", fail)
    async with pki.client(server.url()) as client:
        with pytest.raises(IngestError, match="credentials"):
            await client.put("s/index.m3u8", b"#EXTM3U\n", PLAYLIST)


async def test_temporary_directory_that_cannot_be_used(
    pki: Pki, server: IngestServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test a client key that cannot be written out is an IngestError."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "missing"))
    async with pki.client(server.url()) as client:
        with pytest.raises(IngestError, match="credentials") as raised:
            await client.put("s/index.m3u8", b"#EXTM3U\n", PLAYLIST)
        assert isinstance(raised.value.__cause__, FileNotFoundError)
        assert not server.connections
        # The client is not spent: the next object tries again.
        monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
        assert (await client.put("s/index.m3u8", b"#EXTM3U\n", PLAYLIST)).ok


@pytest.mark.parametrize("module", ["httpx", "h2"])
async def test_missing_extra(
    pki: Pki, server: IngestServer, monkeypatch: pytest.MonkeyPatch, module: str
) -> None:
    """Test the missing extra is named when the first object is sent."""
    monkeypatch.setitem(sys.modules, module, None)
    async with pki.client(server.url()) as client:
        with pytest.raises(ImportError, match=r"HAP-python\[Recording\]"):
            await client.put("s/index.m3u8", b"#EXTM3U\n", PLAYLIST)


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        (
            ("ExampleCam/1.2.0", "Example", "Model One", "4.5.6"),
            "HKSV/3.0 ExampleCam/1.2.0 (Example; Model One; 4.5.6)",
        ),
        (
            ("HAP python", "A; B (C)", "M:1\r\nX", ""),
            "HKSV/3.0 HAP-python (A B C; M 1 X; unknown)",
        ),
        (("", "Ünïcode", " m ", "1"), "HKSV/3.0 unknown (n code; m; 1)"),
    ],
)
def test_user_agent(fields: tuple[str, str, str, str], expected: str) -> None:
    """Test the User-Agent form and that fields cannot break it."""
    assert user_agent(*fields) == expected


# --- An uploader on the real connection ---------------------------------------


def uploader_of(controller: Controller) -> ClipUploader:
    return ClipUploader(
        cast(ClipUploadController, controller), ClipBuffer(), user_agent=lambda: AGENT
    )


async def test_clips_reach_the_publishing_point(
    pki: Pki, server: IngestServer, caplog: pytest.LogCaptureFixture
) -> None:
    """Verify two clips arrive sealed, in order, each on one connection."""
    caplog.set_level("DEBUG", logger="pyhap")
    controller = Controller([])
    uploader = uploader_of(controller)
    credentials = pki.credentials(server.url())
    buffer = recording_of(3)
    start_clip(uploader, upload_of(7, credentials), stopped_clip(buffer))
    await wait_until(lambda: uploader.running == 0)
    start_clip(uploader, upload_of(8, credentials), stopped_clip(buffer, 1))
    await wait_until(lambda: uploader.running == 0)
    await uploader.close()
    assert controller.log == ["started 7", "stopped 7", "started 8", "stopped 8"]
    assert server.connections == 2
    base = f"/v1/{PATH_SECRET}/"
    assert [request.path for request in server.requests] == [
        f"{base}{name}?auth={QUERY_SECRET}"
        for name in (
            "session_7/index.m3u8",
            "session_7/video/index.m3u8",
            "session_7/video/video.init",
            "session_7/video/segment_1001.m4s",
            "session_7/video/segment_1002.m4s",
            "session_7/video/segment_1003.m4s",
            "session_7/video/index.m3u8",
            "session_8/index.m3u8",
            "session_8/video/index.m3u8",
            "session_8/video/video.init",
            "session_8/video/segment_1001.m4s",
            "session_8/video/index.m3u8",
        )
    ]
    requests = server.requests
    assert {request.method for request in requests} == {"PUT"}
    assert {request.headers["user-agent"] for request in requests} == {AGENT}
    assert {request.client_certificate for request in requests} == {
        pki.client_certificate
    }
    assert [request.headers["content-type"] for request in requests[:7]] == [
        cmaf.PLAYLIST_CONTENT_TYPE,
        cmaf.PLAYLIST_CONTENT_TYPE,
        cmaf.INIT_CONTENT_TYPE,
        *[cmaf.SEGMENT_CONTENT_TYPE] * 3,
        cmaf.PLAYLIST_CONTENT_TYPE,
    ]
    assert start_time(requests[0].body) == cmaf.start_time_text(cmaf.unix_time(T0))
    assert unseal(KEY, requests[2].body) == cmaf.cmaf_header(INIT)
    assert [unseal(KEY, request.body) for request in requests[3:6]] == [
        payload(0),
        payload(1),
        payload(2),
    ]
    assert requests[6].body == media_playlist(2.0, 2.0, 2.0)
    for secret in (PATH_SECRET, QUERY_SECRET, CAMERA_KEY.hex(), KEY.key.hex()):
        assert secret not in caplog.text


async def test_refused_segment_fails_the_clip(
    pki: Pki, server: IngestServer, caplog: pytest.LogCaptureFixture
) -> None:
    """Verify a segment the publishing point refuses ends the clip."""
    server.statuses["segment_1002"] = [403]
    controller = Controller([])
    uploader = uploader_of(controller)
    clip = stopped_clip(recording_of(3))
    start_clip(uploader, upload_of(7, pki.credentials(server.url())), clip)
    await wait_until(lambda: uploader.running == 0)
    await uploader.close()
    assert controller.log == ["started 7", "failed 7"]
    refused, last = server.requests[-2:]
    assert refused.path.startswith(
        f"/v1/{PATH_SECRET}/session_7/video/segment_1002.m4s"
    )
    # The clip ends with the segment before it.
    assert last.path.startswith(f"/v1/{PATH_SECRET}/session_7/video/index.m3u8")
    assert last.body == media_playlist(2.0)
    assert clip.ended
    assert "video/segment_1002.m4s (2032 bytes) was answered 403" in caplog.text
    assert PATH_SECRET not in caplog.text
    assert QUERY_SECRET not in caplog.text


async def test_close_while_a_segment_is_on_its_way(
    pki: Pki, server: IngestServer
) -> None:
    """Verify a clip is closed over a new connection when the uploader closes."""
    server.statuses["segment_1002"] = [HANG]
    controller = Controller([])
    uploader = uploader_of(controller)
    clip = recording_of(3).clip(T0)
    start_clip(uploader, upload_of(7, pki.credentials(server.url())), clip)
    await wait_until(
        lambda: any("segment_1002" in request.path for request in server.requests)
    )
    assert server.connections == 1
    await uploader.close()
    assert controller.log == ["started 7", "stopped 7"]
    assert clip.ended
    # The segment that got no answer is not part of the clip.
    last = server.requests[-1]
    assert last.path.startswith(f"/v1/{PATH_SECRET}/session_7/video/index.m3u8")
    assert last.body == media_playlist(2.0)
    # Its connection was not used again.
    assert server.connections == 2
    await wait_until(lambda: all(t.is_closing() for t in server.transports))
