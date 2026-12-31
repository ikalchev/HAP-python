"""A publishing point: an HTTP/2 server with mutual TLS on the loopback."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
import contextlib
from dataclasses import dataclass, field, replace
from pathlib import Path
import ssl
import tempfile
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
import pytest

from pyhap.media._clip_upload.credentials import UploadCredentials
from pyhap.media._clip_upload.ingest import IngestClient

from .bench import AGENT, CAMERA_KEY, KEY_NUMBER
from .pki import Authority, der

h2_config = pytest.importorskip("h2.config")


h2_connection = pytest.importorskip("h2.connection")


h2_events = pytest.importorskip("h2.events")


h2_settings = pytest.importorskip("h2.settings")


PATH_SECRET = "c2VjcmV0LXBhdGgtdG9rZW4"


QUERY_SECRET = "c2VjcmV0LXF1ZXJ5LXRva2Vu"


HANG = 0


DROP = -1


# The connection takes no more requests, this one included.
GOAWAY = -2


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
        self.gone = False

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
        if self.gone:
            return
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
        if status == GOAWAY:
            self.h2.close_connection(last_stream_id=stream_id - 2)
            self.gone = True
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


class Pki:
    """The certificates of a test."""

    def __init__(self) -> None:
        self.server_authority = Authority("Test Ingest")
        self.client_authority = Authority("Test Hub")
        self.client_key = ec.generate_private_key(ec.SECP256R1())
        self.client_certificate = der(
            self.client_authority.issue(self.client_key.public_key())
        )

    def server_context(
        self, *names: x509.GeneralName, authority: Authority | None = None
    ) -> ssl.SSLContext:
        """Return the server's TLS context, with a certificate for the names."""
        key = ec.generate_private_key(ec.SECP256R1())
        certificate = (authority or self.server_authority).issue(
            key.public_key(), "ingest", names=names
        )
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.verify_mode = ssl.CERT_REQUIRED
        context.load_verify_locations(cadata=self.client_authority.der)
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

    def credentials(self, url: str) -> UploadCredentials:
        """Return what a hub provisions for ``url``."""
        return UploadCredentials(
            self.client_key,
            self.client_certificate,
            self.client_authority.der,
            CAMERA_KEY,
            KEY_NUMBER,
            url,
            (self.server_authority.der,),
        )

    @contextlib.asynccontextmanager
    async def client(
        self, url: str, credentials: dict[str, Any] | None = None, **options: Any
    ) -> AsyncGenerator[IngestClient]:
        """A client that does not wait between its attempts.

        ``credentials`` are the ones that differ from the test's.
        """
        options = {"retry_delay": 0.0, "retry_time": 0.0, **options}
        held = replace(self.credentials(url), **(credentials or {}))
        client = IngestClient(held, AGENT, **options)
        try:
            yield client
        finally:
            await client.close()


@contextlib.asynccontextmanager
async def serve(context: ssl.SSLContext) -> AsyncGenerator[IngestServer]:
    """A server on the loopback."""
    ingest = IngestServer(context)
    server = await asyncio.get_running_loop().create_server(
        lambda: _Protocol(ingest), "127.0.0.1", 0, ssl=context
    )
    ingest.port = server.sockets[0].getsockname()[1]
    try:
        yield ingest
    finally:
        server.close()
        for transport in ingest.transports:
            transport.abort()
        await server.wait_closed()
