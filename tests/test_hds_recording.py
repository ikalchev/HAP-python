"""Tests for the HDS dataSend recording transfer."""

import asyncio
from collections.abc import AsyncIterator, Callable
import functools
import os
from typing import Any

import pytest

from pyhap import hds, hds_recording, hds_server
from pyhap.hap_crypto import hap_hkdf
from pyhap.hds_protocol import EVENT, REQUEST, RESPONSE, HDSStatus, Message


def _paired(listener: Any) -> hds.HDSCrypto:
    secret, salt = os.urandom(32), os.urandom(32)
    accessory_salt = listener.register_transport(secret, salt)
    acc_read, acc_write = hds.derive_keys(secret, salt, accessory_salt)
    return hds.HDSCrypto(acc_write, acc_read)


def test_derive_session_keys() -> None:
    secret, controller_key_salt, accessory_key_salt = (os.urandom(32) for _ in "abc")
    salt = controller_key_salt + accessory_key_salt
    keys = hds.derive_session_keys(
        functools.partial(hap_hkdf, secret), controller_key_salt, accessory_key_salt
    )
    assert keys == (
        hap_hkdf(secret, salt, b"HDS-Read-Encryption-Key"),
        hap_hkdf(secret, salt, b"HDS-Write-Encryption-Key"),
    )
    assert keys == hds.derive_keys(secret, controller_key_salt, accessory_key_salt)
    assert hds.derive_session_keys(lambda salt, info: None, b"", b"") is None
    # A session that ends between the two derivations yields no keys either.
    for missing in (b"HDS-Read-Encryption-Key", b"HDS-Write-Encryption-Key"):
        assert (
            hds.derive_session_keys(
                lambda salt, info, missing=missing: None if info == missing else b"k",
                b"",
                b"",
            )
            is None
        )


class _CaptureTransport(asyncio.Transport):
    def __init__(self) -> None:
        super().__init__()
        self.buffer = bytearray()
        self.closed = False

    def write(self, data: Any) -> None:
        self.buffer += data

    def close(self) -> None:
        self.closed = True


def _drain_events(
    controller: hds.HDSCrypto, transport: _CaptureTransport
) -> list[Message]:
    """Decrypt and return every buffered accessory->controller message."""
    buffer = bytearray(transport.buffer)
    transport.buffer = bytearray()
    messages = []
    while True:
        payload = controller.decrypt_frame(buffer)
        if payload is None:
            break
        messages.append(Message.decode(payload))
    return messages


async def _run_recording(
    delegate: Callable[[int], AsyncIterator[hds_recording.RecordingPacket]],
    chunk_size: int = hds_recording.DEFAULT_CHUNK_SIZE,
) -> tuple[hds.HDSCrypto, _CaptureTransport]:
    listener = hds_server.HDSListener()
    controller = _paired(listener)
    connection = hds_server.HDSConnection(listener)
    transport = _CaptureTransport()
    connection.connection_made(transport)
    hds_recording.RecordingStreamManager(connection, delegate, chunk_size=chunk_size)

    # Bind with the control handshake.
    connection.data_received(
        controller.encrypt_frame(
            Message("control", REQUEST, "hello", {}, id=1).encode()
        )
    )
    _drain_events(controller, transport)

    # Open the recording data stream.
    connection.data_received(
        controller.encrypt_frame(
            Message(
                "dataSend",
                REQUEST,
                "open",
                {"streamId": 99, "type": "ipcamera.recording", "target": "controller"},
                id=2,
            ).encode()
        )
    )
    # Let the streaming task run.
    await asyncio.sleep(0.05)
    return controller, transport


@pytest.mark.asyncio
async def test_recording_stream_open_and_fragments() -> None:
    async def delegate(stream_id: int) -> AsyncIterator[hds_recording.RecordingPacket]:
        assert stream_id == 99
        yield hds_recording.RecordingPacket(b"moov-init-segment")
        yield hds_recording.RecordingPacket(b"fragment-1")
        yield hds_recording.RecordingPacket(b"fragment-2", is_last=True)

    controller, transport = await _run_recording(delegate)
    messages = _drain_events(controller, transport)

    # First message is the open response, then three data events.
    assert messages[0].kind == RESPONSE
    assert messages[0].topic == "open"
    assert messages[0].status == HDSStatus.SUCCESS
    assert messages[0].message == {"status": HDSStatus.SUCCESS}

    data_events = [m for m in messages if m.kind == EVENT and m.topic == "data"]
    assert len(data_events) == 3
    metas = [e.message["packets"][0]["metadata"] for e in data_events]
    assert metas[0]["dataType"] == hds_recording.MEDIA_INITIALIZATION
    assert metas[1]["dataType"] == hds_recording.MEDIA_FRAGMENT
    assert [m["dataSequenceNumber"] for m in metas] == [1, 2, 3]
    assert all(m["isLastDataChunk"] for m in metas)
    assert data_events[-1].message["endOfStream"] is True
    assert data_events[0].message["packets"][0]["data"] == b"moov-init-segment"


