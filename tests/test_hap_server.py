"""Tests for the HAPServer."""

import asyncio
import errno
from unittest.mock import MagicMock, patch

from pyhap import hap_server
from pyhap.accessory import Accessory
from pyhap.accessory_driver import AccessoryDriver
from pyhap.connection import HAPConnectionHandle
from pyhap.hap_protocol import HAPServerProtocol

from .test_hap_protocol import RaisingEOFTransport


async def test_we_can_start_stop(driver: AccessoryDriver) -> None:
    """Test we can start and stop."""
    loop = asyncio.get_event_loop()
    addr_info = ("0.0.0.0", None)
    client_1_addr_info = ("1.2.3.4", 44433)
    client_2_addr_info = ("4.5.6.7", 33444)

    server = hap_server.HAPServer(addr_info, driver)
    await server.async_start(loop)
    server.connections[HAPConnectionHandle(client_1_addr_info, 1)] = MagicMock()
    server.connections[HAPConnectionHandle(client_2_addr_info, 2)] = MagicMock()
    server.async_stop()


async def test_stop_closes_server_when_write_eof_fails() -> None:
    """Test stop closes every connection and the server if write_eof fails."""
    loop = asyncio.get_event_loop()
    with (
        patch("pyhap.accessory_driver.AsyncZeroconf"),
        patch("pyhap.accessory_driver.AccessoryDriver.persist"),
    ):
        driver = AccessoryDriver(loop=loop)
    driver.add_accessory(Accessory(driver, "TestAcc"))

    server = hap_server.HAPServer(("0.0.0.0", None), driver)
    await server.async_start(loop)
    assert server.server is not None

    transports = []
    for port in (44433, 33444):
        transport = RaisingEOFTransport(OSError(errno.ENOTCONN, "Socket not connected"))
        transport._extra["peername"] = ("1.2.3.4", port)
        protocol = HAPServerProtocol(loop, server.connections, driver)
        protocol.connection_made(transport)
        transports.append(transport)
    assert len(server.connections) == 2

    server.async_stop()

    assert all(transport.close_calls == 1 for transport in transports)
    assert not server.connections
    assert not server.server.is_serving()
    await server.server.wait_closed()


async def test_we_can_connect() -> None:
    """Test we can start, connect, and stop."""
    loop = asyncio.get_event_loop()
    with (
        patch("pyhap.accessory_driver.AsyncZeroconf"),
        patch("pyhap.accessory_driver.AccessoryDriver.persist"),
    ):
        driver = AccessoryDriver(loop=loop)

    driver.add_accessory(Accessory(driver, "TestAcc"))

    addr_info = ("0.0.0.0", None)
    server = hap_server.HAPServer(addr_info, driver)
    await server.async_start(loop)
    assert server.server is not None
    sock = server.server.sockets[0]
    assert not server.connections
    _, port = sock.getsockname()
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    # The server accepts when the loop next hears of it, which can take a while.
    async with asyncio.timeout(5):
        while not server.connections:
            await asyncio.sleep(0.001)
        server.async_stop()
        assert await reader.read() == b""
    writer.close()


async def test_idle_connection_cleanup() -> None:
    """Test we cleanup idle connections."""
    loop = asyncio.get_event_loop()
    addr_info = ("0.0.0.0", None)
    client_1_addr_info = ("1.2.3.4", 44433)

    with (
        patch.object(hap_server, "IDLE_CONNECTION_CHECK_INTERVAL_SECONDS", 0),
        patch("pyhap.accessory_driver.AsyncZeroconf"),
        patch("pyhap.accessory_driver.AccessoryDriver.persist"),
        patch("pyhap.accessory_driver.AccessoryDriver.load"),
    ):
        driver = AccessoryDriver(loop=loop)
        server = hap_server.HAPServer(addr_info, driver)
        await server.async_start(loop)
        check_idle = MagicMock()
        server.connections[HAPConnectionHandle(client_1_addr_info, 1)] = MagicMock(
            check_idle=check_idle
        )
        for _ in range(3):
            await asyncio.sleep(0)
        assert check_idle.called
        check_idle.reset_mock()
        for _ in range(3):
            await asyncio.sleep(0)
        assert check_idle.called
    server.async_stop()


