"""Tests for pyhap.media.clip_buffer: the fragments kept for a hub's clips."""

from __future__ import annotations

import asyncio
import logging
from types import ModuleType
from typing import Any

import pytest

from pyhap.media import clip_buffer, clip_recording, clip_upload
from pyhap.media.clip_buffer import Clip, ClipBuffer, ClipEnd, ClipFragment

from .clip_media import T0, catch_timers, seconds

pytestmark = pytest.mark.timeout(10)

INIT = b"init"


def filled(count: int, **options: Any) -> ClipBuffer:
    """A buffer with a running recording of ``count`` 2 s fragments."""
    options.setdefault("stop_grace", 0.05)
    buffer = ClipBuffer(**options)
    buffer.begin(INIT)
    for index in range(count):
        add(buffer, index)
    return buffer


def add(buffer: ClipBuffer, index: int, size: int = 10) -> ClipFragment:
    """Add the 2 s fragment number ``index``, from 0."""
    return buffer.add(T0 + seconds(2 * index), 2.0, bytes([index]) * size)


def at(value: float) -> int:
    """The NTP time ``value`` seconds into the recording."""
    return T0 + seconds(value)


async def read(clip: Clip) -> list[int]:
    """The numbers, from 1, of the fragments a clip delivers."""
    return [fragment.index async for fragment in clip]


async def settle() -> None:
    """Let the tasks run."""
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.mark.parametrize(
    ("module", "names"),
    [
        (clip_buffer, {"Clip", "ClipBuffer", "ClipEnd", "ClipFragment"}),
        (
            clip_recording,
            {
                "ClipBufferDelegate",
                "ClipRecordingMediaDelegate",
                "ClipRecordingProducer",
            },
        ),
        (clip_upload, {"ClipUploader"}),
    ],
)
def test_public_names(module: ModuleType, names: set[str]) -> None:
    """Verify the clip modules offer what an application uses and nothing else."""
    assert set(module.__all__) == names
    own = {
        name
        for name, value in vars(module).items()
        if not name.startswith("_")
        and getattr(value, "__module__", None) == module.__name__
    }
    assert own == names


def test_end_reasons() -> None:
    """Verify the reasons a reader of clips tells apart, and their texts."""
    assert {end.name: str(end) for end in ClipEnd} == {
        "STOPPED": "stopped",
        "RECORDING_ENDED": "the recording ended",
        "NEW_RECORDING": "a new recording began",
        "NO_RECORDING": "no recording",
        "OTHER_RECORDING": "its recording is gone",
        "TIMEOUT": "no fragment in time",
        "BEHIND": "the reader fell behind",
        "CLOSED": "closed",
    }


def test_fragment_times() -> None:
    """Verify a fragment ends its duration after its start."""
    fragment = ClipFragment(1, T0, 2.5, b"x")
    assert fragment.end == T0 + seconds(2.5)
    assert fragment.activity is None


@pytest.mark.parametrize(
    "options",
    [
        {"max_seconds": 0},
        {"max_bytes": 0},
        {"fragment_timeout": 0},
        {"stop_grace": -1},
        {"tolerance": -1},
    ],
)
def test_invalid_limits(options: dict[str, Any]) -> None:
    """Verify limits that keep nothing are refused."""
    with pytest.raises(ValueError, match="clip buffer"):
        ClipBuffer(**options)


def test_recording_state() -> None:
    """Verify the buffer follows a recording and keeps it after its end."""
    buffer = ClipBuffer()
    assert buffer.init is None
    assert not buffer.recording
    with pytest.raises(RuntimeError, match="No recording"):
        add(buffer, 0)
    buffer.begin(INIT)
    assert buffer.recording
    first = add(buffer, 0)
    second = add(buffer, 1)
    assert (first.index, second.index) == (1, 2)
    assert buffer.fragments == (first, second)
    buffer.end()
    buffer.end()
    assert not buffer.recording
    assert (buffer.init, buffer.fragments) == (INIT, (first, second))
    # The next recording replaces it and counts from 1 again.
    buffer.begin(b"next")
    assert (buffer.init, buffer.fragments) == (b"next", ())
    assert add(buffer, 0).index == 1