@pytest.mark.asyncio
async def test_recording_fragment_chunking() -> None:
    fragment = os.urandom(1000)

    async def delegate(stream_id: int) -> AsyncIterator[hds_recording.RecordingPacket]:
        yield hds_recording.RecordingPacket(b"init")
        yield hds_recording.RecordingPacket(fragment, is_last=True)

    controller, transport = await _run_recording(delegate, chunk_size=256)
    messages = _drain_events(controller, transport)
    data_events = [m for m in messages if m.kind == EVENT and m.topic == "data"]

    # init (1 chunk) + fragment split into ceil(1000/256)=4 chunks.
    fragment_events = [
        e
        for e in data_events
        if e.message["packets"][0]["metadata"]["dataSequenceNumber"] == 2
    ]
    assert len(fragment_events) == 4
    metas = [e.message["packets"][0]["metadata"] for e in fragment_events]
    assert [m["dataChunkSequenceNumber"] for m in metas] == [1, 2, 3, 4]
    # dataTotalSize only on the first chunk.
    assert metas[0]["dataTotalSize"] == 1000
    assert "dataTotalSize" not in metas[1]
    assert [m["isLastDataChunk"] for m in metas] == [False, False, False, True]
    # Reassembling the chunks reproduces the fragment.
    reassembled = b"".join(e.message["packets"][0]["data"] for e in fragment_events)
    assert reassembled == fragment
    # endOfStream only on the very last chunk.
    assert fragment_events[-1].message["endOfStream"] is True
    assert "endOfStream" not in fragment_events[0].message


@pytest.mark.asyncio
async def test_recording_open_rejects_wrong_type() -> None:
    async def delegate(stream_id: int) -> AsyncIterator[hds_recording.RecordingPacket]:
        yield hds_recording.RecordingPacket(b"x", is_last=True)

    listener = hds_server.HDSListener()
    controller = _paired(listener)
    connection = hds_server.HDSConnection(listener)
    transport = _CaptureTransport()
    connection.connection_made(transport)
    hds_recording.RecordingStreamManager(connection, delegate)

    connection.data_received(
        controller.encrypt_frame(
            Message("control", REQUEST, "hello", {}, id=1).encode()
        )
    )
    _drain_events(controller, transport)

    for number, body in enumerate(
        (
            {"streamId": 1, "type": "wrong", "target": "controller"},
            {"streamId": 1, "type": "ipcamera.recording", "target": "accessory"},
        ),
        2,
    ):
        connection.data_received(
            controller.encrypt_frame(
                Message("dataSend", REQUEST, "open", body, id=number).encode()
            )
        )
        await asyncio.sleep(0.02)
        response = _drain_events(controller, transport)[0]
        assert response.status == HDSStatus.PROTOCOL_SPECIFIC_ERROR
        assert (
            response.message["status"]
            == hds_recording.RecordingReason.UNEXPECTED_FAILURE
        )


@pytest.mark.parametrize(
    ("topic", "stream_id", "stops"),
    [
        ("close", 7, True),
        ("close", 8, False),
        ("ack", 7, True),
        ("ack", 8, False),
    ],
)
@pytest.mark.asyncio
async def test_recording_close_event_stops_stream(
    topic: str, stream_id: int, stops: bool
) -> None:
    """A dataSend close or ack EVENT for the current stream stops it."""
    started = asyncio.Event()
    release = asyncio.Event()

    async def delegate(_stream_id: int) -> AsyncIterator[hds_recording.RecordingPacket]:
        yield hds_recording.RecordingPacket(b"init")
        started.set()
        await release.wait()  # block until the controller closes
        yield hds_recording.RecordingPacket(b"never", is_last=True)

    listener = hds_server.HDSListener()
    controller = _paired(listener)
    connection = hds_server.HDSConnection(listener)
    transport = _CaptureTransport()
    connection.connection_made(transport)
    manager = hds_recording.RecordingStreamManager(connection, delegate)

    connection.data_received(
        controller.encrypt_frame(
            Message("control", REQUEST, "hello", {}, id=1).encode()
        )
    )
    _drain_events(controller, transport)
    connection.data_received(
        controller.encrypt_frame(
            Message(
                "dataSend",
                REQUEST,
                "open",
                {"streamId": 7, "type": "ipcamera.recording", "target": "controller"},
                id=2,
            ).encode()
        )
    )
    await started.wait()
    _drain_events(controller, transport)

    connection.data_received(
        controller.encrypt_frame(
            Message("dataSend", EVENT, topic, {"streamId": stream_id}).encode()
        )
    )
    await asyncio.sleep(0.02)
    # Events get no response, and the blocked "never" fragment was not sent.
    assert not _drain_events(controller, transport)
    task = manager._task
    assert task is not None
    assert task.done() is stops
    release.set()
    await asyncio.sleep(0.02)