async def test_push_event(driver: AccessoryDriver) -> None:
    """Test we can create and send an event."""
    addr_info = ("1.2.3.4", 1234)
    server = hap_server.HAPServer(("127.0.01", 5555), driver)
    server.loop = asyncio.get_event_loop()
    hap_events = []

    def _save_event(hap_event: bytes) -> None:
        hap_events.append(hap_event)

    hap_server_protocol = HAPServerProtocol(
        server.loop, server.connections, server.accessory_handler
    )
    # Patch the protocol to capture outgoing events instead of
    # writing them to a socket.
    hap_server_protocol.write = _save_event  # ty: ignore[invalid-assignment]
    connection = HAPConnectionHandle(addr_info, 1)
    hap_server_protocol.connection_handle = connection
    server.accessory_handler.topics["1.33"] = {connection}
    server.accessory_handler.topics["2.33"] = {connection}
    server.accessory_handler.topics["3.33"] = {connection}

    assert server.push_event({"aid": 1, "iid": 33, "value": False}, connection) is False
    await asyncio.sleep(0)
    server.connections[connection] = hap_server_protocol

    assert (
        server.push_event({"aid": 1, "iid": 33, "value": False}, connection, True)
        is True
    )
    assert (
        server.push_event({"aid": 2, "iid": 33, "value": False}, connection, True)
        is True
    )
    assert (
        server.push_event({"aid": 3, "iid": 33, "value": False}, connection, True)
        is True
    )

    await asyncio.sleep(0)
    assert hap_events == [
        b"EVENT/1.0 200 OK\r\nContent-Type: application/hap+json\r\n"
        b"Content-Length: 120\r\n\r\n"
        b'{"characteristics":[{"aid":1,"iid":33,"value":false},'
        b'{"aid":2,"iid":33,"value":false},{"aid":3,"iid":33,"value":false}]}'
    ]

    hap_events = []
    assert (
        server.push_event({"aid": 1, "iid": 33, "value": False}, connection, False)
        is True
    )
    assert (
        server.push_event({"aid": 2, "iid": 33, "value": False}, connection, False)
        is True
    )
    assert (
        server.push_event({"aid": 3, "iid": 33, "value": False}, connection, False)
        is True
    )

    await asyncio.sleep(0)
    assert not hap_events

    # Ensure that a the event is not sent if its unsubscribed during
    # the coalesce delay
    server.accessory_handler.topics["1.33"].remove(connection)

    await asyncio.sleep(0.55)
    assert hap_events == [
        b"EVENT/1.0 200 OK\r\nContent-Type: application/hap+json\r\n"
        b"Content-Length: 87\r\n\r\n"
        b'{"characteristics":[{"aid":2,"iid":33,"value":false},{"aid":3,"iid":33,"value":false}]}'
    ]


async def test_push_event_overwrites_old_pending_events(
    driver: AccessoryDriver,
) -> None:
    """Test push event overwrites old events in the event queue.

    iOS 15 had a breaking change where events are no longer processed
    in order. We want to make sure when we send an event message we
    only send the latest state and overwrite all the previous states
    for the same AID/IID that are in the queue when the state changes
    before the event is sent.
    """
    addr_info = ("1.2.3.4", 1234)
    server = hap_server.HAPServer(("127.0.01", 5555), driver)
    server.loop = asyncio.get_event_loop()
    hap_events = []

    def _save_event(hap_event: bytes) -> None:
        hap_events.append(hap_event)

    hap_server_protocol = HAPServerProtocol(
        server.loop, server.connections, server.accessory_handler
    )
    # Patch the protocol to capture outgoing events instead of
    # writing them to a socket.
    hap_server_protocol.write = _save_event  # ty: ignore[invalid-assignment]
    connection = HAPConnectionHandle(addr_info, 1)
    hap_server_protocol.connection_handle = connection
    server.accessory_handler.topics["1.33"] = {connection}
    server.accessory_handler.topics["2.33"] = {connection}
    server.connections[connection] = hap_server_protocol

    assert (
        server.push_event({"aid": 1, "iid": 33, "value": False}, connection, True)
        is True
    )
    assert (
        server.push_event({"aid": 1, "iid": 33, "value": True}, connection, True)
        is True
    )
    assert (
        server.push_event({"aid": 2, "iid": 33, "value": False}, connection, True)
        is True
    )

    await asyncio.sleep(0)
    assert hap_events == [
        b"EVENT/1.0 200 OK\r\nContent-Type: application/hap+json\r\n"
        b"Content-Length: 86\r\n\r\n"
        b'{"characteristics":[{"aid":1,"iid":33,"value":true},'
        b'{"aid":2,"iid":33,"value":false}]}'
    ]