def test_expire_drops_an_ended_recording() -> None:
    """Verify expiring drops the fragments only once the recording ended."""
    buffer = filled(2)
    buffer.expire()
    assert len(buffer.fragments) == 2
    buffer.end()
    buffer.expire()
    assert (buffer.init, buffer.fragments) == (None, ())


def test_overflow_by_bytes() -> None:
    """Verify the oldest fragments go when the bytes run over."""
    buffer = filled(0, max_bytes=25)
    for index in range(4):
        add(buffer, index)
    assert [fragment.index for fragment in buffer.fragments] == [3, 4]
    # One fragment larger than the limit is still kept, alone.
    add(buffer, 4, size=100)
    assert [fragment.index for fragment in buffer.fragments] == [5]


def test_overflow_by_duration() -> None:
    """Verify the buffer keeps the newest seconds of a recording."""
    buffer = filled(6, max_seconds=5)
    # The newest ends at 12 s; kept is what ends within 5 s of that.
    assert [fragment.index for fragment in buffer.fragments] == [4, 5, 6]


def test_verdicts_are_kept_per_fragment() -> None:
    """Verify a verdict lands on the fragment its time names."""
    buffer = filled(3)
    # A hub adds up the fragment lengths itself: a little off the edge.
    assert buffer.judge(at(2.0) - seconds(0.01), 1) is buffer.fragments[1]
    assert buffer.judge(at(4.1), 2) is buffer.fragments[2]
    assert [fragment.activity for fragment in buffer.fragments] == [None, 1, 2]
    assert buffer.judge(at(-3.0), 1) is None
    assert buffer.judge(at(6.5), 1) is None
    # A later verdict replaces the first.
    buffer.judge(at(2.0), 2)
    assert buffer.fragments[1].activity == 2


async def test_verdict_between_a_long_and_a_short_fragment() -> None:
    """Verify every time of a recording falls into one of its fragments."""
    buffer = ClipBuffer()
    buffer.begin(INIT)
    buffer.add(at(0.0), 4.0, b"a")
    # As short as after a picture a live viewer asked for.
    buffer.add(at(4.0), 0.3, b"b")
    buffer.add(at(4.3), 4.0, b"c")
    expected = {
        3.74: 1,
        3.76: 2,
        3.8: 2,
        3.84: 2,
        3.86: 2,
        4.0: 2,
        4.14: 2,
        4.16: 3,
        4.2: 3,
    }
    for time, index in expected.items():
        fragment = buffer.judge(at(time), 1)
        assert fragment is not None, time
        assert fragment.index == index, time
        # A clip starts with the fragment a verdict of that time lands on.
        clip = buffer.clip(at(time))
        clip.stop(None)
        assert (await read(clip))[0] == index, time
    # No gap anywhere from the first edge to the last.
    found = [
        buffer.judge(time, 1) for time in range(at(-0.25), at(8.05), seconds(0.01))
    ]
    indexes = [fragment.index for fragment in found if fragment is not None]
    assert len(indexes) == len(found)
    assert indexes == sorted(indexes)


async def test_stop_after_a_fragment() -> None:
    """Verify a clip runs to the fragment that ends at the stop."""
    buffer = filled(2)
    clip = buffer.clip(at(2.0))
    assert clip.init == INIT
    assert buffer.clips == (clip,)
    reading = asyncio.ensure_future(read(clip))
    await settle()
    # The newest fragment is held back: the stop may lie before it.
    assert not reading.done()
    add(buffer, 2)
    add(buffer, 3)
    await settle()
    clip.stop(at(6.0) + seconds(0.01))
    assert await reading == [2, 3]
    assert (clip.reason, clip.stop_time) == ("stopped", at(6.0) + seconds(0.01))
    assert clip.stopped
    assert clip.ended
    assert buffer.clips == ()


