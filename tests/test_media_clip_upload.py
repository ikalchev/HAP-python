"""Clip uploads: sessions, cuts, failures and connections, without a network."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import logging
import math
import re
from typing import Any, cast
import uuid

from cryptography.hazmat.primitives.asymmetric import ec
import pytest

from pyhap.camera_buffer import (
    BufferController,
    BufferStopAction,
    BufferUpload,
    UploadCredentials,
)
from pyhap.media import ClipUploader, clip_upload, cmaf, ingest
from pyhap.media.clip_buffer import Clip, ClipBuffer
from pyhap.media.clip_upload import MAX_UPLOADS, UPLOAD_ERROR
from pyhap.media.ingest import IngestError, PutResult

from .clip_media import INIT, T0, seconds
from .media_peer import wait_until

pytestmark = pytest.mark.timeout(30)

TOKEN = "3f9c2a7b5d1e4c8a9b0f1e2d3c4b5a69"
CAMERA_KEY = bytes(range(32))
KEY_NUMBER = 0x2A94C1F07BE2
KEY = cmaf.content_key(CAMERA_KEY, KEY_NUMBER)
INFO = cmaf.parse_init(INIT)
SENSOR = uuid.UUID("00112233-4455-6677-8899-aabbccddeeff")
AGENT = "HKSV/3.0 pyhap-test/1.0 (Vendor; Model; 1.2.3)"
PLAYLIST = "video/index.m3u8"
INIT_NAME = "video/video.init"

Log = list[tuple[Any, ...]]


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


def payload(index: int) -> bytes:
    """The bytes of fragment ``index``, to be found in no upload unsealed."""
    return bytes([0xA0 + index]) * 2000


@dataclass
class Controller:
    """The part of a buffer controller an uploader uses."""

    log: Log
    number: int = 100

    def session_started(self, number: int) -> None:
        self.log.append(("started", number))

    def session_stopped(self, number: int) -> None:
        self.log.append(("stopped", number))

    def session_failed(self, number: int, error: int) -> None:
        self.log.append(("failed", number, error))

    def continue_upload(self, upload: BufferUpload, start: int) -> BufferUpload:
        self.number += 1
        self.log.append(("continued", upload.number, self.number, start))
        return BufferUpload(
            upload.session_id,
            self.number,
            start,
            upload.credentials,
            upload.stop,
            upload.stop_action,
            upload,
        )


@dataclass
class Sink:
    """A publishing point that takes every object."""

    log: Log
    agent: str = ""
    credentials: UploadCredentials | None = None
    objects: list[tuple[str, bytes, str]] = field(default_factory=list)
    refused: dict[str, PutResult] = field(default_factory=dict)
    errors: dict[str, Exception] = field(default_factory=dict)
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
        for part, error in self.errors.items():
            if part in path:
                raise error
        self.log.append(("put", path))
        for part, result in self.refused.items():
            if part in path:
                return result
        self.objects.append((path, body, content_type))
        return PutResult(201)

    async def close(self) -> None:
        self.closed += 1

    def paths(self) -> list[str]:
        return [path for path, _, _ in self.objects]

    def body(self, path: str, index: int = -1) -> bytes:
        return [body for name, body, _ in self.objects if name == path][index]


@dataclass
class Bench:
    """An uploader on a fake controller and a fake publishing point."""

    log: Log = field(default_factory=list)
    sinks: list[Sink] = field(default_factory=list)
    agents: int = 0

    def __post_init__(self) -> None:
        self.controller = Controller(self.log)
        self.sink = Sink(self.log)
        self.uploader = self.make()

    def make(self, **options: Any) -> ClipUploader:
        options.setdefault("user_agent", self.agent)
        options.setdefault("sensor_id", SENSOR)
        return ClipUploader(
            cast(BufferController, self.controller),
            sink_factory=self.connect,
            **options,
        )

    def agent(self) -> str:
        self.agents += 1
        return AGENT

    def connect(self, credentials: UploadCredentials, agent: str) -> Sink:
        sink = self.sink if not self.sinks else Sink(self.log)
        sink.credentials, sink.agent = credentials, agent
        self.sinks.append(sink)
        return sink

    async def idle(self, uploader: ClipUploader | None = None) -> None:
        uploader = uploader or self.uploader
        await wait_until(lambda: uploader.running == 0)

    def events(self) -> Log:
        return [entry for entry in self.log if entry[0] != "put"]


@pytest.fixture(name="bench")
def bench_fixture() -> Bench:
    return Bench()


class Clock:
    """Moves the clock of the event loop ahead, so a timer is due at once."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._monkeypatch = monkeypatch
        self._ahead = 0.0

    def advance(self, seconds: float) -> None:
        """Let ``seconds`` pass. Timers that are due run as the loop goes on."""
        if not self._ahead:
            loop = asyncio.get_running_loop()
            real = loop.time
            self._monkeypatch.setattr(loop, "time", lambda: real() + self._ahead)
        self._ahead += seconds


