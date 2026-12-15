"""The fragments of a recording, kept until the hub says what to upload.

Developer Preview: HomeKit Secure Video 17.99 is a preview, so this API is
experimental and may change.

A camera that uploads its clips itself still sends each recording to a home
hub over the HomeKit Data Stream. The hub analyses the fragments and answers
with verdicts and upload commands that name fragments by time: a clip starts
at one time and stops at another. The commands come late, a start names a
fragment the hub got seconds ago and a stop can arrive after the recording
has ended. So the camera has to keep what it sent.

A :class:`ClipBuffer` holds the initialization segment and the last fragments
of the recording that runs or ran last. :meth:`ClipBuffer.clip` gives a
:class:`Clip`, an asynchronous iterator over the whole fragments from a start
time on, until :meth:`Clip.stop` says where the clip ends::

    clips = ClipBuffer()
    clips.begin(init)                    # a recording begins
    clips.add(start, duration, data)     # each of its fragments
    clip = clips.clip(upload.start)      # the hub started a clip
    async for fragment in clip:          # clip.init, then whole fragments
        ...
    clip.stop(upload.stop)               # the hub stopped it
    clips.end()                          # the recording ended

This is logic only, it does no I/O.

The times are 64-bit NTP timestamps on the clock of the recording: the time
its first fragment states plus the media time since. That is how home hubs
on tvOS 27 were seen to count, whatever the later fragments state. What the
hub's commands mean follows the HAP-NodeJS write-up of the protocol
(``guides/HKSV3Protocol.md``) and the same observation.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncGenerator
import contextlib
from dataclasses import dataclass
import logging

logger = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_MAX_BYTES",
    "DEFAULT_MAX_SECONDS",
    "ENDED_BEHIND",
    "ENDED_CLOSED",
    "ENDED_NEW_RECORDING",
    "ENDED_NO_RECORDING",
    "ENDED_OTHER_RECORDING",
    "ENDED_RECORDING",
    "ENDED_STOPPED",
    "ENDED_TIMEOUT",
    "FRAGMENT_TIMEOUT",
    "NTP_SECOND",
    "STOP_GRACE",
    "TOLERANCE",
    "Clip",
    "ClipBuffer",
    "ClipFragment",
]

# One second of a 64-bit NTP timestamp.
NTP_SECOND = 1 << 32
# The fragments a buffer keeps: this many seconds and bytes of a recording.
DEFAULT_MAX_SECONDS = 120.0
DEFAULT_MAX_BYTES = 128 * 1024 * 1024
# A clip ends when its recording delivers no fragment for this long.
FRAGMENT_TIMEOUT = 20.0
# How long a clip waits for the hub's stop once its recording has ended.
STOP_GRACE = 2.0
# A time this close to a fragment's edge counts as the edge. A hub adds up
# the fragment lengths itself, so its times are off by a rounding error.
TOLERANCE = 0.25

# Why a clip ended, the values of Clip.reason. After the first three the clip
# has delivered what there was of the footage the hub asked for.
# The hub stopped the clip.
ENDED_STOPPED = "stopped"
# Its recording ended and no stop came within the stop grace.
ENDED_RECORDING = "the recording ended"
# The next recording began before a stop came.
ENDED_NEW_RECORDING = "a new recording began"
# The buffer held no recording when the clip was cut: the clip is empty.
ENDED_NO_RECORDING = "no recording"
# The clip's start lies before the recording held began: the clip is empty.
ENDED_OTHER_RECORDING = "its recording is gone"
# The recording ran on but delivered no fragment within the fragment timeout.
ENDED_TIMEOUT = "no fragment in time"
# The clip held more unread fragments than it may, or nobody read it.
ENDED_BEHIND = "the reader fell behind"
# The clip, its iteration or the buffer was closed.
ENDED_CLOSED = "closed"


@dataclass
class ClipFragment:
    """One fragment of a recording.

    :ivar index: Its place in the recording, from 1.
    :ivar start: The 64-bit NTP timestamp it begins at.
    :ivar duration: The length of its video in seconds.
    :ivar data: The fragment as the hub got it.
    :ivar activity: The hub's verdict on it, the value of its Buffer
        Activity Command, ``None`` until the hub gave one.
    """

    index: int
    start: int
    duration: float
    data: bytes
    activity: int | None = None

    @property
    def end(self) -> int:
        """The 64-bit NTP timestamp it ends at."""
        return self.start + round(self.duration * NTP_SECOND)


def _edge(fragment: ClipFragment, tolerance: float) -> int:
    """``tolerance`` seconds as NTP time, at most half the fragment."""
    return min(round(tolerance * NTP_SECOND), (fragment.end - fragment.start) // 2)


class _Wake:
    """Wakes a clip's reader after :meth:`Clip.stop`."""


