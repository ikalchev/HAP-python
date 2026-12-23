"""Clip recordings: dated H.265 fragments for the hub and for the clip buffer."""

from __future__ import annotations

import asyncio
import calendar
from collections.abc import Callable
import logging
import time
from types import SimpleNamespace
from typing import Any, cast

import pytest

from pyhap.camera_buffer import (
    BufferActivity,
    BufferActivityType,
    BufferDelegate,
    BufferStopAction,
    BufferUpload,
    UploadCredentials,
)
from pyhap.hds_recording import RecordingPacket
from pyhap.media import (
    _cmaf as cmaf,
    clip_buffer,
    clip_recording,
    mpegts,
    recording,
)
from pyhap.media._cmaf import CmafError
from pyhap.media.clip_buffer import Clip, ClipBuffer
from pyhap.media.clip_recording import (
    ClipBufferDelegate,
    ClipRecordingMediaDelegate,
    _FragmentDater,
)
from pyhap.media.pool import ChannelPull, SourcePool
from pyhap.media.recording_delegate import (
    MAX_PENDING_OUTPUT,
    RecordingError,
    RecordingMediaDelegate,
)

from .clip_media import (
    FAKE_TRANSCODER,
    INIT,
    NTP_SECOND,
    T0,
    TIMESCALE,
    catch_timers,
    fragment,
    seconds,
)
from .media_hap import GOP_FRAMES
from .media_peer import KEYFRAME, wait_until
from .test_media_recording import FFMPEG, has_ffmpeg, selected
from .test_media_recording_delegate import (
    MEDIUM,
    Provider,
    pool,  # noqa: F401 - fixture
)

pytestmark = pytest.mark.timeout(30)

INFO = cmaf.parse_init(INIT)
ORIGIN = cmaf.unix_time(T0)


def reader_of(*segments: bytes) -> asyncio.StreamReader:
    """A finished transcoder output."""
    reader = asyncio.StreamReader()
    reader.feed_data(b"".join(segments))
    reader.feed_eof()
    return reader


def upload(
    session: bytes = b"\x01" * 8, number: int = 7, start: int | None = T0
) -> BufferUpload:
    """A clip a hub started."""
    return BufferUpload(session, number, start, cast(UploadCredentials, None))


async def fragments_of(clip: Clip) -> list[bytes]:
    """What a clip delivers."""
    return [item.data async for item in clip]


# --- Dating ------------------------------------------------------------------


def test_dater_counts_from_the_origin() -> None:
    """Verify fragments are dated by the origin and their decode time."""
    asked: list[int] = []

    def origin() -> float:
        asked.append(1)
        return ORIGIN

    dater = _FragmentDater(INFO, origin, clock=lambda: 0.0)
    # ffmpeg starts the video a little after zero when the sound is first.
    plain = [fragment(205), fragment(205 + TIMESCALE, 2 * TIMESCALE), fragment(30925)]
    dated = [dater.date(item) for item in plain]
    assert [item.start - T0 for item in dated] == [0, seconds(1.0), seconds(3.0)]
    assert [item.duration for item in dated] == [1.0, 2.0, 1.0]
    # Asked once: later fragments follow the first, not the clock.
    assert asked == [1]
    for item, source, ticks in zip(dated, plain, (205, 10445, 30925), strict=True):
        assert item.data == cmaf.prft_box(item.start, ticks) + source
        read = cmaf.parse_fragment(item.data, INFO)
        assert (read.ntp, read.decode_ticks) == (item.start, ticks)
        assert read.duration == item.duration


def test_dater_keeps_the_resolution_of_the_timescale() -> None:
    """Verify times are exact to the tick, without drift over a recording."""
    dater = _FragmentDater(INFO, lambda: ORIGIN)
    dater.date(fragment(0, 341))
    late = dater.date(fragment(3600 * TIMESCALE + 341))
    assert late.start == T0 + 3600 * NTP_SECOND + 341 * NTP_SECOND // TIMESCALE


def test_dater_dates_buffered_media_in_the_past() -> None:
    """Verify a recording that starts with its buffer is dated when that arrived."""
    now = ORIGIN + 4.0
    dater = _FragmentDater(INFO, lambda: now - 4.0, clock=lambda: now)
    dated = [dater.date(fragment(index * TIMESCALE)) for index in range(6)]
    starts = [cmaf.unix_time(item.start) for item in dated]
    assert starts == [ORIGIN + index for index in range(6)]
    # Four seconds were buffered: those fragments begin before now.
    assert [start < now for start in starts] == [True] * 4 + [False] * 2


def test_dater_without_an_origin(caplog: pytest.LogCaptureFixture) -> None:
    """Verify a recording without an origin is dated by its first fragment's end."""
    dater = _FragmentDater(INFO, lambda: None, clock=lambda: ORIGIN + 2.0)
    with caplog.at_level(logging.DEBUG, logger=clip_recording.__name__):
        first = dater.date(fragment(0, 2 * TIMESCALE))
        second = dater.date(fragment(2 * TIMESCALE))
    assert (first.start, second.start) == (T0, T0 + seconds(2.0))
    assert caplog.text.count("without an origin") == 1


