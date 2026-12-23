"""An uploader on a fake controller and a fake publishing point."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import re
from typing import Any, cast
from unittest.mock import Mock, patch
import uuid

from cryptography.hazmat.primitives.asymmetric import ec

from pyhap.media import _cmaf as cmaf
from pyhap.media._clip_upload.controller import ClipUploadController
from pyhap.media._clip_upload.credentials import UploadCredentials
from pyhap.media._clip_upload.ingest import PutResult
from pyhap.media._clip_upload.sessions import BufferUpload
from pyhap.media._clip_upload.uploader import _TARGET_DURATION, ClipUploader
from pyhap.media.clip_buffer import Clip, ClipBuffer
from tests.clip_media import INIT, T0, seconds, unseal_text
from tests.media_peer import wait_until

from .hub import TOKEN

CAMERA_KEY = bytes(range(32))
KEY_NUMBER = 0x2A94C1F07BE2
KEY = cmaf.content_key(CAMERA_KEY, KEY_NUMBER)
SENSOR = uuid.UUID("00112233-4455-6677-8899-aabbccddeeff")
AGENT = "HKSV/3.0 pyhap-test/1.0 (Vendor; Model; 1.2.3)"

# What a clip did, in order: "started 7", or the path of an object it sent.
Log = list[str]


def credentials_of(token: str = TOKEN) -> UploadCredentials:
    """What a hub provisions."""
    return UploadCredentials(
        ec.generate_private_key(ec.SECP256R1()),
        b"certificate",
        None,
        CAMERA_KEY,
        KEY_NUMBER,
        f"https://ingest.example/hksv/{token}/",
        (),
    )


CREDENTIALS = credentials_of()


def segment(index: int, number: int = 7) -> str:
    """The path of a clip's fragment ``index``."""
    return f"session_{number}/video/{cmaf.segment_name(index)}"


def playlist(number: int = 7) -> str:
    """The path of a clip's media playlist, the opening and the closing one."""
    return f"session_{number}/video/index.m3u8"


def media_playlist(*durations: float, target: int = _TARGET_DURATION) -> bytes:
    """The closing media playlist of these fragments, without them the opening one."""
    return cmaf.media_playlist("video", KEY, target, durations or None).encode()


def payload(index: int) -> bytes:
    """The bytes of fragment ``index``, to be found in no upload unsealed."""
    return bytes([0xA0 + index]) * 2000


@dataclass
class Controller:
    """The part of an upload controller an uploader uses."""

    log: Log
    number: int = 100
    refused: UploadCredentials | None = None

    def session_started(self, upload: BufferUpload) -> None:
        self.log.append(f"started {upload.number}")

    def session_stopped(self, upload: BufferUpload) -> None:
        upload.ended = True
        self.log.append(f"stopped {upload.number}")

    def session_failed(self, upload: BufferUpload) -> None:
        upload.ended = upload.failed = True
        self.log.append(f"failed {upload.number}")

    def credentials_refused(self, credentials: UploadCredentials) -> None:
        self.log.append("unauthorized")
        self.refused = credentials

    def continue_upload(self, upload: BufferUpload, start: int) -> BufferUpload:
        self.number += 1
        after = (start - T0) / seconds(1.0)
        self.log.append(f"continued {upload.number} as {self.number} at {after:g} s")
        return BufferUpload(
            upload.session_id,
            self.number,
            start,
            upload.credentials,
            stop=upload.stop,
        )


@dataclass
class Sink:
    """A connection to a publishing point that takes every object."""

    log: Log
    agent: str = ""
    credentials: UploadCredentials | None = None
    objects: list[tuple[str, bytes, str]] = field(default_factory=list)
    # What a part of a path is answered, or raises.
    refused: dict[str, PutResult | Exception] = field(default_factory=dict)
    gates: dict[str, asyncio.Event] = field(default_factory=dict)
    # The objects that came to a closed gate, one entry for each time.
    held: list[str] = field(default_factory=list)
    closed: int = 0

    async def put(self, path: str, body: bytes, content_type: str) -> PutResult:
        # A test may add a gate while an object waits at another.
        for part, gate in list(self.gates.items()):
            if part in path and not gate.is_set():
                self.held.append(path)
                await gate.wait()
        self.log.append(path)
        for part, result in self.refused.items():
            if part in path:
                if isinstance(result, Exception):
                    raise result
                return result
        self.objects.append((path, body, content_type))
        return PutResult(201)

    async def close(self) -> None:
        self.closed += 1

    def paths(self) -> list[str]:
        return [path for path, _, _ in self.objects]

    def body(self, path: str, index: int = -1) -> bytes:
        return [body for name, body, _ in self.objects if name == path][index]


