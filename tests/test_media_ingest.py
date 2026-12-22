"""Tests for pyhap.media.ingest against a local HTTP/2 server with mutual TLS."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import dataclasses
from dataclasses import dataclass, field
import datetime
import ipaddress
import logging
import os
from pathlib import Path
import ssl
import stat
import sys
import tempfile
from typing import Any, cast

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
import pytest

from pyhap.media import MediaError, ingest as ingest_module
from pyhap.media.ingest import (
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

from .media_peer import wait_until

anyio = pytest.importorskip("anyio")
httpx = pytest.importorskip("httpx")
h2_config = pytest.importorskip("h2.config")
h2_connection = pytest.importorskip("h2.connection")
h2_events = pytest.importorskip("h2.events")
h2_exceptions = pytest.importorskip("h2.exceptions")
h2_settings = pytest.importorskip("h2.settings")

pytestmark = pytest.mark.timeout(30)

PATH_SECRET = "c2VjcmV0LXBhdGgtdG9rZW4"
QUERY_SECRET = "c2VjcmV0LXF1ZXJ5LXRva2Vu"
AGENT = "HKSV/3.0 pyhap-test/1.0 (Vendor; Model; 1.2.3)"
PLAYLIST = "application/vnd.apple.mpegurl"
HANG = 0
DROP = -1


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


def _name(common_name: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


def make_authority(
    common_name: str,
    issuer: tuple[ec.EllipticCurvePrivateKey, x509.Certificate] | None = None,
) -> tuple[ec.EllipticCurvePrivateKey, x509.Certificate]:
    """Return a certificate authority, self-signed without an ``issuer``."""
    key = ec.generate_private_key(ec.SECP256R1())
    signer, issuer_name = key, _name(common_name)
    if issuer is not None:
        signer, issuer_name = issuer[0], issuer[1].subject
    now = datetime.datetime.now(datetime.UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(_name(common_name))
        .issuer_name(issuer_name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(signer, hashes.SHA256())
    )
    return key, certificate


def issue(
    authority: tuple[ec.EllipticCurvePrivateKey, x509.Certificate],
    common_name: str,
    *,
    names: tuple[x509.GeneralName, ...] = (),
) -> tuple[ec.EllipticCurvePrivateKey, x509.Certificate]:
    """Return a key and its certificate; with ``names`` for a server."""
    authority_key, authority_certificate = authority
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.datetime.now(datetime.UTC)
    usage = (
        ExtendedKeyUsageOID.SERVER_AUTH if names else ExtendedKeyUsageOID.CLIENT_AUTH
    )
    builder = (
        x509.CertificateBuilder()
        .subject_name(_name(common_name))
        .issuer_name(authority_certificate.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([usage]), critical=False)
    )
    if names:
        builder = builder.add_extension(
            x509.SubjectAlternativeName(list(names)), critical=False
        )
    return key, builder.sign(authority_key, hashes.SHA256())


def der(certificate: x509.Certificate) -> bytes:
    """Return the certificate as DER."""
    return certificate.public_bytes(serialization.Encoding.DER)


@dataclass
class Received:
    """One request the server got."""

    method: str
    path: str
    headers: dict[str, str]
    body: bytes
    alpn: str | None
    client_certificate: bytes | None


class _Protocol(asyncio.Protocol):
    def __init__(self, server: IngestServer) -> None:
        self.server = server
        self.h2 = h2_connection.H2Connection(
            h2_config.H2Configuration(client_side=False)
        )
        self.transport: asyncio.Transport | None = None
        self.alpn: str | None = None
        self.peer: bytes | None = None
        self.streams: dict[int, tuple[dict[str, str], bytearray]] = {}

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        assert isinstance(transport, asyncio.Transport)
        self.transport = transport
        tls = transport.get_extra_info("ssl_object")
        self.alpn = tls.selected_alpn_protocol()
        self.peer = tls.getpeercert(binary_form=True)
        self.server.connections += 1
        self.server.transports.append(transport)
        self.h2.initiate_connection()
        self.h2.update_settings(
            {h2_settings.SettingCodes.INITIAL_WINDOW_SIZE: 16 * 1024 * 1024}
        )
        self.h2.increment_flow_control_window(64 * 1024 * 1024)
        transport.write(self.h2.data_to_send())

    def data_received(self, data: bytes) -> None:
        assert self.transport is not None
        for event in self.h2.receive_data(data):
            if isinstance(event, h2_events.RequestReceived):
                headers = {
                    (k.decode() if isinstance(k, bytes) else k): (
                        v.decode() if isinstance(v, bytes) else v
                    )
                    for k, v in event.headers
                }
                self.streams[event.stream_id] = (headers, bytearray())
            elif isinstance(event, h2_events.DataReceived):
                self.streams[event.stream_id][1].extend(event.data)
                self.h2.acknowledge_received_data(
                    event.flow_controlled_length, event.stream_id
                )
            elif isinstance(event, h2_events.StreamEnded):
                self._answer(event.stream_id)
        if not self.transport.is_closing():
            self.transport.write(self.h2.data_to_send())

    def _answer(self, stream_id: int) -> None:
        assert self.transport is not None
        headers, body = self.streams.pop(stream_id)
        path = headers.get(":path", "")
        self.server.requests.append(
            Received(
                headers.get(":method", ""),
                path,
                {k: v for k, v in headers.items() if not k.startswith(":")},
                bytes(body),
                self.alpn,
                self.peer,
            )
        )
        status = self.server.next_status(path)
        if status == HANG:
            return
        if status == DROP:
            self.transport.abort()
            return
        answer = b"" if status < 400 else b'{"error": "test"}'
        response = [(":status", str(status)), ("content-length", str(len(answer)))]
        if 300 <= status < 400:
            response.append(("location", "https://other.invalid/elsewhere"))
        self.h2.send_headers(stream_id, response, end_stream=not answer)
        if answer:
            self.h2.send_data(stream_id, answer, end_stream=True)


@dataclass
class IngestServer:
    """An HTTP/2 server on the loopback that wants a client certificate."""

    context: ssl.SSLContext
    port: int = 0
    connections: int = 0
    requests: list[Received] = field(default_factory=list)
    statuses: dict[str, list[int]] = field(default_factory=dict)
    transports: list[asyncio.Transport] = field(default_factory=list)

    def next_status(self, path: str) -> int:
        """Return the scripted status for the path, 201 without a script."""
        for fragment, statuses in self.statuses.items():
            if fragment in path and statuses:
                return statuses.pop(0) if len(statuses) > 1 else statuses[0]
        return 201

    def url(self, host: str = "localhost") -> str:
        """Return a publishing point address with secrets in path and query."""
        return f"https://{host}:{self.port}/v1/{PATH_SECRET}/?auth={QUERY_SECRET}"


@dataclass
class Pki:
    """The certificates of a test."""

    server_authority: tuple[ec.EllipticCurvePrivateKey, x509.Certificate]
    client_authority: tuple[ec.EllipticCurvePrivateKey, x509.Certificate]
    client_key: ec.EllipticCurvePrivateKey
    client_certificate: x509.Certificate

    def server_context(self, *names: x509.GeneralName) -> ssl.SSLContext:
        """Return the server's TLS context, with a certificate for the names."""
        key, certificate = issue(self.server_authority, "ingest", names=names)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.verify_mode = ssl.CERT_REQUIRED
        context.load_verify_locations(cadata=der(self.client_authority[1]))
        context.set_alpn_protocols(["h2"])
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "server.pem"
            path.write_bytes(
                certificate.public_bytes(serialization.Encoding.PEM)
                + key.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                )
            )
            context.load_cert_chain(str(path))
        return context

    def client(self, url: str, **options: Any) -> IngestClient:
        """Return a client with the test's credentials that does not wait."""
        options.setdefault("retry_delay", 0.0)
        options.setdefault("retry_time", 0.0)
        options.setdefault("server_authorities", [der(self.server_authority[1])])
        options.setdefault("certificate_chain", [der(self.client_authority[1])])
        return IngestClient(
            url,
            self.client_key,
            der(self.client_certificate),
            user_agent=AGENT,
            **options,
        )


