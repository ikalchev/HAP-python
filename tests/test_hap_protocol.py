"""Tests for the HAPServerProtocol."""

import asyncio
import contextlib
import errno
import socket
import time
from typing import Any, NoReturn, cast
from unittest.mock import MagicMock, Mock, patch
from uuid import uuid1

from cryptography.exceptions import InvalidTag
import pytest

from pyhap import hap_handler, hap_protocol
from pyhap.accessory import Accessory, Bridge, get_topic
from pyhap.accessory_driver import AccessoryDriver
from pyhap.characteristic import Characteristic
from pyhap.connection import HAPConnectionHandle
from pyhap.const import HAP_REPR_AID, HAP_REPR_IID, HAP_REPR_VALUE
from pyhap.hap_crypto import HAPCrypto, hap_hkdf
from pyhap.hap_handler import HAPResponse
from pyhap.service import Service
from tests.conftest import run_scheduled_jobs


class MockTransport(asyncio.Transport):
    """A mock transport."""

    _is_closing: bool = False

    def set_write_buffer_limits(
        self, high: int | None = None, low: int | None = None
    ) -> None:
        """Set the write buffer limits."""

    def can_write_eof(self) -> bool:
        """Return True as TCP transports can write EOF."""
        return True

    def write_eof(self) -> None:
        """Write EOF to the stream."""

    def close(self) -> None:
        """Close the stream."""
        self._is_closing = True

    def is_closing(self) -> bool:
        """Return True if the transport is closing or closed."""
        return self._is_closing


class MockHAPCrypto:
    """Mock HAPCrypto that only returns plaintext."""

    def __init__(self) -> None:
        """Create the mock object."""
        self._crypt_in_buffer = bytearray()  # Encrypted buffer

    def receive_data(self, buffer: bytes) -> None:
        """Receive data into the encrypted buffer."""
        self._crypt_in_buffer += buffer

    def decrypt(self) -> bytearray:
        """Mock as plaintext."""
        decrypted = self._crypt_in_buffer
        self._crypt_in_buffer = bytearray()  # Encrypted buffer
        return decrypted

    def encrypt(self, data: bytes) -> bytes:
        """Mock as plaintext."""
        return data


def _enable_encryption(hap_proto: hap_protocol.HAPServerProtocol) -> None:
    """Install the plaintext crypto mock and mark the session encrypted."""
    assert hap_proto.handler is not None
    hap_proto.hap_crypto = cast("HAPCrypto", MockHAPCrypto())
    hap_proto.handler.is_encrypted = True


async def _await_response(hap_proto: hap_protocol.HAPServerProtocol) -> None:
    """Wait for a pending delayed response, ignoring failures."""
    response = hap_proto.response
    assert response is not None
    assert response.task is not None
    with contextlib.suppress(Exception, asyncio.CancelledError):
        await response.task


def test_connection_management(driver: AccessoryDriver) -> None:
    """Verify closing the connection removes it from the pool."""
    loop = MagicMock()
    addr_info = ("1.2.3.4", 5)
    addr_info2 = ("1.2.3.5", 6)

    transport = MagicMock(get_extra_info=Mock(return_value=addr_info))
    connections: dict[Any, Any] = {}
    driver.add_accessory(Accessory(driver, "TestAcc"))

    hap_proto = hap_protocol.HAPServerProtocol(loop, connections, driver)
    hap_proto.connection_made(transport)
    connection = hap_proto.connection_handle
    assert connection is not None
    other = HAPConnectionHandle(addr_info2, 4096)
    driver.async_subscribe_client_topic(connection, "1.1", True)
    driver.async_subscribe_client_topic(connection, "2.2", True)
    driver.async_subscribe_client_topic(other, "1.1", True)

    assert "1.1" in driver.topics
    assert "2.2" in driver.topics

    assert connection in driver.topics["1.1"]
    assert connection in driver.topics["2.2"]
    assert other in driver.topics["1.1"]

    assert len(connections) == 1
    assert connections[connection] == hap_proto
    hap_proto.connection_lost(None)
    assert len(connections) == 0
    assert "1.1" in driver.topics
    assert "2.2" not in driver.topics
    assert connection not in driver.topics["1.1"]
    assert other in driver.topics["1.1"]

    hap_proto.connection_made(transport)
    assert len(connections) == 1
    assert connections[hap_proto.connection_handle] == hap_proto
    hap_proto.close()
    assert len(connections) == 0

    hap_proto.connection_made(transport)
    assert len(connections) == 1
    assert connections[hap_proto.connection_handle] == hap_proto
    hap_proto.connection_lost(None)
    assert len(connections) == 0


def test_pair_setup(driver: AccessoryDriver) -> None:
    """Verify an non-encrypt request."""
    loop = MagicMock()
    transport = MagicMock()
    connections = {}
    driver.add_accessory(Accessory(driver, "TestAcc"))

    hap_proto = hap_protocol.HAPServerProtocol(loop, connections, driver)
    hap_proto.connection_made(transport)

    with patch.object(hap_proto.transport, "write") as writer:
        hap_proto.data_received(
            b"POST /pair-setup HTTP/1.1\r\n"
            b"Host: Bridge\\032C77C47._hap._tcp.local\r\n"
            b"Content-Length: 6\r\n"
            b"Content-Type: application/pairing+tlv8\r\n"
            b"\r\n"
            b"\x00\x01\x00\x06\x01\x01"
        )

    assert writer.call_args_list[0][0][0].startswith(b"HTTP/1.1 200 OK\r\n") is True

    hap_proto.close()


def test_request_body_over_limit_closes_connection(driver: AccessoryDriver) -> None:
    """Verify a request body over the size limit aborts the connection.

    Without the limit a peer can stream an arbitrarily large body (h11 does
    not cap total body size) and exhaust memory before the request is ever
    handled.
    """
    loop = MagicMock()
    transport = MockTransport()
    connections = {}
    driver.add_accessory(Accessory(driver, "TestAcc"))

    hap_proto = hap_protocol.HAPServerProtocol(loop, connections, driver)
    hap_proto.connection_made(transport)

    body = b"x" * (hap_protocol.MAX_REQUEST_BODY_SIZE + 1)
    with patch.object(hap_proto.transport, "write") as writer:
        hap_proto.data_received(
            b"POST /pair-setup HTTP/1.1\r\n"
            b"Host: Bridge\032C77C47._hap._tcp.local\r\n"
            b"Content-Length: " + str(len(body)).encode("ascii") + b"\r\n"
            b"Content-Type: application/pairing+tlv8\r\n"
            b"\r\n" + body
        )

    # The connection is dropped before the request is dispatched.
    assert transport._is_closing is True
    assert not connections
    writer.assert_not_called()


