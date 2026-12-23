"""Tests for the clips of a hub's sessions, without a camera around them.

Clips are named by their Clip ID here, and times are seconds after ``NTP``.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from pyhap.media._clip_upload import sessions
from pyhap.media._clip_upload.sessions import BufferUpload, HubSessions
from pyhap.media._clip_upload.tlv import UploadCommand, UploadCommandType

from .hub import NTP

# When the camera cuts a clip that started at 0.
CUT = 300
SECOND = 1 << 32
TOLERANCE = sessions._CUT_TOLERANCE / SECOND
CREDENTIALS: Any = object()


def ntp(seconds: float | None) -> int | None:
    return None if seconds is None else NTP + int(seconds * SECOND)


class Hub:
    """Gives commands and keeps what the camera did for them."""

    def __init__(self) -> None:
        self.sessions = HubSessions(self._begin, self._stop, asyncio.get_running_loop())
        self.clips: dict[int, BufferUpload] = {}
        self.started: list[int] = []
        # Where the upload was told to end, by Clip ID. Each only once.
        self.stops: dict[int, float | None] = {}

    def _begin(self, session_id: bytes, start: int | None) -> BufferUpload:
        self.started.append(len(self.clips) + 1)
        return self._add(BufferUpload(session_id, self.started[-1], start, CREDENTIALS))

    def _add(self, clip: BufferUpload) -> BufferUpload:
        self.clips[clip.number] = clip
        return clip

    def _stop(self, clip: BufferUpload) -> None:
        assert clip.number not in self.stops
        at = clip.stop
        self.stops[clip.number] = None if at is None else (at - NTP) / SECOND

    def start(self, name: str, at: float | None = 0, end: float | None = None) -> int:
        kind = (
            UploadCommandType.START if end is None else UploadCommandType.START_AND_STOP
        )
        command = UploadCommand(kind, name.encode(), ntp(at), ntp(end))
        number = self.sessions.start(command)
        if end is not None:
            self.sessions.stop(command)
        return number

    def stop(self, name: str, at: float | None = None) -> int:
        return self.sessions.stop(
            UploadCommand(UploadCommandType.STOP, name.encode(), None, ntp(at))
        )

    def cut(self, number: int, at: float = CUT) -> int:
        """The camera carries clip ``number`` on in a new one."""
        start = ntp(at)
        assert start is not None
        follow = len(self.clips) + 1
        self._add(self.sessions.carry_on(self.clips[number], follow, start))
        return follow


@pytest.fixture(name="hub")
async def hub_fixture(monkeypatch: pytest.MonkeyPatch) -> Hub:
    monkeypatch.setattr(sessions, "_JOIN_TIMEOUT", 0.02)
    return Hub()


@pytest.fixture(name="cut")
async def cut_fixture(hub: Hub) -> Hub:
    """Clip 1 of session "a", which the camera carried on in clip 2."""
    assert (hub.start("a"), hub.cut(1)) == (1, 2)
    assert (hub.clips[2].session_id, hub.clips[2].start) == (b"a", ntp(CUT))
    assert hub.clips[2].credentials is CREDENTIALS
    return hub


async def test_repeated_commands(hub: Hub) -> None:
    assert [hub.start(name) for name in ("a", "a", "b", "a")] == [1, 1, 2, 1]
    assert [hub.stop("a", 20), hub.stop("a", 20), hub.stop("a", 30)] == [1, 1, 1]
    # Also once the clip is complete.
    hub.clips[1].ended = True
    assert hub.start("a") == 1
    # Right at the start of a clip nobody cut.
    assert hub.stop("b", 0) == 2
    assert hub.stop("unknown", 20) == 0
    assert (hub.started, hub.stops) == ([1, 2], {1: 20, 2: 0})


async def test_stop_without_a_time(cut: Hub) -> None:
    """A Stop that names no time stops the clip once, no later one moves it."""
    assert [cut.stop("a"), cut.stop("a"), cut.stop("a", 320)] == [2, 2, 2]
    # A clip with a Stop is not joined.
    assert cut.start("b", CUT) == 3
    assert cut.stops == {2: None}


async def test_start_and_stop_in_one(hub: Hub) -> None:
    assert [hub.start("a", 0, 4), hub.start("a", 0, 4)] == [1, 1]
    # Also for a clip that runs.
    assert [hub.start("b"), hub.start("b", 0, 8)] == [2, 2]
    assert (hub.started, hub.stops) == ([1, 2], {1: 4, 2: 8})


async def test_start_after_a_failed_clip_begins_another(hub: Hub) -> None:
    assert [hub.start("a"), hub.start("b")] == [1, 2]
    hub.clips[1].ended = hub.clips[1].failed = True
    # A late Stop is still answered with the clip it was for.
    assert hub.stop("a") == 1
    assert [hub.start(name) for name in ("a", "a", "b")] == [3, 3, 2]
    assert hub.stops == {}


@pytest.mark.parametrize("off", [0, 0.125, -0.125])
async def test_hub_cut_joins_the_clip_the_camera_carried_on(
    cut: Hub, off: float
) -> None:
    # The Stop is for the part before the cut, which is complete.
    assert cut.stop("a", CUT + off) == 1
    assert [cut.start("b", CUT + off), cut.start("b", CUT + off)] == [2, 2]
    assert cut.clips[2].session_id == b"b"
    # Only the new session stops it, whatever comes late for the old one.
    late = [CUT - 10, CUT, CUT + 20, None]
    assert [cut.stop("a", at) for at in late] == [1] * 4
    await asyncio.sleep(0.04)
    assert (cut.started, cut.stops) == ([1], {})
    assert cut.stop("b", CUT + 20) == 2
    assert cut.stops == {2: CUT + 20}


@pytest.mark.parametrize("end", ["waits", "ended", "forgotten"])
async def test_stop_at_the_cut_without_a_start(cut: Hub, end: str) -> None:
    """A clip the hub ended just where the camera cut it does not go on."""
    assert cut.stop("a", CUT) == 1
    if end == "ended":
        cut.clips[2].ended = True
    elif end == "forgotten":
        cut.sessions.clear()
        # The same session for the next home is another one.
        assert [cut.start("a"), cut.cut(3)] == [3, 4]
    assert cut.stops == {}
    await asyncio.sleep(0.04)
    assert cut.stops == ({2: CUT} if end == "waits" else {})
    # A Start at the cut is a clip of its own from now on.
    assert cut.start("b", CUT) == (4 if end == "forgotten" else 3)


@pytest.mark.parametrize(
    ("at", "answer"), [(CUT + 10, 2), (CUT - 10, 1)], ids=["after", "before"]
)
async def test_stop_off_the_cut_ends_the_newest_part(
    cut: Hub, at: float, answer: int
) -> None:
    assert [cut.stop("a", at), cut.stop("a", at)] == [answer, answer]
    assert cut.stops == {2: at}
    # The hub starts another one, at the cut too.
    assert [cut.start("b", CUT), cut.start("c", at)] == [3, 4]


async def test_cut_takes_over_a_stop_written_before_it(hub: Hub) -> None:
    """A Stop past the clip's bound ends the clip that carries it on."""
    assert [hub.start("a"), hub.stop("a", CUT + 5), hub.cut(1)] == [1, 1, 2]
    assert hub.clips[2].stop == ntp(CUT + 5)
    assert [hub.stop("a", CUT + 5), hub.start("b", CUT)] == [2, 3]
    assert hub.stops == {1: CUT + 5}