def test_dater_without_decode_times() -> None:
    """Verify fragments without a tfdt box follow one another."""
    dater = _FragmentDater(INFO, lambda: ORIGIN)
    dated = [dater.date(fragment(None, 2 * TIMESCALE)) for _ in range(3)]
    assert [item.start - T0 for item in dated] == [0, seconds(2.0), seconds(4.0)]
    assert [cmaf.parse_fragment(item.data, INFO).ntp for item in dated] == [
        item.start for item in dated
    ]
    assert dated[2].data[24:32] == (4 * TIMESCALE).to_bytes(8, "big")


def test_dater_counts_across_the_end_of_the_ntp_era() -> None:
    """Verify fragments are dated past 2036-02-07, where the timestamp wraps."""
    era_end = calendar.timegm((2036, 2, 7, 6, 28, 16))
    dater = _FragmentDater(INFO, lambda: era_end - 1.0)
    dated = [dater.date(fragment(index * TIMESCALE)) for index in range(3)]
    assert [item.start for item in dated] == [(1 << 64) - NTP_SECOND, 0, NTP_SECOND]
    assert [cmaf.unix_time(item.start) for item in dated] == [
        era_end - 1.0,
        era_end,
        era_end + 1.0,
    ]
    assert [cmaf.parse_fragment(item.data, INFO).ntp for item in dated] == [
        item.start for item in dated
    ]


def test_dater_refuses_a_fragment_without_video() -> None:
    """Verify a fragment of the audio track alone is not dated."""
    dater = _FragmentDater(INFO, lambda: ORIGIN)
    with pytest.raises(CmafError, match="without video"):
        dater.date(fragment(0, track=2))
    # The recording's first video fragment still starts at the origin.
    assert dater.date(fragment(0)).start == T0


# --- The delegate's packets ---------------------------------------------------


def delegate_of(**options: Any) -> ClipRecordingMediaDelegate:
    """A delegate that is never armed."""
    return ClipRecordingMediaDelegate(
        cast(Any, type("NoProvider", (), {"ffmpeg": "ffmpeg"})()), MEDIUM, **options
    )


async def test_packets_carry_prft_and_fill_the_buffer() -> None:
    """Verify the hub and the buffer get the same dated fragments."""
    delegate = delegate_of()
    reader = reader_of(INIT, fragment(0), fragment(TIMESCALE), fragment(2 * TIMESCALE))
    packets = [p async for p in delegate._packets(reader, lambda: ORIGIN)]
    assert [(len(p.data) > 0, p.is_last) for p in packets] == [
        (True, False),
        (True, False),
        (True, False),
        (True, False),
        (False, True),
    ]
    assert packets[0].data == INIT == delegate.clip_buffer.init
    held = delegate.clip_buffer.fragments
    assert [item.data for item in held] == [p.data for p in packets[1:4]]
    assert [item.start for item in held] == [T0 + seconds(index) for index in range(3)]
    for packet in packets[1:4]:
        kinds = [packet.data[offset : offset + 4] for offset in (4, 36)]
        assert kinds == [b"prft", b"moof"]
        assert packet.data.endswith(b"mdat")
    # The recording has ended; its fragments stay for late commands.
    assert not delegate.clip_buffer.recording
    await delegate.close()


async def test_packets_after_the_end_of_the_ntp_era() -> None:
    """Verify a recording after 2036-02-07 loses no fragment."""
    origin = float(calendar.timegm((2036, 2, 7, 6, 28, 17)))
    delegate = delegate_of()
    reader = reader_of(INIT, fragment(0), fragment(TIMESCALE))
    packets = [p async for p in delegate._packets(reader, lambda: origin)]
    assert [(len(p.data) > 0, p.is_last) for p in packets] == [
        (True, False),
        (True, False),
        (True, False),
        (False, True),
    ]
    assert [cmaf.unix_time(item.start) for item in delegate.clip_buffer.fragments] == [
        origin,
        origin + 1.0,
    ]
    await delegate.close()


async def test_packets_replace_boxes_in_front_of_a_fragment() -> None:
    """Verify a prft box the transcoder wrote does not reach the hub."""
    delegate = delegate_of()
    foreign = cmaf.prft_box(cmaf.ntp_time(1.0), 0)
    reader = reader_of(INIT, foreign, fragment(0))
    packets = [p async for p in delegate._packets(reader, lambda: ORIGIN)]
    assert packets[1].data == cmaf.prft_box(T0, 0) + fragment(0)
    await delegate.close()