@pytest.fixture(name="pki", scope="module")
def pki_fixture() -> Pki:
    client_authority = make_authority("Test Hub")
    client_key, client_certificate = issue(client_authority, "Test Camera")
    return Pki(
        make_authority("Test Ingest"), client_authority, client_key, client_certificate
    )


async def serve(context: ssl.SSLContext) -> tuple[IngestServer, asyncio.Server]:
    """Start a server on the loopback."""
    ingest = IngestServer(context)
    server = await asyncio.get_running_loop().create_server(
        lambda: _Protocol(ingest), "127.0.0.1", 0, ssl=context
    )
    ingest.port = server.sockets[0].getsockname()[1]
    return ingest, server


async def stop(ingest: IngestServer, server: asyncio.Server) -> None:
    """Stop a server and drop its connections."""
    server.close()
    for transport in ingest.transports:
        transport.abort()
    await server.wait_closed()


@pytest.fixture(name="server")
async def server_fixture(pki: Pki) -> AsyncIterator[IngestServer]:
    ingest, server = await serve(
        pki.server_context(
            x509.DNSName("localhost"),
            x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
        )
    )
    yield ingest
    await stop(ingest, server)


@pytest.fixture(name="client")
async def client_fixture(pki: Pki, server: IngestServer) -> AsyncIterator[IngestClient]:
    client = pki.client(server.url())
    yield client
    await client.close()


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
    assert request.client_certificate == der(pki.client_certificate)
    assert client.host == "localhost"


