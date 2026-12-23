"""Recordings of a camera that uploads its clips itself.

Developer Preview: HomeKit Secure Video 17.99 is a preview, so this API is
experimental and may change.

A camera with the Camera Buffer Management service still sends each
recording to a home hub over the HomeKit Data Stream, and the hub answers
with the clips to upload, see :mod:`pyhap.camera_buffer`.
:class:`ClipRecordingMediaDelegate` makes these recordings from one camera
channel. It differs from
:class:`~pyhap.media.recording_delegate.RecordingMediaDelegate` in three
ways:

* The H.265 of the channel is recorded as it is, only repackaged. A
  recording costs no video transcode, and a fragment is as long as the
  channel's IRAP interval, whatever fragment length the hub selected.
* Each fragment starts with a ``prft`` box that states when it was
  recorded. A hub names the fragments by these times.
* The fragments are also kept in a
  :class:`~pyhap.media.clip_buffer.ClipBuffer`, from which the clips are cut.

:class:`ClipBufferDelegate` is the other half: it takes the hub's verdicts
and upload commands from a :class:`~pyhap.camera_buffer.BufferController`
and hands out each clip as an iterator over its fragments::

    recording = ClipRecordingMediaDelegate(provider, tier, prebuffer_ms=4000)
    camera = Camera({..., "recording": {"delegate": recording}}, driver, "Camera")

    def on_clip(upload: BufferUpload, clip: Clip) -> None:
        ...  # start a task that reads the clip

    delegate = ClipBufferDelegate(recording.clip_buffer, on_clip)
    controller = BufferController(camera, delegate)

Nothing here uploads a clip. ``"upload": True`` beside the ``delegate`` does,
with a :class:`~pyhap.media.clip_upload.ClipUploader` as the ``on_clip``, and
builds the rest too, also for a :class:`ClipRecordingProducer` of your own.

Observed with home hubs on tvOS 27: a hub takes H.265 over the data stream
if the sample entry is ``hvc1``, and counts the time of a fragment from the
``prft`` box of the recording's first fragment plus the lengths of the
fragments since. The layout of the box follows what such a hub accepts and
the HAP-NodeJS write-up of the protocol (``guides/HKSV3Protocol.md``).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass
import logging
import time
from typing import TYPE_CHECKING, Protocol

from pyhap import hksv3, hksv_recording
from pyhap.hds_recording import (
    _MAX_FRAGMENT_SIZE,
    ByteReader,
    RecordingPacket,
    RecordingProducer,
    fmp4_recording_segments,
)

from . import _cmaf as cmaf
from .clip_buffer import _NTP_SECOND, Clip, ClipBuffer
from .recording import MAX_BUFFER_BYTES, passthrough_ffmpeg_args
from .recording_delegate import (
    DEFAULT_FIRST_VIDEO_TIMEOUT,
    DEFAULT_PREBUFFER_MS,
    ChannelProvider,
    RecordingMediaDelegate,
)

if TYPE_CHECKING:
    from pyhap.camera_buffer import BufferActivity, BufferUpload

logger = logging.getLogger(__name__)

__all__ = [
    "ClipBufferDelegate",
    "ClipRecordingMediaDelegate",
    "ClipRecordingProducer",
]

# Seconds the fragments of a recording are kept after it ended, for commands
# of the hub that come late.
_CLIP_RETENTION = 60.0
# The fragmented MP4 a recording may hold while the hub reads it. The video
# is the channel's, so a fragment is as large as the channel makes it, up to
# the largest a recording takes, and the prebuffer comes on top in one burst.
_MAX_PENDING_CLIP_OUTPUT = _MAX_FRAGMENT_SIZE + MAX_BUFFER_BYTES


@dataclass(frozen=True)
class _DatedFragment:
    """A fragment that states when it was recorded.

    :ivar start: The 64-bit NTP timestamp it begins at.
    :ivar duration: The length of its video in seconds.
    :ivar data: The fragment, a ``prft`` box in front of its ``moof`` box.
    """

    start: int
    duration: float
    data: bytes


class _FragmentDater:
    """Puts the ``prft`` box in front of the fragments of one recording.

    The first fragment begins at the recording's origin, the wall clock
    time its first picture arrived at. Each later one begins as much later
    as its decode time is, so the times do not depend on when the
    transcoder wrote a fragment, and a recording that starts with buffered
    media is dated in the past.

    :param init: The tracks of the recording's initialization segment.
    :param origin: Gives the origin as a Unix time, ``None`` if it is not
        known. Asked once, for the first fragment; without an answer the
        fragment is taken to end now.
    :param clock: The wall clock, for a recording without an origin.
    """

    def __init__(
        self,
        init: cmaf.InitInfo,
        origin: Callable[[], float | None],
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._init = init
        self._video = init.video
        self._origin = origin
        self._clock = clock
        self._first: tuple[int, int] | None = None
        self._next_ticks = 0

    def date(self, fragment: bytes) -> _DatedFragment:
        """Date the next fragment, a ``moof`` and its ``mdat`` box.

        :raises CmafError: The fragment is malformed or holds no video.
        """
        info = cmaf.parse_fragment(fragment, self._init)
        timescale = self._video.timescale
        ticks = info.decode_ticks
        if ticks is None:
            # No decode time: the fragment follows the one before.
            ticks = self._next_ticks
        self._next_ticks = ticks + round(info.duration * timescale)
        if self._first is None:
            origin = self._origin()
            if origin is None:
                origin = self._clock() - info.duration
                logger.debug("Recording without an origin, dated by its arrival")
            self._first = (cmaf.ntp_time(origin), ticks)
        first_ntp, first_ticks = self._first
        start = first_ntp + (ticks - first_ticks) * _NTP_SECOND // timescale
        # A timestamp has 64 bits: past the end of an NTP era it wraps.
        start %= 1 << 64
        prft = cmaf.prft_box(start, ticks, self._video.track_id)
        return _DatedFragment(start, info.duration, prft + fragment)


class ClipRecordingProducer(RecordingProducer, Protocol):
    """A :class:`~pyhap.hds_recording.RecordingProducer` that keeps its fragments.

    What the camera's ``recording`` option needs as the ``delegate`` for
    ``upload``. :class:`ClipRecordingMediaDelegate` is one. One of your own
    puts what it yields into :attr:`clip_buffer` too::

        async def record(self, selected, audio):
            recording = object()
            try:
                self._newest = recording
                self.clip_buffer.begin(init)
                yield RecordingPacket(init)
                async for start, duration, fragment in ...:
                    if self._newest is recording and self.clip_buffer.recording:
                        self.clip_buffer.add(start, duration, fragment)
                    yield RecordingPacket(fragment)
                yield RecordingPacket(b"", is_last=True)
            finally:
                if self._newest is recording:
                    self.clip_buffer.end()
                ...  # clean up

    * A hub ends most recordings by closing the generator. So a fragment is
      added before it is yielded, and :meth:`ClipBuffer.end
      <pyhap.media.clip_buffer.ClipBuffer.end>` is in a ``finally``, before
      anything that waits.
    * The next recording can begin while this one cleans up. From then on
      the buffer is the next one's.
    * The camera closes the buffer once the last pairing is gone, also
      during a recording: nothing is added after that.
    * About a minute after a recording has ended,
      :meth:`ClipBuffer.expire <pyhap.media.clip_buffer.ClipBuffer.expire>`
      drops its fragments: a hub's commands come late. :meth:`close` closes
      the buffer.

    The video is H.265 under the sample entry ``hvc1``. Each fragment starts
    with a ``prft`` box of version 1 and flags ``0x18``: the ID of the video
    track, ``start`` and the decode time of the fragment's ``tfdt`` box.
    ``start`` is the 64-bit NTP time the first fragment was recorded at plus
    the media time since. It is not the time a fragment was written: a hub
    counts by media time.
    """

    @property
    def clip_buffer(self) -> ClipBuffer:
        """The fragments of the newest recording. Always the same buffer."""


class ClipRecordingMediaDelegate(RecordingMediaDelegate):
    """Records a channel's H.265 as it is and keeps the fragments for clips.

    Arming, the prebuffer and the channel are those of
    :class:`~pyhap.media.recording_delegate.RecordingMediaDelegate`. The
    channel has to deliver H.265 with IRAP pictures a few seconds apart:
    every fragment starts at one, and a hub judges a recording fragment by
    fragment. The sound is encoded to AAC as the hub selected it.

    :param source_provider: Leases the camera channels.
    :param tier: Selects the recording channel.
    :param prebuffer_ms: Milliseconds of media a recording starts before the
        hub asked, 0 to pull the channel for a recording only.
    :param ffmpeg: The ffmpeg binary, by default the provider's.
    :param clip_buffer: The buffer to keep the fragments in, by default a new
        :class:`~pyhap.media.clip_buffer.ClipBuffer`.
    :param retention: Seconds the fragments stay after a recording ended.
    :param first_video_timeout: Seconds a recording waits for its first
        fragment, see
        :class:`~pyhap.media.recording_delegate.RecordingMediaDelegate`.
    :ivar clip_buffer: The fragments of the newest recording.
    """

    def __init__(
        self,
        source_provider: ChannelProvider,
        tier: hksv3.VideoStreamTier,
        *,
        prebuffer_ms: int = DEFAULT_PREBUFFER_MS,
        ffmpeg: str | None = None,
        clip_buffer: ClipBuffer | None = None,
        retention: float = _CLIP_RETENTION,
        first_video_timeout: float = DEFAULT_FIRST_VIDEO_TIMEOUT,
    ) -> None:
        """Configure the delegate; :meth:`arm` starts buffering.

        :raises ValueError: If ``first_video_timeout`` is not positive.
        """
        super().__init__(
            source_provider,
            tier,
            prebuffer_ms=prebuffer_ms,
            ffmpeg=ffmpeg,
            first_video_timeout=first_video_timeout,
        )
        self.clip_buffer = clip_buffer if clip_buffer is not None else ClipBuffer()
        self.retention = retention
        self._expiry: asyncio.TimerHandle | None = None
        # Stands for the recording whose fragments the buffer takes.
        self._current: object | None = None

    async def close(self) -> None:
        """Disarm, release the channel and end the clips, e.g. on shutdown."""
        await super().close()
        self._cancel_expiry()
        self._current = None
        self.clip_buffer.close()

    def _command(
        self,
        selected: hksv_recording.SelectedRecordingConfiguration,
        audio: bool,
        source_audio: bool,
    ) -> list[str]:
        return passthrough_ffmpeg_args(
            selected, audio=audio, source_audio=source_audio, ffmpeg=self.ffmpeg
        )

    def _output_limit(self) -> tuple[int, str]:
        limit = _MAX_PENDING_CLIP_OUTPUT
        return limit, (
            f"more than {limit >> 20} MiB of the recording "
            "wait for the hub to read them"
        )

    async def _packets(
        self, reader: ByteReader, origin: Callable[[], float | None]
    ) -> AsyncGenerator[RecordingPacket, None]:
        dater: _FragmentDater | None = None
        # The buffer holds one recording. Once another one began there, or
        # the delegate closed, this one's fragments go to the hub only.
        recording = object()
        try:
            async for segment in fmp4_recording_segments(reader):
                if dater is None:
                    dater = _FragmentDater(cmaf.parse_init(segment), origin)
                    self._cancel_expiry()
                    self._current = recording
                    self.clip_buffer.begin(segment)
                    yield RecordingPacket(segment)
                    continue
                try:
                    fragment = dater.date(segment)
                except cmaf.CmafError as err:
                    logger.warning("Dropping a fragment that cannot be dated: %s", err)
                    continue
                if self._current is recording and self.clip_buffer.recording:
                    self.clip_buffer.add(
                        fragment.start, fragment.duration, fragment.data
                    )
                yield RecordingPacket(fragment.data)
            if dater is not None:
                yield RecordingPacket(b"", is_last=True)
        finally:
            if self._current is recording:
                self._current = None
                if self.clip_buffer.recording:
                    self.clip_buffer.end()
                    self._expiry = asyncio.get_running_loop().call_later(
                        self.retention, self.clip_buffer.expire
                    )

    def _cancel_expiry(self) -> None:
        expiry, self._expiry = self._expiry, None
        if expiry is not None:
            expiry.cancel()


class ClipBufferDelegate:
    """Turns a hub's upload commands into clips of a :class:`ClipBuffer`.

    A :class:`~pyhap.camera_buffer.BufferDelegate`. The hub's verdicts are
    noted on the fragments. For each clip the hub starts, ``on_clip`` gets
    the command and a :class:`~pyhap.media.clip_buffer.Clip`: its
    initialization segment and an asynchronous iterator over its fragments,
    which ends where the hub stops the clip. ``on_clip`` starts whatever
    reads the clip and returns; if it raises, the hub's command is refused.

    A clip keeps the fragments that are not read yet, and the buffer bounds
    each clip only. ``on_clip`` owns the total: it has every clip read or
    closed. A clip nobody reads is dropped, see
    :class:`~pyhap.media.clip_buffer.Clip`.

    :param clip_buffer: The fragments of the camera's recordings, e.g.
        :attr:`ClipRecordingMediaDelegate.clip_buffer`.
    :param on_clip: Called in the event loop for each clip.
    """

    def __init__(
        self, clip_buffer: ClipBuffer, on_clip: Callable[[BufferUpload, Clip], None]
    ) -> None:
        self.clip_buffer = clip_buffer
        self.on_clip = on_clip
        self._running: dict[bytes, Clip] = {}

    @property
    def clips(self) -> tuple[Clip, ...]:
        """The clips handed out that have not ended."""
        self._prune()
        return tuple(self._running.values())

    async def handle_activity(self, activity: BufferActivity) -> None:
        """Note the hub's verdict on the fragment it is about."""
        fragment = self.clip_buffer.judge(activity.start, int(activity.activity))
        if fragment is None:
            logger.debug("Verdict on a fragment that is not held")
            return
        logger.debug(
            "Fragment %d: the hub says %s",
            fragment.index,
            "record" if activity.should_record else "do not record",
        )

    async def handle_upload_start(self, upload: BufferUpload) -> None:
        """Cut the clip and hand it to ``on_clip``."""
        self._prune()
        clip = self.clip_buffer.clip(upload.start)
        if upload.stopped:
            # Started and stopped in one command.
            clip.stop(upload.stop)
        try:
            self.on_clip(upload, clip)
        except BaseException:
            clip.close()
            raise
        if not clip.ended:
            self._running[upload.session_id] = clip

    async def handle_upload_stop(self, upload: BufferUpload) -> None:
        """Tell the clip where it ends."""
        clip = self._running.get(upload.session_id)
        if clip is None:
            logger.debug("Stop for clip %d, which has ended", upload.number)
            return
        clip.stop(upload.stop)

    def close(self) -> None:
        """End the clips handed out, e.g. on shutdown."""
        running, self._running = self._running, {}
        for clip in running.values():
            clip.close()

    def _prune(self) -> None:
        for session_id in [s for s, clip in self._running.items() if clip.ended]:
            del self._running[session_id]