@pytest.fixture(name="clock")
def clock_fixture(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return Clock(monkeypatch)


def recording_of(count: int, length: float = 2.0, **options: Any) -> ClipBuffer:
    """A buffer with a running recording of ``count`` fragments."""
    options.setdefault("stop_grace", 0.05)
    buffer = ClipBuffer(**options)
    buffer.begin(INIT)
    for index in range(count):
        buffer.add(T0 + seconds(length * index), length, payload(index))
    return buffer


def upload_of(
    number: int = 7, credentials: UploadCredentials = CREDENTIALS
) -> BufferUpload:
    """A clip a hub started at the first fragment."""
    return BufferUpload(bytes([number]) * 8, number, T0, credentials)


def stopped_clip(buffer: ClipBuffer, count: int, length: float = 2.0) -> Clip:
    """A clip of the first ``count`` fragments."""
    clip = buffer.clip(T0)
    clip.stop(T0 + seconds(length * count))
    return clip


def start_time(playlist: bytes) -> str:
    """The start a multivariant playlist states."""
    match = re.search(
        rf'DATA-ID="{re.escape(cmaf.START_TIME_DATA_ID)}",VALUE="([^"]+)"',
        playlist.decode(),
    )
    assert match is not None, playlist
    return cmaf.unseal_text(KEY, match[1])


# --- One clip ----------------------------------------------------------------


async def test_clip_is_sent_in_order(bench: Bench) -> None:
    """Verify the objects of a clip, their order and the events around them."""
    bench.uploader.upload(upload_of(), stopped_clip(recording_of(3), 3))
    await bench.idle()
    opening = [
        ("put", "session_7/index.m3u8"),
        ("put", f"session_7/{PLAYLIST}"),
        ("put", f"session_7/{INIT_NAME}"),
        ("started", 7),
    ]
    assert bench.log == [
        *opening,
        ("put", "session_7/video/segment_1001.m4s"),
        ("put", "session_7/video/segment_1002.m4s"),
        ("put", "session_7/video/segment_1003.m4s"),
        ("put", f"session_7/{PLAYLIST}"),
        ("stopped", 7),
    ]
    sink = bench.sink
    assert [kind for _, _, kind in sink.objects] == [
        cmaf.PLAYLIST_CONTENT_TYPE,
        cmaf.PLAYLIST_CONTENT_TYPE,
        cmaf.INIT_CONTENT_TYPE,
        *[cmaf.SEGMENT_CONTENT_TYPE] * 3,
        cmaf.PLAYLIST_CONTENT_TYPE,
    ]
    multivariant = sink.body("session_7/index.m3u8")
    assert start_time(multivariant) == cmaf.start_time_text(cmaf.unix_time(T0))
    rate = len(payload(0)) * 8 // 2
    assert (
        f"BANDWIDTH={math.ceil(rate * 1.2)},AVERAGE-BANDWIDTH={rate},"
        f"RESOLUTION={INFO.video.width}x{INFO.video.height},"
        f'CODECS="{INFO.codecs}"\nvideo/index.m3u8'
    ) in multivariant.decode()
    assert str(SENSOR).upper() in multivariant.decode()
    assert sink.body(f"session_7/{PLAYLIST}", 0) == (
        cmaf.media_playlist("video", KEY, 6).encode()
    )
    assert sink.body(f"session_7/{PLAYLIST}") == (
        cmaf.media_playlist("video", KEY, 6, [2.0, 2.0, 2.0]).encode()
    )
    assert cmaf.unseal(KEY, sink.body(f"session_7/{INIT_NAME}")) == (
        cmaf.cmaf_header(INIT)
    )
    for index in range(3):
        sealed = sink.body(f"session_7/video/{cmaf.segment_name(index)}")
        assert cmaf.unseal(KEY, sealed) == payload(index)
    # Nothing left the camera unsealed.
    for _, body, _ in sink.objects:
        assert payload(0)[:16] not in body
        assert INIT[:64] not in body
    assert bench.sink.agent == AGENT


async def test_upload_runs_while_the_clip_is_recorded(bench: Bench) -> None:
    """Verify fragments go out as they arrive, before the hub stops the clip."""
    buffer = recording_of(2)
    clip = buffer.clip(T0)
    bench.uploader.upload(upload_of(), clip)
    # The newest fragment waits for the next one, or for the stop.
    await wait_until(lambda: len(bench.sink.objects) == 4)
    assert bench.log[3:] == [
        ("started", 7),
        ("put", "session_7/video/segment_1001.m4s"),
    ]
    buffer.add(T0 + seconds(4.0), 2.0, payload(2))
    await wait_until(lambda: len(bench.sink.objects) == 5)
    assert bench.uploader.running == 1
    clip.stop(T0 + seconds(6.0))
    await bench.idle()
    assert bench.sink.paths()[-2:] == [
        "session_7/video/segment_1003.m4s",
        f"session_7/{PLAYLIST}",
    ]
    assert bench.events() == [("started", 7), ("stopped", 7)]
    assert clip.reason == "stopped"


async def test_clip_without_a_sensor(bench: Bench) -> None:
    uploader = bench.make(sensor_id=None, user_agent=AGENT)
    uploader.upload(upload_of(), stopped_clip(recording_of(1), 1))
    await bench.idle(uploader)
    assert b"sensor" not in bench.sink.body("session_7/index.m3u8").lower()
    assert (bench.sink.agent, bench.agents) == (AGENT, 0)


async def test_target_duration_covers_the_first_fragment(bench: Bench) -> None:
    bench.uploader.upload(upload_of(), stopped_clip(recording_of(2, 7.5), 2, 7.5))
    await bench.idle()
    assert b"#EXT-X-TARGETDURATION:8\n" in bench.sink.body(f"session_7/{PLAYLIST}", 0)
    assert bench.sink.body(f"session_7/{PLAYLIST}") == (
        cmaf.media_playlist("video", KEY, 8, [7.5, 7.5]).encode()
    )


async def test_clip_without_fragments_is_reported_failed(
    bench: Bench, caplog: pytest.LogCaptureFixture
) -> None:
    """Verify a clip of fragments the camera does not hold sends nothing."""
    caplog.set_level(logging.INFO)
    clip = ClipBuffer().clip(T0)
    assert clip.reason == "no recording"
    bench.uploader.upload(upload_of(), clip)
    await bench.idle()
    assert bench.log == [("failed", 7, UPLOAD_ERROR)]
    assert "Clip 7 has no fragment" in caplog.text


async def test_clip_that_ends_early_is_finished(
    bench: Bench, caplog: pytest.LogCaptureFixture
) -> None:
    """Verify what was sent of a clip whose recording stalls is kept."""
    buffer = recording_of(2, fragment_timeout=0.05)
    clip = buffer.clip(T0)
    bench.uploader.upload(upload_of(), clip)
    await bench.idle()
    assert bench.events() == [("started", 7), ("stopped", 7)]
    assert bench.sink.body(f"session_7/{PLAYLIST}") == (
        cmaf.media_playlist("video", KEY, 6, [2.0, 2.0]).encode()
    )
    assert "Clip 7 ended early: no fragment in time" in caplog.text


async def test_clip_that_fell_behind_is_reported_failed(
    bench: Bench, caplog: pytest.LogCaptureFixture
) -> None:
    """Verify a clip that lost fragments it could not send in time fails."""
    buffer = recording_of(2, max_bytes=5000)
    clip = buffer.clip(T0)
    bench.sink.gates["segment_1001"] = gate = asyncio.Event()
    bench.uploader.upload(upload_of(), clip)
    await wait_until(lambda: bench.sink.held == ["session_7/video/segment_1001.m4s"])
    # More than the clip may keep while its first fragment is on its way.
    for index in range(2, 6):
        buffer.add(T0 + seconds(2.0 * index), 2.0, payload(index))
    assert clip.reason == "the reader fell behind"
    gate.set()
    await bench.idle()
    assert bench.events() == [("started", 7), ("failed", 7, UPLOAD_ERROR)]
    # The closing playlist names what is there, the event says it is not all.
    assert (
        bench.sink.body(f"session_7/{PLAYLIST}")
        == cmaf.media_playlist("video", KEY, 6, [2.0]).encode()
    )
    assert "Dropping clip 7, its upload failed: the upload fell behind" in caplog.text
    assert "Traceback" not in caplog.text


async def test_clip_that_fell_behind_after_a_cut_fails_its_last_part(
    bench: Bench,
) -> None:
    """Verify the part of a cut clip that was complete stays complete."""
    uploader = bench.make(max_clip_seconds=2.0)
    buffer = recording_of(2, max_bytes=5000)
    clip = buffer.clip(T0)
    bench.sink.gates["session_101/video/segment_1001"] = gate = asyncio.Event()
    uploader.upload(upload_of(), clip)
    await wait_until(lambda: ("put", "session_7/video/segment_1001.m4s") in bench.log)
    buffer.add(T0 + seconds(4.0), 2.0, payload(2))
    await wait_until(lambda: len(bench.sink.held) == 1)
    for index in range(3, 6):
        buffer.add(T0 + seconds(2.0 * index), 2.0, payload(index))
    assert clip.reason == "the reader fell behind"
    gate.set()
    await bench.idle(uploader)
    assert bench.events() == [
        ("started", 7),
        ("stopped", 7),
        ("continued", 7, 101, T0 + seconds(2.0)),
        ("started", 101),
        ("failed", 101, UPLOAD_ERROR),
    ]


# --- The five minute cut -----------------------------------------------------


async def test_long_clip_is_cut(bench: Bench) -> None:
    """Verify a clip carries on under a new session number at its bound."""
    uploader = bench.make(max_clip_seconds=6.0)
    buffer = recording_of(5)
    clip = buffer.clip(T0)
    uploader.upload(upload_of(), clip)
    # Fragment 3 would end 8 s after the clip's start.
    await wait_until(lambda: ("started", 101) in bench.log)
    cut = T0 + seconds(6.0)
    assert bench.events() == [
        ("started", 7),
        ("stopped", 7),
        ("continued", 7, 101, cut),
        ("started", 101),
    ]
    sink = bench.sink
    assert sink.body(f"session_7/{PLAYLIST}") == (
        cmaf.media_playlist("video", KEY, 6, [2.0, 2.0, 2.0]).encode()
    )
    assert start_time(sink.body("session_101/index.m3u8")) == (
        cmaf.start_time_text(cmaf.unix_time(cut))
    )
    assert cmaf.unseal(KEY, sink.body(f"session_101/{INIT_NAME}")) == (
        cmaf.cmaf_header(INIT)
    )
    assert cmaf.unseal(KEY, sink.body("session_101/video/segment_1001.m4s")) == (
        payload(3)
    )
    # The clips meet end to end, no fragment is in both or in neither.
    clip.stop(T0 + seconds(10.0))
    await bench.idle(uploader)
    assert sink.paths().count("session_101/video/segment_1002.m4s") == 1
    assert "session_101/video/segment_1003.m4s" not in sink.paths()
    assert "session_7/video/segment_1004.m4s" not in sink.paths()
    assert sink.body(f"session_101/{PLAYLIST}") == (
        cmaf.media_playlist("video", KEY, 6, [2.0, 2.0]).encode()
    )
    assert bench.events()[-1] == ("stopped", 101)
    assert len(bench.sinks) == 1


async def test_long_clip_is_cut_again(bench: Bench) -> None:
    uploader = bench.make(max_clip_seconds=4.0)
    uploader.upload(upload_of(), stopped_clip(recording_of(5), 5))
    await bench.idle(uploader)
    assert bench.events() == [
        ("started", 7),
        ("stopped", 7),
        ("continued", 7, 101, T0 + seconds(4.0)),
        ("started", 101),
        ("stopped", 101),
        ("continued", 101, 102, T0 + seconds(8.0)),
        ("started", 102),
        ("stopped", 102),
    ]
    assert [path for path in bench.sink.paths() if "segment" in path] == [
        "session_7/video/segment_1001.m4s",
        "session_7/video/segment_1002.m4s",
        "session_101/video/segment_1001.m4s",
        "session_101/video/segment_1002.m4s",
        "session_102/video/segment_1001.m4s",
    ]


async def test_stop_past_the_bound_goes_to_the_next_clip(bench: Bench) -> None:
    """Verify a clip the hub stopped past its bound is cut all the same."""
    uploader = bench.make(max_clip_seconds=6.0)
    started = upload_of()
    started.stop = T0 + seconds(8.0)
    started.stop_action = BufferStopAction.FINALIZE
    uploader.upload(started, stopped_clip(recording_of(5), 4))
    await bench.idle(uploader)
    assert bench.events() == [
        ("started", 7),
        ("stopped", 7),
        ("continued", 7, 101, T0 + seconds(6.0)),
        ("started", 101),
        ("stopped", 101),
    ]
    assert bench.sink.body(f"session_101/{PLAYLIST}") == (
        cmaf.media_playlist("video", KEY, 6, [2.0]).encode()
    )


async def test_fragment_longer_than_the_target_starts_a_clip(bench: Bench) -> None:
    """Verify the closing playlist never states a longer target than the opening."""
    buffer = ClipBuffer(stop_grace=0.05)
    buffer.begin(INIT)
    buffer.add(T0, 2.0, payload(0))
    buffer.add(T0 + seconds(2.0), 9.0, payload(1))
    bench.uploader.upload(upload_of(), stopped_clip(buffer, 1, 11.0))
    await bench.idle()
    assert bench.events() == [
        ("started", 7),
        ("stopped", 7),
        ("continued", 7, 101, T0 + seconds(2.0)),
        ("started", 101),
        ("stopped", 101),
    ]
    assert bench.sink.body(f"session_101/{PLAYLIST}") == (
        cmaf.media_playlist("video", KEY, 9, [9.0]).encode()
    )


async def test_fragment_half_a_second_over_the_target_starts_a_clip(
    bench: Bench,
) -> None:
    """Verify a fragment the playlist counts as too long is not taken."""
    buffer = ClipBuffer(stop_grace=0.05)
    buffer.begin(INIT)
    buffer.add(T0, 2.0, payload(0))
    buffer.add(T0 + seconds(2.0), 6.5, payload(1))
    bench.uploader.upload(upload_of(), stopped_clip(buffer, 1, 8.5))
    await bench.idle()
    assert bench.events() == [
        ("started", 7),
        ("stopped", 7),
        ("continued", 7, 101, T0 + seconds(2.0)),
        ("started", 101),
        ("stopped", 101),
    ]
    assert bench.sink.body(f"session_101/{PLAYLIST}") == (
        cmaf.media_playlist("video", KEY, 7, [6.5]).encode()
    )


def test_clip_needs_a_length(bench: Bench) -> None:
    with pytest.raises(ValueError, match="needs a length"):
        bench.make(max_clip_seconds=0)


# --- Failures ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "events"),
    [
        ("session_7/index.m3u8", [("failed", 7, UPLOAD_ERROR)]),
        (INIT_NAME, [("failed", 7, UPLOAD_ERROR)]),
        ("segment_1001", [("started", 7), ("failed", 7, UPLOAD_ERROR)]),
    ],
)
async def test_refused_object_drops_the_clip(
    bench: Bench, caplog: pytest.LogCaptureFixture, path: str, events: Log
) -> None:
    """Verify a clip is dropped and reported once an object is not taken."""
    bench.sink.refused[path] = PutResult(503, 4)
    clip = stopped_clip(recording_of(3), 3)
    bench.uploader.upload(upload_of(), clip)
    await bench.idle()
    assert bench.events() == events
    # Nothing follows the refused object.
    assert path in bench.log[-2][1]
    assert clip.ended
    assert "Dropping clip 7, its upload failed" in caplog.text
    assert "was answered 503" in caplog.text
    assert TOKEN not in caplog.text
    assert CAMERA_KEY.hex() not in caplog.text
    assert "Traceback" not in caplog.text