class _End:
    """Ends a clip's input."""

    def __init__(self, reason: str) -> None:
        self.reason = reason


_WAKE = _Wake()


class Clip:
    """One clip of a recording: its whole fragments, in order.

    Iterate it once with ``async for``. The first fragment is the one that
    holds the start time, the last the one that ends at the stop time. The
    newest fragment is held back until the next one arrives or the stop
    time is known, because a stop names a time the recording may have
    passed already. The iteration ends when the stop time is reached, when
    the recording ends, when a new recording begins or when no fragment
    arrives in time; :attr:`reason` says which. When the recording ends
    before the stop is known, the clip waits the buffer's ``stop_grace``
    for it, then ends with the fragment it held back. A clip that is not
    read to its end is ended with :meth:`close`.

    A clip keeps the fragments it has not delivered. A clip nobody reads
    ends as one whose reader fell behind: when it holds more than the
    buffer's ``max_bytes`` on top of the fragments it was cut with, or the
    buffer's ``fragment_timeout`` after no more fragments come to it. That
    bounds one clip, see :class:`ClipBuffer` for all of them.

    :ivar start: The 64-bit NTP timestamp the clip starts at, ``None`` to
        start with the newest fragment.
    """

    def __init__(self, buffer: ClipBuffer, start: int | None, init: bytes) -> None:
        """Use :meth:`ClipBuffer.clip`."""
        self.start = start
        self._buffer = buffer
        self._init = init
        self._stop: int | None = None
        self._stopped = False
        self._stop_event = asyncio.Event()
        self._queue: deque[ClipFragment | _Wake | _End] = deque()
        self._ready = asyncio.Event()
        self._pending_bytes = 0
        # Fragments queued that the buffer held when the clip was cut.
        self._cut_with = 0
        self._first_seen = False
        self._input_closed = False
        self._reason: str | None = None
        self._iterating = False
        self._unread: asyncio.TimerHandle | None = None
        # The newest fragment delivered while no stop was known, unless it
        # is the clip's first.
        self._passed: ClipFragment | None = None

    @property
    def init(self) -> bytes:
        """The initialization segment of the clip's recording."""
        return self._init

    @property
    def stop_time(self) -> int | None:
        """The 64-bit NTP timestamp the clip stops at, ``None`` if not known."""
        return self._stop

    @property
    def stopped(self) -> bool:
        """Whether the hub stopped the clip."""
        return self._stopped

    @property
    def reason(self) -> str | None:
        """Why the clip ended, ``None`` while it runs.

        One of the ``ENDED_`` constants of this module. After
        ``ENDED_STOPPED``, ``ENDED_RECORDING`` and ``ENDED_NEW_RECORDING``
        the clip has delivered what there was of the footage the hub asked
        for. After any other it was cut short or is empty.
        """
        return self._reason

    @property
    def ended(self) -> bool:
        """Whether the clip delivers no more fragments."""
        return self._reason is not None

    def stop(self, stop: int | None) -> None:
        """End the clip at ``stop``, a 64-bit NTP timestamp.

        A fragment that begins at or after that time is not part of the
        clip. Without a time the clip ends with the fragments it has got.
        Only the first stop counts.

        A fragment is delivered once the next one has arrived, so a stop
        that comes later than that cannot take it back: the clip then
        holds footage after its stop time, and a warning says how much.

        :param stop: The time the hub's command gives.
        """
        if self._stopped:
            return
        if stop is not None:
            self._warn_if_late(stop)
        if self.ended:
            return
        self._stop = stop
        self._stopped = True
        self._stop_event.set()
        if stop is None:
            self._end_input(ENDED_STOPPED)
        else:
            self._put(_WAKE)

    def _warn_if_late(self, stop: int) -> None:
        """Say so when fragments that begin at ``stop`` or later are out."""
        passed, self._passed = self._passed, None
        if passed is None:
            return
        if passed.start < stop - _edge(passed, self._buffer.tolerance):
            return
        logger.warning(
            "The stop of a clip came late: fragments up to %.1f s after its "
            "stop time were already delivered",
            (passed.end - stop) / NTP_SECOND,
        )

    def close(self, reason: str = ENDED_CLOSED) -> None:
        """End the clip now, without the fragment it holds."""
        if self.ended:
            return
        self._finish(reason)
        self._ready.set()
        self._stop_event.set()

    def __aiter__(self) -> AsyncGenerator[ClipFragment, None]:
        if self._iterating:
            raise RuntimeError("A clip is iterated once")
        self._iterating = True
        self._cancel_unread()
        return self._fragments()

    # --- Input, from the buffer ------------------------------------------------

    def _offer(self, fragment: ClipFragment, *, cut: bool = False) -> None:
        """Take a fragment of the clip's recording, in order.

        ``cut`` says the buffer held it when the clip was cut. Such a
        fragment is no backlog of the reader, the bound counts from there.
        """
        if self._input_closed:
            return
        if not self._first_seen:
            edge = _edge(fragment, self._buffer.tolerance)
            if self.start is not None and fragment.end - edge <= self.start:
                # Ends before the clip starts.
                return
            self._first_seen = True
        if cut:
            self._cut_with += 1
        else:
            self._pending_bytes += len(fragment.data)
            if self._pending_bytes > self._buffer.max_bytes:
                # Nobody reads the clip, do not keep its recording for ever.
                self._finish(ENDED_BEHIND)
                self._ready.set()
                return
        self._put(fragment)

    def _end_input(self, reason: str) -> None:
        """No more fragments come."""
        if self._input_closed or self.ended:
            return
        self._input_closed = True
        self._put(_End(reason))
        if not self._iterating:
            self._await_reader()

    def _await_reader(self) -> None:
        """Give a reader the fragment timeout to come, then drop the clip."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # No loop, no reader: there is nothing to wait for.
            return
        self._unread = loop.call_later(self._buffer.fragment_timeout, self._abandon)

    def _abandon(self) -> None:
        self._unread = None
        logger.warning(
            "Dropping a clip nobody read for %.1f s after its last fragment",
            self._buffer.fragment_timeout,
        )
        self.close(ENDED_BEHIND)

    def _cancel_unread(self) -> None:
        unread, self._unread = self._unread, None
        if unread is not None:
            unread.cancel()

    def _put(self, item: ClipFragment | _Wake | _End) -> None:
        self._queue.append(item)
        self._ready.set()

    def _drop_pending(self) -> None:
        self._queue = deque(
            item for item in self._queue if not isinstance(item, ClipFragment)
        )
        self._pending_bytes = 0
        self._cut_with = 0

    # --- Output ----------------------------------------------------------------

    def _before_stop(self, fragment: ClipFragment, first: bool) -> bool:
        """Whether ``fragment`` begins before the clip stops."""
        if self._stop is None:
            return True
        # The fragment that holds the start is the clip's, however short the
        # clip is.
        edge = 0 if first else _edge(fragment, self._buffer.tolerance)
        return fragment.start < self._stop - edge

    def _reaches_stop(self, fragment: ClipFragment) -> bool:
        """Whether the clip stops where ``fragment`` ends."""
        if self._stop is None:
            return False
        return fragment.end >= self._stop - _edge(fragment, self._buffer.tolerance)

    def _pass(self, fragment: ClipFragment, first: bool) -> None:
        """Note a fragment that goes out before the stop is known."""
        if not self._stopped and not first:
            self._passed = fragment

    def _fragment_waits(self) -> bool:
        """Whether the next fragment is there to be asked itself."""
        return any(isinstance(item, ClipFragment) for item in self._queue)

    def _finish(self, reason: str) -> None:
        if self._reason is None:
            self._reason = reason
            self._input_closed = True
            self._cancel_unread()
            self._drop_pending()
            self._buffer._forget(self)

    async def _next(self) -> ClipFragment | _Wake | _End:
        """The next input, an end after the buffer's fragment timeout."""
        while not self._queue:
            if self.ended:
                return _End(self._reason or ENDED_CLOSED)
            self._ready.clear()
            try:
                async with asyncio.timeout(self._buffer.fragment_timeout):
                    await self._ready.wait()
            except TimeoutError:
                return _End(ENDED_TIMEOUT)
        item = self._queue.popleft()
        if isinstance(item, ClipFragment):
            if self._cut_with:
                self._cut_with -= 1
            else:
                self._pending_bytes -= len(item.data)
        return item

    async def _await_stop(self) -> None:
        """Give the hub's stop a moment once the recording has ended."""
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(self._buffer.stop_grace):
                await self._stop_event.wait()

    async def _fragments(self) -> AsyncGenerator[ClipFragment, None]:
        held: ClipFragment | None = None
        last: ClipFragment | None = None
        try:
            while not self.ended:
                if self._stopped:
                    # The stop is known, nothing has to be held back.
                    if held is not None:
                        if not self._before_stop(held, first=last is None):
                            break
                        last, held = held, None
                        yield last
                    if (
                        last is not None
                        and self._reaches_stop(last)
                        and not self._fragment_waits()
                    ):
                        break
                item = await self._next()
                if isinstance(item, _Wake):
                    continue
                if isinstance(item, _End):
                    if held is not None and item.reason == ENDED_RECORDING:
                        await self._await_stop()
                    if (
                        held is not None
                        and not self.ended
                        and self._before_stop(held, first=last is None)
                    ):
                        self._pass(held, first=last is None)
                        yield held
                    self._finish(ENDED_STOPPED if self._stopped else item.reason)
                    return
                if held is not None:
                    self._pass(held, first=last is None)
                    last = held
                    yield last
                held = item
            self._finish(ENDED_STOPPED)
        finally:
            # Also when the reader gives up early.
            self._finish(ENDED_CLOSED)