async def test_extra_headers(server: IngestServer, client: IngestClient) -> None:
    """Test further headers are sent and the client's own cannot be set."""
    await client.put("a.m4s", b"x", "video/mp4", headers={"X-Duration": "4.0"})
    assert server.requests[0].headers["x-duration"] == "4.0"
    for headers in (
        {"User-Agent": "other"},
        {"content-type": "text/plain"},
        {"Host": "other.invalid"},
        {"x-bad name": "1"},
        {"x-bad": "1\r\nx-injected: 1"},
    ):
        with pytest.raises(ValueError, match="header"):
            await client.put("a.m4s", b"x", "video/mp4", headers=headers)
    with pytest.raises(ValueError, match="content-type"):
        await client.put("a.m4s", b"x", "video/mp4\r\nx-injected: 1")
    assert len(server.requests) == 1


async def test_already_held_is_ok(server: IngestServer, client: IngestClient) -> None:
    """Test 208, the answer to an object the session holds, counts as taken."""
    server.statuses["index.m3u8"] = [208]
    result = await client.put("session_7/index.m3u8", b"#EXTM3U\n", PLAYLIST)
    assert (result.status, result.ok, result.attempts) == (208, True, 1)


async def test_many_objects_share_one_connection(
    server: IngestServer, client: IngestClient
) -> None:
    """Test objects sent at once go over one connection."""
    results = await asyncio.gather(
        *(client.put(f"track{i}/index.m3u8", b"#EXTM3U\n", PLAYLIST) for i in range(6))
    )
    assert all(result.ok for result in results)
    assert server.connections == 1
    assert len(server.requests) == 6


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

    async def wait_for(waiting: Any, timeout: float) -> None:
        nonlocal now
        waiting.close()
        waits.append(timeout)
        now += timeout
        raise TimeoutError

    async with pki.client(server.url(), retry_delay=1.0, retry_time=30.0) as client:
        monkeypatch.setattr("pyhap.media.ingest.asyncio.wait_for", wait_for)
        monkeypatch.setattr("pyhap.media.ingest.time.monotonic", lambda: now)
        result = await client.put("s/segment_1001.m4s", b"data", "video/mp4")
        monkeypatch.undo()
    assert waits == [1.0, 2.0, 4.0, MAX_RETRY_DELAY, MAX_RETRY_DELAY]
    assert (result.status, result.attempts) == (503, len(waits) + 1)


async def test_default_retries(pki: Pki, server: IngestServer) -> None:
    """Test a client waits between its attempts without being told to."""
    client = IngestClient(
        server.url(), pki.client_key, der(pki.client_certificate), user_agent=AGENT
    )
    assert client._retry_delay == DEFAULT_RETRY_DELAY > 0
    assert client._retry_time == DEFAULT_RETRY_TIME > 10 * DEFAULT_RETRY_DELAY


async def test_close_ends_an_object_that_waits_for_its_retry(
    pki: Pki, server: IngestServer
) -> None:
    """Test closing does not wait for the next attempt, and there is none."""
    server.statuses["segment"] = [503]
    client = pki.client(server.url(), retry_delay=600.0)
    waiting = asyncio.ensure_future(
        client.put("s/segment_1001.m4s", b"data", "video/mp4")
    )
    await wait_until(lambda: len(server.requests) == 1 and not client._attempts)
    await client.close()
    assert await waiting == PutResult(0, 2, "Closed")
    assert len(server.requests) == 1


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
    caplog.set_level(logging.DEBUG, logger="pyhap.media.ingest")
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