@pytest.mark.parametrize("topic", ["ack", "close"])
@pytest.mark.asyncio
async def test_ack_after_end_of_stream_keeps_delegate_cleanup(
    topic: str,
) -> None:
    """The controller acks endOfStream while the delegate is still cleaning up."""
    in_cleanup = asyncio.Event()
    release_cleanup = asyncio.Event()
    cleanup_done = asyncio.Event()

    async def delegate(_stream_id: int) -> AsyncIterator[hds_recording.RecordingPacket]:
        try:
            yield hds_recording.RecordingPacket(b"init")
            yield hds_recording.RecordingPacket(b"last", is_last=True)
        finally:
            in_cleanup.set()
            await release_cleanup.wait()  # e.g. waiting for ffmpeg to exit
            cleanup_done.set()

    listener = hds_server.HDSListener()
    controller = _paired(listener)
    connection = hds_server.HDSConnection(listener)
    transport = _CaptureTransport()
    connection.connection_made(transport)
    manager = hds_recording.RecordingStreamManager(connection, delegate)

    connection.data_received(
        controller.encrypt_frame(
            Message("control", REQUEST, "hello", {}, id=1).encode()
        )
    )
    connection.data_received(
        controller.encrypt_frame(
            Message(
                "dataSend",
                REQUEST,
                "open",
                {"streamId": 5, "type": "ipcamera.recording", "target": "controller"},
                id=2,
            ).encode()
        )
    )
    await in_cleanup.wait()
    assert _drain_events(controller, transport)[-1].message["endOfStream"] is True

    connection.data_received(
        controller.encrypt_frame(
            Message(
                "dataSend", EVENT, topic, {"streamId": 5, "endOfStream": True}
            ).encode()
        )
    )
    await asyncio.sleep(0.01)
    release_cleanup.set()
    await asyncio.sleep(0.01)
    assert cleanup_done.is_set()
    task = manager._task
    assert task is not None
    assert not task.cancelled()
    assert manager._closed


def _open(
    connection: hds_server.HDSConnection,
    controller: hds.HDSCrypto,
    stream_id: int,
    request_id: int,
) -> None:
    connection.data_received(
        controller.encrypt_frame(
            Message(
                "dataSend",
                REQUEST,
                "open",
                {
                    "streamId": stream_id,
                    "type": "ipcamera.recording",
                    "target": "controller",
                },
                id=request_id,
            ).encode()
        )
    )


def _event(
    connection: hds_server.HDSConnection,
    controller: hds.HDSCrypto,
    topic: str,
    body: dict[str, Any],
) -> None:
    connection.data_received(
        controller.encrypt_frame(Message("dataSend", EVENT, topic, body).encode())
    )


@pytest.mark.asyncio
async def test_close_stops_a_second_stream_on_the_same_connection() -> None:
    """A stream that ended on its own must not block stopping the next one."""
    second_started = asyncio.Event()

    async def delegate(stream_id: int) -> AsyncIterator[hds_recording.RecordingPacket]:
        yield hds_recording.RecordingPacket(b"init")
        if stream_id == 1:
            yield hds_recording.RecordingPacket(b"last", is_last=True)
            return
        second_started.set()
        await asyncio.Event().wait()  # block until the controller closes

    listener = hds_server.HDSListener()
    controller = _paired(listener)
    connection = hds_server.HDSConnection(listener)
    connection.connection_made(_CaptureTransport())
    manager = hds_recording.RecordingStreamManager(connection, delegate)
    connection.data_received(
        controller.encrypt_frame(
            Message("control", REQUEST, "hello", {}, id=1).encode()
        )
    )

    _open(connection, controller, 1, 2)
    await asyncio.sleep(0.01)
    task = manager._task
    assert task is not None
    assert task.done()
    _open(connection, controller, 2, 3)
    await second_started.wait()

    _event(connection, controller, "close", {"streamId": 2})
    await asyncio.sleep(0.01)
    task = manager._task
    assert task is not None
    assert task.cancelled()


@pytest.mark.parametrize("body", [[7], None, 7, {"streamId": "7"}])
@pytest.mark.asyncio
async def test_malformed_close_event_is_ignored(body: Any) -> None:
    started = asyncio.Event()

    async def delegate(_stream_id: int) -> AsyncIterator[hds_recording.RecordingPacket]:
        yield hds_recording.RecordingPacket(b"init")
        started.set()
        await asyncio.Event().wait()

    listener = hds_server.HDSListener()
    controller = _paired(listener)
    connection = hds_server.HDSConnection(listener)
    transport = _CaptureTransport()
    connection.connection_made(transport)
    manager = hds_recording.RecordingStreamManager(connection, delegate)
    connection.data_received(
        controller.encrypt_frame(
            Message("control", REQUEST, "hello", {}, id=1).encode()
        )
    )
    _open(connection, controller, 7, 2)
    await started.wait()

    _event(connection, controller, "close", body)
    await asyncio.sleep(0.01)
    task = manager._task
    assert task is not None
    assert not task.done()
    assert not transport.closed
    manager._stop()
    await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_unbound_connection_is_capped() -> None:
    """A connection that never completes the control handshake must not buffer
    unboundedly: once it exceeds the pre-bind cap it is closed.
    """
    listener = hds_server.HDSListener()
    connection = hds_server.HDSConnection(listener)
    transport = _CaptureTransport()
    connection.connection_made(transport)
    connection.data_received(b"\x00" * (hds_server._MAX_UNBOUND_BYTES + 1))
    assert transport.closed