@pytest.mark.parametrize("taken", [True, False])
async def test_failed_clip_is_closed_with_what_was_sent(
    bench: Bench, caplog: pytest.LogCaptureFixture, taken: bool
) -> None:
    """Verify a clip that fails keeps the length of what the service holds."""
    caplog.set_level(logging.DEBUG)
    bench.sink.gates["segment_1003"] = gate = asyncio.Event()
    clip = recording_of(4).clip(T0)
    bench.uploader.upload(upload_of(), clip)
    await wait_until(lambda: len(bench.sink.held) == 1)
    bench.sink.refused["segment_1003"] = PutResult(0, 6, "ConnectError")
    if not taken:
        bench.sink.refused[PLAYLIST] = PutResult(503, 6)
    gate.set()
    await bench.idle()
    # Closed before the hub hears that the clip failed.
    assert bench.log[-2:] == [
        ("put", f"session_7/{PLAYLIST}"),
        ("failed", 7, UPLOAD_ERROR),
    ]
    assert bench.events() == [("started", 7), ("failed", 7, UPLOAD_ERROR)]
    assert clip.reason == "closed"
    playlist = bench.sink.body(f"session_7/{PLAYLIST}")
    assert (
        playlist
        == cmaf.media_playlist("video", KEY, 6, [2.0, 2.0] if taken else None).encode()
    )
    assert ("stays without a closing playlist" in caplog.text) is not taken