async def test_other_objects_survive_a_retry(pki: Pki, server: IngestServer) -> None:
    """Test a retry leaves an object on the old connection alone."""
    server.statuses["slow"] = [HANG]
    server.statuses["failing"] = [503, 201]
    async with pki.client(server.url()) as client:
        slow = asyncio.ensure_future(client.put("slow.m4s", b"s", "video/mp4"))
        await wait_until(lambda: len(server.requests) == 1)
        failing = await client.put("failing.m4s", b"f", "video/mp4")
        assert (failing.status, failing.attempts) == (201, 2)
        # Still waiting on the first connection, not failed by the retry.
        assert not slow.done()
        slow.cancel()
        with pytest.raises(asyncio.CancelledError):
            await slow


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
        connection.transport.handle_async_request = handle
        result = await client.put("s/segment_1001.m4s", b"data", "video/mp4")
    assert (result.status, result.attempts) == (400, 1)
    assert MAX_ANSWER < read <= MAX_ANSWER + size


async def test_server_authority_that_is_no_root(pki: Pki, server: IngestServer) -> None:
    """Test an intermediate authority the hub names is enough on its own."""
    root = make_authority("Test Root")
    between = make_authority("Test Between", root)
    context = dataclasses.replace(pki, server_authority=between).server_context(
        x509.DNSName("localhost")
    )
    other, listener = await serve(context)
    try:
        async with pki.client(
            other.url(), server_authorities=[der(between[1])]
        ) as client:
            assert (await client.put("s/index.m3u8", b"#EXTM3U\n", PLAYLIST)).ok
        async with pki.client(
            other.url(), server_authorities=[der(pki.server_authority[1])]
        ) as client:
            result = await client.put("s/index.m3u8", b"#EXTM3U\n", PLAYLIST)
        assert (result.status, result.attempts) == (0, 1)
    finally:
        await stop(other, listener)


async def test_wrong_host_in_certificate(pki: Pki) -> None:
    """Test a server whose certificate names another host gets nothing."""
    ingest, server = await serve(pki.server_context(x509.DNSName("other.invalid")))
    try:
        async with pki.client(ingest.url()) as client:
            result = await client.put("s/index.m3u8", b"#EXTM3U\n", PLAYLIST)
        assert (result.status, result.ok, result.attempts) == (0, False, 1)
        assert result.error
        assert not ingest.requests
    finally:
        await stop(ingest, server)


async def test_unknown_server_authority(pki: Pki, server: IngestServer) -> None:
    """Test a server of an authority the client was not given gets nothing."""
    other = [der(make_authority("Other")[1])]
    for authorities in (other, []):
        async with pki.client(server.url(), server_authorities=authorities) as client:
            result = await client.put("s/index.m3u8", b"#EXTM3U\n", PLAYLIST)
        assert (result.status, result.attempts) == (0, 1)
    assert not server.requests


def test_certificate_check_ends_in_a_loop_of_errors() -> None:
    """Test errors that name each other as their cause do not hang a retry."""
    first, second = OSError("first"), OSError("second")
    first.__context__, second.__context__ = second, first
    assert not ingest_module._certificate_refused(first)
    second.__cause__ = ssl.SSLCertVerificationError()
    assert ingest_module._certificate_refused(first)


async def test_client_certificate_is_required(pki: Pki, server: IngestServer) -> None:
    """Test a certificate of another authority is refused by the server."""
    authority = make_authority("Other Hub")
    key, certificate = issue(authority, "Other Camera")
    client = IngestClient(
        server.url(),
        key,
        der(certificate),
        user_agent=AGENT,
        server_authorities=[der(pki.server_authority[1])],
        retry_delay=0.0,
        retry_time=0.0,
    )
    async with client:
        result = await client.put("s/index.m3u8", b"#EXTM3U\n", PLAYLIST)
    assert (result.status, result.ok) == (0, False)
    assert not server.requests


@pytest.mark.parametrize(
    "path",
    [
        "",
        "/session_1/index.m3u8",
        "session_1//index.m3u8",
        "session_1/../index.m3u8",
        "../index.m3u8",
        "./index.m3u8",
        "session_1/index.m3u8?x=1",
        "session_1/index.m3u8#x",
        "session_1/in dex.m3u8",
        "session_1\\index.m3u8",
        "https://other.invalid/index.m3u8",
        "//other.invalid/index.m3u8",
        "@other.invalid/index.m3u8",
        "session_1/%2e%2e/index.m3u8",
    ],
)
async def test_path_stays_below_publishing_point(
    server: IngestServer, client: IngestClient, path: str
) -> None:
    """Test a path that could leave the publishing point is refused."""
    with pytest.raises(ValueError, match="not a path"):
        await client.put(path, b"x", PLAYLIST)
    assert not server.requests
    assert not server.connections