def test_pending_transports_are_bounded() -> None:
    """Abandoned SetupDataStreamTransport registrations must not accumulate."""
    listener = hds_server.HDSListener()
    for _ in range(hds_server._MAX_PENDING_TRANSPORTS + 5):
        listener.register_transport(os.urandom(32), os.urandom(32))
    assert len(listener._pending) == hds_server._MAX_PENDING_TRANSPORTS


@pytest.mark.asyncio
async def test_connection_loss_cancels_stream_and_runs_delegate_cleanup() -> None:
    """Dropping the TCP connection mid-recording must cancel the stream task and
    run the delegate's cleanup (e.g. terminate its ffmpeg subprocess).
    """
    started = asyncio.Event()
    cleaned = asyncio.Event()

    async def delegate(stream_id: int) -> AsyncIterator[hds_recording.RecordingPacket]:
        try:
            yield hds_recording.RecordingPacket(b"init")
            started.set()
            await asyncio.Event().wait()  # block until cancelled
            yield hds_recording.RecordingPacket(b"never", is_last=True)
        finally:
            cleaned.set()

    listener = hds_server.HDSListener()
    controller = _paired(listener)
    connection = hds_server.HDSConnection(listener)
    transport = _CaptureTransport()
    connection.connection_made(transport)
    manager = hds_recording.RecordingStreamManager(connection, delegate)
    connection.data_received(
        controller.encrypt_frame(
            Message("control", REQUEST, "hello", {}, id=1).encode()
        )
    )
    connection.data_received(
        controller.encrypt_frame(
            Message(
                "dataSend",
                REQUEST,
                "open",
                {"streamId": 5, "type": "ipcamera.recording", "target": "controller"},
                id=2,
            ).encode()
        )
    )
    await started.wait()

    connection.connection_lost(None)
    await asyncio.sleep(0.02)
    assert cleaned.is_set()
    task = manager._task
    assert task is not None
    assert task.done()


@pytest.mark.asyncio
async def test_write_backpressure_gates_fragments() -> None:
    """While the transport is paused, no data events are produced; resuming lets
    them flow.
    """

    async def delegate(stream_id: int) -> AsyncIterator[hds_recording.RecordingPacket]:
        yield hds_recording.RecordingPacket(b"init")
        yield hds_recording.RecordingPacket(b"fragment", is_last=True)

    listener = hds_server.HDSListener()
    controller = _paired(listener)
    connection = hds_server.HDSConnection(listener)
    transport = _CaptureTransport()
    connection.connection_made(transport)
    hds_recording.RecordingStreamManager(connection, delegate)
    connection.data_received(
        controller.encrypt_frame(
            Message("control", REQUEST, "hello", {}, id=1).encode()
        )
    )
    connection.pause_writing()
    connection.data_received(
        controller.encrypt_frame(
            Message(
                "dataSend",
                REQUEST,
                "open",
                {"streamId": 8, "type": "ipcamera.recording", "target": "controller"},
                id=2,
            ).encode()
        )
    )
    await asyncio.sleep(0.02)
    paused = [
        m
        for m in _drain_events(controller, transport)
        if m.kind == EVENT and m.topic == "data"
    ]
    assert paused == []  # nothing sent while paused

    connection.resume_writing()
    await asyncio.sleep(0.02)
    resumed = [
        m
        for m in _drain_events(controller, transport)
        if m.kind == EVENT and m.topic == "data"
    ]
    assert len(resumed) == 2  # init + fragment now delivered


@pytest.mark.asyncio
async def test_double_stop_does_not_abort_delegate_cleanup() -> None:
    """A dataSend/close followed by a TCP drop (two _stop calls) must not cancel
    the stream twice and abort the delegate's in-flight async cleanup.
    """
    started = asyncio.Event()
    release_cleanup = asyncio.Event()
    cleanup_done = asyncio.Event()

    async def delegate(stream_id: int) -> AsyncIterator[hds_recording.RecordingPacket]:
        try:
            yield hds_recording.RecordingPacket(b"init")
            started.set()
            await asyncio.Event().wait()  # block until cancelled
        finally:
            await release_cleanup.wait()  # async teardown that must complete
            cleanup_done.set()

    listener = hds_server.HDSListener()
    controller = _paired(listener)
    connection = hds_server.HDSConnection(listener)
    transport = _CaptureTransport()
    connection.connection_made(transport)
    manager = hds_recording.RecordingStreamManager(connection, delegate)
    connection.data_received(
        controller.encrypt_frame(
            Message("control", REQUEST, "hello", {}, id=1).encode()
        )
    )
    connection.data_received(
        controller.encrypt_frame(
            Message(
                "dataSend",
                REQUEST,
                "open",
                {"streamId": 9, "type": "ipcamera.recording", "target": "controller"},
                id=2,
            ).encode()
        )
    )
    await started.wait()

    manager._stop()  # cancel #1 (dataSend/close) -> enters aclose cleanup
    await asyncio.sleep(0.01)
    connection.connection_lost(None)  # cancel #2 (TCP drop) must be suppressed
    await asyncio.sleep(0.01)
    assert not cleanup_done.is_set()  # still blocked in the delegate's cleanup
    release_cleanup.set()
    await asyncio.sleep(0.01)
    assert cleanup_done.is_set()  # cleanup ran to completion despite double stop