@pytest.mark.parametrize("abort", [True, False])
async def test_uploader_closes_while_a_failed_clip_is_closed(
    bench: Bench, abort: bool
) -> None:
    """Verify the failed clip is reported once, and not after an abort."""
    bench.sink.gates["segment_1002"] = gate = asyncio.Event()
    clip = recording_of(3).clip(T0)
    bench.uploader.upload(upload_of(), clip)
    await wait_until(lambda: len(bench.sink.held) == 1)
    bench.sink.refused["segment_1002"] = PutResult(403)
    bench.sink.gates[PLAYLIST] = asyncio.Event()
    gate.set()
    await wait_until(lambda: len(bench.sink.held) == 2)
    # It keeps no fragments while its playlist is on the way.
    assert clip.ended
    if abort:
        bench.uploader.abort()
    await bench.uploader.close()
    failed = [] if abort else [("failed", 7, UPLOAD_ERROR)]
    assert bench.events() == [("started", 7), *failed]
    assert bench.uploader.running == 0
    assert bench.sink.closed == 1


async def test_cancelled_start_still_closes_the_old_connection(bench: Bench) -> None:
    """Verify a clip that is dropped as it starts lets a connection close."""
    first = bench.sink
    bench.uploader.upload(upload_of(), stopped_clip(recording_of(1), 1))
    await bench.idle()
    closing, gate = asyncio.Event(), asyncio.Event()
    closed: list[bool] = []

    async def close() -> None:
        closing.set()
        await gate.wait()
        closed.append(True)

    first.close = close  # type: ignore[method-assign]
    other = credentials_of("other")
    bench.uploader.upload(upload_of(8, other), recording_of(1).clip(T0))
    await closing.wait()
    bench.uploader.abort()
    await bench.idle()
    gate.set()
    await bench.uploader.close()
    assert closed == [True]


async def test_unanswered_object_drops_the_clip(
    bench: Bench, caplog: pytest.LogCaptureFixture
) -> None:
    bench.sink.refused["segment_1001"] = PutResult(0, 4, "ConnectTimeout")
    bench.uploader.upload(upload_of(), stopped_clip(recording_of(2), 2))
    await bench.idle()
    assert bench.events() == [("started", 7), ("failed", 7, UPLOAD_ERROR)]
    assert "was answered ConnectTimeout" in caplog.text


