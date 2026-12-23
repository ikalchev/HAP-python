"""Clip uploads: sessions, cuts, failures and connections, without a network."""

from __future__ import annotations

import asyncio
import logging
import math
from typing import Any

import pytest

from pyhap.media import _cmaf as cmaf
from pyhap.media._clip_upload import ingest, uploader as clip_upload
from pyhap.media._clip_upload.ingest import IngestError, PutResult
from pyhap.media._clip_upload.uploader import (
    _MAX_UPLOADS,
    _TARGET_DURATION,
)
from pyhap.media.clip_buffer import ClipBuffer
from tests.clip_media import INIT, T0, seconds, unseal
from tests.media_peer import wait_until

from .bench import (
    AGENT,
    CAMERA_KEY,
    CREDENTIALS,
    KEY,
    SENSOR,
    Bench,
    Log,
    Sink,
    credentials_of,
    payload,
    recording_of,
    start_time,
    stopped_clip,
    upload_of,
)
from .hub import TOKEN

# The upload needs the Recording extra.
pytest.importorskip("httpx")
pytest.importorskip("h2")

pytestmark = pytest.mark.timeout(30)

INFO = cmaf.parse_init(INIT)
PLAYLIST = "video/index.m3u8"
INIT_NAME = "video/video.init"


# --- One clip ----------------------------------------------------------------


async def test_clip_is_cut_out_of_the_recording(
    bench: Bench, caplog: pytest.LogCaptureFixture
) -> None:
    """Verify a clip holds what the hub's Start and Stop say."""
    caplog.set_level(logging.DEBUG)
    bench.uploader.clip_buffer = recording_of(5)
    first, second = upload_of(7), upload_of(8)
    first.start = T0 + seconds(2.0)
    for upload in (first, second):
        bench.uploader.start(upload)
    first.stop = T0 + seconds(6.0)
    bench.uploader.stop(first)
    await wait_until(lambda: ("stopped", 7) in bench.log)
    assert [
        unseal(KEY, bench.sink.body(f"session_7/video/{cmaf.segment_name(index)}"))
        for index in range(2)
    ] == [payload(1), payload(2)]
    # The other clip goes on.
    await wait_until(lambda: bench.uploader.running == 1)
    second.stop = T0 + seconds(2.0)
    bench.uploader.stop(second)
    await bench.idle()
    assert "Stop for clip" not in caplog.text
    bench.uploader.stop(first)
    assert "Stop for clip 7, which has ended" in caplog.text


async def test_clip_is_sent_in_order(bench: Bench) -> None:
    """Verify the objects of a clip, their order and the events around them."""
    bench.upload(upload_of(), stopped_clip(recording_of(3), 3))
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
        cmaf.media_playlist("video", KEY, _TARGET_DURATION).encode()
    )
    assert sink.body(f"session_7/{PLAYLIST}") == (
        cmaf.media_playlist("video", KEY, _TARGET_DURATION, [2.0, 2.0, 2.0]).encode()
    )
    assert unseal(KEY, sink.body(f"session_7/{INIT_NAME}")) == (cmaf.cmaf_header(INIT))
    for index in range(3):
        sealed = sink.body(f"session_7/video/{cmaf.segment_name(index)}")
        assert unseal(KEY, sealed) == payload(index)
    # Nothing left the camera unsealed.
    for _, body, _ in sink.objects:
        assert payload(0)[:16] not in body
        assert INIT[:64] not in body
    assert bench.sink.agent == AGENT


async def test_upload_runs_while_the_clip_is_recorded(bench: Bench) -> None:
    """Verify fragments go out as they arrive, before the hub stops the clip."""
    buffer = recording_of(2)
    clip = buffer.clip(T0)
    bench.upload(upload_of(), clip)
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
    uploader = bench.make(sensor_id=None)
    bench.upload(upload_of(), stopped_clip(recording_of(1), 1), uploader)
    await bench.idle(uploader)
    assert b"sensor" not in bench.sink.body("session_7/index.m3u8").lower()