@pytest.mark.asyncio
async def test_fmp4_recording_packets_splits_init_and_fragments() -> None:
    """Yield ftyp+moov as init and each moof+mdat as a fragment, then end.

    Exercises the source-agnostic framer end to end over a synthetic stream.
    """

    def box(box_type: bytes, body: bytes = b"\x00" * 8) -> bytes:
        return (8 + len(body)).to_bytes(4, "big") + box_type + body

    stream = (
        box(b"ftyp")
        + box(b"moov")  # initialization
        + box(b"moof")
        + box(b"mdat")  # fragment 1
        + box(b"moof")
        + box(b"mdat")  # fragment 2
    )
    reader = asyncio.StreamReader()
    reader.feed_data(stream)
    reader.feed_eof()

    packets = [p async for p in hds_recording.fmp4_recording_packets(reader)]
    assert len(packets) == 4
    # init packet carries both ftyp and moov, not flagged last
    assert packets[0].data[4:8] == b"ftyp"
    assert b"moov" in packets[0].data
    assert not packets[0].is_last
    assert packets[1].data[4:8] == b"moof" and not packets[1].is_last
    assert packets[2].data[4:8] == b"moof" and not packets[2].is_last
    # EOF is signalled with an empty last packet
    assert packets[3].data == b"" and packets[3].is_last


@pytest.mark.asyncio
async def test_fmp4_recording_packets_handles_64bit_box_size() -> None:
    """A box using the 64-bit extended-size form is read whole."""
    body = b"\x11" * 8
    ftyp = (16).to_bytes(4, "big") + b"ftyp" + b"\x00" * 8
    moov = (16).to_bytes(4, "big") + b"moov" + b"\x00" * 8
    # moof with 64-bit size: size32 == 1, then 64-bit size = 16 + 8 + len(body)
    big_moof = (
        (1).to_bytes(4, "big") + b"moof" + (16 + len(body)).to_bytes(8, "big") + body
    )
    reader = asyncio.StreamReader()
    mdat = (8).to_bytes(4, "big") + b"mdat"
    reader.feed_data(ftyp + moov + big_moof + mdat)
    reader.feed_eof()
    packets = [p async for p in hds_recording.fmp4_recording_packets(reader)]
    assert len(packets) == 3
    assert packets[1].data == big_moof + mdat
    assert packets[2].is_last


# --- snapshots over dataSend -------------------------------------------------


async def _never(_stream_id: int) -> AsyncIterator[hds_recording.RecordingPacket]:
    yield hds_recording.RecordingPacket(b"init")
    await asyncio.Event().wait()


def _snapshot_connection(
    snapshot_delegate: hds_recording.SnapshotDelegate | None,
    chunk_size: int = hds_recording.DEFAULT_CHUNK_SIZE,
) -> tuple[
    hds_server.HDSConnection,
    hds.HDSCrypto,
    _CaptureTransport,
    hds_recording.RecordingStreamManager,
]:
    listener = hds_server.HDSListener()
    controller = _paired(listener)
    connection = hds_server.HDSConnection(listener)
    transport = _CaptureTransport()
    connection.connection_made(transport)
    manager = hds_recording.RecordingStreamManager(
        connection, _never, chunk_size=chunk_size, snapshot_delegate=snapshot_delegate
    )
    connection.data_received(
        controller.encrypt_frame(
            Message("control", REQUEST, "hello", {}, id=1).encode()
        )
    )
    _drain_events(controller, transport)
    return connection, controller, transport, manager


def _open_snapshot(
    connection: hds_server.HDSConnection,
    controller: hds.HDSCrypto,
    stream_id: Any,
    request_id: int,
    metadata: Any = None,
) -> None:
    body = {
        "streamId": stream_id,
        "type": "ipcamera.snapshot",
        "target": "controller",
        "reason": "snapshot",
        "metadata": {"reason": 1, "imageWidth": 1280, "imageHeight": 720}
        if metadata is None
        else metadata,
    }
    connection.data_received(
        controller.encrypt_frame(
            Message("dataSend", REQUEST, "open", body, id=request_id).encode()
        )
    )


async def _snapshots_done(manager: hds_recording.RecordingStreamManager) -> None:
    """Wait until every snapshot stream of the manager has ended."""
    async with asyncio.timeout(1):
        while manager._snapshots:
            await asyncio.sleep(0.001)


