"""Classic HomeKit Secure Video recordings from a shared media source.

A :class:`Recorder` attaches a :class:`PrebufferRing` to a
:class:`~pyhap.media.source.MediaSource`: while the hub has recording on,
the ring keeps the last seconds of the channel as compressed access units
and Opus packets, starting at an IRAP picture. Nothing is decoded while no
recording runs.

When the hub opens a recording, the recorder starts ffmpeg with
:func:`recording_ffmpeg_args`, writes the buffered media and then the live
media to its stdin as MPEG-TS (:mod:`pyhap.media.mpegts`) and hands
ffmpeg's fragmented MP4 to ``on_data``. ffmpeg reads the buffered part as
fast as it can encode, so the recording catches up with the live picture
within the first fragment or two. The hub selects H.264 and AAC in an exact
size, frame rate, profile, level and bit rate; the transcode makes exactly
that, with an IRAP picture, and so a fragment, every selected interval.

A camera that uploads its clips itself records differently: with
:func:`passthrough_ffmpeg_args` ffmpeg only repackages the H.265 of the
channel and encodes the sound to AAC, so a recording costs no video
transcode and a fragment is as long as the channel's IRAP interval. The
recorder tells when the first picture of a recording arrived (``on_origin``),
which dates its fragments.

The recorder runs where the source runs, in the media worker or in process.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
import contextlib
from dataclasses import dataclass
import logging
import math
import time
from typing import TYPE_CHECKING

from pyhap import hksv_recording

from . import rtp
from .ffmpeg import FFMPEG_STOP_TIMEOUT, StderrLines, redact_urls
from .hevc import AccessUnit
from .mpegts import MpegTsMuxer
from .rtp import VIDEO_CLOCK_RATE

if TYPE_CHECKING:
    from .source import MediaSource

logger = logging.getLogger(__name__)

AUDIO_CLOCK_RATE = 48000
TS_CLOCK_RATE = 90000
# The ring drops its oldest media beyond this many bytes, whatever the time.
MAX_BUFFER_BYTES = 64 * 1024 * 1024
# A recording ends when ffmpeg falls this far behind its live input. The
# buffered media it starts with does not count.
MAX_PENDING_BYTES = 32 * 1024 * 1024
# A timestamp this far from what the arrival times say starts a new anchor,
# e.g. after the pull restarted with a new SSRC.
MAX_TIMESTAMP_DRIFT = 1.0
# The shortest IRAP interval, i.e. fragment length, a recording uses.
MIN_FRAGMENT_SECONDS = 1.0
# The first PTS, so audio that arrived just before the video is not negative.
PTS_START = TS_CLOCK_RATE
OUTPUT_CHUNK = 64 * 1024
# The selected recording values and their ffmpeg names.
H264_PROFILES = {0: "baseline", 1: "main", 2: "high"}
H264_LEVELS = {0: "3.1", 1: "3.2", 2: "4.0"}
SAMPLE_RATES = {
    hksv_recording.AudioSampleRate.KHZ_8: 8000,
    hksv_recording.AudioSampleRate.KHZ_16: 16000,
    hksv_recording.AudioSampleRate.KHZ_24: 24000,
    hksv_recording.AudioSampleRate.KHZ_32: 32000,
    hksv_recording.AudioSampleRate.KHZ_44_1: 44100,
    hksv_recording.AudioSampleRate.KHZ_48: 48000,
}
# Encoders that take ``-level`` and the x264 speed options.
X264_ENCODERS = ("libx264",)


@dataclass(frozen=True)
class BufferedMedia:
    """One access unit or Opus packet and when it arrived."""

    arrival: float
    unit: AccessUnit | None = None
    audio: rtp.RtpPacket | None = None

    @property
    def keyframe(self) -> bool:
        """Whether a decoder can start here: an IRAP picture with VPS, SPS, PPS.

        A source that joins a stream in the middle of an access unit can
        deliver an IRAP picture without its parameter sets.
        """
        return self.unit is not None and self.unit.self_contained

    @property
    def size(self) -> int:
        """Bytes of media."""
        if self.unit is not None:
            return sum(len(nal) for nal in self.unit.nals)
        return len(self.audio.payload) if self.audio is not None else 0


class PrebufferRing:
    """The last seconds of a source, starting at an IRAP picture.

    A :class:`~pyhap.media.source.MediaConsumer` that always wants media.
    It keeps at least ``seconds`` before now, from the latest IRAP picture
    at or before that point; ``listener`` gets each new item once set.
    """

    def __init__(
        self,
        seconds: float,
        max_bytes: int = MAX_BUFFER_BYTES,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Configure the ring; attach it to a source to fill it."""
        self.seconds = seconds
        self.max_bytes = max_bytes
        self.listener: Callable[[BufferedMedia], None] | None = None
        self.on_closed: Callable[[str], None] | None = None
        self._clock = clock
        self._items: deque[BufferedMedia] = deque()
        self._bytes = 0
        self._ssrc: int | None = None

    @property
    def wants_media(self) -> bool:
        """Always, the ring buffers while it is attached."""
        return True

    @property
    def buffered(self) -> float:
        """Seconds from the first buffered IRAP picture to now, 0 without one."""
        if not self._items or not self._items[0].keyframe:
            return 0.0
        return self._clock() - self._items[0].arrival

    def on_source_video(self, unit: AccessUnit, ssrc: int) -> None:
        """Buffer an access unit; video before a decoder can start is dropped."""
        if ssrc != self._ssrc:
            # A restarted pull: its timestamps start over.
            self._ssrc = ssrc
            self._clear()
        if not self._items and not unit.self_contained:
            return
        self._add(BufferedMedia(self._clock(), unit=unit))

    def on_source_audio(self, packet: rtp.RtpPacket) -> None:
        """Buffer an Opus packet once there is video to go with it."""
        if self._items:
            self._add(BufferedMedia(self._clock(), audio=packet))

    def on_source_closed(self, reason: str) -> None:
        """The source ended."""
        self._clear()
        if self.on_closed is not None:
            self.on_closed(reason)

    def snapshot(self, seconds: float) -> list[BufferedMedia]:
        """The buffered media from the latest IRAP at least ``seconds`` ago.

        Fewer seconds when the ring holds less; empty without an IRAP. Media
        from before a pause of the ring's seconds or longer is left out, e.g.
        what came before the camera went offline.
        """
        items = list(self._items)
        later = self._clock()
        limit = later - seconds
        start = len(items)
        for index in reversed(range(len(items))):
            item = items[index]
            if later - item.arrival >= self.seconds:
                # No media for the ring's seconds after this item: it and all
                # before it are older than the ring is meant to hold.
                break
            later = item.arrival
            if item.keyframe:
                start = index
                if item.arrival <= limit:
                    break
        return items[start:]

    def _add(self, item: BufferedMedia) -> None:
        self._items.append(item)
        self._bytes += item.size
        self._trim()
        if self.listener is not None:
            self.listener(item)

    def _trim(self) -> None:
        limit = self._clock() - self.seconds
        while True:
            # The second IRAP from the left: everything before it can go once
            # it is old enough, or the ring is too large.
            second = next(
                (i for i, item in enumerate(self._items) if i and item.keyframe), None
            )
            if second is None:
                if self._bytes > self.max_bytes:
                    # No later IRAP to cut at, e.g. a very long GOP: start over
                    # at the next IRAP rather than grow without bound. A
                    # running recording misses the frames until that IRAP.
                    self._clear()
                return
            if self._items[second].arrival > limit and self._bytes <= self.max_bytes:
                return
            for _ in range(second):
                self._bytes -= self._items.popleft().size

    def _clear(self) -> None:
        self._items.clear()
        self._bytes = 0