async def test_target_duration_covers_the_first_fragment(bench: Bench) -> None:
    bench.upload(upload_of(), stopped_clip(recording_of(2, 17.5), 2, 17.5))
    await bench.idle()
    assert b"#EXT-X-TARGETDURATION:18\n" in bench.sink.body(f"session_7/{PLAYLIST}", 0)
    assert bench.sink.body(f"session_7/{PLAYLIST}") == (
        cmaf.media_playlist("video", KEY, 18, [17.5, 17.5]).encode()
    )


async def test_fragments_of_different_lengths_are_one_clip(bench: Bench) -> None:
    """Verify a camera that moves its keyframes apart gets one clip, not many."""
    buffer = ClipBuffer(stop_grace=0.05)
    buffer.begin(INIT)
    lengths = [2.0, 8.0, 2.0, 10.0, 2.0]
    for index, length in enumerate(lengths):
        buffer.add(T0 + seconds(sum(lengths[:index])), length, payload(index))
    bench.upload(upload_of(), stopped_clip(buffer, 1, sum(lengths)))
    await bench.idle()
    assert bench.events() == [("started", 7), ("stopped", 7)]
    assert bench.sink.body(f"session_7/{PLAYLIST}") == (
        cmaf.media_playlist("video", KEY, _TARGET_DURATION, lengths).encode()
    )


async def test_clip_without_fragments_is_reported_failed(
    bench: Bench, caplog: pytest.LogCaptureFixture
) -> None:
    """Verify a clip of fragments the camera does not hold sends nothing."""
    caplog.set_level(logging.INFO)
    clip = ClipBuffer().clip(T0)
    assert clip.reason == "no recording"
    bench.upload(upload_of(), clip)
    await bench.idle()
    assert bench.log == [("failed", 7)]
    assert "Clip 7 has no fragment" in caplog.text


async def test_clip_that_ends_early_is_finished(
    bench: Bench, caplog: pytest.LogCaptureFixture
) -> None:
    """Verify what was sent of a clip whose recording stalls is kept."""
    buffer = recording_of(2, fragment_timeout=0.05)
    clip = buffer.clip(T0)
    bench.upload(upload_of(), clip)
    await bench.idle()
    assert bench.events() == [("started", 7), ("stopped", 7)]
    assert bench.sink.body(f"session_7/{PLAYLIST}") == (
        cmaf.media_playlist("video", KEY, _TARGET_DURATION, [2.0, 2.0]).encode()
    )
    assert "Clip 7 ended early: no fragment in time" in caplog.text


async def test_clip_that_fell_behind_is_reported_failed(
    bench: Bench, caplog: pytest.LogCaptureFixture
) -> None:
    """Verify a clip that lost fragments it could not send in time fails."""
    buffer = recording_of(2, max_bytes=5000)
    clip = buffer.clip(T0)
    bench.sink.gates["segment_1001"] = gate = asyncio.Event()
    bench.upload(upload_of(), clip)
    await wait_until(lambda: bench.sink.held == ["session_7/video/segment_1001.m4s"])
    # More than the clip may keep while its first fragment is on its way.
    for index in range(2, 6):
        buffer.add(T0 + seconds(2.0 * index), 2.0, payload(index))
    assert clip.reason == "the reader fell behind"
    gate.set()
    await bench.idle()
    assert bench.events() == [("started", 7), ("failed", 7)]
    # The closing playlist names what is there, the event says it is not all.
    assert (
        bench.sink.body(f"session_7/{PLAYLIST}")
        == cmaf.media_playlist("video", KEY, _TARGET_DURATION, [2.0]).encode()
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
    bench.upload(upload_of(), clip, uploader)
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
        ("failed", 101),
    ]


# --- The five minute cut -----------------------------------------------------


