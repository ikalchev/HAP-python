"""This module implements the communication of HAP.

The HAPServerProtocol is a protocol implementation that manages the "TLS" of the
connection.
"""

import asyncio
import logging
import socket
import time
from typing import TYPE_CHECKING, Any

from cryptography.exceptions import InvalidTag
import h11

from pyhap.accessory import get_topic
from pyhap.connection import HAPConnectionHandle
from pyhap.const import HAP_REPR_AID, HAP_REPR_IID

from .hap_crypto import HAPCrypto, hap_hkdf
from .hap_event import create_hap_event
from .hap_handler import HAPResponse, HAPServerHandler
from .util import async_create_background_task

if TYPE_CHECKING:
    from .accessory_driver import AccessoryDriver

logger = logging.getLogger(__name__)

HIGH_WRITE_BUFFER_SIZE = 2**19
# We timeout idle connections after 90 hours as we must
# clean up unused sockets periodically. 90 hours was choosen
# as its the longest time we expect a user to be away from
# their phone or device before they have to resync when they
# reopen homekit.
IDLE_CONNECTION_TIMEOUT_SECONDS = 90 * 60 * 60

# TCP keepalive reaps connections whose controller is gone without the close
# reaching us, after about 20 minutes. Live idle controllers answer the probes.
KEEPALIVE_IDLE_SECONDS = 600
KEEPALIVE_INTERVAL_SECONDS = 60
KEEPALIVE_PROBES = 10

EVENT_COALESCE_TIME_WINDOW = 0.5

# HAP request bodies are small - characteristics writes and pairings are a few
# KiB at most, and even a very large bridge's accessories data is only a few
# hundred KiB. h11 does not impose a total body-size limit on its own, so a
# hostile peer could declare a huge Content-Length and stream data until the
# process dies of memory exhaustion. Anything larger than this is abusive and
# the connection is dropped. (The encrypted input buffer is inherently bounded
# to about 64 KiB - one incomplete cipher block - by HAPCrypto.decrypt.)
MAX_REQUEST_BODY_SIZE = 2**20

H11_END_OF_MESSAGE = h11.EndOfMessage()
H11_CONNECTION_CLOSED = h11.ConnectionClosed()


def _enable_keepalive(transport: asyncio.BaseTransport) -> None:
    """Enable TCP keepalive on the transport's socket, if it has one."""
    sock = transport.get_extra_info("socket")
    if not hasattr(sock, "setsockopt"):
        return
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        # macOS calls the idle time TCP_KEEPALIVE, and not every platform
        # allows the timers to be tuned.
        for names, value in (
            (("TCP_KEEPIDLE", "TCP_KEEPALIVE"), KEEPALIVE_IDLE_SECONDS),
            (("TCP_KEEPINTVL",), KEEPALIVE_INTERVAL_SECONDS),
            (("TCP_KEEPCNT",), KEEPALIVE_PROBES),
        ):
            for name in names:
                if hasattr(socket, name):
                    sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, name), value)
                    break
    except OSError as ex:
        logger.debug("Could not enable TCP keepalive: %s", ex)