@pytest.mark.parametrize(
    "url",
    [
        f"http://localhost/{PATH_SECRET}/",
        f"https://user:{PATH_SECRET}@localhost/",
        f"https://localhost/{PATH_SECRET}/#fragment",
        f"https:///{PATH_SECRET}/",
        f"https://localhost:port/{PATH_SECRET}/",
        f"/{PATH_SECRET}/",
        "",
    ],
)
def test_publishing_point_must_be_https(pki: Pki, url: str) -> None:
    """Test other addresses are refused without repeating them."""
    with pytest.raises(ValueError, match="plain https") as raised:
        pki.client(url)
    assert PATH_SECRET not in str(raised.value)


def test_publishing_point_forms(pki: Pki) -> None:
    """Test the host of a publishing point with a port, without, and IPv6."""
    assert pki.client(f"https://example.invalid/{PATH_SECRET}").host == (
        "example.invalid"
    )
    assert pki.client("https://example.invalid:8443/").host == "example.invalid"
    assert pki.client("https://[::1]:8443/x/").host == "::1"


def test_credentials_are_checked(pki: Pki) -> None:
    """Test unreadable certificates and a foreign key are refused at once."""
    other_key = ec.generate_private_key(ec.SECP256R1())
    with pytest.raises(ValueError, match="not for the client key"):
        IngestClient(
            "https://example.invalid/",
            other_key,
            der(pki.client_certificate),
            user_agent=AGENT,
        )
    with pytest.raises(ValueError):
        IngestClient(
            "https://example.invalid/", pki.client_key, b"junk", user_agent=AGENT
        )
    with pytest.raises(ValueError):
        pki.client("https://example.invalid/", server_authorities=[b"junk"])
    with pytest.raises(ValueError):
        pki.client("https://example.invalid/", certificate_chain=[b"junk"])


class _PublicKey:
    """A public key that is equal to itself only, as older libraries had it."""

    def __init__(self, key: ec.EllipticCurvePublicKey) -> None:
        self._key = key

    def public_bytes(self, *args: Any) -> bytes:
        return self._key.public_bytes(*args)


class _PrivateKey:
    def __init__(self, key: ec.EllipticCurvePrivateKey) -> None:
        self._key = key

    def public_key(self) -> _PublicKey:
        return _PublicKey(self._key.public_key())


def test_client_key_is_compared_by_its_encoding(pki: Pki) -> None:
    """Test the key check does not need key objects that compare by value."""
    key = cast(ec.EllipticCurvePrivateKey, _PrivateKey(pki.client_key))
    client = IngestClient(
        "https://example.invalid/", key, der(pki.client_certificate), user_agent=AGENT
    )
    assert client.host == "example.invalid"
    other = cast(
        ec.EllipticCurvePrivateKey,
        _PrivateKey(ec.generate_private_key(ec.SECP256R1())),
    )
    with pytest.raises(ValueError, match="not for the client key"):
        IngestClient(
            "https://example.invalid/",
            other,
            der(pki.client_certificate),
            user_agent=AGENT,
        )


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


async def test_closed_client(pki: Pki, server: IngestServer) -> None:
    """Test a closed client sends nothing and closing twice is fine."""
    client = pki.client(server.url())
    await client.close()
    await client.close()
    with pytest.raises(IngestError, match="closed"):
        await client.put("s/index.m3u8", b"#EXTM3U\n", PLAYLIST)
    assert issubclass(IngestError, MediaError)
    assert not server.connections


async def test_close_ends_objects_on_their_way(pki: Pki, server: IngestServer) -> None:
    """Test closing ends an object that waits for its answer."""
    server.statuses["slow"] = [HANG]
    client = pki.client(server.url())
    waiting = asyncio.ensure_future(client.put("slow.m4s", b"data", "video/mp4"))
    await wait_until(lambda: len(server.requests) == 1)
    await client.close()
    assert await waiting == PutResult(0, 1, "Closed")
    assert len(server.requests) == 1