async def test_packets_drop_a_fragment_that_cannot_be_dated(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify a fragment without video is left out, the recording goes on."""
    delegate = delegate_of()
    reader = reader_of(INIT, fragment(0), fragment(0, track=2), fragment(TIMESCALE))
    with caplog.at_level(logging.WARNING, logger=clip_recording.__name__):
        packets = [p async for p in delegate._packets(reader, lambda: ORIGIN)]
    assert "cannot be dated" in caplog.text
    assert len(packets) == 4
    assert [item.index for item in delegate.clip_buffer.fragments] == [1, 2]
    await delegate.close()


async def test_no_packets_without_an_init_segment() -> None:
    """Verify an output that ends early begins no recording in the buffer."""
    delegate = delegate_of()
    assert [p async for p in delegate._packets(reader_of(), lambda: None)] == []
    assert delegate.clip_buffer.init is None
    with pytest.raises(CmafError):
        async for _packet in delegate._packets(
            reader_of(INIT[:28] + b"\x00\x00\x00\x08moov"), lambda: None
        ):
            pass
    assert delegate.clip_buffer.init is None


async def test_fragments_expire_after_the_retention(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify an ended recording is dropped by its own timer, not an older one."""
    timers = catch_timers(monkeypatch)
    delegate = delegate_of(retention=30.0)
    origin: Callable[[], float | None] = lambda: ORIGIN  # noqa: E731
    assert len([p async for p in delegate._packets(reader_of(INIT), origin)]) == 2
    assert [timer.delay for timer in timers] == [30.0]
    assert delegate.clip_buffer.init == INIT
    # The next recording begins and ends before the first is due to expire.
    second = reader_of(INIT, fragment(0))
    assert len([p async for p in delegate._packets(second, origin)]) == 3
    assert not delegate.clip_buffer.recording
    assert [timer.delay for timer in timers] == [30.0, 30.0]
    # The time of the first recording is up: the second one stays.
    timers[0].fire()
    assert len(delegate.clip_buffer.fragments) == 1
    # Its own time drops it.
    assert timers[1].fire()
    assert (delegate.clip_buffer.init, delegate.clip_buffer.fragments) == (None, ())


async def test_running_recording_does_not_expire(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify nothing is dropped while a recording runs."""
    timers = catch_timers(monkeypatch)
    delegate = delegate_of()
    live = asyncio.StreamReader()
    live.feed_data(INIT + fragment(0))
    stream = delegate._packets(live, lambda: ORIGIN)
    await anext(stream)
    await anext(stream)
    assert timers == []
    delegate.clip_buffer.expire()
    assert len(delegate.clip_buffer.fragments) == 1
    await stream.aclose()
    assert [timer.delay for timer in timers] == [clip_recording._CLIP_RETENTION]
    assert len(delegate.clip_buffer.fragments) == 1
    # Closing the delegate leaves no timer behind.
    await delegate.close()
    assert timers[0].cancelled


async def test_close_ends_the_clips() -> None:
    """Verify closing the delegate ends its clips and drops the fragments."""
    buffer = ClipBuffer()
    delegate = delegate_of(clip_buffer=buffer)
    assert delegate.clip_buffer is buffer
    live = asyncio.StreamReader()
    live.feed_data(INIT + fragment(0))
    stream = delegate._packets(live, lambda: ORIGIN)
    await anext(stream)
    await anext(stream)
    clip = buffer.clip(T0)
    await delegate.close()
    assert clip.reason == "closed"
    assert buffer.init is None
    # What the transcoder still wrote goes to the hub, not into the buffer.
    live.feed_data(fragment(TIMESCALE))
    live.feed_eof()
    assert [p.is_last async for p in stream] == [False, True]
    assert buffer.fragments == ()


async def test_buffer_closed_by_the_application_leaves_the_recording(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify the hub gets the rest of a recording whose buffer was closed."""
    timers = catch_timers(monkeypatch)
    delegate = delegate_of()
    live = asyncio.StreamReader()
    live.feed_data(INIT + fragment(0))
    stream = delegate._packets(live, lambda: ORIGIN)
    await anext(stream)
    await anext(stream)
    delegate.clip_buffer.close()
    live.feed_data(fragment(TIMESCALE))
    live.feed_eof()
    assert [p.is_last async for p in stream] == [False, True]
    assert delegate.clip_buffer.fragments == ()
    # Nothing is held, so nothing has to expire.
    assert timers == []
    await delegate.close()


async def test_recording_that_is_still_read_leaves_the_next_alone() -> None:
    """Verify what an old recording still writes does not reach the next one."""
    delegate = delegate_of()
    old = asyncio.StreamReader()
    old.feed_data(INIT + fragment(0))
    first = delegate._packets(old, lambda: ORIGIN)
    await anext(first)
    await anext(first)
    new = asyncio.StreamReader()
    new.feed_data(INIT + fragment(0))
    second = delegate._packets(new, lambda: ORIGIN + 100.0)
    await anext(second)
    await anext(second)
    held = delegate.clip_buffer.fragments
    assert [item.start for item in held] == [T0 + seconds(100.0)]
    # The hub still gets the rest of the old recording, the buffer does not.
    old.feed_data(fragment(TIMESCALE))
    late = await anext(first)
    assert cmaf.parse_fragment(late.data, INFO).ntp == T0 + seconds(1.0)
    assert delegate.clip_buffer.fragments == held
    # Its end is not the end of the recording that runs.
    await first.aclose()
    assert delegate.clip_buffer.recording
    assert delegate._expiry is None
    new.feed_data(fragment(TIMESCALE))
    await anext(second)
    assert len(delegate.clip_buffer.fragments) == 2
    await second.aclose()
    assert not delegate.clip_buffer.recording
    await delegate.close()


def test_command_is_the_passthrough() -> None:
    """Verify the delegate records the channel's video as it is."""
    delegate = delegate_of(ffmpeg="/opt/ffmpeg")
    command = delegate._command(selected(), True, False)
    joined = " ".join(command)
    assert command[0] == "/opt/ffmpeg"
    assert "-c:v copy -tag:v hvc1" in joined
    assert "anullsrc" in joined
    assert "anullsrc" not in " ".join(delegate._command(selected(), True, True))


# --- What a recording may hold ------------------------------------------------


class BurstRecorder:
    """A recorder whose transcoder writes its whole output at once."""

    closed = False

    def __init__(self, output: bytes) -> None:
        self.output = output
        self.recording = False
        self.on_data: Callable[[bytes], None] | None = None
        self.on_ended: Callable[[str | None], None] | None = None
        self.on_closed: Callable[[str], None] | None = None
        self.on_origin: Callable[[float], None] | None = None

    async def start(self, _command: list[str], _prebuffer: float) -> None:
        self.recording = True
        assert self.on_data is not None
        assert self.on_ended is not None
        self.on_data(self.output)
        self.on_ended(None)

    async def stop(self) -> None:
        self.recording = False

    async def close(self) -> None:
        self.closed = True


class BurstProvider:
    """Leases a channel whose recorder is a :class:`BurstRecorder`."""

    ffmpeg = "ffmpeg"
    channel = "burst"
    source = type("NoAudio", (), {"has_audio": False})()

    def __init__(self, output: bytes) -> None:
        self.recorder = BurstRecorder(output)

    async def lease_channel(self, _tier: Any, /) -> Any:
        return self

    async def activate(self) -> None:
        return None

    async def open_recorder(self, **_options: Any) -> BurstRecorder:
        return self.recorder

    async def release(self) -> None:
        return None


async def test_fragment_larger_than_a_transcoded_recording_holds() -> None:
    """Verify a fragment and a burst beyond the classic limit are recorded."""
    large = fragment(0, payload=bytes(MAX_PENDING_OUTPUT + 1))
    burst = [fragment((index + 1) * TIMESCALE, payload=bytes(100)) for index in (0, 1)]
    output = INIT + large + b"".join(burst)
    delegate = ClipRecordingMediaDelegate(cast(Any, BurstProvider(output)), MEDIUM)
    packets = [p async for p in delegate.record(selected(), audio=False)]
    assert [len(p.data) for p in packets] == [
        len(INIT),
        len(cmaf.prft_box(T0, 0)) + len(large),
        *(len(cmaf.prft_box(T0, 0)) + len(item) for item in burst),
        0,
    ]
    assert packets[-1].is_last
    assert len(delegate.clip_buffer.fragments) == 3
    await delegate.close()
    # A transcoded recording is paced by its encoder and keeps its limit.
    classic = RecordingMediaDelegate(cast(Any, BurstProvider(output)), MEDIUM)
    with pytest.raises(RecordingError, match="reads the recording too slowly"):
        async for _packet in classic.record(selected(), audio=False):
            pass
    await classic.close()


async def test_recording_nobody_reads_is_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify unread output beyond the delegate's limit ends the recording."""
    monkeypatch.setattr(clip_recording, "_MAX_PENDING_CLIP_OUTPUT", 2 << 20)
    output = INIT + fragment(0, payload=bytes(3 << 20))
    delegate = ClipRecordingMediaDelegate(cast(Any, BurstProvider(output)), MEDIUM)
    with pytest.raises(RecordingError) as error:
        async for _packet in delegate.record(selected(), audio=False):
            pass
    # It says what happened, not that the hub is slow.
    assert str(error.value) == (
        "more than 2 MiB of the recording wait for the hub to read them"
    )
    await delegate.close()


class StallingRecorder(BurstRecorder):
    """A recorder whose transcoder writes its output and then stalls."""

    async def start(self, _command: list[str], _prebuffer: float) -> None:
        self.recording = True
        assert self.on_data is not None
        self.on_data(self.output)


class StallingProvider(BurstProvider):
    """Leases a channel whose recorder is a :class:`StallingRecorder`."""

    def __init__(self, output: bytes) -> None:
        self.recorder = StallingRecorder(output)


async def test_recording_without_a_fragment_in_time_ends_its_clip() -> None:
    """Verify a recording whose first fragment is late fails and ends its clip."""
    delegate = ClipRecordingMediaDelegate(
        cast(Any, StallingProvider(INIT)), MEDIUM, first_video_timeout=0.2
    )
    assert delegate.first_video_timeout == 0.2
    stream = delegate.record(selected(), audio=False)
    assert (await anext(stream)).data == INIT
    assert delegate.clip_buffer.recording
    with pytest.raises(RecordingError, match=r"No video to record within 0\.2 s"):
        await anext(stream)
    assert not delegate.recording
    assert not delegate.clip_buffer.recording
    assert delegate._expiry is not None
    await delegate.close()


def test_first_video_timeout_must_be_positive() -> None:
    """Verify the clip delegate refuses a bound that is not positive."""
    with pytest.raises(ValueError, match="first_video_timeout must be positive"):
        ClipRecordingMediaDelegate(
            cast(Any, BurstProvider(INIT)), MEDIUM, first_video_timeout=0
        )


# --- Through a channel, in process and in the worker --------------------------


@pytest.fixture
def fake_passthrough(monkeypatch: pytest.MonkeyPatch) -> list[float | None]:
    """Run the fake transcoder; collect the origins the recordings are dated by."""
    origins: list[float | None] = []

    class Dater(_FragmentDater):
        def __init__(self, init: cmaf.InitInfo, origin: Any) -> None:
            def spy() -> float | None:
                origins.append(origin())
                return origins[-1]

            super().__init__(init, spy)

    monkeypatch.setattr(
        clip_recording, "passthrough_ffmpeg_args", lambda *_a, **_k: FAKE_TRANSCODER
    )
    monkeypatch.setattr(clip_recording, "_FragmentDater", Dater)
    return origins


@pytest.fixture
def wall_clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[float], float]:
    """Tie the recorder's wall clock to the monotonic one, a fixed time ahead.

    Returns the monotonic time of a wall clock time. Holds for a recorder in
    this process; one in the worker keeps the clocks of its own process.
    """
    ahead = ORIGIN
    clock = SimpleNamespace(
        monotonic=time.monotonic, time=lambda: time.monotonic() + ahead
    )
    monkeypatch.setattr(recording, "time", clock)
    return lambda wall: wall - ahead


async def test_recording_is_dated_from_its_buffer(
    pool: SourcePool,  # noqa: F811
    fake_passthrough: list[float | None],
    wall_clock: Callable[[float], float],
) -> None:
    """Verify the origin of a buffered recording reaches the delegate."""
    provider = Provider(pool)
    delegate = ClipRecordingMediaDelegate(provider, MEDIUM, prebuffer_ms=1000)
    await delegate.arm()
    await wait_until(lambda: provider.pulls["medium"].frames > 6 * GOP_FRAMES)
    packets: list[RecordingPacket] = []
    asked = time.monotonic()
    stream = delegate.record(selected(), audio=True)
    async for packet in stream:
        packets.append(packet)
        if len(packets) == 3:
            break
    assert delegate.recording
    assert delegate.clip_buffer.recording
    init, first, second = packets
    assert init.data == INIT
    info = cmaf.parse_fragment(first.data, INFO)
    assert first.data[4:8] == b"prft"
    assert mpegts.START_CODE + KEYFRAME[0] in first.data
    origin = fake_passthrough[0]
    assert origin is not None
    assert info.ntp == cmaf.ntp_time(origin)
    if pool.worker is None:
        # The first picture was buffered: it arrived before the hub asked.
        assert wall_clock(origin) < asked
    assert cmaf.parse_fragment(second.data, INFO).ntp == info.ntp + NTP_SECOND
    assert [item.data for item in delegate.clip_buffer.fragments[:2]] == [
        first.data,
        second.data,
    ]
    await stream.aclose()
    assert not delegate.recording
    assert not delegate.clip_buffer.recording
    assert delegate.clip_buffer.fragments
    # The next recording is told its origin anew.
    again = delegate.record(selected(), audio=True)
    await anext(again)
    await anext(again)
    await again.aclose()
    assert len(fake_passthrough) == 2
    assert fake_passthrough[1] is not None
    await delegate.close()
    assert delegate.clip_buffer.init is None


async def test_recording_without_buffer_is_dated_live(
    pool: SourcePool,  # noqa: F811
    fake_passthrough: list[float | None],
    wall_clock: Callable[[float], float],
) -> None:
    """Verify a recording without a prebuffer is dated by its first live picture."""
    delegate = ClipRecordingMediaDelegate(Provider(pool), MEDIUM)
    asked = time.monotonic()
    stream = delegate.record(selected(), audio=False)
    await anext(stream)
    first = await anext(stream)
    origin = fake_passthrough[0]
    assert origin is not None
    assert cmaf.parse_fragment(first.data, INFO).ntp == cmaf.ntp_time(origin)
    if pool.worker is None:
        # Its first picture arrived after the hub asked.
        assert asked < wall_clock(origin) <= time.monotonic()
    await stream.aclose()
    await delegate.close()


async def test_disarm_ends_the_recording_in_the_buffer(
    pool: SourcePool,  # noqa: F811
    fake_passthrough: list[float | None],
) -> None:
    """Verify a recording that is cut also ends in the buffer."""
    delegate = ClipRecordingMediaDelegate(Provider(pool), MEDIUM)
    await delegate.arm()
    stream = delegate.record(selected(), audio=True)
    await anext(stream)
    await anext(stream)
    clip = delegate.clip_buffer.clip(None)
    await delegate.disarm()
    with pytest.raises(RecordingError, match="released"):
        async for _packet in stream:
            pass
    assert not delegate.clip_buffer.recording
    delegate.clip_buffer.stop_grace = 0.0
    assert await fragments_of(clip)
    assert clip.reason == "the recording ended"
    await delegate.close()


# --- The hub's commands -------------------------------------------------------


def recording_of(count: int) -> ClipBuffer:
    """A buffer with a running recording of ``count`` 2 s fragments."""
    buffer = ClipBuffer(stop_grace=0.05)
    buffer.begin(INIT)
    for index in range(count):
        buffer.add(T0 + seconds(2 * index), 2.0, bytes([index]))
    return buffer


async def test_commands_cut_a_clip() -> None:
    """Verify Start hands out a clip and Stop ends it."""
    buffer = recording_of(2)
    handed: list[tuple[BufferUpload, Clip]] = []
    delegate = ClipBufferDelegate(buffer, lambda *clip: handed.append(clip))
    commands: BufferDelegate = delegate
    started = upload(start=T0 + seconds(2.0))
    await commands.handle_upload_start(started)
    assert [item[0] for item in handed] == [started]
    clip = handed[0][1]
    assert clip.init == INIT
    assert delegate.clips == (clip,)
    reading = asyncio.ensure_future(fragments_of(clip))
    buffer.add(T0 + seconds(4.0), 2.0, b"\x02")
    buffer.end()
    started.stop = T0 + seconds(6.0)
    started.stop_action = BufferStopAction.FINALIZE
    await commands.handle_upload_stop(started)
    assert await reading == [b"\x01", b"\x02"]
    assert clip.reason == "stopped"
    assert delegate.clips == ()
    # A stop for a clip that ended changes nothing.
    await commands.handle_upload_stop(started)


async def test_late_stop_is_reported(caplog: pytest.LogCaptureFixture) -> None:
    """Verify a Stop behind fragments that went out leaves them and says so."""
    buffer = recording_of(1)
    handed: list[Clip] = []
    delegate = ClipBufferDelegate(buffer, lambda _upload, clip: handed.append(clip))
    command = upload()
    await delegate.handle_upload_start(command)
    reading = asyncio.ensure_future(fragments_of(handed[0]))
    for index in range(1, 5):
        buffer.add(T0 + seconds(2 * index), 2.0, bytes([index]))
        for _ in range(5):
            await asyncio.sleep(0)
    command.stop = T0 + seconds(4.0)
    with caplog.at_level(logging.WARNING, logger=clip_buffer.__name__):
        await delegate.handle_upload_stop(command)
    assert "fragments up to 4.0 s after its stop time" in caplog.text
    assert await reading == [b"\x00", b"\x01", b"\x02", b"\x03"]
    assert handed[0].reason == "stopped"


async def test_start_and_stop_in_one_command() -> None:
    """Verify a clip that comes with its stop needs no second command."""
    buffer = recording_of(3)
    handed: list[tuple[BufferUpload, Clip]] = []
    delegate = ClipBufferDelegate(buffer, lambda *clip: handed.append(clip))
    command = upload()
    command.stop = T0 + seconds(4.0)
    command.stop_action = BufferStopAction.FINALIZE
    command._stopped = True
    await delegate.handle_upload_start(command)
    clip = handed[0][1]
    assert clip.stop_time == T0 + seconds(4.0)
    assert await fragments_of(clip) == [b"\x00", b"\x01"]
    # A stop without a time and an action stops the clip as well.
    bare = upload(b"\x02" * 8)
    bare._stopped = True
    await delegate.handle_upload_start(bare)
    assert handed[1][1].stopped
    assert await fragments_of(handed[1][1]) == [b"\x00", b"\x01", b"\x02"]


async def test_clips_run_side_by_side() -> None:
    """Verify each session stops its own clip."""
    buffer = recording_of(3)
    handed: dict[bytes, Clip] = {}
    delegate = ClipBufferDelegate(
        buffer, lambda command, clip: handed.update({command.session_id: clip})
    )
    first, second = upload(b"a" * 8), upload(b"b" * 8, 8, T0 + seconds(2.0))
    await delegate.handle_upload_start(first)
    await delegate.handle_upload_start(second)
    assert set(delegate.clips) == set(handed.values())
    first.stop = T0 + seconds(2.0)
    await delegate.handle_upload_stop(first)
    assert handed[b"a" * 8].stopped
    assert not handed[b"b" * 8].stopped
    assert await fragments_of(handed[b"a" * 8]) == [b"\x00"]
    delegate.close()
    assert handed[b"b" * 8].reason == "closed"
    assert delegate.clips == ()


async def test_refused_clip_is_closed() -> None:
    """Verify a clip nobody takes is closed and the command fails."""
    buffer = recording_of(2)
    handed: list[Clip] = []

    def refuse(_upload: BufferUpload, clip: Clip) -> None:
        handed.append(clip)
        raise RuntimeError("no uploader")

    delegate = ClipBufferDelegate(buffer, refuse)
    with pytest.raises(RuntimeError, match="no uploader"):
        await delegate.handle_upload_start(upload())
    assert handed[0].reason == "closed"
    assert delegate.clips == ()
    assert buffer.clips == ()


async def test_clip_nobody_takes_does_not_stay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify a clip whose on_clip never reads it is dropped after its recording."""
    timers = catch_timers(monkeypatch)
    buffer = recording_of(3)
    delegate = ClipBufferDelegate(buffer, lambda _upload, _clip: None)
    await delegate.handle_upload_start(upload())
    (clip,) = delegate.clips
    buffer.end()
    buffer.expire()
    assert delegate.clips == (clip,)
    assert timers[0].fire()
    assert clip.reason == "the reader fell behind"
    assert delegate.clips == ()


async def test_clip_without_a_recording_is_handed_out_empty() -> None:
    """Verify a start without a recording gives a clip that has ended."""
    handed: list[Clip] = []
    delegate = ClipBufferDelegate(
        ClipBuffer(), lambda _upload, clip: handed.append(clip)
    )
    await delegate.handle_upload_start(upload())
    assert handed[0].reason == "no recording"
    assert delegate.clips == ()


async def test_late_start_for_the_recording_before_is_handed_out_empty() -> None:
    """Verify a start that names the recording before gets none of the next."""
    buffer = recording_of(3)
    buffer.end()
    buffer.begin(INIT)
    buffer.add(T0 + seconds(11.0), 2.0, b"next")
    handed: list[Clip] = []
    delegate = ClipBufferDelegate(buffer, lambda _upload, clip: handed.append(clip))
    await delegate.handle_upload_start(upload(start=T0 + seconds(2.0)))
    buffer.add(T0 + seconds(13.0), 2.0, b"next")
    assert handed[0].reason == "its recording is gone"
    assert await fragments_of(handed[0]) == []
    assert delegate.clips == ()


async def test_verdicts_reach_the_fragments(caplog: pytest.LogCaptureFixture) -> None:
    """Verify a verdict is noted on its fragment and changes no clip."""
    buffer = recording_of(2)
    delegate = ClipBufferDelegate(buffer, lambda *_clip: None)
    await delegate.handle_upload_start(upload())
    (clip,) = delegate.clips
    with caplog.at_level(logging.DEBUG, logger=clip_recording.__name__):
        await delegate.handle_activity(
            BufferActivity(T0, 2000, BufferActivityType.SHOULD_RECORD)
        )
        await delegate.handle_activity(BufferActivity(T0 + seconds(2.0), 2000, 9))
        await delegate.handle_activity(BufferActivity(T0 - seconds(60.0), 2000, 1))
    assert [item.activity for item in buffer.fragments] == [
        BufferActivityType.SHOULD_RECORD,
        9,
    ]
    assert "Fragment 1: the hub says record" in caplog.text
    assert "Fragment 2: the hub says do not record" in caplog.text
    assert "not held" in caplog.text
    assert not clip.stopped
    assert not clip.ended
    delegate.close()


# --- Real ffmpeg --------------------------------------------------------------


class LavfiPull:
    """Pulls a test pattern as H.265 and a tone as Opus with ffmpeg."""

    def __init__(self) -> None:
        self._process: asyncio.subprocess.Process | None = None

    async def start(self, rtp_input: tuple[str, int, int]) -> None:
        host, video_port, audio_port = rtp_input
        assert FFMPEG is not None
        self._process = await asyncio.create_subprocess_exec(
            *(FFMPEG, "-hide_banner", "-loglevel", "error", "-re"),
            *("-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25"),
            *("-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000"),
            *("-map", "0:v", "-c:v", "libx265", "-x265-params"),
            "keyint=25:min-keyint=25:bframes=0:log-level=error",
            *("-bsf:v", "dump_extra", "-f", "rtp", f"rtp://{host}:{video_port}"),
            *("-map", "1:a", "-c:a", "libopus", "-ac", "1", "-ar", "48000"),
            *("-f", "rtp", f"rtp://{host}:{audio_port}"),
        )

    async def stop(self) -> None:
        if self._process is not None:
            self._process.terminate()
            await self._process.wait()

    def keyframe_requested(self, age: float | None, gop: float | None) -> None:
        del age, gop


class LavfiProvider:
    """Leases the one real channel."""

    def __init__(self, pool: SourcePool) -> None:  # noqa: F811
        self.pool = pool
        self.ffmpeg = FFMPEG or "ffmpeg"

    async def lease_channel(self, tier: Any, /) -> Any:
        def make() -> ChannelPull:
            return LavfiPull()

        return await self.pool.lease("real", make, audio=True, name="real")


def boxes(data: bytes) -> list[tuple[bytes, bytes]]:
    """The top-level boxes of an MP4 as kind and content."""
    found: list[tuple[bytes, bytes]] = []
    offset = 0
    while offset < len(data):
        size = int.from_bytes(data[offset : offset + 4], "big")
        found.append((data[offset + 4 : offset + 8], data[offset + 8 : offset + size]))
        offset += size
    return found


def first_sample_flags(moof: bytes, track: int) -> int:
    """The flags of the first sample of a track's run, read from a moof body."""
    position = 0
    while position < len(moof):
        size = int.from_bytes(moof[position : position + 4], "big")
        if moof[position + 4 : position + 8] == b"traf":
            traf = dict(boxes(moof[position + 8 : position + size]))
            if int.from_bytes(traf[b"tfhd"][4:8], "big") == track:
                trun = traf[b"trun"]
                flags = int.from_bytes(trun[1:4], "big")
                assert flags & 0x4, "ffmpeg states the first sample's flags"
                offset = 8 + (4 if flags & 0x1 else 0)
                return int.from_bytes(trun[offset : offset + 4], "big")
        position += size
    raise AssertionError("no run of the track")


@pytest.mark.skipif(not has_ffmpeg(), reason="set HAP_PYTHON_FFMPEG_TESTS=1")
@pytest.mark.timeout(60)
async def test_real_passthrough_makes_dated_hevc_fragments() -> None:
    """Verify ffmpeg repackages real H.265 into dated fragments of one GOP each."""
    pool = SourcePool()  # noqa: F811
    delegate = ClipRecordingMediaDelegate(
        LavfiProvider(pool), MEDIUM, prebuffer_ms=3000
    )
    try:
        await delegate.arm()
        await wait_until(
            lambda: (
                delegate._recorder is not None
                and cast(Any, delegate._recorder).ring.buffered >= 3.0
            )
        )
        started = time.time()
        packets: list[tuple[float, RecordingPacket]] = []
        stream = delegate.record(selected(), audio=True)
        async for packet in stream:
            packets.append((time.time() - started, packet))
            if len(packets) == 6:
                break
        await stream.aclose()
        init = packets[0][1].data
        info = cmaf.parse_init(init)
        # H.265 under the sample entry hvc1 at the channel's size, sound as AAC-LC.
        assert info.video.codecs.startswith("hvc1.")
        assert b"hvc1" in init
        assert b"hev1" not in init
        assert (info.video.width, info.video.height) == (640, 360)
        assert info.codecs.endswith(",mp4a.40.2")
        fragments = [packet.data for _, packet in packets[1:]]
        read = [cmaf.parse_fragment(item, info) for item in fragments]
        for item, measured in zip(fragments, read, strict=True):
            # A prft box of the lib in front of each moof, then the mdat.
            (prft, stated), (moof, body), (mdat, _) = boxes(item)
            assert (prft, moof, mdat) == (b"prft", b"moof", b"mdat")
            assert stated[:8] == bytes.fromhex("0100001800000001")
            assert int.from_bytes(stated[16:24], "big") == measured.decode_ticks
            # Each fragment starts at an IRAP picture: a sync sample.
            assert not first_sample_flags(body, info.video.track_id) & 0x10000
            # One GOP of the channel, a second, whatever the hub selected.
            assert measured.duration == pytest.approx(1.0, abs=0.1)
        # The times are continuous: each fragment begins where the last ended.
        for before, after in zip(read, read[1:], strict=False):
            assert before.ntp is not None
            assert after.ntp is not None
            assert after.ntp > before.ntp
            gap = (after.ntp - before.ntp) / NTP_SECOND
            assert gap == pytest.approx(before.duration, abs=0.002)
        # The recording begins with the buffer: dated about 3 s before the start,
        # and those fragments arrive at once.
        assert read[0].wall_clock is not None
        assert 2.0 < started - read[0].wall_clock < 4.5
        assert packets[3][0] < 2.0
        assert [item.data for item in delegate.clip_buffer.fragments] == fragments
    finally:
        await delegate.close()
        await pool.close()