@pytest.mark.asyncio
async def test_snapshot_stream() -> None:
    """A snapshot is the one piece of data of its stream, without a dataType."""
    asked = []

    async def snapshot(width: int, height: int) -> bytes:
        asked.append((width, height))
        return b"\xff\xd8jpeg\xff\xd9"

    connection, controller, transport, manager = _snapshot_connection(snapshot)
    _open_snapshot(connection, controller, 5, 2)
    await _snapshots_done(manager)
    response, event = _drain_events(controller, transport)
    assert (response.kind, response.topic, response.id) == (RESPONSE, "open", 2)
    assert response.status == HDSStatus.SUCCESS
    assert response.message == {"status": HDSStatus.SUCCESS}
    assert (event.kind, event.protocol, event.topic) == (EVENT, "dataSend", "data")
    assert event.message == {
        "streamId": 5,
        "packets": [
            {
                "data": b"\xff\xd8jpeg\xff\xd9",
                "metadata": {
                    "dataSequenceNumber": 1,
                    "dataChunkSequenceNumber": 1,
                    "isLastDataChunk": True,
                    "dataTotalSize": 8,
                },
            }
        ],
        "endOfStream": True,
    }
    assert asked == [(1280, 720)]
    assert not manager._snapshots
    # The controller's ack of the finished stream changes nothing.
    _event(connection, controller, "ack", {"streamId": 5, "endOfStream": True})
    assert not _drain_events(controller, transport)


@pytest.mark.asyncio
async def test_snapshot_larger_than_a_chunk() -> None:
    """A large picture is split like a recording fragment."""

    async def snapshot(_width: int, _height: int) -> bytes:
        return b"0123456789"

    connection, controller, transport, manager = _snapshot_connection(
        snapshot, chunk_size=4
    )
    _open_snapshot(connection, controller, 5, 2)
    await _snapshots_done(manager)
    events = _drain_events(controller, transport)[1:]
    packets = [event.message["packets"][0] for event in events]
    assert b"".join(packet["data"] for packet in packets) == b"0123456789"
    metas = [packet["metadata"] for packet in packets]
    assert [m["dataChunkSequenceNumber"] for m in metas] == [1, 2, 3]
    assert [m["isLastDataChunk"] for m in metas] == [False, False, True]
    assert [m.get("dataTotalSize") for m in metas] == [10, None, None]
    assert [event.message.get("endOfStream") for event in events] == [None, None, True]


@pytest.mark.asyncio
async def test_snapshot_without_delegate_is_rejected() -> None:
    """Without a snapshot delegate the type is unknown, as before."""
    connection, controller, transport, _ = _snapshot_connection(None)
    _open_snapshot(connection, controller, 5, 2)
    (response,) = _drain_events(controller, transport)
    assert response.status == HDSStatus.PROTOCOL_SPECIFIC_ERROR
    assert (
        response.message["status"] == hds_recording.RecordingReason.UNEXPECTED_FAILURE
    )


@pytest.mark.parametrize(
    "metadata",
    [
        {},
        "1280x720",
        {"imageWidth": 1280},
        {"imageWidth": 0, "imageHeight": 720},
        {"imageWidth": 1280, "imageHeight": -1},
        {"imageWidth": "1280", "imageHeight": 720},
        {"imageWidth": True, "imageHeight": 720},
    ],
)
@pytest.mark.asyncio
async def test_snapshot_needs_an_image_size(metadata: Any) -> None:
    """An open without a usable image size never reaches the delegate."""

    async def snapshot(_width: int, _height: int) -> bytes:
        raise AssertionError

    connection, controller, transport, manager = _snapshot_connection(snapshot)
    _open_snapshot(connection, controller, 5, 2, metadata)
    (response,) = _drain_events(controller, transport)
    assert response.status == HDSStatus.PROTOCOL_SPECIFIC_ERROR
    assert (
        response.message["status"]
        == hds_recording.RecordingReason.INVALID_CONFIGURATION
    )
    assert not manager._snapshots


@pytest.mark.asyncio
async def test_snapshot_stream_ids_and_limit() -> None:
    """A stream id in use and a fifth snapshot at once are refused."""
    release = asyncio.Event()

    async def snapshot(_width: int, _height: int) -> bytes:
        await release.wait()
        return b"jpeg"

    reasons = hds_recording.RecordingReason
    connection, controller, transport, manager = _snapshot_connection(snapshot)
    _open(connection, controller, 1, 2)
    for request_id, stream_id in enumerate((1, [2], "2", 2, 2, 3, 4, 5, 6), 3):
        _open_snapshot(connection, controller, stream_id, request_id)
    await asyncio.sleep(0.01)
    responses = [m for m in _drain_events(controller, transport) if m.kind == RESPONSE]
    assert [m.message["status"] for m in responses[1:]] == [
        reasons.PROTOCOL_ERROR,  # the recording stream's id
        reasons.PROTOCOL_ERROR,
        reasons.PROTOCOL_ERROR,
        HDSStatus.SUCCESS,
        reasons.PROTOCOL_ERROR,  # 2 is already open
        HDSStatus.SUCCESS,
        HDSStatus.SUCCESS,
        HDSStatus.SUCCESS,
        reasons.BUSY,
    ]
    assert sorted(manager._snapshots) == [2, 3, 4, 5]
    release.set()
    await _snapshots_done(manager)
    events = _drain_events(controller, transport)
    assert sorted(
        e.message["streamId"]
        for e in events
        if e.topic == "data"
        and "packets" in e.message
        and e.message["packets"][0]["data"] == b"jpeg"
    ) == [2, 3, 4, 5]
    assert not manager._snapshots
    # The recording stream ran through all of it.
    assert manager.streaming
    manager._stop()
    await asyncio.sleep(0.01)