async def test_error_drops_the_clip(
    bench: Bench, caplog: pytest.LogCaptureFixture
) -> None:
    bench.sink.errors["segment_1002"] = IngestError(
        "the TLS credentials cannot be loaded"
    )
    clip = recording_of(3).clip(T0)
    bench.uploader.upload(upload_of(), clip)
    await bench.idle()
    assert bench.events() == [("started", 7), ("failed", 7, UPLOAD_ERROR)]
    assert clip.reason == "closed"
    assert "the TLS credentials cannot be loaded" in caplog.text


async def test_failed_closing_playlist_fails_the_clip(bench: Bench) -> None:
    """Verify a cut whose closing playlist is refused ends the whole clip."""
    uploader = bench.make(max_clip_seconds=4.0)
    bench.sink.gates["segment_1002"] = gate = asyncio.Event()
    clip = recording_of(4).clip(T0)
    uploader.upload(upload_of(), clip)
    await wait_until(lambda: ("put", "session_7/video/segment_1001.m4s") in bench.log)
    bench.sink.refused[PLAYLIST] = PutResult(500, 4)
    gate.set()
    await bench.idle(uploader)
    assert bench.log[-2] == ("put", f"session_7/{PLAYLIST}")
    assert bench.events() == [("started", 7), ("failed", 7, UPLOAD_ERROR)]
    assert clip.ended