async def test_long_clip_is_cut(bench: Bench) -> None:
    """Verify a clip carries on under a new session number at its bound."""
    uploader = bench.make(max_clip_seconds=6.0)
    buffer = recording_of(5)
    clip = buffer.clip(T0)
    bench.upload(upload_of(), clip, uploader)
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
        cmaf.media_playlist("video", KEY, _TARGET_DURATION, [2.0, 2.0, 2.0]).encode()
    )
    assert start_time(sink.body("session_101/index.m3u8")) == (
        cmaf.start_time_text(cmaf.unix_time(cut))
    )
    assert unseal(KEY, sink.body(f"session_101/{INIT_NAME}")) == (
        cmaf.cmaf_header(INIT)
    )
    assert unseal(KEY, sink.body("session_101/video/segment_1001.m4s")) == (payload(3))
    # The clips meet end to end, no fragment is in both or in neither.
    clip.stop(T0 + seconds(10.0))
    await bench.idle(uploader)
    assert sink.paths().count("session_101/video/segment_1002.m4s") == 1
    assert "session_101/video/segment_1003.m4s" not in sink.paths()
    assert "session_7/video/segment_1004.m4s" not in sink.paths()
    assert sink.body(f"session_101/{PLAYLIST}") == (
        cmaf.media_playlist("video", KEY, _TARGET_DURATION, [2.0, 2.0]).encode()
    )
    assert bench.events()[-1] == ("stopped", 101)
    assert len(bench.sinks) == 1


async def test_long_clip_is_cut_again(bench: Bench) -> None:
    uploader = bench.make(max_clip_seconds=4.0)
    bench.upload(upload_of(), stopped_clip(recording_of(5), 5), uploader)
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
    bench.upload(started, stopped_clip(recording_of(5), 4), uploader)
    await bench.idle(uploader)
    assert bench.events() == [
        ("started", 7),
        ("stopped", 7),
        ("continued", 7, 101, T0 + seconds(6.0)),
        ("started", 101),
        ("stopped", 101),
    ]
    assert bench.sink.body(f"session_101/{PLAYLIST}") == (
        cmaf.media_playlist("video", KEY, _TARGET_DURATION, [2.0]).encode()
    )


async def test_fragment_longer_than_the_target_starts_a_clip(bench: Bench) -> None:
    """Verify the closing playlist never states a longer target than the opening."""
    buffer = ClipBuffer(stop_grace=0.05)
    buffer.begin(INIT)
    buffer.add(T0, 2.0, payload(0))
    buffer.add(T0 + seconds(2.0), 18.0, payload(1))
    bench.upload(upload_of(), stopped_clip(buffer, 1, 20.0))
    await bench.idle()
    assert bench.events() == [
        ("started", 7),
        ("stopped", 7),
        ("continued", 7, 101, T0 + seconds(2.0)),
        ("started", 101),
        ("stopped", 101),
    ]
    assert bench.sink.body(f"session_101/{PLAYLIST}") == (
        cmaf.media_playlist("video", KEY, 18, [18.0]).encode()
    )


async def test_fragment_half_a_second_over_the_target_starts_a_clip(
    bench: Bench,
) -> None:
    """Verify a fragment the playlist counts as too long is not taken."""
    buffer = ClipBuffer(stop_grace=0.05)
    buffer.begin(INIT)
    buffer.add(T0, 2.0, payload(0))
    length = _TARGET_DURATION + 0.5
    buffer.add(T0 + seconds(2.0), length, payload(1))
    bench.upload(upload_of(), stopped_clip(buffer, 1, 2.0 + length))
    await bench.idle()
    assert bench.events() == [
        ("started", 7),
        ("stopped", 7),
        ("continued", 7, 101, T0 + seconds(2.0)),
        ("started", 101),
        ("stopped", 101),
    ]
    assert bench.sink.body(f"session_101/{PLAYLIST}") == (
        cmaf.media_playlist("video", KEY, _TARGET_DURATION + 1, [length]).encode()
    )