def test_request_body_at_limit_is_processed(driver: AccessoryDriver) -> None:
    """Verify a body exactly at the limit is still handled normally."""
    loop = MagicMock()
    transport = MagicMock()
    connections = {}
    driver.add_accessory(Accessory(driver, "TestAcc"))

    hap_proto = hap_protocol.HAPServerProtocol(loop, connections, driver)
    hap_proto.connection_made(transport)

    body = b"x" * hap_protocol.MAX_REQUEST_BODY_SIZE
    with patch.object(hap_proto.transport, "write") as writer:
        hap_proto.data_received(
            b"POST /pair-setup HTTP/1.1\r\n"
            b"Host: Bridge\032C77C47._hap._tcp.local\r\n"
            b"Content-Length: " + str(len(body)).encode("ascii") + b"\r\n"
            b"Content-Type: application/pairing+tlv8\r\n"
            b"\r\n" + body
        )

    # The (garbage) body is dispatched and answered with a 500, not dropped.
    assert not transport.close.called
    assert connections
    assert writer.call_args_list[0][0][0].startswith(b"HTTP/1.1 500") is True
    hap_proto.close()


def test_http10_close(driver: AccessoryDriver) -> None:
    """Test we handle http/1.0."""
    loop = MagicMock()
    transport = MagicMock()
    connections = {}
    driver.add_accessory(Accessory(driver, "TestAcc"))

    hap_proto = hap_protocol.HAPServerProtocol(loop, connections, driver)
    hap_proto.connection_made(transport)

    with patch.object(hap_proto.transport, "write") as writer:
        hap_proto.data_received(
            b"POST /pair-setup HTTP/1.0\r\n"
            b"Connection:close\r\n"
            b"Host: Bridge\\032C77C47._hap._tcp.local\r\n"
            b"Content-Length: 6\r\n"
            b"Content-Type: application/pairing+tlv8\r\n"
            b"\r\n"
            b"\x00\x01\x00\x06\x01\x01"
        )

    assert writer.call_args_list[0][0][0].startswith(b"HTTP/1.1 200 OK\r\n") is True
    assert len(writer.call_args_list) == 1
    assert not connections
    hap_proto.close()


def test_invalid_content_length(driver: AccessoryDriver) -> None:
    """Test we handle invalid content length."""
    loop = MagicMock()
    transport = MagicMock()
    connections = {}
    driver.add_accessory(Accessory(driver, "TestAcc"))

    hap_proto = hap_protocol.HAPServerProtocol(loop, connections, driver)
    hap_proto.connection_made(transport)

    with patch.object(hap_proto.transport, "write") as writer:
        hap_proto.data_received(
            b"POST /pair-setup HTTP/1.0\r\n"
            b"Connection:close\r\n"
            b"Host: Bridge\\032C77C47._hap._tcp.local\r\n"
            b"Content-Length: 2\r\n"
            b"Content-Type: application/pairing+tlv8\r\n"
            b"\r\n"
            b"\x00\x01\x00\x06\x01\x01"
        )
        hap_proto.data_received(
            b"POST /pair-setup HTTP/1.0\r\n"
            b"Connection:close\r\n"
            b"Host: Bridge\\032C77C47._hap._tcp.local\r\n"
            b"Content-Length: 2\r\n"
            b"Content-Type: application/pairing+tlv8\r\n"
            b"\r\n"
            b"\x00\x01\x00\x06\x01\x01"
        )

    assert (
        writer.call_args_list[0][0][0].startswith(
            b"HTTP/1.1 500 Internal Server Error\r\n"
        )
        is True
    )
    assert len(writer.call_args_list) == 1
    assert not connections
    hap_proto.close()


def test_invalid_client_closes_connection(driver: AccessoryDriver) -> None:
    """Test we handle client closing the connection."""
    loop = MagicMock()
    transport = MagicMock()
    connections = {}
    driver.add_accessory(Accessory(driver, "TestAcc"))

    hap_proto = hap_protocol.HAPServerProtocol(loop, connections, driver)
    hap_proto.connection_made(transport)

    with patch.object(hap_proto.transport, "write") as writer:
        hap_proto.data_received(
            b"POST /pair-setup HTTP/1.0\r\n"
            b"Connection:close\r\n"
            b"Host: Bridge\\032C77C47._hap._tcp.local\r\n"
            b"Content-Length: 6\r\n"
            b"Content-Type: application/pairing+tlv8\r\n"
            b"\r\n"
            b"\x00\x01\x00\x06\x01\x01"
        )
        hap_proto.data_received(b"")

    assert writer.call_args_list[0][0][0].startswith(b"HTTP/1.1 200 OK\r\n") is True
    assert len(writer.call_args_list) == 1
    assert not connections
    hap_proto.close()


def test_pair_setup_split_between_packets(driver: AccessoryDriver) -> None:
    """Verify an non-encrypt request."""
    loop = MagicMock()
    transport = MagicMock()
    connections = {}
    driver.add_accessory(Accessory(driver, "TestAcc"))

    hap_proto = hap_protocol.HAPServerProtocol(loop, connections, driver)
    hap_proto.connection_made(transport)

    with patch.object(hap_proto.transport, "write") as writer:
        hap_proto.data_received(
            b"POST /pair-setup HTTP/1.1\r\nHost: Bridge\\032C77C47._hap._tcp.local\r\n"
        )
        hap_proto.data_received(b"Content-Length: 6\r\n")
        hap_proto.data_received(
            b"Content-Type: application/pairing+tlv8\r\n\r\n\x00\x01\x00\x06\x01\x01"
        )

    assert writer.call_args_list[0][0][0].startswith(b"HTTP/1.1 200 OK\r\n") is True

    hap_proto.close()


def test_get_accessories_without_crypto(driver: AccessoryDriver) -> None:
    """Verify an non-encrypt request that expected to be encrypted."""
    loop = MagicMock()
    transport = MagicMock()
    connections = {}
    driver.add_accessory(Accessory(driver, "TestAcc"))

    hap_proto = hap_protocol.HAPServerProtocol(loop, connections, driver)
    hap_proto.connection_made(transport)

    with patch.object(hap_proto.transport, "write") as writer:
        hap_proto.data_received(
            b"GET /accessories HTTP/1.1\r\n"
            b"Host: Bridge\\032C77C47._hap._tcp.local\r\n"
            b"\r\n"
            b""
        )

    hap_proto.close()
    assert b"-70401" in writer.call_args_list[0][0][0]


async def test_get_accessories_with_crypto(driver: AccessoryDriver) -> None:
    """Verify an encrypt accessories request."""
    loop = asyncio.get_running_loop()
    transport = MagicMock()
    transport.is_closing = Mock(return_value=False)
    connections = {}
    driver.add_accessory(Accessory(driver, "TestAcc"))

    hap_proto = hap_protocol.HAPServerProtocol(loop, connections, driver)
    hap_proto.connection_made(transport)

    _enable_encryption(hap_proto)

    with patch.object(hap_proto.transport, "writelines") as writelines:
        hap_proto.data_received(
            b"GET /accessories HTTP/1.1\r\n"
            b"Host: Bridge\\032C77C47._hap._tcp.local\r\n"
            b"\r\n"
            b""
        )
        await run_scheduled_jobs()

    hap_proto.close()
    assert b"accessories" in b"".join(writelines.call_args_list[0][0])


