"""The event queue of the clip upload services (internal)."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from enum import IntEnum

from pyhap.hksv3 import (
    _fields,
    _optional_int,
    _required,
    _to_int,
    encode_item,
    encode_list,
)

from .tlv import encode_uint64

_MAX_EVENTS = 256
# The error code of a failed session. No hub was seen to read it.
_UPLOAD_ERROR = 1


class EventType(IntEnum):
    """The kind of an event."""

    SESSION_START = 1
    SESSION_STOP = 2
    MOTION = 3
    SESSION_ERROR = 4


# The TLV type of each kind's body.
_BODY = {
    EventType.SESSION_START: 3,
    EventType.SESSION_STOP: 4,
    EventType.MOTION: 5,
    EventType.SESSION_ERROR: 6,
}


class EventCommandType(IntEnum):
    """What a Buffer Event Command does."""

    QUERY = 1
    ACKNOWLEDGE = 2


@dataclass(frozen=True)
class EventCommand:
    """A Buffer Event Command: query the queue or acknowledge its events.

    ``number`` is the first event to answer or the last one to drop,
    ``limit`` the most events to answer.
    """

    type: EventCommandType
    number: int | None = None
    limit: int | None = None

    @classmethod
    def decode(cls, data: bytes) -> EventCommand:
        """Read a write of the hub."""
        fields = _fields(data)
        return cls(
            EventCommandType(_to_int(_required(fields, 1))),
            _optional_int(fields, 2),
            _optional_int(fields, 3),
        )


@dataclass(frozen=True)
class Event:
    """One event: ``value`` is the session number, or whether there is motion."""

    number: int
    type: EventType
    value: int

    def encode(self) -> bytes:
        """The event as a hub reads it."""
        if self.type == EventType.MOTION:
            body = encode_item(1, bytes((self.value,)))
        else:
            body = encode_item(1, encode_uint64(self.value))
        if self.type == EventType.SESSION_ERROR:
            body += encode_item(2, bytes((_UPLOAD_ERROR,)))
        return (
            encode_item(1, encode_uint64(self.number))
            + encode_item(2, bytes((self.type,)))
            + encode_item(_BODY[self.type], body)
        )


class EventQueue:
    """The newest events for a hub, in memory only: none was seen to read them.

    :param number: The number before the first event. From the current time
        on, a hub that remembers a number from before a restart does not
        miss the events since.
    """

    def __init__(self, number: int) -> None:
        self.events: deque[Event] = deque(maxlen=_MAX_EVENTS)
        self._number = number

    @property
    def sequence_number(self) -> int:
        """The value of Buffer Event Sequence Number, which has 32 bits."""
        return self._number & 0xFFFFFFFF

    def push(self, kind: EventType, value: int) -> None:
        """Add an event. The oldest one goes if the queue is full."""
        self._number += 1
        self.events.append(Event(self._number, kind, value))

    def answer(self, command: EventCommand) -> bytes:
        """Answer the queued events, or drop the acknowledged ones."""
        if command.type == EventCommandType.ACKNOWLEDGE:
            last = self._number if command.number is None else command.number
            while self.events and self.events[0].number <= last:
                self.events.popleft()
            return b""
        found = [
            event for event in self.events if event.number >= (command.number or 0)
        ]
        return encode_list(
            1, (event.encode() for event in found[: command.limit or None])
        )