async def test_failed_cut_does_not_fail_the_part_that_is_complete(
    bench: Bench, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify an error between two sessions is not reported for the first."""
    uploader = bench.make(max_clip_seconds=4.0)
    monkeypatch.setattr(bench.controller, "continue_upload", None)
    clip = stopped_clip(recording_of(3), 3)
    uploader.upload(upload_of(), clip)
    await bench.idle(uploader)
    assert bench.events() == [("started", 7), ("stopped", 7)]
    assert "Dropping clip 7, its upload failed" in caplog.text
    assert clip.ended


async def test_failed_report_does_not_crash(
    bench: Bench, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    bench.sink.refused["segment"] = PutResult(500, 4)
    monkeypatch.setattr(bench.controller, "session_failed", None)
    bench.uploader.upload(upload_of(), stopped_clip(recording_of(1), 1))
    await bench.idle()
    assert "Could not report the failed clip 7" in caplog.text
    assert "crashed" not in caplog.text


# --- Shutdown and unpairing --------------------------------------------------


async def test_close_ends_the_uploads(bench: Bench) -> None:
    """Verify shutdown ends a started session with the fragments sent."""
    sink = bench.sink
    sink.gates["segment_1002"] = asyncio.Event()
    started, opening = recording_of(3).clip(T0), recording_of(3).clip(T0)
    bench.uploader.upload(upload_of(7), started)
    await wait_until(lambda: ("put", "session_7/video/segment_1001.m4s") in bench.log)
    sink.gates["session_8/index"] = asyncio.Event()
    bench.uploader.upload(upload_of(8), opening)
    waiting = recording_of(0).clip(T0)
    bench.uploader.upload(upload_of(9), waiting)
    await wait_until(lambda: "session_8/index.m3u8" in sink.held)
    assert bench.uploader.running == 3
    await bench.uploader.close()
    assert bench.uploader.running == 0
    # Session 8 had not started, clip 9 had no fragment yet.
    assert bench.events() == [
        ("started", 7),
        ("stopped", 7),
        ("failed", 8, UPLOAD_ERROR),
        ("failed", 9, UPLOAD_ERROR),
    ]
    assert sink.body(f"session_7/{PLAYLIST}") == (
        cmaf.media_playlist("video", KEY, 6, [2.0]).encode()
    )
    assert "session_7/video/segment_1002.m4s" not in sink.paths()
    assert started.ended and opening.ended and waiting.ended
    assert sink.closed == 1
    with pytest.raises(RuntimeError, match="closed"):
        bench.uploader.upload(upload_of(10), recording_of(1).clip(T0))
    await bench.uploader.close()
    assert sink.closed == 1


async def test_close_right_after_a_clip_was_taken(bench: Bench) -> None:
    """Verify a clip whose upload has not run yet is ended and reported."""
    buffer = recording_of(2)
    clip = buffer.clip(T0)
    bench.uploader.upload(upload_of(), clip)
    await bench.uploader.close()
    assert bench.uploader.running == 0
    assert clip.ended
    # The recording feeds the clip no more.
    assert buffer.clips == ()
    assert bench.log == [("failed", 7, UPLOAD_ERROR)]
    assert bench.sinks == []
    await bench.uploader.close()
    assert bench.log == [("failed", 7, UPLOAD_ERROR)]


async def test_close_before_the_first_fragment_is_sent(bench: Bench) -> None:
    """Verify a session the publishing point holds no fragment of fails."""
    bench.sink.gates["segment_1001"] = asyncio.Event()
    bench.uploader.upload(upload_of(), recording_of(2).clip(T0))
    await wait_until(lambda: ("started", 7) in bench.log)
    await bench.uploader.close()
    assert bench.events() == [("started", 7), ("failed", 7, UPLOAD_ERROR)]
    assert bench.sink.paths().count(f"session_7/{PLAYLIST}") == 1


async def closing_playlist_on_its_way(bench: Bench) -> asyncio.Event:
    """Start clip 7 and return the gate its closing playlist waits at."""
    sink = bench.sink
    sink.gates["segment_1002"] = segment = asyncio.Event()
    bench.uploader.upload(upload_of(), stopped_clip(recording_of(2), 2))
    await wait_until(lambda: ("put", "session_7/video/segment_1001.m4s") in bench.log)
    # After the opening playlist, so only the closing one waits.
    gate = sink.gates[PLAYLIST] = asyncio.Event()
    segment.set()
    await wait_until(lambda: sink.held.count(f"session_7/{PLAYLIST}") == 1)
    assert bench.uploader.running == 1
    assert bench.events() == [("started", 7)]
    return gate


async def test_close_while_the_closing_playlist_is_sent(bench: Bench) -> None:
    """Verify a clip the hub stopped is still completed on shutdown."""
    sink = bench.sink
    gate = await closing_playlist_on_its_way(bench)
    closing = asyncio.ensure_future(bench.uploader.close())
    # The playlist that was cut off is sent again.
    await wait_until(lambda: sink.held.count(f"session_7/{PLAYLIST}") == 2)
    gate.set()
    await closing
    assert bench.events() == [("started", 7), ("stopped", 7)]
    assert sink.body(f"session_7/{PLAYLIST}") == (
        cmaf.media_playlist("video", KEY, 6, [2.0, 2.0]).encode()
    )


async def test_close_twice_at_once_ends_the_uploads_once(bench: Bench) -> None:
    """Verify a second close waits for the first and costs no clip."""
    sink = bench.sink
    gate = await closing_playlist_on_its_way(bench)
    first = asyncio.ensure_future(bench.uploader.close())
    await wait_until(lambda: sink.held.count(f"session_7/{PLAYLIST}") == 2)
    second = asyncio.ensure_future(bench.uploader.close())
    # The second close has run as far as it gets.
    await asyncio.sleep(0)
    assert not first.done()
    assert not second.done()
    gate.set()
    await second
    assert first.done()
    assert bench.events() == [("started", 7), ("stopped", 7)]
    assert sink.paths().count(f"session_7/{PLAYLIST}") == 2
    assert sink.closed == 1
    await bench.uploader.close()
    assert sink.closed == 1


async def test_close_goes_on_when_its_caller_gives_up(bench: Bench) -> None:
    """Verify a cancelled close still ends the clip and the connection."""
    sink = bench.sink
    gate = await closing_playlist_on_its_way(bench)
    first = asyncio.ensure_future(bench.uploader.close())
    await wait_until(lambda: sink.held.count(f"session_7/{PLAYLIST}") == 2)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    gate.set()
    await bench.uploader.close()
    assert bench.events() == [("started", 7), ("stopped", 7)]
    assert sink.closed == 1


async def test_close_reports_a_refused_closing_playlist(
    bench: Bench, caplog: pytest.LogCaptureFixture
) -> None:
    sink = bench.sink
    sink.gates["segment_1002"] = asyncio.Event()
    bench.uploader.upload(upload_of(), recording_of(3).clip(T0))
    await wait_until(lambda: ("put", "session_7/video/segment_1001.m4s") in bench.log)
    sink.refused[PLAYLIST] = PutResult(503, 4)
    await bench.uploader.close()
    assert bench.events() == [("started", 7), ("failed", 7, UPLOAD_ERROR)]
    assert "Clip 7 could not be closed on shutdown" in caplog.text
    assert "answered 503" in caplog.text
    assert sink.closed == 1


async def test_close_does_not_wait_for_a_stuck_closing_playlist(
    bench: Bench, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(clip_upload, "CLOSE_TIMEOUT", 0.05)
    sink = bench.sink
    sink.gates["segment_1002"] = asyncio.Event()
    bench.uploader.upload(upload_of(), recording_of(3).clip(T0))
    await wait_until(lambda: ("put", "session_7/video/segment_1001.m4s") in bench.log)
    sink.gates[PLAYLIST] = asyncio.Event()
    await asyncio.wait_for(bench.uploader.close(), 2)
    assert bench.events() == [("started", 7), ("failed", 7, UPLOAD_ERROR)]
    assert "Clip 7 could not be closed on shutdown: TimeoutError" in caplog.text
    assert sink.closed == 1


async def test_close_without_uploads(bench: Bench) -> None:
    await bench.uploader.close()
    assert bench.sinks == []


async def test_abort_drops_the_uploads_silently(bench: Bench) -> None:
    """Verify unpairing cancels the uploads and closes their connection."""
    bench.sink.gates["segment_1002"] = asyncio.Event()
    clip = recording_of(3).clip(T0)
    bench.uploader.upload(upload_of(), clip)
    await wait_until(lambda: ("put", "session_7/video/segment_1001.m4s") in bench.log)
    bench.uploader.abort()
    await bench.idle()
    await wait_until(lambda: bench.sink.closed == 1)
    assert bench.events() == [("started", 7)]
    assert clip.ended
    # The uploader goes on with the next credentials, on a new connection.
    bench.uploader.upload(upload_of(8), stopped_clip(recording_of(1), 1))
    await bench.idle()
    assert bench.events()[1:] == [("started", 8), ("stopped", 8)]
    assert len(bench.sinks) == 2
    await bench.uploader.close()
    assert [sink.closed for sink in bench.sinks] == [1, 1]


async def test_abort_twice_drops_the_uploads_once(bench: Bench) -> None:
    """Verify an abort leaves the uploads alone that are on their way out."""
    bench.sink.gates["segment_1001"] = asyncio.Event()
    bench.uploader.upload(upload_of(), recording_of(2).clip(T0))
    await wait_until(lambda: len(bench.sink.held) == 1)
    (task,) = bench.uploader._runs
    bench.uploader.abort()
    bench.uploader.abort()
    assert task.cancelling() == 1
    await bench.idle()
    assert bench.events() == [("started", 7)]


async def test_crash_of_an_upload_is_logged(
    bench: Bench, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify an error outside the upload's own handling is not lost."""

    async def crash(*_: Any) -> None:
        raise ZeroDivisionError

    monkeypatch.setattr(bench.uploader, "_upload", crash)
    bench.uploader.upload(upload_of(), stopped_clip(recording_of(1), 1))
    await bench.idle()
    assert "The upload of a clip crashed" in caplog.text
    assert "ZeroDivisionError" in caplog.text


async def test_connection_that_does_not_come_about_fails_the_clip(
    bench: Bench, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify credentials no connection can be made with fail the clip."""

    def refuse(*_: Any) -> Sink:
        raise ValueError("the client certificate is not for the client key")

    monkeypatch.setattr(bench.uploader, "_sink_factory", refuse)
    clip = stopped_clip(recording_of(1), 1)
    bench.uploader.upload(upload_of(), clip)
    await bench.idle()
    assert bench.events() == [("failed", 7, UPLOAD_ERROR)]
    assert clip.ended
    assert "Dropping clip 7" in caplog.text


async def test_abort_right_after_a_clip_was_taken(bench: Bench) -> None:
    """Verify a clip whose upload has not run yet is ended without a word."""
    buffer = recording_of(2)
    clip = buffer.clip(T0)
    bench.uploader.upload(upload_of(), clip)
    bench.uploader.abort()
    assert clip.ended
    assert buffer.clips == ()
    await bench.idle()
    assert bench.log == []
    assert bench.sinks == []


async def test_close_right_after_abort_says_nothing(bench: Bench) -> None:
    """Verify the clips an unpairing dropped stay dropped when the camera stops."""
    sink = bench.sink
    sink.gates["segment_1002"] = asyncio.Event()
    clip = recording_of(3).clip(T0)
    bench.uploader.upload(upload_of(7), clip)
    await wait_until(lambda: ("put", "session_7/video/segment_1001.m4s") in bench.log)
    bench.uploader.upload(upload_of(8), recording_of(1).clip(T0))
    sent = list(bench.log)
    bench.uploader.abort()
    await bench.uploader.close()
    # Nothing went out under the void credentials, no event names a clip.
    assert bench.log == sent
    assert bench.events() == [("started", 7)]
    assert clip.ended
    assert bench.uploader.running == 0
    assert sink.closed == 1


async def test_abort_while_the_uploader_closes(bench: Bench) -> None:
    """Verify an unpairing ends a closing playlist that is on its way."""
    sink = bench.sink
    await closing_playlist_on_its_way(bench)
    closing = asyncio.ensure_future(bench.uploader.close())
    await wait_until(lambda: sink.held.count(f"session_7/{PLAYLIST}") == 2)
    bench.uploader.abort()
    await closing
    assert bench.events() == [("started", 7)]
    assert sink.paths().count(f"session_7/{PLAYLIST}") == 1
    assert sink.closed == 1


async def test_abort_closes_an_idle_connection(bench: Bench) -> None:
    bench.uploader.upload(upload_of(), stopped_clip(recording_of(1), 1))
    await bench.idle()
    assert bench.sink.closed == 0
    bench.uploader.abort()
    await wait_until(lambda: bench.sink.closed == 1)
    await bench.uploader.close()
    assert bench.sink.closed == 1


def test_abort_outside_a_loop(bench: Bench) -> None:
    bench.uploader.abort()


# --- Connections -------------------------------------------------------------


async def test_clips_share_a_connection(bench: Bench) -> None:
    """Verify one connection serves every clip under the same credentials."""
    buffer = recording_of(3)
    bench.sink.gates["session_7/video/segment_1003"] = gate = asyncio.Event()
    bench.uploader.upload(upload_of(7), stopped_clip(buffer, 3))
    bench.uploader.upload(upload_of(8), stopped_clip(buffer, 2))
    await wait_until(lambda: ("stopped", 8) in bench.log)
    assert bench.uploader.running == 1
    gate.set()
    await bench.idle()
    bench.uploader.upload(upload_of(9), stopped_clip(buffer, 1))
    await bench.idle()
    assert len(bench.sinks) == 1
    assert bench.agents == 1
    assert bench.sink.credentials is CREDENTIALS
    assert bench.sink.closed == 0
    assert [event for event in bench.events() if event[0] == "stopped"] == [
        ("stopped", 8),
        ("stopped", 7),
        ("stopped", 9),
    ]


async def test_idle_connection_is_closed_after_a_while(
    bench: Bench, clock: Clock
) -> None:
    """Verify a connection no clip uses is not kept with its key for ever."""
    bench.uploader.upload(upload_of(7), stopped_clip(recording_of(1), 1))
    await bench.idle()
    assert bench.sink.closed == 0
    clock.advance(ingest.KEEPALIVE + 1)
    await wait_until(lambda: bench.sink.closed == 1)
    # The next clip connects anew.
    bench.uploader.upload(upload_of(8), stopped_clip(recording_of(1), 1))
    await bench.idle()
    assert len(bench.sinks) == 2
    assert bench.events()[-1] == ("stopped", 8)
    await bench.uploader.close()
    assert [sink.closed for sink in bench.sinks] == [1, 1]


async def test_connection_in_use_is_kept(bench: Bench, clock: Clock) -> None:
    """Verify the time a connection is kept counts from its last clip."""
    sink = bench.sink
    bench.uploader.upload(upload_of(7), stopped_clip(recording_of(1), 1))
    await bench.idle()
    clock.advance(ingest.KEEPALIVE / 2)
    sink.gates["session_8/video/segment_1001"] = gate = asyncio.Event()
    bench.uploader.upload(upload_of(8), stopped_clip(recording_of(1), 1))
    await wait_until(lambda: len(sink.held) == 1)
    clock.advance(ingest.KEEPALIVE)
    gate.set()
    await bench.idle()
    assert bench.events()[-1] == ("stopped", 8)
    clock.advance(ingest.KEEPALIVE / 2)
    # Room for a timer that still counted from the first clip.
    for _ in range(3):
        await asyncio.sleep(0)
    assert sink.closed == 0
    assert len(bench.sinks) == 1
    clock.advance(ingest.KEEPALIVE)
    await wait_until(lambda: sink.closed == 1)


async def test_expired_connection_that_a_clip_took_is_kept(bench: Bench) -> None:
    """Verify a timer that fires as a clip takes the connection changes nothing."""
    bench.sink.gates["session_8/index"] = gate = asyncio.Event()
    bench.uploader.upload(upload_of(), stopped_clip(recording_of(1), 1))
    await bench.idle()
    bench.uploader.upload(upload_of(8), stopped_clip(recording_of(1), 1))
    await wait_until(lambda: len(bench.sink.held) == 1)
    (lease,) = bench.uploader._leases
    bench.uploader._expire(lease)
    assert bench.uploader._leases == [lease]
    gate.set()
    await bench.idle()
    assert bench.sink.closed == 0
    assert ("stopped", 8) in bench.log


async def test_close_ends_the_wait_of_an_idle_connection(
    bench: Bench, clock: Clock
) -> None:
    sink = bench.sink
    bench.uploader.upload(upload_of(7), stopped_clip(recording_of(1), 1))
    await bench.idle()
    lease = bench.uploader._leases[0]
    assert lease.expiry is not None
    await bench.uploader.close()
    assert lease.expiry is None
    assert sink.closed == 1


async def test_clips_at_once_are_bounded(bench: Bench) -> None:
    """Verify the uploader refuses a clip while it uploads as many as it may."""
    buffer = recording_of(2)
    bench.sink.gates["segment_1002"] = gate = asyncio.Event()
    for number in range(1, MAX_UPLOADS + 1):
        bench.uploader.upload(upload_of(number), stopped_clip(buffer, 2))
    refused = buffer.clip(T0)
    with pytest.raises(RuntimeError, match="no more clips at once"):
        bench.uploader.upload(upload_of(MAX_UPLOADS + 1), refused)
    assert bench.uploader.running == MAX_UPLOADS == 8
    # The clip stays the caller's, which ends it.
    assert not refused.ended
    refused.close()
    gate.set()
    await bench.idle()
    # There is room again once a clip has ended.
    bench.uploader.upload(upload_of(MAX_UPLOADS + 1), stopped_clip(buffer, 1))
    await bench.idle()
    stopped = [event[1] for event in bench.events() if event[0] == "stopped"]
    assert sorted(stopped) == list(range(1, MAX_UPLOADS + 2))
    assert not [event for event in bench.events() if event[0] == "failed"]


async def test_new_credentials_get_a_new_connection(bench: Bench) -> None:
    """Verify the connection of replaced credentials closes with its last clip."""
    first = bench.sink
    first.gates["segment_1002"] = gate = asyncio.Event()
    bench.uploader.upload(upload_of(7), stopped_clip(recording_of(2), 2))
    await wait_until(lambda: ("put", "session_7/video/segment_1001.m4s") in bench.log)
    renewed = credentials_of("other")
    bench.uploader.upload(upload_of(8, renewed), stopped_clip(recording_of(1), 1))
    await wait_until(lambda: ("stopped", 8) in bench.log)
    assert len(bench.sinks) == 2
    second = bench.sinks[1]
    assert (first.credentials, second.credentials) == (CREDENTIALS, renewed)
    assert (first.closed, second.closed) == (0, 0)
    gate.set()
    await bench.idle()
    assert ("stopped", 7) in bench.log
    assert (first.closed, second.closed) == (1, 0)
    assert bench.agents == 2


async def test_close_waits_for_a_connection_that_is_being_closed(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify close returns once every connection is closed, not before."""
    first = bench.sink
    release = asyncio.Event()
    state: list[str] = []

    async def slow_close() -> None:
        state.append("closing")
        await release.wait()
        state.append("closed")

    monkeypatch.setattr(first, "close", slow_close)
    first.gates["segment_1002"] = gate = asyncio.Event()
    bench.uploader.upload(upload_of(7), stopped_clip(recording_of(2), 2))
    await wait_until(lambda: ("put", "session_7/video/segment_1001.m4s") in bench.log)
    renewed = credentials_of("other")
    bench.uploader.upload(upload_of(8, renewed), stopped_clip(recording_of(1), 1))
    await wait_until(lambda: ("stopped", 8) in bench.log)
    # Clip 7 ends and closes the connection of the replaced credentials.
    gate.set()
    await wait_until(lambda: state == ["closing"])
    closing = asyncio.ensure_future(bench.uploader.close())
    await bench.idle()
    # Room for a close that does not wait to return.
    for _ in range(5):
        await asyncio.sleep(0)
    assert not closing.done()
    release.set()
    await closing
    assert state == ["closing", "closed"]
    assert bench.sinks[1].closed == 1


async def test_failing_close_is_not_fatal(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fail() -> None:
        raise OSError("gone")

    monkeypatch.setattr(bench.sink, "close", fail)
    bench.uploader.upload(upload_of(), stopped_clip(recording_of(1), 1))
    await bench.idle()
    await bench.uploader.close()


# --- The real connection -----------------------------------------------------


def test_uploader_needs_the_recording_extra(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    def missing() -> None:
        raise ImportError("Uploading clips needs the Recording extra")

    monkeypatch.setattr(ingest, "_httpx", missing)
    with pytest.raises(ImportError, match="Recording extra"):
        ClipUploader(cast(BufferController, bench.controller), user_agent=AGENT)
    # A connection of the caller's needs nothing.
    bench.make()


def test_default_connection_is_an_ingest_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    monkeypatch.setattr(
        ingest, "IngestClient", lambda *args, **kwargs: made.append((args, kwargs))
    )
    credentials = UploadCredentials(
        CREDENTIALS.client_key,
        b"certificate",
        b"authority",
        CAMERA_KEY,
        KEY_NUMBER,
        CREDENTIALS.publishing_point,
        (b"one", b"two"),
    )
    clip_upload._ingest_client(credentials, AGENT)
    clip_upload._ingest_client(CREDENTIALS, AGENT)
    assert made == [
        (
            (CREDENTIALS.publishing_point, CREDENTIALS.client_key, b"certificate"),
            {
                "user_agent": AGENT,
                "timeout": ingest.DEFAULT_TIMEOUT,
                "certificate_chain": [b"authority"],
                "server_authorities": [b"one", b"two"],
            },
        ),
        (
            (CREDENTIALS.publishing_point, CREDENTIALS.client_key, b"certificate"),
            {
                "user_agent": AGENT,
                "timeout": ingest.DEFAULT_TIMEOUT,
                "certificate_chain": [],
                "server_authorities": [],
            },
        ),
    ]


def test_timeout_reaches_the_ingest_client(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify an application can give the uploads more time."""
    made: list[dict[str, Any]] = []
    monkeypatch.setattr(ingest, "require_http2", lambda: None)
    monkeypatch.setattr(
        ingest, "IngestClient", lambda *args, **kwargs: made.append(kwargs)
    )
    controller = cast(BufferController, bench.controller)
    for uploader in (
        ClipUploader(controller, user_agent=AGENT),
        ClipUploader(controller, user_agent=AGENT, timeout=90.0),
    ):
        uploader._sink_factory(CREDENTIALS, AGENT)
    assert [kwargs["timeout"] for kwargs in made] == [ingest.DEFAULT_TIMEOUT, 90.0]


def test_closing_playlist_has_time_for_a_new_connection() -> None:
    """Verify the time to close a clip covers connecting anew.

    The object that was on its way when the uploader closed was cancelled,
    which costs its connection.
    """
    assert clip_upload.CLOSE_TIMEOUT > ingest.DEFAULT_CONNECT_TIMEOUT