async def test_get_characteristics_with_crypto(driver: AccessoryDriver) -> None:
    """Verify an encrypt characteristics request."""
    loop = asyncio.get_running_loop()
    transport = MagicMock()
    transport.is_closing = Mock(return_value=False)
    connections = {}

    acc = Accessory(driver, "TestAcc", aid=1)
    assert acc.aid == 1
    service = acc.driver.loader.get_service("TemperatureSensor")
    acc.add_service(service)
    driver.add_accessory(acc)

    hap_proto = hap_protocol.HAPServerProtocol(loop, connections, driver)
    hap_proto.connection_made(transport)

    _enable_encryption(hap_proto)

    with patch.object(hap_proto.transport, "writelines") as writelines:
        hap_proto.data_received(
            b"GET /characteristics?id=3762173001.7 HTTP/1.1\r\n"
            b"Host: HASS\\032Bridge\\032YPHW\\032B223AD._hap._tcp.local\r\n"
            b"\r\n"
            b""
        )
        await run_scheduled_jobs()
        hap_proto.data_received(
            b"GET /characteristics?id=1.5 HTTP/1.1\r\n"
            b"Host: HASS\\032Bridge\\032YPHW\\032B223AD._hap._tcp.local\r\n"
            b"\r\n"
            b""
        )
        await run_scheduled_jobs()

    hap_proto.close()
    joined0 = b"".join(writelines.call_args_list[0][0])
    assert b"Content-Length:" in joined0
    assert b"Transfer-Encoding: chunked\r\n\r\n" not in joined0
    assert b"-70402" in joined0

    joined1 = b"".join(writelines.call_args_list[1][0])
    assert b"Content-Length:" in joined1
    assert b"Transfer-Encoding: chunked\r\n\r\n" not in joined1
    assert b"TestAcc" in joined1


async def test_set_characteristics_with_crypto(driver: AccessoryDriver) -> None:
    """Verify an encrypt characteristics request."""
    loop = asyncio.get_running_loop()
    transport = MagicMock()
    transport.is_closing = Mock(return_value=False)
    connections = {}

    acc = Accessory(driver, "TestAcc", aid=1)
    assert acc.aid == 1
    service = acc.driver.loader.get_service("GarageDoorOpener")
    acc.add_service(service)
    driver.add_accessory(acc)

    hap_proto = hap_protocol.HAPServerProtocol(loop, connections, driver)
    hap_proto.connection_made(transport)

    _enable_encryption(hap_proto)

    with patch.object(hap_proto.transport, "writelines") as writelines:
        hap_proto.data_received(
            b"PUT /characteristics HTTP/1.1\r\n"
            b"Host: HASS12\\032AD1C22._hap._tcp.local\r\n"
            b"Content-Length: 50\r\n"
            b"Content-Type: application/hap+json\r\n"
            b"\r\n"
            b'{"characteristics":[{"aid":1,"iid":11,"ev":true}]}'
        )
        await run_scheduled_jobs()

    hap_proto.close()
    assert (
        b"".join(writelines.call_args_list[0][0]) == b"HTTP/1.1 204 No Content\r\n\r\n"
    )


def test_crypto_failure_closes_connection(driver: AccessoryDriver) -> None:
    """Verify a decrypt failure closes the connection."""
    loop = MagicMock()
    addr_info = ("1.2.3.4", 5)
    transport = MagicMock(get_extra_info=Mock(return_value=addr_info))
    connections = {}

    driver.add_accessory(Accessory(driver, "TestAcc"))

    hap_proto = hap_protocol.HAPServerProtocol(loop, connections, driver)
    hap_proto.connection_made(transport)

    _enable_encryption(hap_proto)
    assert connections[hap_proto.connection_handle] == hap_proto
    with patch.object(hap_proto.hap_crypto, "decrypt", side_effect=InvalidTag):
        hap_proto.data_received(b"any")

    assert len(connections) == 0


async def test_empty_encrypted_data(driver: AccessoryDriver) -> None:
    """Verify an encrypt request when we start with an empty block."""
    loop = asyncio.get_running_loop()
    transport = MagicMock()
    transport.is_closing = Mock(return_value=False)
    connections = {}

    driver.add_accessory(Accessory(driver, "TestAcc"))

    hap_proto = hap_protocol.HAPServerProtocol(loop, connections, driver)
    hap_proto.connection_made(transport)

    _enable_encryption(hap_proto)
    with patch.object(hap_proto.transport, "writelines") as writelines:
        hap_proto.data_received(b"")
        hap_proto.data_received(
            b"GET /accessories HTTP/1.1\r\n"
            b"Host: Bridge\\032C77C47._hap._tcp.local\r\n"
            b"\r\n"
            b""
        )
        await run_scheduled_jobs()

    hap_proto.close()
    assert b"accessories" in b"".join(writelines.call_args_list[0][0])


def test_http_11_keep_alive(driver: AccessoryDriver) -> None:
    """Verify we can handle multiple requests."""
    loop = MagicMock()
    transport = MagicMock()
    connections = {}
    driver.add_accessory(Accessory(driver, "TestAcc"))

    hap_proto = hap_protocol.HAPServerProtocol(loop, connections, driver)
    hap_proto.connection_made(transport)

    with patch.object(hap_proto.transport, "write") as writer:
        hap_proto.data_received(
            b"POST /pair-setup HTTP/1.1\r\n"
            b"Host: Bridge\\032C77C47._hap._tcp.local\r\n"
            b"Content-Length: 6\r\n"
            b"Content-Type: application/pairing+tlv8\r\n"
            b"\r\n"
            b"\x00\x01\x00\x06\x01\x01"
        )
        hap_proto.data_received(
            b"POST /pair-setup HTTP/1.1\r\n"
            b"Host: Bridge\\032C77C47._hap._tcp.local\r\n"
            b"Content-Length: 6\r\n"
            b"Content-Type: application/pairing+tlv8\r\n"
            b"\r\n"
            b"\x00\x01\x00\x06\x01\x01"
        )

    assert writer.call_args_list[0][0][0].startswith(b"HTTP/1.1 200 OK\r\n") is True
    hap_proto.close()


async def test_camera_snapshot_connection_closed(driver: AccessoryDriver) -> None:
    """Test camera snapshot when the other side closes the connection."""
    loop = MagicMock()
    transport = MagicMock()
    transport.is_closing = Mock(return_value=True)
    connections = {}

    async def _async_get_snapshot(*_: Any) -> bytes:
        return b"fakesnap"

    acc = Accessory(driver, "TestAcc")
    # get_snapshot/async_get_snapshot are camera-only methods, not part
    # of Accessory's interface; attach them dynamically so the handler
    # dispatches to them.
    acc.async_get_snapshot = _async_get_snapshot  # ty: ignore[missing-attribute]
    driver.add_accessory(acc)

    hap_proto = hap_protocol.HAPServerProtocol(loop, connections, driver)
    hap_proto.connection_made(transport)

    _enable_encryption(hap_proto)

    with patch.object(hap_proto.transport, "write") as writer:
        hap_proto.data_received(
            b"POST /resource HTTP/1.1\r\n"
            b"Host: HASS\\032Bridge\\032BROZ\\0323BF435._hap._tcp.local\r\n"
            b"Content-Length: 79\r\n"
            b"Content-Type: application/hap+json\r\n"
            b"\r\n"
            b'{"image-height":360,"resource-type":"image","image-width":640,"aid":14116'
            b"20844}"
        )
        hap_proto.close()
        await _await_response(hap_proto)
        await asyncio.sleep(0)

    assert writer.call_args_list == []

    hap_proto.close()