def start_clip(uploader: ClipUploader, upload: BufferUpload, clip: Clip) -> None:
    """Start the upload of a clip the test has cut."""
    with patch.object(uploader, "clip_buffer", Mock(clip=lambda _start: clip)):
        uploader.start(upload)


@dataclass
class Bench:
    """An uploader on a fake controller and a fake publishing point."""

    log: Log = field(default_factory=list)
    sinks: list[Sink] = field(default_factory=list)
    agents: int = 0

    def __post_init__(self) -> None:
        self.controller = Controller(self.log)
        self.sink = Sink(self.log)
        self.make()

    def make(self, **options: Any) -> ClipUploader:
        """An uploader with other options."""
        options.setdefault("user_agent", self.agent)
        options.setdefault("sensor_id", SENSOR)
        uploader = ClipUploader(
            cast(ClipUploadController, self.controller), ClipBuffer(), **options
        )
        uploader._connect = self.connect
        self.uploader = uploader
        return uploader

    def agent(self) -> str:
        self.agents += 1
        return AGENT

    def connect(self, credentials: UploadCredentials, agent: str) -> Sink:
        first = self.sink
        if self.sinks:
            # Another connection to the same publishing point.
            sink = Sink(
                self.log,
                objects=first.objects,
                refused=first.refused,
                gates=first.gates,
                held=first.held,
            )
        else:
            sink = first
        sink.credentials, sink.agent = credentials, agent
        self.sinks.append(sink)
        return sink

    def upload(
        self, clip: Clip, number: int = 7, credentials: UploadCredentials = CREDENTIALS
    ) -> None:
        start_clip(self.uploader, upload_of(number, credentials), clip)

    def hold(self, part: str) -> asyncio.Event:
        """Hold the objects with ``part`` in their path until the event is set."""
        gate = self.sink.gates[part] = asyncio.Event()
        return gate

    async def held(self, path: str, count: int = 1) -> None:
        """Wait for an object to be held."""
        await wait_until(lambda: self.sink.held.count(path) == count)

    async def logged(self, entry: str) -> None:
        """Wait for an event, or for an object to be sent."""
        await wait_until(lambda: entry in self.log)

    async def idle(self) -> None:
        await wait_until(lambda: self.uploader.running == 0)

    def events(self) -> str:
        """What the controller heard."""
        return ", ".join(entry for entry in self.log if "/" not in entry)


def recording_of(lengths: int | list[float], **options: Any) -> ClipBuffer:
    """A buffer with a running recording of fragments, a number of 2 s each."""
    if isinstance(lengths, int):
        lengths = [2.0] * lengths
    options.setdefault("stop_grace", 0.05)
    buffer = ClipBuffer(**options)
    buffer.begin(INIT)
    for index, length in enumerate(lengths):
        buffer.add(T0 + seconds(sum(lengths[:index])), length, payload(index))
    return buffer


def upload_of(
    number: int = 7, credentials: UploadCredentials = CREDENTIALS
) -> BufferUpload:
    """A clip a hub started at the first fragment."""
    return BufferUpload(bytes([number]) * 8, number, T0, credentials)


def stopped_clip(buffer: ClipBuffer, count: int = 0) -> Clip:
    """A clip of the first ``count`` fragments, or of all."""
    clip = buffer.clip(T0)
    clip.stop(buffer.fragments[count - 1].end)
    return clip


def start_time(playlist: bytes) -> str:
    """The start a multivariant playlist states."""
    match = re.search(
        rf'DATA-ID="{re.escape(cmaf.START_TIME_DATA_ID)}",VALUE="([^"]+)"',
        playlist.decode(),
    )
    assert match is not None, playlist
    return unseal_text(KEY, match[1])