class _Timestamps:
    """Maps the RTP timestamps of one stream to a common 90 kHz timeline."""

    def __init__(self, clock_rate: int, origin: float) -> None:
        self._rate = clock_rate
        self._origin = origin
        self._anchor: tuple[int, float] | None = None
        self._last = 0

    def pts(self, timestamp: int, arrival: float) -> int:
        elapsed = 0
        if self._anchor is not None:
            elapsed = (
                (timestamp - self._anchor[0] + 0x80000000) & 0xFFFFFFFF
            ) - 0x80000000
            expected = arrival - self._anchor[1]
            if abs(elapsed / self._rate - expected) > MAX_TIMESTAMP_DRIFT:
                self._anchor = None
        if self._anchor is None:
            self._anchor = (timestamp, arrival)
            elapsed = 0
        seconds = self._anchor[1] - self._origin + elapsed / self._rate
        pts = PTS_START + round(seconds * TS_CLOCK_RATE)
        # Strictly increasing, ffmpeg drops repeated or earlier timestamps.
        self._last = pts if pts > self._last else self._last + 1
        return self._last


def recording_ffmpeg_args(
    selected: hksv_recording.SelectedRecordingConfiguration,
    *,
    audio: bool,
    source_audio: bool = True,
    ffmpeg: str = "ffmpeg",
    video_encoder: str = "libx264",
    encoder_args: tuple[str, ...] = (),
) -> list[str]:
    """The ffmpeg command transcoding MPEG-TS on stdin to the hub's selection.

    ``audio`` is whether the hub wants audio; without it, or without
    ``source_audio``, the recording gets a silent track, the hub expects one.
    """
    video = selected.video
    attributes = video.attributes[0]
    fps = attributes.frame_rate
    width, height = attributes.width, attributes.height
    # Fragments start at each IRAP picture, so the IRAP interval is the
    # fragment length the hub selected.
    containers = selected.recording.media_containers
    fragment_ms = (
        containers[0].fragment_length_ms if containers else video.iframe_interval_ms
    )
    interval = max(fragment_ms / 1000, MIN_FRAGMENT_SECONDS)
    profile = video.profile[0] if isinstance(video.profile, list) else video.profile
    level = video.level[0] if isinstance(video.level, list) else video.level
    real_audio = audio and source_audio
    command = _input_args(selected, ffmpeg, real_audio)
    encoder = []
    if video_encoder in X264_ENCODERS:
        encoder = [
            *("-level:v", H264_LEVELS.get(level, "4.0")),
            *("-preset", "veryfast", "-tune", "zerolatency"),
        ]
    command += [
        *("-map", "0:v:0", "-c:v", video_encoder),
        *("-profile:v", H264_PROFILES.get(profile, "main")),
        *encoder,
        *encoder_args,
        "-pix_fmt",
        "yuv420p",
        # The hub expects exactly the selected size, other aspect ratios are padded.
        "-vf",
        f"scale={width}:{height}:force_original_aspect_ratio=decrease:"
        f"force_divisible_by=2,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1",
        *("-r", str(fps), "-b:v", f"{video.bitrate_kbps}k"),
        *(
            "-maxrate",
            f"{video.bitrate_kbps}k",
            "-bufsize",
            f"{video.bitrate_kbps * 2}k",
        ),
        *("-bf", "0", "-g", str(math.ceil(fps * interval))),
        *("-force_key_frames", f"expr:gte(t,n_forced*{interval:g})"),
        # Scene cuts would add IRAP pictures and split fragments.
        *("-sc_threshold", "0"),
    ]
    return command + _output_args(selected, real_audio)