def test_camera_snapshot_without_snapshot_support(driver: AccessoryDriver) -> None:
    """Test camera snapshot fails if there is not support for it."""
    loop = MagicMock()
    transport = MagicMock()
    transport.is_closing = Mock(return_value=False)
    connections = {}

    acc = Accessory(driver, "TestAcc")
    driver.add_accessory(acc)

    hap_proto = hap_protocol.HAPServerProtocol(loop, connections, driver)
    hap_proto.connection_made(transport)

    _enable_encryption(hap_proto)

    with patch.object(hap_proto.transport, "writelines") as writelines:
        hap_proto.data_received(
            b"POST /resource HTTP/1.1\r\n"
            b"Host: HASS\\032Bridge\\032BROZ\\0323BF435._hap._tcp.local\r\n"
            b"Content-Length: 79\r\n"
            b"Content-Type: application/hap+json\r\n"
            b"\r\n"
            b'{"image-height":360,"resource-type":"image","image-width":640,"aid":14116'
            b"20844}"
        )

    hap_proto.close()
    assert b"-70402" in b"".join(writelines.call_args_list[0][0])


async def test_camera_snapshot_works_sync(driver: AccessoryDriver) -> None:
    """Test camera snapshot works if there is support for it."""
    loop = MagicMock()
    transport = MagicMock()
    transport.is_closing = Mock(return_value=False)
    connections = {}

    def _get_snapshot(*_: Any) -> bytes:
        return b"fakesnap"

    acc = Accessory(driver, "TestAcc")
    # Camera-only snapshot method, attached dynamically so the
    # handler dispatches to it.
    acc.get_snapshot = _get_snapshot  # ty: ignore[missing-attribute]
    driver.add_accessory(acc)

    hap_proto = hap_protocol.HAPServerProtocol(loop, connections, driver)
    hap_proto.connection_made(transport)

    _enable_encryption(hap_proto)

    with patch.object(hap_proto.transport, "writelines") as writelines:
        hap_proto.data_received(
            b"POST /resource HTTP/1.1\r\n"
            b"Host: HASS\\032Bridge\\032BROZ\\0323BF435._hap._tcp.local\r\n"
            b"Content-Length: 79\r\n"
            b"Content-Type: application/hap+json\r\n"
            b"\r\n"
            b'{"image-height":360,"resource-type":"image","image-width":640,"aid":14116'
            b"20844}"
        )
        await _await_response(hap_proto)
        await asyncio.sleep(0)

    assert b"fakesnap" in b"".join(writelines.call_args_list[0][0])

    hap_proto.close()


async def test_camera_snapshot_works_async(driver: AccessoryDriver) -> None:
    """Test camera snapshot works if there is support for it."""
    loop = MagicMock()
    transport = MagicMock()
    transport.is_closing = Mock(return_value=False)
    connections = {}

    async def _async_get_snapshot(*_: Any) -> bytes:
        return b"fakesnap"

    acc = Accessory(driver, "TestAcc")
    # get_snapshot/async_get_snapshot are camera-only methods, not part
    # of Accessory's interface; attach them dynamically so the handler
    # dispatches to them.
    acc.async_get_snapshot = _async_get_snapshot  # ty: ignore[missing-attribute]
    driver.add_accessory(acc)

    hap_proto = hap_protocol.HAPServerProtocol(loop, connections, driver)
    hap_proto.connection_made(transport)

    _enable_encryption(hap_proto)

    with patch.object(hap_proto.transport, "writelines") as writelines:
        hap_proto.data_received(
            b"POST /resource HTTP/1.1\r\n"
            b"Host: HASS\\032Bridge\\032BROZ\\0323BF435._hap._tcp.local\r\n"
            b"Content-Length: 79\r\n"
            b"Content-Type: application/hap+json\r\n"
            b"\r\n"
            b'{"image-height":360,"resource-type":"image","image-width":640,"aid":14116'
            b"20844}"
        )
        await _await_response(hap_proto)
        await asyncio.sleep(0)

    assert b"fakesnap" in b"".join(writelines.call_args_list[0][0])

    hap_proto.close()


def _snapshot_request(*extra_headers: bytes) -> bytes:
    body = b'{"image-height":360,"resource-type":"image","image-width":640,"aid":1}'
    return (
        b"POST /resource HTTP/1.1\r\n"
        b"Host: HASS\\032Bridge._hap._tcp.local\r\n"
        + b"".join(header + b"\r\n" for header in extra_headers)
        + b"Content-Length: "
        + str(len(body)).encode()
        + b"\r\nContent-Type: application/hap+json\r\n\r\n"
        + body
    )


SNAPSHOT_REQUEST = _snapshot_request()


def _delayed_snapshot_protocol(
    driver: AccessoryDriver, release: asyncio.Event
) -> tuple[hap_protocol.HAPServerProtocol, Accessory, MagicMock]:
    """Create an encrypted connection whose snapshots wait for ``release``.

    Each snapshot is numbered, so responses can be told apart.
    """
    transport = MagicMock(get_extra_info=Mock(return_value=("1.2.3.4", 5)))
    transport.is_closing = Mock(return_value=False)
    calls: list[int] = []

    async def _async_get_snapshot(*_: Any) -> bytes:
        number = len(calls) + 1
        calls.append(number)
        await release.wait()
        return b"snap%d" % number

    acc = Accessory(driver, "TestAcc")
    acc.async_get_snapshot = _async_get_snapshot  # ty: ignore[missing-attribute]
    acc.snapshot_calls = calls  # ty: ignore[missing-attribute]
    driver.add_accessory(acc)
    hap_proto = hap_protocol.HAPServerProtocol(MagicMock(), {}, driver)
    hap_proto.connection_made(transport)
    _enable_encryption(hap_proto)
    return hap_proto, acc, transport


async def test_request_waits_for_delayed_response(driver: AccessoryDriver) -> None:
    """A request behind a delayed response is answered after it, in order."""
    release = asyncio.Event()
    hap_proto, acc, transport = _delayed_snapshot_protocol(driver, release)

    with patch.object(hap_proto.transport, "writelines") as writelines:
        hap_proto.data_received(SNAPSHOT_REQUEST + SNAPSHOT_REQUEST)
        await asyncio.sleep(0)
        assert writelines.call_args_list == []
        transport.close.assert_not_called()
        # The second request is not dispatched before the first is answered.
        assert acc.snapshot_calls == [1]  # ty: ignore[missing-attribute]

        release.set()
        await _await_response(hap_proto)
        await asyncio.sleep(0)
        await _await_response(hap_proto)
        await asyncio.sleep(0)

    responses = [b"".join(call[0]) for call in writelines.call_args_list]
    assert len(responses) == 2
    assert responses[0].endswith(b"snap1")
    assert responses[1].endswith(b"snap2")
    transport.close.assert_not_called()
    hap_proto.close()


