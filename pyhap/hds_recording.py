"""Classic HomeKit Secure Video recording transfer over HDS ``dataSend``.

Once a controller has set up an HDS connection and completed the ``control``
handshake, it opens a ``dataSend`` stream of type ``ipcamera.recording``. The
accessory answers and then streams fragmented-MP4 recording fragments as
``dataSend``/``data`` events: the first fragment is the MP4 initialization
segment (``moov``), the rest are media fragments. Fragments larger than a chunk
are split across several events and reassembled by the controller using the
per-chunk metadata.

The fragments themselves come from a delegate: an async generator yielding
:class:`RecordingPacket` objects. This module owns the protocol; producing the
MP4 bytes is the accessory's job.

A controller also asks for snapshots this way: a ``dataSend`` stream of type
``ipcamera.snapshot`` whose open carries the image size. The accessory answers
with the JPEG as the one piece of data of that stream. Observed with iOS 27:
a controller asks a camera with the Camera Buffer Management service for its
snapshots this way and does not send the ``/resource`` request.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import dataclass
from enum import IntEnum
import functools
import logging
from typing import TYPE_CHECKING, Any, Protocol, cast

from pyhap.hds_protocol import HDSStatus, Message

if TYPE_CHECKING:
    from pyhap.hksv_recording import SelectedRecordingConfiguration

logger = logging.getLogger(__name__)

_DATA_SEND = "dataSend"
_TYPE_RECORDING = "ipcamera.recording"
_TYPE_SNAPSHOT = "ipcamera.snapshot"
_TARGET_CONTROLLER = "controller"

# The controller reassembles chunks; this only bounds a single HDS frame.
DEFAULT_CHUNK_SIZE = 0x40000

MEDIA_INITIALIZATION = "mediaInitialization"
MEDIA_FRAGMENT = "mediaFragment"

# Snapshot streams one HDS connection serves at once.
MAX_SNAPSHOT_STREAMS = 4
# The longest a snapshot may take, in seconds. A controller gives up sooner.
SNAPSHOT_TIMEOUT = 9.0


class RecordingReason(IntEnum):
    NORMAL = 0
    NOT_ALLOWED = 1
    BUSY = 2
    CANCELLED = 3
    UNSUPPORTED = 4
    UNEXPECTED_FAILURE = 5
    TIMEOUT = 6
    BAD_DATA = 7
    PROTOCOL_ERROR = 8
    INVALID_CONFIGURATION = 9


@dataclass
class RecordingPacket:
    """One recording fragment produced by the delegate."""

    data: bytes
    is_last: bool = False


# A delegate is called with the stream id and yields RecordingPackets. The first
# yielded packet is the MP4 initialization segment.
RecordingDelegate = Callable[[int], AsyncIterator[RecordingPacket]]


class ByteReader(Protocol):
    """A byte stream, e.g. an :class:`asyncio.StreamReader`."""

    async def readexactly(self, n: int) -> bytes:
        """Read ``n`` bytes or raise :class:`asyncio.IncompleteReadError`."""


class RecordingProducer(Protocol):
    """Makes a camera's recordings, see the camera's ``recording`` option.

    :class:`pyhap.media.recording_delegate.RecordingMediaDelegate` is one.
    """

    @property
    def prebuffer_ms(self) -> int:
        """The prebuffer the camera advertises."""

    async def set_armed(self, armed: bool) -> None:
        """Armed while the hub has recording on and the camera is on."""

    def record(
        self, selected: SelectedRecordingConfiguration, audio: bool
    ) -> AsyncGenerator[RecordingPacket, None]:
        """Yield the selected recording.

        The init segment comes first and a packet with ``is_last`` at the
        end: without that one the hub is told that the recording failed.
        """

    async def close(self) -> None:
        """Disarm and release everything.

        A camera that starts again arms the producer again.
        """


# An open gate returns a reason to reject a dataSend/open, or None to accept it.
OpenGate = Callable[["RecordingStreamManager"], RecordingReason | None]

# A snapshot delegate is called with the image width and height the controller
# asks for and returns the JPEG.
SnapshotDelegate = Callable[[int, int], Awaitable[bytes]]


def _data_events(
    stream_id: int,
    data: bytes,
    chunk_size: int,
    sequence_number: int,
    data_type: str | None,
    is_last: bool,
) -> Iterator[dict[str, Any]]:
    """Split one piece of data into ``dataSend``/``data`` events."""
    offset = 0
    chunk_sequence_number = 1
    total = len(data)
    # Zero-length data still needs a single event to carry its metadata.
    while True:
        chunk = data[offset : offset + chunk_size]
        offset += len(chunk)
        last_chunk = offset >= total
        metadata: dict[str, Any] = {} if data_type is None else {"dataType": data_type}
        metadata["dataSequenceNumber"] = sequence_number
        metadata["dataChunkSequenceNumber"] = chunk_sequence_number
        metadata["isLastDataChunk"] = last_chunk
        if chunk_sequence_number == 1:
            metadata["dataTotalSize"] = total
        event: dict[str, Any] = {
            "streamId": stream_id,
            "packets": [{"data": chunk, "metadata": metadata}],
        }
        if last_chunk and is_last:
            event["endOfStream"] = True
        yield event
        chunk_sequence_number += 1
        if last_chunk:
            break


class RecordingStreamManager:
    """Handle the ``dataSend`` streams on one HDS connection.

    That is the recording stream and, with a ``snapshot_delegate``, the
    snapshot streams.
    """

    def __init__(
        self,
        connection: Any,
        delegate: RecordingDelegate,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        open_gate: OpenGate | None = None,
        snapshot_delegate: SnapshotDelegate | None = None,
    ) -> None:
        self._connection = connection
        self._delegate = functools.partial(self._guard_delegate, delegate)
        self._chunk_size = chunk_size
        self._open_gate = open_gate
        self._snapshot_delegate = snapshot_delegate
        self._snapshots: dict[int, asyncio.Task[None]] = {}
        self._stream_id: int | None = None
        self._task: asyncio.Task[None] | None = None
        self._closed = False
        self._stopping = False
        connection.add_request_handler(_DATA_SEND, "open", self._handle_open)
        # The controller sends close and ack as events, not requests.
        connection.add_event_handler(_DATA_SEND, "close", self._handle_close)
        connection.add_event_handler(_DATA_SEND, "ack", self._handle_ack)
        # Stop the recording task (and its delegate/subprocess) if the controller
        # drops the connection instead of sending a clean dataSend/close.
        connection.add_close_callback(lambda _connection: self._stop())
        connection.add_close_callback(lambda _connection: self._stop_snapshots())

    @staticmethod
    def _reject(reason: RecordingReason) -> tuple[HDSStatus, dict[str, Any]]:
        # A rejected request carries HDSStatus.PROTOCOL_SPECIFIC_ERROR in the
        # header and the specific reason in the message body.
        return HDSStatus.PROTOCOL_SPECIFIC_ERROR, {"status": reason}

    @property
    def streaming(self) -> bool:
        """Whether a stream runs and is not being stopped."""
        task = self._task
        return task is not None and not task.done() and not self._stopping

    async def _guard_delegate(
        self, delegate: RecordingDelegate, stream_id: int
    ) -> AsyncIterator[RecordingPacket]:
        # Tell the controller when the delegate raises or runs out early instead
        # of leaving it waiting. The stream stops iterating after the last
        # packet, so falling off the loop means the delegate ended too soon.
        generator = delegate(stream_id)
        try:
            async for packet in generator:
                yield packet
        except Exception:
            self._send_failure(stream_id)
            raise
        finally:
            # The stream only closes this wrapper, so close the delegate here.
            aclose = getattr(generator, "aclose", None)
            if aclose is not None:
                await aclose()
        self._send_failure(stream_id)

    def close(self, reason: RecordingReason) -> None:
        """Close the running stream and tell the controller why."""
        if not self.streaming:
            return
        self._connection.send_event(
            _DATA_SEND, "close", {"streamId": self._stream_id, "reason": reason}
        )
        self._stop()

    def _send_failure(self, stream_id: int) -> None:
        if not self._closed:
            self._connection.send_event(
                _DATA_SEND,
                "close",
                {"streamId": stream_id, "reason": RecordingReason.UNEXPECTED_FAILURE},
            )

    def _handle_open(self, message: Message) -> tuple[HDSStatus, dict[str, Any]]:
        body = message.message
        if not isinstance(body, dict) or "streamId" not in body:
            return self._reject(RecordingReason.UNEXPECTED_FAILURE)
        if body.get("target") != _TARGET_CONTROLLER:
            return self._reject(RecordingReason.UNEXPECTED_FAILURE)
        if body.get("type") == _TYPE_SNAPSHOT and self._snapshot_delegate is not None:
            return self._open_snapshot(body)
        if body.get("type") != _TYPE_RECORDING:
            return self._reject(RecordingReason.UNEXPECTED_FAILURE)
        if self._open_gate is not None:
            reason = self._open_gate(self)
            if reason is not None:
                return self._reject(reason)
        stream_id = body["streamId"]
        # A stream is told from another by its id alone: with the id of a
        # snapshot that runs, a close of one would end the other.
        if isinstance(stream_id, int) and stream_id in self._snapshots:
            return self._reject(RecordingReason.PROTOCOL_ERROR)
        # On one connection a new stream waits for the old task's cleanup, as
        # both share this manager's stream state.
        if self._task is not None and not self._task.done():
            return self._reject(RecordingReason.BUSY)
        self._stream_id = stream_id
        self._closed = False
        self._stopping = False
        self._task = asyncio.get_running_loop().create_task(self._stream())
        # Controllers read the status from the body, HAP-NodeJS sends it there too.
        return HDSStatus.SUCCESS, {"status": HDSStatus.SUCCESS}

    def _open_snapshot(self, body: dict[str, Any]) -> tuple[HDSStatus, dict[str, Any]]:
        stream_id = body["streamId"]
        metadata = body.get("metadata")
        size = (
            (metadata.get("imageWidth"), metadata.get("imageHeight"))
            if isinstance(metadata, dict)
            else (None, None)
        )
        if type(stream_id) is not int:
            return self._reject(RecordingReason.PROTOCOL_ERROR)
        if not all(type(side) is int and side > 0 for side in size):
            return self._reject(RecordingReason.INVALID_CONFIGURATION)
        if stream_id in self._snapshots or (
            self._task is not None
            and not self._task.done()
            and stream_id == self._stream_id
        ):
            return self._reject(RecordingReason.PROTOCOL_ERROR)
        if len(self._snapshots) >= MAX_SNAPSHOT_STREAMS:
            return self._reject(RecordingReason.BUSY)
        width, height = cast(tuple[int, int], size)
        task = asyncio.get_running_loop().create_task(
            self._send_snapshot(stream_id, width, height)
        )
        self._snapshots[stream_id] = task
        # Not in the task: one that is cancelled right away never runs.
        task.add_done_callback(lambda _: self._snapshots.pop(stream_id, None))
        return HDSStatus.SUCCESS, {"status": HDSStatus.SUCCESS}

    async def _send_snapshot(self, stream_id: int, width: int, height: int) -> None:
        task = asyncio.current_task()
        assert task is not None  # noqa: S101
        self._connection.track_task(task)
        assert self._snapshot_delegate is not None  # noqa: S101
        image = b""
        try:
            async with asyncio.timeout(SNAPSHOT_TIMEOUT):
                image = await self._snapshot_delegate(width, height)
            if not image:
                # Sent as it is, it would be a snapshot that succeeded.
                raise ValueError("The snapshot delegate returned no image")
            # A snapshot carries no dataType.
            for event in _data_events(
                stream_id, image, self._chunk_size, 1, None, is_last=True
            ):
                await self._connection.drain()
                self._connection.send_event(_DATA_SEND, "data", event)
        except (Exception, asyncio.CancelledError) as err:
            if task.cancelling():
                if isinstance(err, asyncio.CancelledError):
                    raise
                # The delegate's own error on the way out, nobody waits for it.
                logger.debug("Cancelled snapshot stream %s failed", stream_id)
                return
            # Not cancelled itself, it is something the delegate waited for.
            if image and isinstance(err, ConnectionError):
                # The controller is gone, there is nobody to tell. Without an
                # image it is the delegate's connection to the camera.
                logger.debug("Snapshot stream %s lost its connection", stream_id)
                return
            timed_out = isinstance(err, TimeoutError)
            logger.warning(
                "Snapshot stream %s failed", stream_id, exc_info=not timed_out
            )
            reason = (
                RecordingReason.TIMEOUT
                if timed_out
                else RecordingReason.UNEXPECTED_FAILURE
            )
            try:
                self._connection.send_event(
                    _DATA_SEND, "close", {"streamId": stream_id, "reason": reason}
                )
            except (ConnectionError, RuntimeError):
                # The connection is gone as well, there is nobody to tell.
                logger.debug("Snapshot stream %s lost its connection", stream_id)

    def _stop_snapshots(self) -> None:
        for task in self._snapshots.values():
            task.cancel()

    def _handle_close(self, message: Message) -> None:
        body = message.message
        stream_id = body.get("streamId") if isinstance(body, dict) else None
        snapshot = self._snapshots.get(stream_id) if type(stream_id) is int else None
        if snapshot is not None:
            snapshot.cancel()
            return
        # A stale or duplicate close for an earlier stream must not stop the
        # currently running one.
        if self._is_current_stream(message):
            logger.debug(
                "Recording stream %s closed by controller, reason %s",
                self._stream_id,
                message.message.get("reason"),
            )
            self._stop()

    def _handle_ack(self, message: Message) -> None:
        # The controller acknowledges endOfStream, which completes the stream.
        if self._is_current_stream(message):
            self._stop()

    def _is_current_stream(self, message: Message) -> bool:
        body = message.message
        return cast(
            bool, isinstance(body, dict) and body.get("streamId") == self._stream_id
        )

    def _stop(self) -> None:
        # Cancel at most once: _stop() is reached from both dataSend/close and
        # connection loss, and a second cancel() landing inside the stream's
        # `finally: await generator.aclose()` would abort the delegate's own
        # cleanup (e.g. reaping its ffmpeg subprocess) with a CancelledError.
        self._closed = True
        task = self._task
        if task is not None and not task.done() and not self._stopping:
            self._stopping = True
            task.cancel()

    async def _stream(self) -> None:
        self._connection.track_task(asyncio.current_task())
        assert self._stream_id is not None  # noqa: S101
        generator = self._delegate(self._stream_id)
        try:
            sequence_number = 1
            async for packet in generator:
                if self._closed:
                    break
                await self._send_fragment(
                    packet.data,
                    sequence_number,
                    initialization=sequence_number == 1,
                    is_last=packet.is_last,
                )
                if packet.is_last:
                    break
                sequence_number += 1
        except Exception:
            logger.warning("Recording stream %s failed", self._stream_id, exc_info=True)
        finally:
            # A close, ack or connection loss from here on must not cancel the
            # delegate's cleanup below.
            self._stopping = True
            # Deterministically run the delegate's cleanup (e.g. terminate its
            # ffmpeg subprocess) even when the controller dropped the connection.
            aclose = getattr(generator, "aclose", None)
            if aclose is not None:
                try:
                    await aclose()
                # aclose() may raise anything; the connection is gone
                # either way, so cleanup is best-effort.
                except Exception:  # noqa: S110, BLE001
                    pass

    async def _send_fragment(
        self, fragment: bytes, sequence_number: int, initialization: bool, is_last: bool
    ) -> None:
        assert self._stream_id is not None  # noqa: S101
        for event in _data_events(
            self._stream_id,
            fragment,
            self._chunk_size,
            sequence_number,
            MEDIA_INITIALIZATION if initialization else MEDIA_FRAGMENT,
            is_last,
        ):
            # Respect transport write back-pressure so a slow controller cannot
            # make us buffer an entire multi-megabyte fragment in memory.
            await self._connection.drain()
            if self._closed:
                return
            self._connection.send_event(_DATA_SEND, "data", event)


# Cap what is buffered, so a non-MP4 source or a corrupt box size fails at
# once instead of being buffered until the source ends. Real init segments
# are a few KiB. A 10 s fragment at 50 Mbit/s is about 60 MiB.
_MAX_INIT_SIZE = 4 * 1024 * 1024
_MAX_FRAGMENT_SIZE = 64 * 1024 * 1024


async def _read_mp4_box(reader: ByteReader, max_size: int) -> bytes | None:
    """Read one top-level MP4 box (header + body) from ``reader``.

    Returns ``None`` at end of stream (also mid-box) and for a size smaller
    than the header, including 0 (box runs to end of file). Raises
    ``ValueError`` for a box larger than ``max_size``, before reading its body.
    """
    try:
        header = await reader.readexactly(8)
        size = int.from_bytes(header[0:4], "big")
        if size == 1:  # 64-bit extended size
            header += await reader.readexactly(8)
            size = int.from_bytes(header[8:16], "big")
        if size < len(header):
            return None
        if size > max_size:
            raise ValueError(f"MP4 box of {size} bytes exceeds limit of {max_size}")
        return header + await reader.readexactly(size - len(header))
    except asyncio.IncompleteReadError:
        return None


async def fmp4_recording_packets(
    reader: ByteReader,
) -> AsyncIterator[RecordingPacket]:
    """Turn a fragmented-MP4 byte stream into HKSV recording packets.

    Reads MP4 boxes from ``reader`` - any object with an ``readexactly``
    coroutine, e.g. an ffmpeg subprocess' ``stdout`` or an aiohttp/go2rtc
    response body. Everything up to and including ``moov`` is yielded as the
    initialization packet once ``moov`` is complete, and each ``moof``+``mdat``
    fragment once its ``mdat`` is complete. Fragments must have one ``mdat``
    per ``moof`` (CMAF style, as ffmpeg writes them). Other boxes between
    fragments (``styp``, ``sidx``, ffmpeg's trailing ``mfra``, a second
    ``mdat``) are dropped. End of stream counts as a normal end and is
    signalled with an empty packet flagged ``is_last``. A caller that knows
    the source failed (e.g. from ffmpeg's exit code) should raise instead.
    Raises ``ValueError`` if no ``moov`` shows up within ``_MAX_INIT_SIZE``
    bytes or a fragment exceeds ``_MAX_FRAGMENT_SIZE`` bytes.

    This is source-agnostic: point it at whatever produces keyframe-aligned
    fragmented MP4 whose fragment length matches the selected recording
    configuration. It never owns the source - the caller starts and stops it
    (e.g. terminates the ffmpeg subprocess in its own ``finally``), which the
    recording stream lifecycle already drives via the delegate's ``aclose()``.
    """
    sent_init = False
    async for segment in fmp4_recording_segments(reader):
        yield RecordingPacket(segment)
        sent_init = True
    # Fragments go out before we know which one is last, so end with an empty
    # packet. An incomplete fragment is dropped.
    if sent_init:
        yield RecordingPacket(b"", is_last=True)


async def fmp4_recording_segments(reader: ByteReader) -> AsyncIterator[bytes]:
    """Split a fragmented-MP4 byte stream into its segments.

    The first is the initialization segment, everything up to and including
    ``moov``; each one after it is a ``moof``+``mdat`` fragment. What
    :func:`fmp4_recording_packets` says about the stream holds here too; it
    wraps these segments into packets.
    """
    init = bytearray()
    sent_init = False
    fragment: bytearray | None = None
    warned_mdat = False
    while True:
        if sent_init:
            max_size = _MAX_FRAGMENT_SIZE - len(fragment or b"")
        else:
            max_size = _MAX_INIT_SIZE - len(init)
        box = await _read_mp4_box(reader, max_size)
        if box is None:
            break
        box_type = bytes(box[4:8])
        if not sent_init:
            init += box
            if box_type == b"moov":
                yield bytes(init)
                sent_init = True
        elif box_type == b"moof":
            fragment = bytearray(box)
        elif fragment is not None:
            fragment += box
            if box_type == b"mdat":
                yield bytes(fragment)
                fragment = None
        elif box_type == b"mdat" and not warned_mdat:
            # Once per stream: several mdat per moof would hit this every fragment.
            logger.warning("Dropping mdat outside a fragment, expected one per moof")
            warned_mdat = True
