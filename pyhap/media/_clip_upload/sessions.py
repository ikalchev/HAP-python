"""The clips a home hub starts and stops (internal).

A camera ends a clip that grows too long and uploads what follows as a new
clip. A hub cuts a long recording too: it writes Stop for the running clip
and, right after, Start under a new Session ID for the same instant. Each
session here is a list of parts, so the two cuts end up as one:

* A Stop after the camera's cut ends the newest part. One the hub wrote
  before the cut is the newest part's too.
* A Stop at the cut is the hub's own cut. It changes nothing, the part
  before is complete. The Start at the cut takes the newest part over into
  its own session. If none follows within a few seconds, the hub ended the
  clip there, and the newest part is stopped.
* A Stop before the cut says the clip ended before the camera cut it. It
  ends the newest part as well.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import asyncio
    from collections.abc import Callable

    from .credentials import UploadCredentials
    from .tlv import UploadCommand

# Sessions remembered to answer a repeated or late command.
_MAX_SESSIONS = 64
# A hub adds up the lengths of the fragments itself, so its times are off by
# a rounding error. A time this close to where the camera cut a clip, in
# 64-bit NTP time, counts as the cut: a quarter of a second.
_CUT_TOLERANCE = 1 << 30
# Seconds the Start of a hub's cut may come after its Stop. The HAP-NodeJS
# write-up of the protocol saw it 12 milliseconds later.
_JOIN_TIMEOUT = 5.0


@dataclass(eq=False)
class BufferUpload:
    """One clip a hub told the camera to upload, or a part of it.

    ``session_id`` is the hub's name for the clip, ``number`` the session
    number the camera uploads it under, which is also the Clip ID the hub
    is answered. ``start`` and, once the hub stopped the clip, ``stop`` are
    64-bit NTP timestamps on the clock of the recording: the clip is the run
    of whole fragments between them. ``credentials`` are the ones held when
    the clip started.
    """

    session_id: bytes
    number: int
    start: int | None
    credentials: UploadCredentials
    stop: int | None = None
    # A Stop can come without a time.
    stopped: bool = False
    # Its upload is over, as the uploader told the controller. After a failed
    # one a Start begins another clip.
    ended: bool = field(default=False, repr=False)
    failed: bool = field(default=False, repr=False)


class HubSessions:
    """The clips of the hub's sessions, by Session ID.

    :param begin: Starts the upload of a clip for a Start.
    :param stop: Tells an upload where its clip ends.
    :param loop: The loop the commands come in on.
    """

    def __init__(
        self,
        begin: Callable[[bytes, int | None], BufferUpload],
        stop: Callable[[BufferUpload], None],
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        self._begin = begin
        self._stop = stop
        self._loop = loop
        # The parts of each session. The newest one is last, the ones
        # before are complete.
        self._sessions: dict[bytes, list[BufferUpload]] = {}

    def clear(self) -> None:
        """Forget every session."""
        self._sessions.clear()

    def start(self, command: UploadCommand) -> int:
        """Start a clip and return its Clip ID.

        A repeated Start is answered the clip that runs already.
        """
        parts = self._sessions.get(command.session_id)
        if parts is None or parts[-1].failed:
            part = self._join(command.start)
            if part is None:
                part = self._begin(command.session_id, command.start)
            part.session_id = command.session_id
            parts = self._sessions[command.session_id] = [part]
            over = [key for key, known in self._sessions.items() if known[-1].ended]
            for session_id in over[: max(len(self._sessions) - _MAX_SESSIONS, 0)]:
                del self._sessions[session_id]
        return parts[-1].number

    def stop(self, command: UploadCommand) -> int:
        """Stop a clip and return its Clip ID, 0 for a clip not known."""
        parts = self._sessions.get(command.session_id)
        if parts is None:
            return 0
        part = newest = parts[-1]
        if (time := command.stop) is not None:
            # The answer is the part the time lies in.
            later = (part for part in reversed(parts[1:]) if _from_cut(part, time) > 0)
            part = next(later, parts[0])
        if part is not newest and time is not None and _from_cut(newest, time) == 0:
            self._loop.call_later(
                _JOIN_TIMEOUT, self._stop_unless_joined, parts, command
            )
        else:
            self._end(newest, command)
        return part.number

    def carry_on(self, upload: BufferUpload, number: int, start: int) -> BufferUpload:
        """Add a part to the session of ``upload``, which the camera cut.

        :param upload: The newest part. It is complete.
        :param number: The session number of the new part.
        :param start: The 64-bit NTP timestamp the new part begins at.
        """
        upload.ended = True
        part = BufferUpload(
            upload.session_id,
            number,
            start,
            upload.credentials,
            stop=upload.stop,
            stopped=upload.stopped,
        )
        self._sessions[upload.session_id].append(part)
        return part

    def _join(self, start: int | None) -> BufferUpload | None:
        """Take over the part the camera carried on that a Start is for.

        Only the Start of the hub's own cut. One for a later time is another
        clip: joined, it would get what came since the cut.
        """
        found = [
            parts
            for parts in self._sessions.values()
            if len(parts) > 1
            and not (parts[-1].stopped or parts[-1].ended)
            and (start is None or _from_cut(parts[-1], start) == 0)
        ]
        return max(found, key=lambda parts: parts[-1].number).pop() if found else None

    def _stop_unless_joined(
        self, parts: list[BufferUpload], command: UploadCommand
    ) -> None:
        """Stop the part the camera carried on if the hub has let go of it.

        The recording's event ended just at the cut then, and nothing else
        would stop the clip before the recording ends.
        """
        if len(parts) > 1 and self._sessions.get(command.session_id) is parts:
            self._end(parts[-1], command)

    def _end(self, upload: BufferUpload, command: UploadCommand) -> None:
        """Stop ``upload`` as ``command`` says. A repeated Stop changes nothing."""
        if not (upload.stopped or upload.ended):
            upload.stop, upload.stopped = command.stop, True
            self._stop(upload)


def _from_cut(part: BufferUpload, time: int) -> int:
    """How far ``time`` is from the cut ``part`` begins at, 0 at the cut."""
    offset = time - (part.start or 0)
    return 0 if abs(offset) <= _CUT_TOLERANCE else offset