async def test_close_ends_objects_on_a_connection_left_behind(
    pki: Pki, server: IngestServer
) -> None:
    """Test closing ends an object on a connection a failed object left."""
    server.statuses["slow"] = [HANG]
    server.statuses["failing"] = [503, 201]
    client = pki.client(server.url())
    slow = asyncio.ensure_future(client.put("slow.m4s", b"s", "video/mp4"))
    await wait_until(lambda: len(server.requests) == 1)
    assert (await client.put("failing.m4s", b"f", "video/mp4")).attempts == 2
    assert server.connections == 2
    assert not slow.done()
    await client.close()
    assert await slow == PutResult(0, 1, "Closed")
    await wait_until(lambda: all(t.is_closing() for t in server.transports))


async def test_close_ends_an_object_that_is_connecting(
    pki: Pki, server: IngestServer
) -> None:
    """Test nothing is sent once the client is closed."""
    # The first object of a client, which loads the credentials first.
    client = pki.client(server.url())
    first = asyncio.ensure_future(client.put("first.m4s", b"x", "video/mp4"))
    await asyncio.sleep(0)
    await client.close()
    assert await first == PutResult(0, 1, "Closed")
    # An object that has the credentials and needs a new connection.
    server.statuses["refused"] = [503]
    client = pki.client(server.url())
    assert (await client.put("refused.m4s", b"x", "video/mp4")).status == 503
    held = len(server.requests)
    late = asyncio.ensure_future(client.put("late.m4s", b"x", "video/mp4"))
    for _ in range(2):
        await asyncio.sleep(0)
    await client.close()
    assert await late == PutResult(0, 1, "Closed")
    assert len(server.requests) == held
    with pytest.raises(IngestError, match="closed"):
        await client.put("s/index.m3u8", b"#EXTM3U\n", PLAYLIST)


async def test_close_while_the_credentials_load(
    pki: Pki, server: IngestServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test a client closed while a thread loads its credentials sends nothing."""
    client = pki.client(server.url())
    prepare = ingest_module._prepare

    def load(*args: Any) -> ssl.SSLContext:
        # close() cancels the object, which leaves the thread behind.
        client._closed = True
        return prepare(*args)

    monkeypatch.setattr(ingest_module, "_prepare", load)
    result = await client.put("s/index.m3u8", b"#EXTM3U\n", PLAYLIST)
    assert result == PutResult(0, 1, "Closed")
    assert not server.connections


async def test_connection_that_does_not_close(
    pki: Pki, server: IngestServer, caplog: pytest.LogCaptureFixture
) -> None:
    """Test a retired connection that fails to close does not fail the object."""
    caplog.set_level(logging.DEBUG)
    server.statuses["segment"] = [503, 201]
    async with pki.client(server.url()) as client:
        connection = await client._connect()
        assert connection is not None
        aclose = connection.transport.aclose

        async def fail() -> None:
            await aclose()
            raise OSError("gone")

        connection.transport.aclose = fail
        assert (await client.put("s/segment_1001.m4s", b"x", "video/mp4")).attempts == 2
    assert "Closing an ingest connection failed" in caplog.text


async def test_cancelled_caller_is_not_taken_for_a_close(
    pki: Pki, server: IngestServer
) -> None:
    """Test a put that is cancelled as the client closes stays cancelled."""
    server.statuses["slow"] = [HANG]
    client = pki.client(server.url())
    waiting = asyncio.ensure_future(client.put("slow.m4s", b"data", "video/mp4"))
    await wait_until(lambda: len(server.requests) == 1)
    waiting.cancel()
    await client.close()
    with pytest.raises(asyncio.CancelledError):
        await waiting


async def test_credentials_that_do_not_load(
    pki: Pki, server: IngestServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test a TLS context that cannot be built is an IngestError."""

    def fail(*_: Any) -> ssl.SSLContext:
        raise ssl.SSLError("no")

    monkeypatch.setattr("pyhap.media.ingest._prepare", fail)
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


async def test_missing_extra(
    pki: Pki, server: IngestServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test the missing extra is named when the first object is sent."""
    monkeypatch.setitem(sys.modules, "httpx", None)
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


def test_public_names() -> None:
    """Test the module names what an application and the uploader use."""
    names = set(ingest_module.__all__)
    assert names >= {
        "IngestClient",
        "IngestError",
        "PutResult",
        "require_http2",
        "user_agent",
    }
    assert all(hasattr(ingest_module, name) for name in names)
    assert not [name for name in names if name.startswith("_")]