async def test_stop_releases_the_held_fragment() -> None:
    """Verify a stop at the end of the held fragment delivers it at once."""
    buffer = filled(2)
    clip = buffer.clip(at(0.0))
    reading = asyncio.ensure_future(read(clip))
    await settle()
    clip.stop(at(4.0))
    assert await reading == [1, 2]
    assert clip.reason == "stopped"


async def test_stop_ahead_of_the_recording() -> None:
    """Verify a clip with a known stop holds nothing back and waits for it."""
    buffer = filled(1)
    clip = buffer.clip(at(0.0))
    clip.stop(at(6.0))
    reading = asyncio.ensure_future(read(clip))
    await settle()
    add(buffer, 1)
    await settle()
    assert not reading.done()
    add(buffer, 2)
    assert await reading == [1, 2, 3]
    # Fragments after the stop are not the clip's.
    add(buffer, 3)
    assert buffer.clips == ()


async def test_stop_after_the_recording_ended() -> None:
    """Verify a stop that arrives after the recording's end closes the clip."""
    buffer = filled(3, stop_grace=5.0)
    clip = buffer.clip(at(2.5))
    reading = asyncio.ensure_future(read(clip))
    buffer.end()
    await settle()
    # The last fragment waits for the stop that names it.
    assert not reading.done()
    clip.stop(at(6.0))
    assert await reading == [2, 3]
    assert clip.reason == "stopped"


async def test_stop_without_a_time_after_the_recording_ended() -> None:
    """Verify a late stop without a time releases the fragment held back."""
    buffer = filled(2, stop_grace=5.0)
    clip = buffer.clip(at(0.0))
    reading = asyncio.ensure_future(read(clip))
    buffer.end()
    await settle()
    assert not reading.done()
    clip.stop(None)
    assert await reading == [1, 2]
    assert clip.reason == "stopped"


async def test_stop_before_the_held_fragment() -> None:
    """Verify a late stop leaves out the fragment held back."""
    buffer = filled(3, stop_grace=5.0)
    clip = buffer.clip(at(0.0))
    reading = asyncio.ensure_future(read(clip))
    buffer.end()
    await settle()
    clip.stop(at(4.0))
    assert await reading == [1, 2]