class ClipBuffer:
    """The last fragments of a recording and the clips cut from them.

    The recording side calls :meth:`begin` with the initialization segment,
    :meth:`add` for each fragment and :meth:`end`. The fragments stay after
    the end, a hub's commands can arrive then; the next :meth:`begin`
    replaces them and :meth:`expire` drops them. The buffer keeps the
    newest ``max_seconds`` and ``max_bytes`` of a recording, always its
    newest fragment.

    The limits bound the buffer and each clip, not the clips together. A
    clip holds the fragments its reader has not taken: those it was cut
    with and at most ``max_bytes`` more. Every clip that is still read adds
    to that, also the clips of recordings that have ended. Whoever takes
    the clips, e.g. the ``on_clip`` of a
    :class:`~pyhap.media.clip_recording.ClipBufferDelegate`, owns the
    total: it reads each clip or closes it, and decides how many it reads
    at once.

    :ivar max_seconds: Seconds of a recording the buffer keeps.
    :ivar max_bytes: Bytes of a recording the buffer keeps. Also what a clip
        nobody reads may hold, on top of the fragments it was cut with,
        before it ends.
    :ivar fragment_timeout: Seconds a clip waits for the next fragment, and
        for a reader once no more fragments come.
    :ivar stop_grace: Seconds a clip waits for its stop once its recording
        has ended, before it delivers the fragment it holds. 0 to not wait.
    :ivar tolerance: Seconds a time may be off a fragment's edge and still
        mean the edge.
    """

    def __init__(
        self,
        *,
        max_seconds: float = DEFAULT_MAX_SECONDS,
        max_bytes: int = DEFAULT_MAX_BYTES,
        fragment_timeout: float = FRAGMENT_TIMEOUT,
        stop_grace: float = STOP_GRACE,
        tolerance: float = TOLERANCE,
    ) -> None:
        if max_seconds <= 0 or max_bytes <= 0:
            raise ValueError("A clip buffer needs room for a fragment")
        if fragment_timeout <= 0 or stop_grace < 0 or tolerance < 0:
            raise ValueError("Invalid clip buffer timing")
        self.max_seconds = max_seconds
        self.max_bytes = max_bytes
        self.fragment_timeout = fragment_timeout
        self.stop_grace = stop_grace
        self.tolerance = tolerance
        self._init: bytes | None = None
        self._fragments: deque[ClipFragment] = deque()
        self._bytes = 0
        self._count = 0
        # Where the recording's first fragment began.
        self._origin: int | None = None
        self._recording = False
        # Every clip that has not ended, also those that get no more fragments.
        self._clips: set[Clip] = set()

    @property
    def init(self) -> bytes | None:
        """The initialization segment of the recording held, if any."""
        return self._init

    @property
    def recording(self) -> bool:
        """Whether a recording runs."""
        return self._recording

    @property
    def fragments(self) -> tuple[ClipFragment, ...]:
        """The fragments held, oldest first."""
        return tuple(self._fragments)

    @property
    def clips(self) -> tuple[Clip, ...]:
        """The clips that still get fragments."""
        return tuple(clip for clip in self._clips if not clip._input_closed)

    def begin(self, init: bytes) -> None:
        """A recording begins with the initialization segment ``init``.

        The fragments of the recording before are dropped and its clips
        end with what they have.
        """
        for clip in list(self._clips):
            clip._end_input(ENDED_NEW_RECORDING)
        self._init = bytes(init)
        self._fragments.clear()
        self._bytes = 0
        self._count = 0
        self._origin = None
        self._recording = True

    def add(self, start: int, duration: float, data: bytes) -> ClipFragment:
        """Keep the next fragment of the recording and hand it to its clips.

        :param start: The 64-bit NTP timestamp the fragment begins at.
        :param duration: The length of its video in seconds.
        :param data: The fragment.
        :raises RuntimeError: No recording runs.
        """
        if not self._recording:
            raise RuntimeError("No recording runs")
        self._count += 1
        fragment = ClipFragment(self._count, start, duration, bytes(data))
        self._fragments.append(fragment)
        self._bytes += len(fragment.data)
        self._trim()
        if self._origin is None:
            self._origin = start
            # A clip that waited for the recording's first fragment.
            for clip in self.clips:
                if self._other_recording(clip.start):
                    clip.close(ENDED_OTHER_RECORDING)
        for clip in list(self._clips):
            clip._offer(fragment)
        return fragment

    def end(self) -> None:
        """The recording ended. Its fragments stay for commands that come late."""
        if not self._recording:
            return
        self._recording = False
        for clip in list(self._clips):
            clip._end_input(ENDED_RECORDING)

    def expire(self) -> None:
        """Drop the fragments of a recording that has ended.

        Does nothing while a recording runs. Clips keep the fragments they
        got; a clip asked for afterwards is empty.
        """
        if not self._recording:
            self._init = None
            self._fragments.clear()
            self._bytes = 0
            self._origin = None

    def close(self) -> None:
        """End the recording and every clip now and drop the fragments.

        That includes the clips of a recording that has ended, which may
        still deliver what they hold or wait for their stop.
        """
        for clip in list(self._clips):
            clip.close()
        self._recording = False
        self.expire()

    def judge(self, start: int, activity: int) -> ClipFragment | None:
        """Note the hub's verdict on the fragment that holds ``start``.

        A verdict does not change what a clip holds, the upload commands do
        that. It is kept on the fragment for whoever wants to know.

        :param start: The 64-bit NTP timestamp of the hub's Buffer Activity
            Command.
        :param activity: Its activity value.
        :return: The fragment, ``None`` if the buffer does not hold it.
        """
        fragment = self._holding(start)
        if fragment is not None:
            fragment.activity = int(activity)
        return fragment

    def clip(self, start: int | None) -> Clip:
        """A clip of the newest recording from the fragment that holds ``start``.

        With a start older than the buffer the clip starts at the oldest
        fragment held; without a start, at the newest. Without a recording
        the clip is empty: a hub starts a clip of fragments it got. So is a
        clip whose start lies before the newest recording began: it names a
        recording that is gone, and gets none of the newest one.

        :param start: A 64-bit NTP timestamp.
        """
        if self._init is None:
            clip = Clip(self, start, b"")
            clip._finish(ENDED_NO_RECORDING)
            return clip
        if self._other_recording(start):
            clip = Clip(self, start, b"")
            clip._finish(ENDED_OTHER_RECORDING)
            return clip
        clip = Clip(self, start, self._init)
        self._clips.add(clip)
        fragments = list(self._fragments)
        if start is None:
            fragments = fragments[-1:]
        elif fragments and start < fragments[0].start - _edge(
            fragments[0], self.tolerance
        ):
            logger.info(
                "Clip start is %.1f s older than the buffer, starting at its "
                "oldest fragment",
                (fragments[0].start - start) / NTP_SECOND,
            )
        for fragment in fragments:
            clip._offer(fragment, cut=True)
        if not self._recording:
            clip._end_input(ENDED_RECORDING)
        return clip

    def _other_recording(self, start: int | None) -> bool:
        """Whether a clip start lies before the recording's first fragment."""
        if start is None or self._origin is None:
            return False
        early = (self._origin - start) / NTP_SECOND
        if early <= self.tolerance:
            return False
        logger.info(
            "Clip start is %.1f s before the recording began, its recording is gone",
            early,
        )
        return True

    def _holding(self, time: int) -> ClipFragment | None:
        """The fragment a time falls into, an edge counting for the later one."""
        before: int | None = None
        for fragment in self._fragments:
            edge = _edge(fragment, self.tolerance)
            # Both sides of a boundary use the edge of its earlier fragment,
            # so no time falls between a long fragment and a short one.
            first = fragment.start - (edge if before is None else before)
            if first <= time < fragment.end - edge:
                return fragment
            before = edge
        return None

    def _trim(self) -> None:
        while len(self._fragments) > 1 and (
            self._bytes > self.max_bytes
            or (self._fragments[-1].end - self._fragments[0].end) / NTP_SECOND
            > self.max_seconds
        ):
            self._bytes -= len(self._fragments.popleft().data)

    def _forget(self, clip: Clip) -> None:
        self._clips.discard(clip)