async def test_events_wait_for_delayed_response(driver: AccessoryDriver) -> None:
    """Events are not sent while a delayed response is outstanding."""
    release = asyncio.Event()
    hap_proto, acc, _ = _delayed_snapshot_protocol(driver, release)
    assert acc.aid is not None
    handle = hap_proto.connection_handle
    assert handle is not None
    driver.topics[get_topic(acc.aid, 9)] = {handle}

    with patch.object(hap_proto.transport, "writelines") as writelines:
        hap_proto.data_received(SNAPSHOT_REQUEST)
        hap_proto.queue_event(
            {HAP_REPR_AID: acc.aid, HAP_REPR_IID: 9, HAP_REPR_VALUE: 1}, False
        )
        hap_proto._send_events()
        assert writelines.call_args_list == []

        release.set()
        await _await_response(hap_proto)
        await asyncio.sleep(0)

    writes = [b"".join(call[0]) for call in writelines.call_args_list]
    assert len(writes) == 2
    assert writes[0].startswith(b"HTTP/1.1 200 OK")
    assert writes[1].startswith(b"EVENT/1.0 200 OK")
    hap_proto.close()


async def test_cancelled_delayed_response_answers(driver: AccessoryDriver) -> None:
    """A cancelled delayed response is answered with a failure."""
    hap_proto, _, _ = _delayed_snapshot_protocol(driver, asyncio.Event())

    with patch.object(hap_proto.transport, "writelines") as writelines:
        hap_proto.data_received(SNAPSHOT_REQUEST)
        response = hap_proto.response
        assert response is not None
        assert response.task is not None
        await asyncio.sleep(0)
        response.task.cancel()
        await _await_response(hap_proto)
        await asyncio.sleep(0)

    assert b"".join(writelines.call_args_list[0][0]).startswith(
        b"HTTP/1.1 500 Internal Server Error"
    )
    hap_proto.close()


async def test_close_cancels_delayed_response(driver: AccessoryDriver) -> None:
    """Closing the connection stops the work for a delayed response."""
    hap_proto, _, _ = _delayed_snapshot_protocol(driver, asyncio.Event())
    hap_proto.data_received(SNAPSHOT_REQUEST)
    response = hap_proto.response
    assert response is not None
    assert response.task is not None

    hap_proto.close()
    await _await_response(hap_proto)

    assert response.task.cancelled()