async def test_stop_more_than_a_fragment_late(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify a stop behind fragments that are out is reported, not undone."""
    buffer = filled(0)
    clip = buffer.clip(at(0.0))
    reading = asyncio.ensure_future(read(clip))
    for index in range(6):
        add(buffer, index)
        await settle()
    with caplog.at_level(logging.WARNING, logger=clip_buffer.__name__):
        clip.stop(at(4.0))
    # The fragments from 4 s to 10 s went out before the stop was known.
    assert "fragments up to 6.0 s after its stop time were already" in caplog.text
    assert await reading == [1, 2, 3, 4, 5]
    assert clip.reason == "stopped"


@pytest.mark.parametrize("stop", [4.0, 3.9, 4.2, 5.0, 6.0, 9.0, None])
async def test_stop_in_time_is_not_reported(
    stop: float | None, caplog: pytest.LogCaptureFixture
) -> None:
    """Verify a stop at or after the newest fragment delivered says nothing."""
    buffer = filled(0)
    clip = buffer.clip(at(0.0))
    reading = asyncio.ensure_future(read(clip))
    for index in range(3):
        add(buffer, index)
        await settle()
    # Two fragments are out, the third is held back.
    with caplog.at_level(logging.WARNING, logger=clip_buffer.__name__):
        clip.stop(None if stop is None else at(stop))
        buffer.end()
        delivered = await reading
    assert delivered == ([1, 2] if stop in (4.0, 3.9, 4.2) else [1, 2, 3])
    assert caplog.text == ""


async def test_stop_before_the_first_fragment_is_not_reported(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify the fragment that holds the start is the clip's for any stop."""
    buffer = filled(0)
    clip = buffer.clip(at(0.5))
    reading = asyncio.ensure_future(read(clip))
    add(buffer, 0)
    add(buffer, 1)
    await settle()
    with caplog.at_level(logging.WARNING, logger=clip_buffer.__name__):
        clip.stop(at(0.6))
    assert await reading == [1]
    assert caplog.text == ""


async def test_stop_after_the_clip_ended_with_its_recording(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify a stop that misses the grace is reported once and changes nothing."""
    buffer = filled(3, stop_grace=0.0)
    clip = buffer.clip(at(0.0))
    buffer.end()
    assert await read(clip) == [1, 2, 3]
    assert clip.reason == "the recording ended"
    with caplog.at_level(logging.WARNING, logger=clip_buffer.__name__):
        clip.stop(at(4.0))
        clip.stop(at(4.0))
    assert caplog.text.count("fragments up to 2.0 s after its stop time") == 1
    assert (clip.reason, clip.stopped) == ("the recording ended", False)


@pytest.mark.parametrize("grace", [0.05, 0.0])
async def test_recording_ends_without_a_stop(grace: float) -> None:
    """Verify a clip ends with its recording when no stop comes."""
    buffer = filled(2, stop_grace=grace)
    clip = buffer.clip(at(0.0))
    buffer.end()
    assert await read(clip) == [1, 2]
    assert clip.reason == "the recording ended"
    assert not clip.stopped


@pytest.mark.parametrize("reading_first", [True, False])
async def test_stop_without_a_time(reading_first: bool) -> None:
    """Verify a stop without a time ends the clip with what it has got."""
    buffer = filled(2)
    clip = buffer.clip(at(0.0))
    reading = asyncio.ensure_future(read(clip))
    if reading_first:
        await settle()
    clip.stop(None)
    assert buffer.clips == ()
    # Only the first stop counts, and nothing more is taken.
    clip.stop(at(2.0))
    add(buffer, 2)
    assert await reading == [1, 2]
    assert (clip.reason, clip.stop_time) == ("stopped", None)


async def test_two_clips_in_one_recording() -> None:
    """Verify clips run side by side and one after the other."""
    buffer = filled(2)
    first = buffer.clip(at(0.0))
    second = buffer.clip(at(2.0))
    readers = [asyncio.ensure_future(read(clip)) for clip in (first, second)]
    add(buffer, 2)
    first.stop(at(4.0))
    add(buffer, 3)
    await settle()
    assert await readers[0] == [1, 2]
    assert not readers[1].done()
    # A third clip starts where the first ended, while the second runs.
    third = buffer.clip(at(4.0))
    assert set(buffer.clips) == {second, third}
    add(buffer, 4)
    second.stop(at(8.0))
    third.stop(at(10.0))
    assert await readers[1] == [2, 3, 4]
    assert await read(third) == [3, 4, 5]
    assert buffer.clips == ()


async def test_start_older_than_the_buffer(caplog: pytest.LogCaptureFixture) -> None:
    """Verify a start the buffer no longer holds begins at its oldest fragment."""
    buffer = filled(6, max_seconds=5)
    with caplog.at_level(logging.INFO, logger=clip_buffer.__name__):
        clip = buffer.clip(at(1.0))
    assert "5.0 s older than the buffer" in caplog.text
    # The start lies in this recording: not taken for one that is gone.
    assert "before the recording" not in caplog.text
    clip.stop(at(12.0))
    assert await read(clip) == [4, 5, 6]


@pytest.mark.parametrize(
    ("start", "first"),
    [
        (3.0, 2),
        # On an edge, give or take a rounding error, it is the later one.
        (2.0, 2),
        (1.99, 2),
        (2.01, 2),
        (1.5, 1),
        (3.9, 3),
    ],
)
async def test_start_inside_a_fragment(
    start: float, first: int, caplog: pytest.LogCaptureFixture
) -> None:
    """Verify a clip starts with the whole fragment that holds its start."""
    buffer = filled(3)
    with caplog.at_level(logging.INFO, logger=clip_buffer.__name__):
        clip = buffer.clip(at(start))
    assert "older" not in caplog.text
    clip.stop(at(6.0))
    assert await read(clip) == list(range(first, 4))


async def test_start_without_a_time() -> None:
    """Verify a clip without a start begins at the newest fragment."""
    buffer = filled(3)
    clip = buffer.clip(None)
    add(buffer, 3)
    clip.stop(at(8.0))
    assert await read(clip) == [3, 4]


async def test_start_ahead_of_the_recording() -> None:
    """Verify a clip waits for the fragment its start names."""
    buffer = filled(2)
    clip = buffer.clip(at(6.0))
    reading = asyncio.ensure_future(read(clip))
    add(buffer, 2)
    add(buffer, 3)
    add(buffer, 4)
    clip.stop(at(10.0))
    assert await reading == [4, 5]


async def test_short_clip_keeps_its_first_fragment() -> None:
    """Verify the fragment that holds the start is delivered for any later stop."""
    buffer = filled(2)
    clip = buffer.clip(at(0.5))
    clip.stop(at(0.6))
    assert await read(clip) == [1]
    # A stop before the clip's first fragment leaves nothing.
    empty = buffer.clip(at(2.5))
    empty.stop(at(1.0))
    assert await read(empty) == []
    assert empty.reason == "stopped"


async def test_short_last_fragment() -> None:
    """Verify a last fragment shorter than the tolerance still counts."""
    buffer = filled(2)
    buffer.add(at(4.0), 0.1, b"tail")
    clip = buffer.clip(at(2.0))
    clip.stop(at(4.1))
    assert await read(clip) == [2, 3]
    assert buffer.judge(at(4.02), 1) is buffer.fragments[2]


async def test_clip_without_a_recording() -> None:
    """Verify a clip is empty when the buffer holds no recording."""
    buffer = ClipBuffer()
    clip = buffer.clip(T0)
    assert clip.ended
    assert clip.reason == "no recording"
    assert await read(clip) == []
    assert buffer.clips == ()
    expired = filled(2)
    expired.end()
    expired.expire()
    assert await read(expired.clip(at(0.0))) == []


async def test_clip_of_an_ended_recording() -> None:
    """Verify a clip started after the recording ended gets what is held."""
    buffer = filled(3)
    buffer.end()
    clip = buffer.clip(at(2.0))
    clip.stop(at(6.0))
    assert await read(clip) == [2, 3]
    late = buffer.clip(at(4.0))
    assert await read(late) == [3]
    assert late.reason == "the recording ended"


def next_recording(buffer: ClipBuffer, count: int = 1) -> None:
    """End the recording and begin one that starts 11 s after the first did."""
    buffer.end()
    buffer.begin(b"next")
    for index in range(count):
        buffer.add(at(11.0 + 2 * index), 2.0, b"next")


@pytest.mark.parametrize("running", [True, False])
async def test_start_of_the_recording_before(
    running: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """Verify a late start for the recording before gets none of the next one."""
    buffer = filled(3)
    next_recording(buffer)
    if not running:
        buffer.end()
    with caplog.at_level(logging.INFO, logger=clip_buffer.__name__):
        clip = buffer.clip(at(2.0))
    assert "9.0 s before the recording began" in caplog.text
    assert (clip.reason, clip.init) == ("its recording is gone", b"")
    assert buffer.clips == ()
    if running:
        buffer.add(at(13.0), 2.0, b"next")
    clip.stop(at(6.0))
    assert await read(clip) == []
    assert clip.reason == "its recording is gone"


async def test_start_before_the_first_fragment_of_the_next_recording() -> None:
    """Verify a late start is told apart once the next recording has a fragment."""
    buffer = filled(3)
    next_recording(buffer, count=0)
    late = buffer.clip(at(2.0))
    ahead = buffer.clip(at(13.0))
    reading = asyncio.ensure_future(read(late))
    await settle()
    assert not reading.done()
    buffer.add(at(11.0), 2.0, b"next")
    assert await reading == []
    assert late.reason == "its recording is gone"
    # A clip of the new recording is not touched.
    assert buffer.clips == (ahead,)
    buffer.add(at(13.0), 2.0, b"next")
    ahead.stop(at(15.0))
    assert await read(ahead) == [2]


async def test_start_just_before_the_recording(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify a start a rounding error before the recording is the recording's."""
    buffer = filled(3)
    with caplog.at_level(logging.INFO, logger=clip_buffer.__name__):
        clip = buffer.clip(at(-0.2))
    assert "before the recording" not in caplog.text
    clip.stop(at(4.0))
    assert await read(clip) == [1, 2]


async def test_new_recording_ends_the_clips_of_the_old() -> None:
    """Verify a clip never crosses into the next recording."""
    buffer = filled(2)
    clip = buffer.clip(at(0.0))
    reading = asyncio.ensure_future(read(clip))
    await settle()
    buffer.begin(b"next")
    add(buffer, 0)
    assert await reading == [1, 2]
    assert clip.reason == "a new recording began"
    assert clip.init == INIT
    assert buffer.clips == ()


async def test_no_fragment_in_time() -> None:
    """Verify a clip ends when its recording stalls."""
    buffer = filled(2, fragment_timeout=0.05)
    clip = buffer.clip(at(0.0))
    assert await read(clip) == [1, 2]
    assert clip.reason == "no fragment in time"
    assert buffer.clips == ()


def test_recording_that_ends_outside_a_loop() -> None:
    """Verify a clip nobody can read yet waits for no reader."""
    buffer = filled(2)
    clip = buffer.clip(at(0.0))
    buffer.end()
    assert clip._unread is None
    assert not clip.ended


async def test_clip_nobody_reads_is_bounded() -> None:
    """Verify an unread clip stops taking fragments at the byte limit."""
    buffer = filled(0, max_bytes=35)
    clip = buffer.clip(None)
    for index in range(3):
        add(buffer, index)
    assert not clip.ended
    add(buffer, 3)
    assert clip.reason == "the reader fell behind"
    assert buffer.clips == ()
    assert await read(clip) == []


async def test_clip_cut_from_a_full_buffer_has_room() -> None:
    """Verify the fragments a clip is cut with do not count as its backlog."""
    buffer = filled(10, max_bytes=100)
    clip = buffer.clip(at(0.0))
    reading = asyncio.ensure_future(read(clip))
    # The next fragments arrive before the reader takes its first step.
    for index in range(10, 20):
        add(buffer, index)
    assert not clip.ended
    clip.stop(at(40.0))
    assert await reading == list(range(1, 21))
    # Beyond that the clip is bounded as any other.
    unread = buffer.clip(at(20.0))
    for index in range(20, 30):
        add(buffer, index)
    assert not unread.ended
    add(buffer, 30)
    assert unread.reason == "the reader fell behind"


async def test_bound_counts_what_arrived_after_the_cut() -> None:
    """Verify reading the fragments of the cut frees no room for later ones."""
    buffer = filled(3, max_bytes=30)
    clip = buffer.clip(at(0.0))
    fragments = aiter(clip)
    for index in range(3, 6):
        add(buffer, index)
    assert [(await anext(fragments)).index for _ in range(3)] == [1, 2, 3]
    # The reader holds the fourth back, the next three fill the bound.
    add(buffer, 6)
    assert not clip.ended
    add(buffer, 7)
    assert clip.reason == "the reader fell behind"
    await fragments.aclose()


@pytest.mark.parametrize("how", ["end", "begin", "stop", "cut"])
async def test_clip_nobody_reads_is_dropped(
    how: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Verify a clip without a reader ends a while after its last fragment."""
    timers = catch_timers(monkeypatch)
    buffer = filled(2, fragment_timeout=7.0)
    if how == "cut":
        buffer.end()
    clip = buffer.clip(at(0.0))
    if how == "end":
        buffer.end()
    elif how == "begin":
        buffer.begin(b"next")
    elif how == "stop":
        clip.stop(None)
    assert [timer.delay for timer in timers] == [7.0]
    assert not clip.ended
    with caplog.at_level(logging.WARNING, logger=clip_buffer.__name__):
        assert timers[0].fire()
    assert "nobody read for 7.0 s" in caplog.text
    assert clip.reason == "the reader fell behind"
    assert await read(clip) == []
    # The buffer has let go of it.
    buffer.close()
    assert clip.reason == "the reader fell behind"


async def test_clip_that_is_read_is_not_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify a reader that comes in time gets the clip, however long it takes."""
    timers = catch_timers(monkeypatch)
    buffer = filled(2, stop_grace=0.0)
    clip = buffer.clip(at(0.0))
    buffer.end()
    fragments = aiter(clip)
    assert not timers[0].fire()
    assert [item.index async for item in fragments] == [1, 2]
    assert clip.reason == "the recording ended"
    # A clip that is read when its recording ends waits for nobody.
    buffer = filled(2, stop_grace=0.0)
    clip = buffer.clip(at(0.0))
    reading = asyncio.ensure_future(read(clip))
    await settle()
    buffer.end()
    assert len(timers) == 1
    assert await reading == [1, 2]


async def test_closing_an_unread_clip_cancels_its_timer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify a clip that is closed leaves no timer behind."""
    timers = catch_timers(monkeypatch)
    buffer = filled(2)
    clip = buffer.clip(at(0.0))
    buffer.end()
    assert not timers[0].cancelled
    clip.close()
    assert timers[0].cancelled
    assert clip.reason == "closed"


async def test_reader_that_gives_up() -> None:
    """Verify closing the iteration early ends the clip."""
    buffer = filled(3)
    clip = buffer.clip(at(0.0))
    fragments = aiter(clip)
    assert (await anext(fragments)).index == 1
    await fragments.aclose()
    assert clip.reason == "closed"
    assert buffer.clips == ()
    with pytest.raises(RuntimeError, match="iterated once"):
        aiter(clip)


async def test_close_ends_a_waiting_reader() -> None:
    """Verify closing a clip or the buffer ends the iteration at once."""
    buffer = filled(2, stop_grace=5.0)
    clip = buffer.clip(at(0.0))
    reading = asyncio.ensure_future(read(clip))
    await settle()
    clip.close()
    clip.close(ClipEnd.TIMEOUT)
    clip.stop(at(4.0))
    assert await reading == [1]
    assert clip.reason == "closed"
    # Closing the buffer ends the recording, its clips and the fragments.
    other = buffer.clip(at(0.0))
    waiting = asyncio.ensure_future(read(other))
    await settle()
    buffer.close()
    assert await waiting == [1]
    assert other.reason == "closed"
    assert (buffer.init, buffer.fragments, buffer.recording) == (None, (), False)


async def test_close_ends_the_clips_of_an_ended_recording() -> None:
    """Verify closing the buffer ends clips whose recording has ended before."""
    buffer = filled(3, stop_grace=5.0)
    waiting = buffer.clip(at(0.0))
    unread = buffer.clip(at(2.0))
    reading = asyncio.ensure_future(read(waiting))
    buffer.end()
    await settle()
    # One waits for its stop, the other for a reader: neither gets more.
    assert not reading.done()
    assert buffer.clips == ()
    buffer.close()
    assert await reading == [1, 2]
    assert (waiting.reason, unread.reason) == ("closed", "closed")
    assert await read(unread) == []


async def test_clip_of_the_recording_before_keeps_what_it_got() -> None:
    """Verify the next recording's fragments do not end a clip still being read."""
    buffer = filled(3)
    clip = buffer.clip(at(0.0))
    next_recording(buffer, count=2)
    assert await read(clip) == [1, 2, 3]
    assert clip.reason == "the recording ended"


async def test_close_during_the_stop_grace() -> None:
    """Verify closing a clip that waits for its stop does not deliver more."""
    buffer = filled(2, stop_grace=5.0)
    clip = buffer.clip(at(0.0))
    reading = asyncio.ensure_future(read(clip))
    buffer.end()
    await settle()
    assert not reading.done()
    clip.close()
    assert await reading == [1]
    assert clip.reason == "closed"