def passthrough_ffmpeg_args(
    selected: hksv_recording.SelectedRecordingConfiguration,
    *,
    audio: bool,
    source_audio: bool = True,
    ffmpeg: str = "ffmpeg",
) -> list[str]:
    """The ffmpeg command repackaging MPEG-TS on stdin with its H.265 as is.

    The video is copied, not transcoded, under the sample entry ``hvc1``:
    with ``hev1`` a home hub ends the recording (observed with tvOS 27). So
    the hub's selection of size, frame rate and bit rate does not apply, the
    recording is what the channel delivers, and a fragment is as long as the
    channel's IRAP interval, whatever fragment length the hub selected. The
    sound is encoded to AAC as the hub selected it; ``audio`` and
    ``source_audio`` as for :func:`recording_ffmpeg_args`.
    """
    real_audio = audio and source_audio
    return [
        *_input_args(selected, ffmpeg, real_audio),
        *("-map", "0:v:0", "-c:v", "copy", "-tag:v", "hvc1"),
        # The fragments are dated by media time: a camera that was away for more
        # than ffmpeg's 10 s must leave that gap in it.
        *("-dts_delta_threshold", "3600"),
        *_output_args(selected, real_audio),
    ]


def _input_args(
    selected: hksv_recording.SelectedRecordingConfiguration,
    ffmpeg: str,
    real_audio: bool,
) -> list[str]:
    """The inputs: MPEG-TS on stdin and, without real audio, silence."""
    command = [
        *(ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "warning", "-nostats"),
        # Media is ready at once; do not wait seconds to probe it.
        *("-analyzeduration", "1000000", "-f", "mpegts", "-i", "pipe:0"),
    ]
    if not real_audio:
        layout = "mono" if selected.audio.channels == 1 else "stereo"
        rate = SAMPLE_RATES[selected.audio.sample_rate]
        command += ["-f", "lavfi", "-i", f"anullsrc=r={rate}:cl={layout}"]
    return command