async def test_held_data_is_limited(driver: AccessoryDriver) -> None:
    """A peer cannot make us buffer without limit while a response is pending."""
    hap_proto, _, transport = _delayed_snapshot_protocol(driver, asyncio.Event())
    hap_proto.data_received(SNAPSHOT_REQUEST)
    chunk = b"x" * 65536

    for _ in range(hap_protocol.MAX_REQUEST_BODY_SIZE // len(chunk)):
        hap_proto.data_received(chunk)
    transport.close.assert_not_called()

    hap_proto.data_received(chunk)
    transport.close.assert_called_once()


async def test_held_data_is_limited_across_delayed_responses(
    driver: AccessoryDriver,
) -> None:
    """Data still held when the next response is delayed counts toward the limit."""
    release = asyncio.Event()
    hap_proto, _, transport = _delayed_snapshot_protocol(driver, release)
    padding = b"x" * (hap_protocol.MAX_REQUEST_BODY_SIZE - len(SNAPSHOT_REQUEST))

    with patch.object(hap_proto.transport, "writelines"):
        hap_proto.data_received(SNAPSHOT_REQUEST)
        hap_proto.data_received(SNAPSHOT_REQUEST + padding)
        release.set()
        await _await_response(hap_proto)
        release.clear()
        # The second snapshot is pending now and the padding is still held.
        assert hap_proto.response is not None
        transport.close.assert_not_called()

        hap_proto.data_received(SNAPSHOT_REQUEST + b"x")

    transport.close.assert_called_once()
    await asyncio.sleep(0)


async def test_events_coalesce_after_delayed_response(
    driver: AccessoryDriver,
) -> None:
    """Events whose coalescing window is still open wait for it."""
    release = asyncio.Event()
    hap_proto, acc, _ = _delayed_snapshot_protocol(driver, release)
    assert acc.aid is not None
    handle = hap_proto.connection_handle
    assert handle is not None
    driver.topics[get_topic(acc.aid, 9)] = {handle}

    with patch.object(hap_proto.transport, "writelines") as writelines:
        hap_proto.data_received(SNAPSHOT_REQUEST)
        # Schedules the coalescing timer, which has not fired yet.
        hap_proto.queue_event(
            {HAP_REPR_AID: acc.aid, HAP_REPR_IID: 9, HAP_REPR_VALUE: 1}, False
        )
        release.set()
        await _await_response(hap_proto)
        await asyncio.sleep(0)
        assert len(writelines.call_args_list) == 1

        hap_proto._send_events()  # the timer fires

    assert b"".join(writelines.call_args_list[1][0]).startswith(b"EVENT/1.0 200 OK")
    hap_proto.close()


async def test_connection_close_after_delayed_response(
    driver: AccessoryDriver,
) -> None:
    """A delayed response to a request with Connection: close closes it."""
    release = asyncio.Event()
    hap_proto, _, transport = _delayed_snapshot_protocol(driver, release)

    with patch.object(hap_proto.transport, "writelines"):
        hap_proto.data_received(_snapshot_request(b"Connection: close"))
        release.set()
        await _await_response(hap_proto)
        await asyncio.sleep(0)

    transport.close.assert_called_once()


async def test_camera_snapshot_timeout_async(driver: AccessoryDriver) -> None:
    """Test camera snapshot timeout is handled."""
    loop = MagicMock()
    transport = MagicMock()
    transport.is_closing = Mock(return_value=False)
    connections = {}

    async def _async_get_snapshot(*_: Any) -> bytes:
        await asyncio.sleep(10)
        return b"fakesnap"

    acc = Accessory(driver, "TestAcc")
    # get_snapshot/async_get_snapshot are camera-only methods, not part
    # of Accessory's interface; attach them dynamically so the handler
    # dispatches to them.
    acc.async_get_snapshot = _async_get_snapshot  # ty: ignore[missing-attribute]
    driver.add_accessory(acc)

    hap_proto = hap_protocol.HAPServerProtocol(loop, connections, driver)
    hap_proto.connection_made(transport)

    _enable_encryption(hap_proto)

    with (
        patch.object(hap_handler, "RESPONSE_TIMEOUT", 0.1),
        patch.object(hap_proto.transport, "writelines") as writelines,
    ):
        hap_proto.data_received(
            b"POST /resource HTTP/1.1\r\n"
            b"Host: HASS\\032Bridge\\032BROZ\\0323BF435._hap._tcp.local\r\n"
            b"Content-Length: 79\r\n"
            b"Content-Type: application/hap+json\r\n"
            b"\r\n"
            b'{"image-height":360,"resource-type":"image","image-width":640,"aid":14116'
            b"20844}"
        )
        await asyncio.sleep(0.3)

    assert b"-70402" in b"".join(writelines.call_args_list[0][0])

    hap_proto.close()


ASYNC_PUT_REQUEST = (
    b"PUT /characteristics HTTP/1.1\r\n"
    b"Host: HASS12\\032AD1C22._hap._tcp.local\r\n"
    b"Content-Length: 58\r\n"
    b"Content-Type: application/hap+json\r\n"
    b"\r\n"
    b'{"characteristics":[{"aid":1,"iid":9,"value":0,"r":true}]}'
)
ASYNC_PUT_RESPONSE = (
    b"HTTP/1.1 207 Multi-Status\r\n"
    b"Content-Type: application/hap+json\r\n"
    b"Content-Length: 60\r\n\r\n"
    b'{"characteristics":[{"status":0,"value":1,"aid":1,"iid":9}]}'
)


def _async_setter_protocol(
    driver: AccessoryDriver, setter_done: asyncio.Event
) -> hap_protocol.HAPServerProtocol:
    """A connection to an accessory whose char 1.9 has an async setter.

    The setter waits for ``setter_done`` and answers 1 in the write response.
    """
    transport = MagicMock()
    transport.is_closing = Mock(return_value=False)

    async def _setter(_value: int) -> int:
        await setter_done.wait()
        return 1

    acc = Accessory(driver, "TestAcc")
    service = Service(uuid1(), "Test Service")
    char = Characteristic(
        "Value", uuid1(), {"Format": "int", "Permissions": ["pr", "pw", "wr"]}
    )
    char.setter_callback = _setter
    service.add_characteristic(char)
    acc.add_service(service)
    driver.add_accessory(acc)
    assert acc.iid_manager.get_iid(char) == 9

    # The server's connections, as a real protocol is given them: the
    # driver keeps a write response only of a connection it may still
    # answer, see ``AccessoryDriver._is_open``.
    hap_proto = hap_protocol.HAPServerProtocol(
        MagicMock(), driver.http_server.connections, driver
    )
    hap_proto.connection_made(transport)
    _enable_encryption(hap_proto)
    return hap_proto


async def test_set_characteristics_async_setter_write_response(
    driver: AccessoryDriver,
) -> None:
    """The write response of an async setter is sent once the setter is done."""
    setter_done = asyncio.Event()
    hap_proto = _async_setter_protocol(driver, setter_done)

    with patch.object(hap_proto.transport, "writelines") as writelines:
        hap_proto.data_received(ASYNC_PUT_REQUEST)
        writelines.assert_not_called()
        setter_done.set()
        await _await_response(hap_proto)

    hap_proto.close()
    assert b"".join(writelines.call_args_list[0][0]) == ASYNC_PUT_RESPONSE


async def test_get_pipelined_behind_async_setter(driver: AccessoryDriver) -> None:
    """A GET behind an async write is answered after the 207, with the new value."""
    setter_done = asyncio.Event()
    hap_proto = _async_setter_protocol(driver, setter_done)

    with patch.object(hap_proto.transport, "writelines") as writelines:
        hap_proto.data_received(
            ASYNC_PUT_REQUEST
            + b"GET /characteristics?id=1.9 HTTP/1.1\r\n"
            + b"Host: HASS12\\032AD1C22._hap._tcp.local\r\n\r\n"
        )
        await asyncio.sleep(0)
        writelines.assert_not_called()
        setter_done.set()
        await _await_response(hap_proto)
        await run_scheduled_jobs()

    hap_proto.close()
    assert writelines.call_count == 2
    assert b"".join(writelines.call_args_list[0][0]) == ASYNC_PUT_RESPONSE
    assert b"".join(writelines.call_args_list[1][0]) == (
        b"HTTP/1.1 200 OK\r\n"
        b"Content-Type: application/hap+json\r\n"
        b"Content-Length: 49\r\n\r\n"
        b'{"characteristics":[{"aid":1,"iid":9,"value":1}]}'
    )


def test_upgrade_to_encrypted(driver: AccessoryDriver) -> None:
    """Test we switch to encrypted wen we get a shared_key."""
    loop = MagicMock()
    transport = MagicMock()
    transport.is_closing = Mock(return_value=False)
    connections = {}

    acc = Accessory(driver, "TestAcc")
    driver.add_accessory(acc)

    hap_proto = hap_protocol.HAPServerProtocol(loop, connections, driver)
    hap_proto.connection_made(transport)

    assert hap_proto.hap_crypto is None

    def _make_response(*_: Any) -> HAPResponse:
        response = HAPResponse()
        response.shared_key = b"newkey"
        return response

    with (
        patch.object(hap_proto.transport, "writelines"),
        patch.object(hap_proto.handler, "dispatch", _make_response),
    ):
        hap_proto.data_received(
            b"POST /pair-setup HTTP/1.1\r\n"
            b"Host: Bridge\\032C77C47._hap._tcp.local\r\n"
            b"Content-Length: 6\r\n"
            b"Content-Type: application/pairing+tlv8\r\n"
            b"\r\n"
            b"\x00\x01\x00\x06\x01\x01"
        )

    assert hap_proto.hap_crypto is not None
    assert hap_proto.derive_key(b"salt", b"info") == hap_hkdf(
        b"newkey", b"salt", b"info"
    )

    hap_proto.close()
    assert hap_proto.derive_key(b"salt", b"info") is None


def _pair_verify(hap_proto: Any, shared_key: bytes) -> None:
    """Process a handler response that upgrades to ``shared_key``."""
    response = HAPResponse()
    response.shared_key = shared_key
    with patch.object(hap_proto, "send_response"):
        hap_proto._process_response(response)


def test_derive_key_uses_latest_pair_verify(driver: AccessoryDriver) -> None:
    """Test a repeated pair-verify replaces the session key."""
    driver.add_accessory(Accessory(driver, "TestAcc"))
    hap_proto = hap_protocol.HAPServerProtocol(MagicMock(), {}, driver)
    hap_proto.connection_made(MagicMock())
    assert hap_proto.derive_key(b"salt", b"info") is None

    _pair_verify(hap_proto, b"firstkey")
    _pair_verify(hap_proto, b"secondkey")

    assert hap_proto.derive_key(b"salt", b"info") == hap_hkdf(
        b"secondkey", b"salt", b"info"
    )


def test_close_keeps_newer_connection_with_same_peername(
    driver: AccessoryDriver,
) -> None:
    """Test closing a stale connection does not drop a newer one."""
    loop = MagicMock()
    connections = {}
    driver.add_accessory(Accessory(driver, "TestAcc"))
    old_proto = hap_protocol.HAPServerProtocol(loop, connections, driver)
    transport = MagicMock()
    old_proto.connection_made(transport)
    _pair_verify(old_proto, b"oldkey")
    new_proto = hap_protocol.HAPServerProtocol(loop, connections, driver)
    new_proto.connection_made(transport)
    _pair_verify(new_proto, b"newkey")
    # The newer connection has its own handle, even on a reused address.
    assert connections[new_proto.connection_handle] is new_proto

    old_proto.close()

    assert connections[new_proto.connection_handle] is new_proto
    assert old_proto.connection_handle not in connections
    assert old_proto.derive_key(b"salt", b"info") is None
    assert new_proto.derive_key(b"salt", b"info") is not None


class RaisingEOFTransport(MockTransport):
    """A transport whose write_eof fails, e.g. as the peer already half-closed."""

    def __init__(self, error: Exception) -> None:
        """Create the transport."""
        super().__init__()
        self.error = error
        self.write_eof_calls = 0
        self.close_calls = 0

    def write_eof(self) -> None:
        """Fail like a socket that was already shut down by the peer."""
        self.write_eof_calls += 1
        raise self.error

    def close(self) -> None:
        """Close the stream."""
        self.close_calls += 1
        super().close()


@pytest.mark.parametrize(
    "error",
    [
        OSError(errno.ENOTCONN, "Socket not connected"),
        OSError(errno.EPIPE, "Broken pipe"),
        RuntimeError("Cannot call write() after write_eof()"),
    ],
)
def test_close_when_write_eof_fails(driver: AccessoryDriver, error: Exception) -> None:
    """Test close still closes the transport when write_eof raises."""
    connections: dict[Any, Any] = {}
    driver.add_accessory(Accessory(driver, "TestAcc"))
    transport = RaisingEOFTransport(error)
    hap_proto = hap_protocol.HAPServerProtocol(MagicMock(), connections, driver)
    hap_proto.connection_made(transport)

    hap_proto.close()

    assert transport.write_eof_calls == 1
    assert transport.close_calls == 1
    assert transport.is_closing() is True


def test_close_skips_write_eof_when_unsupported(driver: AccessoryDriver) -> None:
    """Test close does not call write_eof when the transport cannot."""
    driver.add_accessory(Accessory(driver, "TestAcc"))
    transport = RaisingEOFTransport(OSError(errno.ENOTCONN, "Socket not connected"))
    hap_proto = hap_protocol.HAPServerProtocol(MagicMock(), {}, driver)
    hap_proto.connection_made(transport)

    with patch.object(transport, "can_write_eof", return_value=False):
        hap_proto.close()

    assert transport.write_eof_calls == 0
    assert transport.close_calls == 1


def test_close_when_transport_already_closing(driver: AccessoryDriver) -> None:
    """Test close does not write EOF to a transport that is already closing."""
    driver.add_accessory(Accessory(driver, "TestAcc"))
    transport = RaisingEOFTransport(OSError(errno.ENOTCONN, "Socket not connected"))
    hap_proto = hap_protocol.HAPServerProtocol(MagicMock(), {}, driver)
    hap_proto.connection_made(transport)
    transport.close()

    hap_proto.close()

    assert transport.write_eof_calls == 0
    assert transport.close_calls == 1


async def test_pairing_changed(driver: AccessoryDriver) -> None:
    """Test we update mdns when the pairing changes."""
    loop = MagicMock()

    run_in_executor_called = False

    async def _run_in_executor(*_: Any) -> None:
        nonlocal run_in_executor_called
        run_in_executor_called = True

    loop.run_in_executor = _run_in_executor
    transport = MagicMock()
    connections = {}

    acc = Accessory(driver, "TestAcc")
    driver.add_accessory(acc)

    hap_proto = hap_protocol.HAPServerProtocol(loop, connections, driver)
    hap_proto.connection_made(transport)

    def _make_response(*_: Any) -> HAPResponse:
        response = HAPResponse()
        response.pairing_changed = True
        return response

    with (
        patch.object(hap_proto.transport, "write"),
        patch.object(hap_proto.handler, "dispatch", _make_response),
    ):
        hap_proto.data_received(
            b"POST /pair-setup HTTP/1.1\r\n"
            b"Host: Bridge\\032C77C47._hap._tcp.local\r\n"
            b"Content-Length: 6\r\n"
            b"Content-Type: application/pairing+tlv8\r\n"
            b"\r\n"
            b"\x00\x01\x00\x06\x01\x01"
        )
        await asyncio.sleep(0)

    assert run_in_executor_called is True
    hap_proto.close()


async def test_camera_snapshot_throws_an_exception(driver: AccessoryDriver) -> None:
    """Test camera snapshot that throws an exception."""
    loop = MagicMock()
    transport = MagicMock()
    transport.is_closing = Mock(return_value=False)
    connections = {}

    async def _async_get_snapshot(*_: Any) -> NoReturn:
        raise ValueError("any error")

    acc = Accessory(driver, "TestAcc")
    # get_snapshot/async_get_snapshot are camera-only methods, not part
    # of Accessory's interface; attach them dynamically so the handler
    # dispatches to them.
    acc.async_get_snapshot = _async_get_snapshot  # ty: ignore[missing-attribute]
    driver.add_accessory(acc)

    hap_proto = hap_protocol.HAPServerProtocol(loop, connections, driver)
    hap_proto.connection_made(transport)

    _enable_encryption(hap_proto)

    with patch.object(hap_proto.transport, "writelines") as writelines:
        hap_proto.data_received(
            b"POST /resource HTTP/1.1\r\n"
            b"Host: HASS\\032Bridge\\032BROZ\\0323BF435._hap._tcp.local\r\n"
            b"Content-Length: 79\r\n"
            b"Content-Type: application/hap+json\r\n"
            b"\r\n"
            b'{"image-height":360,"resource-type":"image","image-width":640,"aid":14116'
            b"20844}"
        )
        await _await_response(hap_proto)
        await asyncio.sleep(0)

    assert b"-70402" in b"".join(writelines.call_args_list[0][0])

    hap_proto.close()


async def test_camera_snapshot_times_out(driver: AccessoryDriver) -> None:
    """Test camera snapshot times out."""
    loop = MagicMock()
    transport = MagicMock()
    transport.is_closing = Mock(return_value=False)
    connections = {}

    def _get_snapshot(*_: Any) -> NoReturn:
        raise TimeoutError("timeout")

    acc = Accessory(driver, "TestAcc")
    # Camera-only snapshot method, attached dynamically so the
    # handler dispatches to it.
    acc.get_snapshot = _get_snapshot  # ty: ignore[missing-attribute]
    driver.add_accessory(acc)

    hap_proto = hap_protocol.HAPServerProtocol(loop, connections, driver)
    hap_proto.connection_made(transport)

    _enable_encryption(hap_proto)

    with patch.object(hap_proto.transport, "writelines") as writelines:
        hap_proto.data_received(
            b"POST /resource HTTP/1.1\r\n"
            b"Host: HASS\\032Bridge\\032BROZ\\0323BF435._hap._tcp.local\r\n"
            b"Content-Length: 79\r\n"
            b"Content-Type: application/hap+json\r\n"
            b"\r\n"
            b'{"image-height":360,"resource-type":"image","image-width":640,"aid":14116'
            b"20844}"
        )
        await _await_response(hap_proto)
        await asyncio.sleep(0)

    assert b"-70402" in b"".join(writelines.call_args_list[0][0])

    hap_proto.close()


async def test_camera_snapshot_missing_accessory(driver: AccessoryDriver) -> None:
    """Test camera snapshot that throws an exception."""
    loop = MagicMock()
    transport = MagicMock()
    connections = {}

    bridge = Bridge(driver, "Test Bridge")
    driver.add_accessory(bridge)

    hap_proto = hap_protocol.HAPServerProtocol(loop, connections, driver)
    hap_proto.connection_made(transport)

    _enable_encryption(hap_proto)

    with patch.object(hap_proto.transport, "writelines") as writelines:
        hap_proto.data_received(
            b"POST /resource HTTP/1.1\r\n"
            b"Host: HASS\\032Bridge\\032BROZ\\0323BF435._hap._tcp.local\r\n"
            b"Content-Length: 79\r\n"
            b"Content-Type: application/hap+json\r\n"
            b"\r\n"
            b'{"image-height":360,"resource-type":"image","image-width":640,"aid":14116'
            b"20844}"
        )
        await asyncio.sleep(0)

    assert hap_proto.response is None
    assert b"-70402" in b"".join(writelines.call_args_list[0][0])
    hap_proto.close()


async def test_idle_timeout(driver: AccessoryDriver) -> None:
    """Test we close the connection once we reach the idle timeout."""
    loop = asyncio.get_event_loop()
    transport = MagicMock()
    connections = {}
    driver.add_accessory(Accessory(driver, "TestAcc"))

    hap_proto = hap_protocol.HAPServerProtocol(loop, connections, driver)
    hap_proto.connection_made(transport)

    with (
        patch.object(hap_protocol, "IDLE_CONNECTION_TIMEOUT_SECONDS", 0),
        patch.object(hap_proto, "close") as hap_proto_close,
        patch.object(hap_proto.transport, "write") as writer,
    ):
        hap_proto.data_received(
            b"POST /pair-setup HTTP/1.1\r\n"
            b"Host: Bridge\\032C77C47._hap._tcp.local\r\n"
            b"Content-Length: 6\r\n"
            b"Content-Type: application/pairing+tlv8\r\n"
            b"\r\n"
            b"\x00\x01\x00\x06\x01\x01"
        )
        assert writer.call_args_list[0][0][0].startswith(b"HTTP/1.1 200 OK\r\n") is True
        hap_proto.check_idle(time.time())
        assert hap_proto_close.called is True


async def test_does_not_timeout(driver: AccessoryDriver) -> None:
    """Test we do not timeout the connection if we have not reached the idle."""
    loop = asyncio.get_event_loop()
    transport = MagicMock()
    connections = {}
    driver.add_accessory(Accessory(driver, "TestAcc"))

    hap_proto = hap_protocol.HAPServerProtocol(loop, connections, driver)
    hap_proto.connection_made(transport)

    with (
        patch.object(hap_proto, "close") as hap_proto_close,
        patch.object(hap_proto.transport, "write") as writer,
    ):
        hap_proto.data_received(
            b"POST /pair-setup HTTP/1.1\r\n"
            b"Host: Bridge\\032C77C47._hap._tcp.local\r\n"
            b"Content-Length: 6\r\n"
            b"Content-Type: application/pairing+tlv8\r\n"
            b"\r\n"
            b"\x00\x01\x00\x06\x01\x01"
        )
        assert writer.call_args_list[0][0][0].startswith(b"HTTP/1.1 200 OK\r\n") is True
        hap_proto.check_idle(time.time())
        assert hap_proto_close.called is False


async def test_explicit_close(driver: AccessoryDriver) -> None:
    """Test an explicit connection close."""
    loop = asyncio.get_running_loop()

    transport = MockTransport()
    connections = {}

    acc = Accessory(driver, "TestAcc", aid=1)
    assert acc.aid == 1
    service = acc.driver.loader.get_service("TemperatureSensor")
    acc.add_service(service)
    driver.add_accessory(acc)

    hap_proto = hap_protocol.HAPServerProtocol(loop, connections, driver)
    hap_proto.connection_made(transport)

    _enable_encryption(hap_proto)
    transport_ = hap_proto.transport
    assert transport_ is not None
    assert transport_.is_closing() is False

    with patch.object(hap_proto.transport, "writelines") as writelines:
        hap_proto.data_received(
            b"GET /characteristics?id=3762173001.7 HTTP/1.1\r\n"
            b"Host: HASS\\032Bridge\\032YPHW\\032B223AD._hap._tcp.local\r\n"
            b"\r\n"
            b""
        )
        await run_scheduled_jobs()
        hap_proto.data_received(
            b"GET /characteristics?id=1.5 HTTP/1.1\r\n"
            b"Connection: close\r\n"
            b"Host: HASS\\032Bridge\\032YPHW\\032B223AD._hap._tcp.local\r\n"
            b"\r\n"
            b""
        )
        await run_scheduled_jobs()

    join0 = b"".join(writelines.call_args_list[0][0])
    assert b"Content-Length:" in join0
    assert b"Transfer-Encoding: chunked\r\n\r\n" not in join0
    assert b"-70402" in join0

    join1 = b"".join(writelines.call_args_list[1][0])
    assert b"Content-Length:" in join1
    assert b"Transfer-Encoding: chunked\r\n\r\n" not in join1
    assert b"TestAcc" in join1

    transport_ = hap_proto.transport
    assert transport_ is not None
    assert transport_.is_closing() is True


def test_connection_made_enables_keepalive(driver: AccessoryDriver) -> None:
    """Accepted sockets have TCP keepalive enabled."""
    driver.add_accessory(Accessory(driver, "TestAcc"))
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        info = {"peername": ("1.2.3.4", 5), "socket": sock}
        transport = MagicMock(get_extra_info=Mock(side_effect=info.get))
        hap_proto = hap_protocol.HAPServerProtocol(MagicMock(), {}, driver)
        hap_proto.connection_made(transport)

        assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE)
        if hasattr(socket, "TCP_KEEPIDLE"):
            assert (
                sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE)
                == hap_protocol.KEEPALIVE_IDLE_SECONDS
            )


def test_connection_made_survives_keepalive_failure(driver: AccessoryDriver) -> None:
    """A socket that refuses keepalive options still gets a working connection."""
    driver.add_accessory(Accessory(driver, "TestAcc"))
    sock = Mock(setsockopt=Mock(side_effect=OSError))
    info = {"peername": ("1.2.3.4", 5), "socket": sock}
    transport = MagicMock(get_extra_info=Mock(side_effect=info.get))
    hap_proto = hap_protocol.HAPServerProtocol(MagicMock(), {}, driver)
    hap_proto.connection_made(transport)

    assert hap_proto.transport is transport