@pytest.mark.parametrize(
    "error_type", [OSError, ConnectionRefusedError, asyncio.CancelledError]
)
@pytest.mark.asyncio
async def test_snapshot_failure_closes_the_stream(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error_type: type[BaseException],
) -> None:
    """A delegate that raises or hangs ends its stream with the reason."""
    monkeypatch.setattr(hds_recording, "SNAPSHOT_TIMEOUT", 0.02)
    error = error_type("camera unreachable")

    async def snapshot(width: int, _height: int) -> bytes:
        if width == 640:
            raise error
        await asyncio.Event().wait()
        return b""

    reasons = hds_recording.RecordingReason
    connection, controller, transport, manager = _snapshot_connection(snapshot)
    _open_snapshot(
        connection, controller, 5, 2, {"imageWidth": 640, "imageHeight": 360}
    )
    _open_snapshot(connection, controller, 6, 3)
    await _snapshots_done(manager)
    closes = {
        e.message["streamId"]: e.message["reason"]
        for e in _drain_events(controller, transport)
        if e.topic == "close"
    }
    assert closes == {5: reasons.UNEXPECTED_FAILURE, 6: reasons.TIMEOUT}
    assert not manager._snapshots
    assert caplog.text.count("Snapshot stream") == 2
    assert "camera unreachable" in caplog.text


@pytest.mark.asyncio
async def test_snapshot_closed_at_once_frees_its_slot() -> None:
    """A close that comes before the snapshot has begun does not use up a slot."""

    async def snapshot(_width: int, _height: int) -> bytes:
        return b"jpeg"

    connection, controller, transport, manager = _snapshot_connection(snapshot)
    for stream_id in range(hds_recording.MAX_SNAPSHOT_STREAMS):
        # Both messages arrive in one piece.
        _open_snapshot(connection, controller, stream_id, 2 + stream_id)
        connection.data_received(
            controller.encrypt_frame(
                Message("dataSend", EVENT, "close", {"streamId": stream_id}).encode()
            )
        )
    await _snapshots_done(manager)
    _drain_events(controller, transport)
    _open_snapshot(connection, controller, 9, 20)
    await _snapshots_done(manager)
    response, data = _drain_events(controller, transport)
    assert response.status == HDSStatus.SUCCESS
    assert (data.topic, data.message["streamId"]) == ("data", 9)


@pytest.mark.parametrize("image", [b"", bytearray()])
@pytest.mark.asyncio
async def test_empty_snapshot_is_a_failed_one(
    image: bytes, caplog: pytest.LogCaptureFixture
) -> None:
    """A delegate that returns no image fails its stream, it sends no data."""

    async def snapshot(_width: int, _height: int) -> bytes:
        return image

    connection, controller, transport, manager = _snapshot_connection(snapshot)
    _open_snapshot(connection, controller, 5, 2)
    await _snapshots_done(manager)
    response, event = _drain_events(controller, transport)
    assert response.status == HDSStatus.SUCCESS
    assert (event.topic, event.message) == (
        "close",
        {"streamId": 5, "reason": hds_recording.RecordingReason.UNEXPECTED_FAILURE},
    )
    assert "Snapshot stream 5 failed" in caplog.text
    assert "returned no image" in caplog.text


@pytest.mark.asyncio
async def test_snapshot_that_cannot_be_sent_closes_the_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An error with the image at hand is told to the controller too."""

    async def snapshot(_width: int, _height: int) -> bytes:
        return b"jpeg"

    def broken(*_args: Any, **_kwargs: Any) -> None:
        raise ValueError

    connection, controller, transport, manager = _snapshot_connection(snapshot)
    monkeypatch.setattr(hds_recording, "_data_events", broken)
    _open_snapshot(connection, controller, 5, 2)
    await _snapshots_done(manager)
    _response, event = _drain_events(controller, transport)
    assert (event.topic, event.message) == (
        "close",
        {"streamId": 5, "reason": hds_recording.RecordingReason.UNEXPECTED_FAILURE},
    )


@pytest.mark.asyncio
async def test_failed_snapshot_on_a_dead_connection(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A failure nobody can be told of still ends the stream's task cleanly."""
    release = asyncio.Event()

    async def snapshot(_width: int, _height: int) -> bytes:
        await release.wait()
        raise OSError("camera unreachable")

    def send_event(*_args: Any) -> None:
        raise RuntimeError("HDS connection is not ready to send")

    connection, controller, _transport, manager = _snapshot_connection(snapshot)
    _open_snapshot(connection, controller, 5, 2)
    task = manager._snapshots[5]
    monkeypatch.setattr(connection, "send_event", send_event)
    release.set()
    await asyncio.wait([task], timeout=1)
    assert task.done()
    assert task.exception() is None
    assert not manager._snapshots
    assert "camera unreachable" in caplog.text