# --- Failures ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "events"),
    [
        ("session_7/index.m3u8", [("failed", 7)]),
        (INIT_NAME, [("failed", 7)]),
        ("segment_1001", [("started", 7), ("failed", 7)]),
    ],
)
async def test_refused_object_drops_the_clip(
    bench: Bench, caplog: pytest.LogCaptureFixture, path: str, events: Log
) -> None:
    """Verify a clip is dropped and reported once an object is not taken."""
    bench.sink.refused[path] = PutResult(503, 4)
    clip = stopped_clip(recording_of(3), 3)
    bench.upload(upload_of(), clip)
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
    bench.upload(upload_of(), clip)
    await wait_until(lambda: len(bench.sink.held) == 1)
    bench.sink.refused["segment_1003"] = PutResult(0, 6, "ConnectError")
    if not taken:
        bench.sink.refused[PLAYLIST] = PutResult(503, 6)
    gate.set()
    await bench.idle()
    # Closed before the hub hears that the clip failed.
    assert bench.log[-2:] == [
        ("put", f"session_7/{PLAYLIST}"),
        ("failed", 7),
    ]
    assert bench.events() == [("started", 7), ("failed", 7)]
    assert clip.reason == "closed"
    playlist = bench.sink.body(f"session_7/{PLAYLIST}")
    assert (
        playlist
        == cmaf.media_playlist(
            "video", KEY, _TARGET_DURATION, [2.0, 2.0] if taken else None
        ).encode()
    )
    # The clip has had its warning, this one is for the curious.
    unclosed = [
        record.levelname
        for record in caplog.records
        if "stays without a closing playlist" in record.getMessage()
    ]
    assert unclosed == ([] if taken else ["DEBUG"])


@pytest.mark.parametrize("abort", [True, False])
async def test_uploader_closes_while_a_failed_clip_is_closed(
    bench: Bench, abort: bool
) -> None:
    """Verify the failed clip is reported once, and not after an abort."""
    bench.sink.gates["segment_1002"] = gate = asyncio.Event()
    clip = recording_of(3).clip(T0)
    bench.upload(upload_of(), clip)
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
    failed = [] if abort else [("failed", 7)]
    assert bench.events() == [("started", 7), *failed]
    assert bench.uploader.running == 0
    assert bench.sink.closed == 1


async def test_clip_dropped_while_its_connection_closes(bench: Bench) -> None:
    """Verify a connection that is being closed is closed to the end."""
    closing, gate = asyncio.Event(), asyncio.Event()
    closed: list[bool] = []

    async def close() -> None:
        closing.set()
        await gate.wait()
        closed.append(True)

    bench.sink.close = close  # type: ignore[method-assign]
    bench.upload(upload_of(), stopped_clip(recording_of(1), 1))
    await closing.wait()
    bench.uploader.abort()
    ending = asyncio.ensure_future(bench.uploader.close())
    # Room for a close that does not wait to return.
    for _ in range(5):
        await asyncio.sleep(0)
    assert not ending.done()
    assert bench.uploader.running == 1
    gate.set()
    await ending
    assert closed == [True]
    assert bench.uploader.running == 0


@pytest.mark.parametrize("path", ["session_7/index.m3u8", "segment_1002"])
async def test_refused_credentials_are_reported(bench: Bench, path: str) -> None:
    """Verify the controller hears of a 401, so it can ask for new credentials."""
    bench.sink.refused[path] = PutResult(401)
    bench.upload(upload_of(), stopped_clip(recording_of(3), 3))
    await bench.idle()
    # Without a closing playlist, which would be refused as well.
    assert path in bench.log[-3][1]
    assert bench.log[-2:] == [
        ("failed", 7),
        ("unauthorized", CREDENTIALS),
    ]


async def test_unanswered_object_drops_the_clip(
    bench: Bench, caplog: pytest.LogCaptureFixture
) -> None:
    bench.sink.refused["segment_1001"] = PutResult(0, 4, "ConnectTimeout")
    bench.upload(upload_of(), stopped_clip(recording_of(2), 2))
    await bench.idle()
    assert bench.events() == [("started", 7), ("failed", 7)]
    assert "was answered ConnectTimeout" in caplog.text


async def test_error_drops_the_clip(
    bench: Bench, caplog: pytest.LogCaptureFixture
) -> None:
    bench.sink.errors["segment_1002"] = IngestError(
        "the TLS credentials cannot be loaded"
    )
    clip = recording_of(3).clip(T0)
    bench.upload(upload_of(), clip)
    await bench.idle()
    assert bench.events() == [("started", 7), ("failed", 7)]
    assert clip.reason == "closed"
    assert "the TLS credentials cannot be loaded" in caplog.text