class HAPServerProtocol(asyncio.Protocol):
    """A asyncio.Protocol implementing the HAP protocol."""

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        connections: dict[HAPConnectionHandle, "HAPServerProtocol"],
        accessory_driver: "AccessoryDriver",
    ) -> None:
        self.loop = loop
        self.conn = h11.Connection(h11.SERVER)
        self.connections = connections
        self.accessory_driver = accessory_driver
        self.handler: HAPServerHandler | None = None
        self.peername: tuple[str, int] | None = None
        self.connection_handle: HAPConnectionHandle | None = None
        self.transport: asyncio.Transport | None = None

        self.request: h11.Request | None = None
        self.request_body: list[bytes] = []
        self._request_body_size = 0
        self.response: HAPResponse | None = None
        # Bytes held in h11's buffer while a delayed response is pending. h11
        # does not limit that buffer while we are not reading events from it,
        # so _hold_data closes the connection beyond MAX_REQUEST_BODY_SIZE.
        self._held_bytes = 0

        self.last_activity: float | None = None
        self.hap_crypto: HAPCrypto | None = None
        self._shared_key: bytes | None = None
        self._event_timer: asyncio.TimerHandle | None = None
        self._event_queue: dict[tuple[int, int], dict[str, Any]] = {}

    @property
    def _handler(self) -> HAPServerHandler:
        """Return the request handler, which exists once connected."""
        assert self.handler is not None  # noqa: S101
        return self.handler

    @property
    def _transport(self) -> asyncio.Transport:
        """Return the transport, which exists once connected."""
        assert self.transport is not None  # noqa: S101
        return self.transport

    def connection_lost(self, exc: BaseException | None) -> None:
        """Handle connection lost."""
        accessory = self.accessory_driver.accessory
        assert accessory is not None  # noqa: S101
        logger.debug(
            "%s (%s): Connection lost to %s: %s",
            self.peername,
            self._handler.client_uuid,
            accessory.display_name,
            exc,
        )
        self.accessory_driver.connection_lost(
            self.peername,
            connection=self.connection_handle,
            client_uuid=self._handler.client_uuid,
        )
        self.close()

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        """Handle incoming connection."""
        self.last_activity = time.time()
        peername = transport.get_extra_info("peername")
        accessory = self.accessory_driver.accessory
        assert accessory is not None  # noqa: S101
        logger.info(
            "%s: Connection made to %s",
            peername,
            accessory.display_name,
        )
        # Ensure we do not write a partial encrypted response
        # as it can cause the controller to send a RST and drop
        # the connection with large responses.
        if TYPE_CHECKING:
            # TCP transports are always full asyncio transports.
            assert isinstance(transport, asyncio.Transport)  # noqa: S101
        transport.set_write_buffer_limits(high=HIGH_WRITE_BUFFER_SIZE)
        _enable_keepalive(transport)
        self.transport = transport
        self.peername = peername
        # The stable identity of this connection, passed to the delegate
        # calls made for its requests and keying the driver's per-connection
        # state, see ``HAPConnectionHandle``.
        self.connection_handle = HAPConnectionHandle(
            peername, self.accessory_driver._next_connection_generation()
        )
        self.connections[self.connection_handle] = self
        self.handler = HAPServerHandler(
            self.accessory_driver, peername, self.connection_handle
        )
        self.accessory_driver.client_connected(peername)

    def derive_key(self, salt: bytes, info: bytes) -> bytes | None:
        """Derive a key from this connection's pair-verify session key.

        Uses HKDF-SHA512 like the HAP control channel. Never returns the session
        key itself. Returns ``None`` while the connection is not encrypted.
        """
        if self._shared_key is None:
            return None
        return hap_hkdf(self._shared_key, salt, info)

    def write(self, data: bytes) -> None:
        """Write data to the client."""
        self.last_activity = time.time()
        if self.hap_crypto:
            result = self.hap_crypto.encrypt(data)
            logger.debug(
                "%s (%s): Send encrypted: %s",
                self.peername,
                self._handler.client_uuid,
                data,
            )
            self._transport.writelines(result)
        else:
            logger.debug(
                "%s (%s): Send unencrypted: %s",
                self.peername,
                self._handler.client_uuid,
                data,
            )
            self._transport.write(data)

    def close(self) -> None:
        """Remove the connection and close the transport."""
        # The handle is unique per connection, so this never removes a newer
        # connection that reuses this one's address.
        if self.connection_handle is not None:
            self.connections.pop(self.connection_handle, None)
        self._shared_key = None
        # Nobody is left to answer; stop work for a delayed response. Cancel
        # on the next iteration so a task created in this one has started and
        # its coroutines are cancelled rather than never awaited.
        if self.response is not None and self.response.task is not None:
            task = self.response.task
            task.get_loop().call_soon(task.cancel)
        # The peer may already have half-closed or reset the socket, in which
        # case write_eof() raises, e.g. ENOTCONN. That must not escape, or
        # callers such as HAPServer.async_stop() abort before they close the
        # listening server, and the transport itself is never closed.
        transport = self.transport
        if transport is None or transport.is_closing():
            return
        try:
            if transport.can_write_eof():
                transport.write_eof()
        except (OSError, RuntimeError) as exc:
            logger.debug(
                "%s: Could not write EOF while closing: %s",
                self.peername,
                exc,
            )
        transport.close()

    def queue_event(self, data: dict[str, Any], immediate: bool) -> None:
        """Queue an event for sending."""
        self._event_queue[(data[HAP_REPR_AID], data[HAP_REPR_IID])] = data
        if immediate:
            self.loop.call_soon(self._send_events)
        elif not self._event_timer:
            self._event_timer = self.loop.call_later(
                EVENT_COALESCE_TIME_WINDOW, self._send_events
            )

    def send_response(self, response: HAPResponse) -> None:
        """Send a HAPResponse object."""
        body_len = len(response.body)
        if body_len:
            # Force Content-Length as iOS can sometimes
            # stall if it gets chunked encoding
            response.headers.append(("Content-Length", str(body_len)))
        send = self.conn.send
        self.write(
            b"".join(
                (
                    send(
                        h11.Response(
                            status_code=response.status_code,
                            reason=response.reason,
                            headers=response.headers,
                        )
                    ),
                    send(h11.Data(data=response.body)),
                    send(H11_END_OF_MESSAGE),
                )
            )
        )

    def finish_and_close(self) -> None:
        """Cleanly finish and close the connection."""
        self.conn.send(H11_CONNECTION_CLOSED)
        self.close()

    def check_idle(self, now: float) -> None:
        """Abort when do not get any data within the timeout."""
        assert self.last_activity is not None  # noqa: S101
        accessory = self.accessory_driver.accessory
        assert accessory is not None  # noqa: S101
        if self.last_activity + IDLE_CONNECTION_TIMEOUT_SECONDS >= now:
            return
        logger.info(
            "%s: Idle time out after %s to %s",
            self.peername,
            IDLE_CONNECTION_TIMEOUT_SECONDS,
            accessory.display_name,
        )
        self.close()

    def data_received(self, data: bytes) -> None:
        """Process new data from the socket."""
        self.last_activity = time.time()
        if self.hap_crypto:
            self.hap_crypto.receive_data(data)
            try:
                unencrypted_data = self.hap_crypto.decrypt()
            except InvalidTag as ex:
                logger.debug(
                    "%s (%s): Decrypt failed, closing connection: %s",
                    self.peername,
                    self._handler.client_uuid,
                    ex,
                )
                self.close()
                return
            if unencrypted_data == b"":
                logger.debug("No decryptable data")
                return
            logger.debug(
                "%s (%s): Recv decrypted: %s",
                self.peername,
                self._handler.client_uuid,
                unencrypted_data,
            )
        else:
            unencrypted_data = data
            logger.debug(
                "%s (%s): Recv unencrypted: %s",
                self.peername,
                self._handler.client_uuid,
                data,
            )
        if not self._hold_data(len(unencrypted_data)):
            return
        self.conn.receive_data(unencrypted_data)
        self._process_events()

    def _hold_data(self, size: int) -> bool:
        """Account for data held while a delayed response is pending.

        Returns ``False`` and closes the connection when more than
        ``MAX_REQUEST_BODY_SIZE`` bytes are held before the response is sent.
        """
        if self.response is None:
            return True
        self._held_bytes += size
        if self._held_bytes <= MAX_REQUEST_BODY_SIZE:
            return True
        logger.warning(
            "%s (%s): Received more than %d bytes while a response is pending, "
            "closing connection",
            self.peername,
            self._handler.client_uuid,
            MAX_REQUEST_BODY_SIZE,
        )
        self.close()
        return False

    def _process_events(self) -> None:
        """Process pending events."""
        try:
            # While a delayed response is outstanding, further requests stay
            # buffered in h11 and are processed once it has been sent.
            while self.response is None and self._process_one_event():
                if self.conn.our_state is h11.MUST_CLOSE:
                    self.finish_and_close()
                    return
        except h11.ProtocolError as protocol_ex:
            self._handle_invalid_conn_state(protocol_ex)

    def _send_events(self) -> None:
        """Send any pending events."""
        if self._event_timer:
            self._event_timer.cancel()
            self._event_timer = None
        # Events must not be sent while a response is outstanding; they are
        # flushed once the delayed response has been sent.
        if not self._event_queue or self.response is not None:
            return
        subscribed_events = self._event_queue_with_active_subscriptions()
        if subscribed_events:
            self.write(create_hap_event(subscribed_events))
        self._event_queue.clear()

    def _event_queue_with_active_subscriptions(self) -> list[dict[str, Any]]:
        """Remove topics that were unsubscribed after the event was generated."""
        topics = self.accessory_driver.topics
        return [
            event
            for event in self._event_queue.values()
            if self.connection_handle
            in topics.get(get_topic(event[HAP_REPR_AID], event[HAP_REPR_IID]), [])
        ]

    def _process_one_event(self) -> bool:
        """Process one http event."""
        event = self.conn.next_event()
        logger.debug(
            "%s (%s): h11 Event: %s", self.peername, self._handler.client_uuid, event
        )
        if event is h11.NEED_DATA:
            return False

        if event is h11.PAUSED:
            self.conn.start_next_cycle()
            return True

        event_type = type(event)
        if event_type is h11.ConnectionClosed:
            return False

        if event_type is h11.Request:
            # Narrow the event for static analysis only; the runtime
            # check above already established the concrete type.
            if TYPE_CHECKING:
                assert isinstance(event, h11.Request)  # noqa: S101
            self.request = event
            self.request_body = []
            self._request_body_size = 0
            return True

        if event_type is h11.Data:
            # Narrow the event for static analysis only; the runtime
            # check above already established the concrete type.
            if TYPE_CHECKING:
                assert isinstance(event, h11.Data)  # noqa: S101
            self.request_body.append(event.data)
            self._request_body_size += len(event.data)
            if self._request_body_size > MAX_REQUEST_BODY_SIZE:
                # A hostile peer streaming an oversized body must not be able
                # to make us buffer it all before handling the request.
                logger.warning(
                    "%s (%s): Request body exceeds %d bytes, closing connection",
                    self.peername,
                    self._handler.client_uuid,
                    MAX_REQUEST_BODY_SIZE,
                )
                self.close()
                return False
            return True

        if event_type is h11.EndOfMessage:
            assert self.request is not None  # noqa: S101
            response = self._handler.dispatch(self.request, b"".join(self.request_body))
            self._process_response(response)
            self.request = None
            self.request_body = []
            self._request_body_size = 0
            return True

        return self._handle_invalid_conn_state(f"Unexpected event: {event}")

    def _process_response(self, response: HAPResponse) -> None:
        """Process a response from the handler."""
        if response.task:
            # If there is a task pending we will schedule
            # the response later
            self.response = response
            # Pipelined data already received is held from now on as well.
            self._held_bytes = len(self.conn.trailing_data[0])
            response.task.add_done_callback(self._handle_response_ready)
        else:
            self.send_response(response)

        # If we get a shared key, upgrade to encrypted
        if response.shared_key:
            self.hap_crypto = HAPCrypto(response.shared_key)
            # Kept for transports derived from this session, e.g. HomeKit Data Stream.
            self._shared_key = response.shared_key
        # Only update mDNS after sending the response
        if response.pairing_changed:
            async_create_background_task(
                self.loop.run_in_executor(None, self.accessory_driver.finish_pair)
            )

    def _handle_response_ready(self, task: asyncio.Future[bytes]) -> None:
        """Handle delayed response."""
        response = self.response
        assert response is not None  # noqa: S101
        self.response = None
        try:
            response.body = task.result()
        except (Exception, asyncio.CancelledError) as ex:
            logger.debug(
                "%s (%s): exception during delayed response",
                self.peername,
                self._handler.client_uuid,
                exc_info=ex,
            )
            response = self._handler.generic_failure_response()
        if self._transport.is_closing():
            logger.debug(
                "%s (%s): delayed response not sent as the transport as closed.",
                self.peername,
                self._handler.client_uuid,
            )
            return
        self.send_response(response)
        if self.conn.our_state is h11.MUST_CLOSE:
            self.finish_and_close()
            return
        # Requests that arrived meanwhile come first; events held meanwhile are
        # sent unless their coalescing timer has not fired yet.
        self._process_events()
        if self._event_timer is None and not self._transport.is_closing():
            self._send_events()

    def _handle_invalid_conn_state(self, message: str | Exception) -> bool:
        """Log invalid state and close."""
        logger.debug(
            "%s (%s): Invalid state: %s: close the client socket",
            self.peername,
            self._handler.client_uuid,
            message,
        )
        self.close()
        return False