@pytest.mark.asyncio
async def test_recording_cannot_take_the_id_of_a_snapshot() -> None:
    """A recording open with the id of a running snapshot is refused."""
    started = asyncio.Event()
    release = asyncio.Event()

    async def snapshot(_width: int, _height: int) -> bytes:
        started.set()
        await release.wait()
        return b"jpeg"

    reasons = hds_recording.RecordingReason
    connection, controller, transport, manager = _snapshot_connection(snapshot)
    _open_snapshot(connection, controller, 5, 2)
    await started.wait()
    _open(connection, controller, 5, 3)
    _open(connection, controller, 6, 4)
    responses = [m for m in _drain_events(controller, transport) if m.kind == RESPONSE]
    assert [m.message["status"] for m in responses] == [
        HDSStatus.SUCCESS,
        reasons.PROTOCOL_ERROR,
        HDSStatus.SUCCESS,
    ]
    assert manager.streaming
    # Each close ends its own stream: first the recording, the snapshot runs on.
    _event(connection, controller, "close", {"streamId": 6, "reason": 0})
    assert not manager.streaming
    assert list(manager._snapshots) == [5]
    release.set()
    await _snapshots_done(manager)
    assert [
        e.message["packets"][0]["data"]
        for e in _drain_events(controller, transport)
        if e.topic == "data" and e.message["streamId"] == 5
    ] == [b"jpeg"]
    # The id is free again once the snapshot has ended.
    await asyncio.wait([manager._task], timeout=1)
    _open(connection, controller, 5, 5)
    (response,) = [
        m for m in _drain_events(controller, transport) if m.kind == RESPONSE
    ]
    assert response.message["status"] == HDSStatus.SUCCESS
    manager._stop()
    await asyncio.wait([manager._task], timeout=1)


@pytest.mark.asyncio
async def test_cancelled_snapshot_whose_delegate_fails() -> None:
    """Verify an error a delegate makes of its cancellation ends there."""
    started = asyncio.Event()

    async def snapshot(_width: int, _height: int) -> bytes:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise OSError("camera session closed") from None
        return b""

    connection, controller, _transport, manager = _snapshot_connection(snapshot)
    _open_snapshot(connection, controller, 5, 2)
    await started.wait()
    (task,) = manager._snapshots.values()
    _event(connection, controller, "close", {"streamId": 5, "reason": 0})
    await _snapshots_done(manager)
    # Nobody reads the task: an error in it would be logged as a crash.
    assert task.cancelled() or task.exception() is None


@pytest.mark.parametrize("how", ["close", "connection lost"])
@pytest.mark.asyncio
async def test_snapshot_is_cancelled(how: str) -> None:
    """The controller's close and a lost connection cancel the delegate."""
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def snapshot(_width: int, _height: int) -> bytes:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return b""

    connection, controller, transport, manager = _snapshot_connection(snapshot)
    _open(connection, controller, 1, 2)
    _open_snapshot(connection, controller, 5, 3)
    await started.wait()
    # A close of another stream, or a malformed one, leaves it alone.
    others: tuple[Any, ...] = ({"streamId": 9}, {"streamId": [5]}, [5])
    for body in others:
        _event(connection, controller, "close", body)
    await asyncio.sleep(0.01)
    assert not cancelled.is_set()
    _drain_events(controller, transport)
    if how == "close":
        _event(connection, controller, "close", {"streamId": 5, "reason": 0})
    else:
        connection.connection_lost(None)
    await asyncio.wait_for(cancelled.wait(), 1)
    await _snapshots_done(manager)
    assert not manager._snapshots
    # Nothing is sent for a cancelled snapshot.
    assert not [
        e
        for e in _drain_events(controller, transport)
        if e.message.get("streamId") == 5
    ]
    # Closing the snapshot does not stop the recording stream.
    assert manager.streaming is (how == "close")
    manager._stop()
    await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_snapshot_to_a_stalled_peer(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A peer that stopped reading gets no close and is no failed snapshot."""

    async def snapshot(_width: int, _height: int) -> bytes:
        return b"jpeg"

    async def drain() -> None:
        raise ConnectionResetError("HDS peer stopped reading")

    connection, controller, transport, manager = _snapshot_connection(snapshot)
    monkeypatch.setattr(connection, "drain", drain)
    _open_snapshot(connection, controller, 5, 2)
    await _snapshots_done(manager)
    (response,) = _drain_events(controller, transport)
    assert response.kind == RESPONSE
    assert not manager._snapshots
    assert "failed" not in caplog.text