async def test_cut_leaves_the_other_clips_alone(hub: Hub) -> None:
    assert [hub.start("a"), hub.start("b"), hub.cut(1)] == [1, 2, 3]
    assert hub.stop("b", CUT + 1) == 2
    assert hub.stops == {2: CUT + 1}


async def test_start_and_stop_joins_and_ends_the_clip(cut: Hub) -> None:
    assert cut.stop("a", CUT) == 1
    assert [cut.start("b", CUT, CUT + 1), cut.start("b", CUT, CUT + 1)] == [2, 2]
    assert (cut.started, cut.stops) == ([1], {2: CUT + 1})


async def test_clip_cut_twice(cut: Hub) -> None:
    """Each session answers for the parts from its own Start on."""
    assert [cut.start("b", CUT), cut.cut(2, 600)] == [2, 3]
    assert cut.clips[3].session_id == b"b"
    # The second hub cut: the Stop is for the part the Start joined.
    assert [cut.stop("b", 600), cut.start("c", 600), cut.stop("c", 601)] == [2, 3, 3]
    # A Stop for an earlier part is answered that part's Clip ID.
    assert [cut.stop("b", CUT), cut.stop("a", CUT)] == [2, 1]
    assert (cut.started, cut.stops) == ([1], {3: 601})


async def test_clip_cut_twice_by_the_camera_alone(cut: Hub) -> None:
    """Only the newest part is still open, for a Start and for a Stop."""
    assert [cut.start("b"), cut.cut(3), cut.cut(2, 600)] == [3, 4, 5]
    assert [cut.stop("a", CUT - 1), cut.stop("b", 599)] == [1, 4]
    assert cut.stops == {5: CUT - 1, 4: 599}
    assert [cut.start("c"), cut.cut(6), cut.cut(7, 600)] == [6, 7, 8]
    assert [cut.start("d", CUT), cut.start("e", 600)] == [9, 8]


@pytest.mark.parametrize(
    ("at", "joins"),
    [
        (CUT + TOLERANCE, True),
        (CUT - TOLERANCE, True),
        (None, True),
        (CUT + TOLERANCE + 1e-6, False),
        (CUT - 10, False),
        (CUT + 300, False),
    ],
)
async def test_only_a_start_at_the_cut_joins(
    cut: Hub, at: float | None, joins: bool
) -> None:
    """Joined later, a clip would hold everything since the cut."""
    assert cut.start("b", at) == (2 if joins else 3)
    # The camera's clip stays open for the hub's cut.
    assert cut.start("c", CUT) == (3 if joins else 2)
    assert cut.stops == {}


@pytest.mark.parametrize("failed", [True, False])
async def test_ended_clip_is_not_joined(cut: Hub, failed: bool) -> None:
    cut.clips[2].ended, cut.clips[2].failed = True, failed
    assert cut.start("b", CUT) == 3


async def test_sessions_are_bounded(hub: Hub) -> None:
    """The oldest sessions are forgotten, but none whose clip runs."""
    names = [str(number) for number in range(sessions._MAX_SESSIONS + 3)]
    for name in names:
        number = hub.start(name)
        hub.clips[number].ended = name != "0"
    known = [name for name in names if hub.stop(name)]
    assert known == [names[0], *names[4:]]