async def test_failed_closing_playlist_fails_the_clip(bench: Bench) -> None:
    """Verify a cut whose closing playlist is refused ends the whole clip."""
    uploader = bench.make(max_clip_seconds=4.0)
    bench.sink.gates["segment_1002"] = gate = asyncio.Event()
    clip = recording_of(4).clip(T0)
    bench.upload(upload_of(), clip, uploader)
    await wait_until(lambda: ("put", "session_7/video/segment_1001.m4s") in bench.log)
    bench.sink.refused[PLAYLIST] = PutResult(500, 4)
    gate.set()
    await bench.idle(uploader)
    assert bench.log[-2] == ("put", f"session_7/{PLAYLIST}")
    assert bench.events() == [("started", 7), ("failed", 7)]
    assert clip.ended


async def test_failed_cut_does_not_fail_the_part_that_is_complete(
    bench: Bench, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify an error between two sessions is not reported for the first."""
    uploader = bench.make(max_clip_seconds=4.0)
    monkeypatch.setattr(bench.controller, "continue_upload", None)
    clip = stopped_clip(recording_of(3), 3)
    bench.upload(upload_of(), clip, uploader)
    await bench.idle(uploader)
    assert bench.events() == [("started", 7), ("stopped", 7)]
    assert "Dropping clip 7, its upload failed" in caplog.text
    assert clip.ended


async def test_failed_report_does_not_crash(
    bench: Bench, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    bench.sink.refused["segment"] = PutResult(500, 4)
    monkeypatch.setattr(bench.controller, "session_failed", None)
    bench.upload(upload_of(), stopped_clip(recording_of(1), 1))
    await bench.idle()
    assert "Could not report the failed clip 7" in caplog.text
    assert "crashed" not in caplog.text


# --- Shutdown and unpairing --------------------------------------------------


async def test_close_ends_the_uploads(
    bench: Bench, caplog: pytest.LogCaptureFixture
) -> None:
    """Verify shutdown ends a started session with the fragments sent."""
    caplog.set_level(logging.INFO)
    sink = bench.sink
    sink.gates["segment_1002"] = asyncio.Event()
    started, opening = recording_of(3).clip(T0), recording_of(3).clip(T0)
    bench.upload(upload_of(7), started)
    await wait_until(lambda: ("put", "session_7/video/segment_1001.m4s") in bench.log)
    sink.gates["session_8/index"] = asyncio.Event()
    bench.upload(upload_of(8), opening)
    waiting = recording_of(0).clip(T0)
    bench.upload(upload_of(9), waiting)
    await wait_until(lambda: "session_8/index.m3u8" in sink.held)
    assert bench.uploader.running == 3
    await bench.uploader.close()
    assert bench.uploader.running == 0
    assert "Clip 7 uploaded: 1 fragments, 2.0 s" in caplog.text
    # Session 8 had not started, clip 9 had no fragment yet.
    assert bench.events() == [
        ("started", 7),
        ("stopped", 7),
        ("failed", 8),
        ("failed", 9),
    ]
    assert sink.body(f"session_7/{PLAYLIST}") == (
        cmaf.media_playlist("video", KEY, _TARGET_DURATION, [2.0]).encode()
    )
    assert "session_7/video/segment_1002.m4s" not in sink.paths()
    assert started.ended and opening.ended and waiting.ended
    assert [connection.closed for connection in bench.sinks] == [1, 1, 1]
    with pytest.raises(RuntimeError, match="closed"):
        bench.uploader.start(upload_of(10))
    await bench.uploader.close()
    assert [connection.closed for connection in bench.sinks] == [1, 1, 1]


async def test_uploader_takes_clips_again(bench: Bench) -> None:
    """Verify an uploader that is opened again leaves the old clips to end."""
    gate = await closing_playlist_on_its_way(bench)
    closing = asyncio.ensure_future(bench.uploader.close())
    held = bench.sink.held
    await wait_until(lambda: held.count(f"session_7/{PLAYLIST}") == 2)
    # Whoever closed it gave up waiting and starts it again.
    closing.cancel()
    bench.uploader.open()
    bench.upload(upload_of(8), recording_of(0).clip(T0))
    again = asyncio.ensure_future(bench.uploader.close())
    await wait_until(lambda: ("failed", 8) in bench.log or bench.uploader.running == 1)
    assert not again.done()
    gate.set()
    await again
    assert sorted(bench.events()) == [("failed", 8), ("started", 7), ("stopped", 7)]
    assert bench.uploader.running == 0


async def test_close_right_after_a_clip_was_taken(bench: Bench) -> None:
    """Verify a clip whose upload has not run yet is ended and reported."""
    buffer = recording_of(2)
    clip = buffer.clip(T0)
    bench.upload(upload_of(), clip)
    await bench.uploader.close()
    assert bench.uploader.running == 0
    assert clip.ended
    # The recording feeds the clip no more.
    assert buffer.clips == ()
    assert bench.log == [("failed", 7)]
    assert bench.sinks == []
    await bench.uploader.close()
    assert bench.log == [("failed", 7)]


async def test_close_before_the_first_fragment_is_sent(bench: Bench) -> None:
    """Verify a session the publishing point holds no fragment of fails."""
    bench.sink.gates["segment_1001"] = asyncio.Event()
    bench.upload(upload_of(), recording_of(2).clip(T0))
    await wait_until(lambda: ("started", 7) in bench.log)
    await bench.uploader.close()
    assert bench.events() == [("started", 7), ("failed", 7)]
    assert bench.sink.paths().count(f"session_7/{PLAYLIST}") == 1


async def closing_playlist_on_its_way(bench: Bench) -> asyncio.Event:
    """Start clip 7 and return the gate its closing playlist waits at."""
    sink = bench.sink
    sink.gates["segment_1002"] = segment = asyncio.Event()
    bench.upload(upload_of(), stopped_clip(recording_of(2), 2))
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
        cmaf.media_playlist("video", KEY, _TARGET_DURATION, [2.0, 2.0]).encode()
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
    bench.upload(upload_of(), recording_of(3).clip(T0))
    await wait_until(lambda: ("put", "session_7/video/segment_1001.m4s") in bench.log)
    sink.refused[PLAYLIST] = PutResult(503, 4)
    await bench.uploader.close()
    assert bench.events() == [("started", 7), ("failed", 7)]
    assert "Clip 7 stays without a closing playlist" in caplog.text
    assert "answered 503" in caplog.text
    assert sink.closed == 1


async def test_close_does_not_wait_for_a_stuck_closing_playlist(
    bench: Bench, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(clip_upload, "_CLOSE_TIMEOUT", 0.05)
    sink = bench.sink
    sink.gates["segment_1002"] = asyncio.Event()
    bench.upload(upload_of(), recording_of(3).clip(T0))
    await wait_until(lambda: ("put", "session_7/video/segment_1001.m4s") in bench.log)
    sink.gates[PLAYLIST] = asyncio.Event()
    await asyncio.wait_for(bench.uploader.close(), 2)
    assert bench.events() == [("started", 7), ("failed", 7)]
    assert "Clip 7 stays without a closing playlist: TimeoutError" in caplog.text
    assert sink.closed == 1


async def test_close_without_uploads(bench: Bench) -> None:
    await bench.uploader.close()
    assert bench.sinks == []


async def test_abort_drops_the_uploads_silently(bench: Bench) -> None:
    """Verify unpairing cancels the uploads and closes their connection."""
    bench.sink.gates["segment_1002"] = asyncio.Event()
    clip = recording_of(3).clip(T0)
    bench.upload(upload_of(), clip)
    await wait_until(lambda: ("put", "session_7/video/segment_1001.m4s") in bench.log)
    bench.uploader.abort()
    await bench.idle()
    await wait_until(lambda: bench.sink.closed == 1)
    assert bench.events() == [("started", 7)]
    assert clip.ended
    # The uploader goes on with the next credentials, on a new connection.
    bench.upload(upload_of(8), stopped_clip(recording_of(1), 1))
    await bench.idle()
    assert bench.events()[1:] == [("started", 8), ("stopped", 8)]
    assert len(bench.sinks) == 2
    await bench.uploader.close()
    assert [sink.closed for sink in bench.sinks] == [1, 1]


async def test_abort_twice_drops_the_uploads_once(bench: Bench) -> None:
    """Verify an abort leaves the uploads alone that are on their way out."""
    bench.sink.gates["segment_1001"] = asyncio.Event()
    bench.upload(upload_of(), recording_of(2).clip(T0))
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
    bench.upload(upload_of(), stopped_clip(recording_of(1), 1))
    await bench.idle()
    assert "The upload of a clip crashed" in caplog.text
    assert "ZeroDivisionError" in caplog.text


async def test_connection_that_does_not_come_about_fails_the_clip(
    bench: Bench, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify credentials no connection can be made with fail the clip."""

    def refuse(*_: Any) -> Sink:
        raise ValueError("the client certificate is not for the client key")

    monkeypatch.setattr(bench.uploader, "_connect", refuse)
    clip = stopped_clip(recording_of(1), 1)
    bench.upload(upload_of(), clip)
    await bench.idle()
    assert bench.events() == [("failed", 7)]
    assert clip.ended
    assert "Dropping clip 7" in caplog.text


async def test_abort_right_after_a_clip_was_taken(bench: Bench) -> None:
    """Verify a clip whose upload has not run yet is ended without a word."""
    buffer = recording_of(2)
    clip = buffer.clip(T0)
    bench.upload(upload_of(), clip)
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
    bench.upload(upload_of(7), clip)
    await wait_until(lambda: ("put", "session_7/video/segment_1001.m4s") in bench.log)
    bench.upload(upload_of(8), recording_of(1).clip(T0))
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


# --- Connections -------------------------------------------------------------


async def test_each_clip_has_its_own_connection(bench: Bench) -> None:
    """Verify a clip that is held up holds up no other clip."""
    buffer = recording_of(3)
    bench.sink.gates["session_7/video/segment_1003"] = gate = asyncio.Event()
    bench.upload(upload_of(7), stopped_clip(buffer, 3))
    await wait_until(lambda: len(bench.sink.held) == 1)
    renewed = credentials_of("other")
    bench.upload(upload_of(8, renewed), stopped_clip(buffer, 2))
    await wait_until(lambda: ("stopped", 8) in bench.log)
    await wait_until(lambda: bench.uploader.running == 1)
    first, second = bench.sinks
    assert (first.credentials, second.credentials) == (CREDENTIALS, renewed)
    # Closed with its clip, the other one goes on.
    assert (first.closed, second.closed) == (0, 1)
    gate.set()
    await bench.idle()
    assert ("stopped", 7) in bench.log
    assert (first.closed, second.closed) == (1, 1)
    assert bench.agents == 2


async def test_clips_at_once_are_bounded(bench: Bench) -> None:
    """Verify the uploader refuses a clip while it uploads as many as it may."""
    buffer = recording_of(2)
    bench.sink.gates["segment_1002"] = gate = asyncio.Event()
    for number in range(1, _MAX_UPLOADS + 1):
        bench.upload(upload_of(number), stopped_clip(buffer, 2))
    with pytest.raises(RuntimeError, match="no more clips at once"):
        bench.uploader.start(upload_of(_MAX_UPLOADS + 1))
    assert bench.uploader.running == _MAX_UPLOADS == 8
    gate.set()
    await bench.idle()
    # There is room again once a clip has ended.
    bench.upload(upload_of(_MAX_UPLOADS + 1), stopped_clip(buffer, 1))
    await bench.idle()
    stopped = [event[1] for event in bench.events() if event[0] == "stopped"]
    assert sorted(stopped) == list(range(1, _MAX_UPLOADS + 2))
    assert not [event for event in bench.events() if event[0] == "failed"]


async def test_failing_close_is_not_fatal(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fail() -> None:
        raise OSError("gone")

    monkeypatch.setattr(bench.sink, "close", fail)
    bench.upload(upload_of(), stopped_clip(recording_of(1), 1))
    await bench.idle()
    await bench.uploader.close()


# --- The real connection -----------------------------------------------------


def test_closing_playlist_has_time_for_a_new_connection() -> None:
    """Verify the time to close a clip covers connecting anew.

    The object that was on its way when the uploader closed was cancelled,
    which costs its connection.
    """
    assert clip_upload._CLOSE_TIMEOUT > ingest.DEFAULT_CONNECT_TIMEOUT