def _output_args(
    selected: hksv_recording.SelectedRecordingConfiguration, real_audio: bool
) -> list[str]:
    """The AAC track and the fragmented MP4 on stdout."""
    sample_rate = SAMPLE_RATES[selected.audio.sample_rate]
    channels = selected.audio.channels
    audio_bitrate = selected.audio.max_audio_bitrate_kbps or 64
    command = [
        *("-map", "0:a:0" if real_audio else "1:a:0"),
        *("-c:a", "aac", "-profile:a", "aac_low"),
        *("-ac", str(channels), "-ar", str(sample_rate), "-b:a", f"{audio_bitrate}k"),
    ]
    if not real_audio:
        command.append("-shortest")
    command += [
        *(
            "-f",
            "mp4",
            "-movflags",
            "frag_keyframe+empty_moov+default_base_moof+skip_trailer",
        ),
        "pipe:1",
    ]
    return command


class Recorder:
    """Buffers a source and transcodes it into recordings, one at a time.

    ``on_data(chunk)`` gets ffmpeg's fragmented MP4 output and
    ``on_ended(error)`` the end of a recording, None for a normal end.
    ``on_closed(reason)`` fires when the source ends.

    ``on_origin(unix_time)`` gets, once per recording and before its first
    data, the wall clock time the recording's first picture arrived at the
    source. For a recording that starts with buffered media that is in the
    past.
    """

    def __init__(
        self, source: MediaSource, *, prebuffer: float, audio: bool = True
    ) -> None:
        """Attach the ring to ``source``; it buffers from now on."""
        self.on_data: Callable[[bytes], None] | None = None
        self.on_ended: Callable[[str | None], None] | None = None
        self.on_closed: Callable[[str], None] | None = None
        self.on_origin: Callable[[float], None] | None = None
        self.audio = audio
        self.ring = PrebufferRing(prebuffer)
        self.ring.on_closed = self._source_closed
        self._source = source
        self._process: asyncio.subprocess.Process | None = None
        self._tasks: list[asyncio.Task[None]] = []
        # The last transcoder lines, the newest says why it failed.
        self._stderr_tail: deque[str] = deque(maxlen=3)
        self._stderr_done: asyncio.Task[None] | None = None
        # Stops started from callbacks, kept so they are not collected.
        self._stops: set[asyncio.Task[None]] = set()
        self._truncated = False
        # The input of the running recording, and of the newest one.
        self._queue: _Input | None = None
        self._newest: _Input | None = None
        self._closed = False
        source.attach(self.ring)

    @property
    def closed(self) -> bool:
        """Whether the recorder or its source ended."""
        return self._closed

    @property
    def recording(self) -> bool:
        """Whether a recording runs."""
        return self._process is not None

    async def start(self, command: list[str], prebuffer: float) -> None:
        """Run ``command`` on the last ``prebuffer`` seconds and the live media."""
        if self._closed:
            raise RuntimeError("Recorder is closed")
        if self._process is not None:
            raise RuntimeError("A recording runs already")
        items = self.ring.snapshot(prebuffer)
        origin = items[0].arrival if items else time.monotonic()
        video = _Timestamps(VIDEO_CLOCK_RATE, origin)
        audio = _Timestamps(AUDIO_CLOCK_RATE, origin)
        muxer = MpegTsMuxer(audio=self.audio)
        queue = self._queue = self._newest = _Input()
        self._truncated = False
        started = bool(items)
        dated = False
        live = False

        def mux(item: BufferedMedia) -> None:
            nonlocal started, dated
            if item.unit is not None:
                if not started and not item.keyframe:
                    return
                started = True
                if not dated:
                    # The first picture of the recording.
                    dated = True
                    self._report_origin(item.arrival)
                data = muxer.video(
                    item.unit.nals,
                    video.pts(item.unit.timestamp, item.arrival),
                    item.keyframe,
                )
            elif item.audio is not None and started:
                data = muxer.opus(
                    item.audio.payload, audio.pts(item.audio.timestamp, item.arrival)
                )
            else:
                return
            if live:
                queue.live += len(data)
                if queue.live > MAX_PENDING_BYTES:
                    self.ring.listener = None
                    self._truncated = True
                    logger.warning("Recording transcoder fell behind, ending it")
                    queue.put_nowait(None)
                    return
            queue.put_nowait(data)

        logger.debug(
            "Recording starts with %.1f s of buffered media",
            time.monotonic() - origin if items else 0.0,
        )
        for item in items:
            mux(item)
        queue.buffered = queue.qsize()
        live = True
        self.ring.listener = mux
        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except BaseException:
            self.ring.listener = None
            self._queue = None
            raise
        if self._queue is not queue or self._closed:
            # stop() ran, or the source ended, while the transcoder started
            # and found none to end.
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()
            raise RuntimeError("The recording was stopped while it started")
        self._process = process
        logger.info("Recording transcoder started, pid %d", process.pid)
        loop = asyncio.get_running_loop()
        self._stderr_tail.clear()
        self._stderr_done = loop.create_task(_log_stderr(process, self._stderr_tail))
        self._tasks = [
            loop.create_task(self._write(process, queue)),
            loop.create_task(self._read(process, queue)),
            self._stderr_done,
        ]

    def _report_origin(self, arrival: float) -> None:
        """Tell the wall clock time of the recording's first picture."""
        if self.on_origin is None:
            return
        # Arrivals are on the monotonic clock.
        origin = time.time() - (time.monotonic() - arrival)
        try:
            self.on_origin(origin)
        except Exception:
            logger.exception("Error handling the recording origin")

    async def _write(self, process: asyncio.subprocess.Process, queue: _Input) -> None:
        stdin = process.stdin
        assert stdin is not None  # noqa: S101
        try:
            while (data := await queue.get()) is not None:
                if queue.buffered:
                    queue.buffered -= 1
                else:
                    queue.live -= len(data)
                stdin.write(data)
                await stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            return
        finally:
            with contextlib.suppress(Exception):
                stdin.close()

    async def _read(self, process: asyncio.subprocess.Process, queue: _Input) -> None:
        stdout = process.stdout
        assert stdout is not None  # noqa: S101
        while chunk := await stdout.read(OUTPUT_CHUNK):
            # What a stopped transcoder still writes is its recording's last
            # fragment. It must not land in the recording after it.
            if self.on_data is not None and self._newest is queue:
                try:
                    self.on_data(chunk)
                except Exception as err:
                    logger.exception("Error handling the recording output")
                    if self._process is process:
                        self._finish(f"recording output failed: {err!r}")
                    return
        code = await process.wait()
        if self._process is not process:
            return
        if code != 0:
            # The last line usually says why; wait briefly for it.
            if self._stderr_done is not None:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(asyncio.shield(self._stderr_done), 1.0)
            reason = f": {self._stderr_tail[-1]}" if self._stderr_tail else ""
            self._finish(f"ffmpeg exited with {code}{reason}")
        elif self._truncated:
            self._finish("the transcoder fell behind, the recording was cut short")
        else:
            self._finish(None)

    def _finish(self, error: str | None) -> None:
        self.ring.listener = None
        self._process = None
        if self._queue is not None:
            self._queue.put_nowait(None)
            self._queue = None
        if self.on_ended is not None:
            self.on_ended(error)

    async def stop(self) -> None:
        """End the running recording; ``on_ended`` is not called.

        ``on_data`` still gets what the transcoder writes as it ends, unless
        another recording starts meanwhile.
        """
        process, self._process = self._process, None
        self.ring.listener = None
        if self._queue is not None:
            self._queue.put_nowait(None)
            self._queue = None
        tasks, self._tasks = self._tasks, []
        if process is not None and process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.terminate()
            try:
                await asyncio.wait_for(process.wait(), FFMPEG_STOP_TIMEOUT)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def close(self) -> None:
        """Stop recording and buffering."""
        if self._closed:
            if self._stops:
                # The source ended, its transcoder may not have yet.
                await asyncio.wait(self._stops)
            return
        self._closed = True
        await self.stop()
        self._source.detach(self.ring)

    def _source_closed(self, reason: str) -> None:
        if self._closed:
            return
        self._closed = True
        if self._process is not None:
            task = asyncio.get_running_loop().create_task(self.stop())
            self._stops.add(task)
            task.add_done_callback(self._stops.discard)
            if self.on_ended is not None:
                self.on_ended(f"media source ended: {reason}")
        if self.on_closed is not None:
            self.on_closed(reason)


class _Input(asyncio.Queue[bytes | None]):
    """What a transcoder has not read yet, up to a None."""

    def __init__(self) -> None:
        super().__init__()
        # The chunks of buffered media in it, ahead of the live media.
        self.buffered = 0
        # The bytes of live media in it.
        self.live = 0


async def _log_stderr(process: asyncio.subprocess.Process, tail: deque[str]) -> None:
    stream = process.stderr
    if stream is None:
        return
    lines = StderrLines()
    while chunk := await stream.read(4096):
        for line in lines.feed(chunk):
            _log_line(line, tail)
    for line in lines.end():
        _log_line(line, tail)


def _log_line(line: bytes, tail: deque[str]) -> None:
    text = redact_urls(line.decode(errors="replace").rstrip())
    if text:
        tail.append(text)
        logger.debug("Recording ffmpeg: %s", text)
