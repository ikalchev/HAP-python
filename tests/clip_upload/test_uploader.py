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
from pyhap.media._clip_upload.uploader import _MAX_UPLOADS
from pyhap.media.clip_buffer import Clip, ClipBuffer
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
    media_playlist,
    payload,
    playlist,
    recording_of,
    segment,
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
INDEX = "session_7/index.m3u8"
INIT_NAME = "session_7/video/video.init"


async def half_sent(bench: Bench) -> Clip:
    """Clip 7 of three fragments, the first one sent and the second held."""
    bench.hold(segment(1))
    clip = recording_of(3).clip(T0)
    bench.upload(clip)
    await bench.logged(segment(0))
    await bench.held(segment(1))
    return clip


async def closing(bench: Bench) -> tuple[asyncio.Event, asyncio.Task[None]]:
    """An uploader that closes as the closing playlist of clip 7 is on its way.

    The playlist was cut off and is held again, until the event is set.
    """
    second = bench.hold(segment(1))
    bench.upload(stopped_clip(recording_of(2)))
    await bench.logged(segment(0))
    # After the opening playlist, so only the closing one waits.
    gate = bench.hold(playlist())
    second.set()
    await bench.held(playlist())
    assert bench.events() == "started 7"
    task = asyncio.ensure_future(bench.uploader.close())
    await bench.held(playlist(), 2)
    return gate, task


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
    await bench.logged("stopped 7")
    sealed = [bench.sink.body(segment(index)) for index in range(2)]
    assert [unseal(KEY, body) for body in sealed] == [payload(1), payload(2)]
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
    bench.upload(stopped_clip(recording_of(3)))
    await bench.idle()
    segments = [segment(index) for index in range(3)]
    assert segments[0] == "session_7/video/segment_1001.m4s"
    assert bench.log == [
        INDEX,
        playlist(),
        INIT_NAME,
        "started 7",
        *segments,
        playlist(),
        "stopped 7",
    ]
    sink = bench.sink
    assert [kind for _, _, kind in sink.objects] == [
        cmaf.PLAYLIST_CONTENT_TYPE,
        cmaf.PLAYLIST_CONTENT_TYPE,
        cmaf.INIT_CONTENT_TYPE,
        *[cmaf.SEGMENT_CONTENT_TYPE] * 3,
        cmaf.PLAYLIST_CONTENT_TYPE,
    ]
    multivariant = sink.body(INDEX)
    assert start_time(multivariant) == cmaf.start_time_text(cmaf.unix_time(T0))
    rate = len(payload(0)) * 8 // 2
    assert (
        f"BANDWIDTH={math.ceil(rate * 1.2)},AVERAGE-BANDWIDTH={rate},"
        f"RESOLUTION={INFO.video.width}x{INFO.video.height},"
        f'CODECS="{INFO.codecs}"\nvideo/index.m3u8'
    ) in multivariant.decode()
    assert str(SENSOR).upper() in multivariant.decode()
    assert sink.body(playlist(), 0) == media_playlist()
    assert sink.body(playlist()) == media_playlist(2.0, 2.0, 2.0)
    assert unseal(KEY, sink.body(INIT_NAME)) == cmaf.cmaf_header(INIT)
    for index, path in enumerate(segments):
        assert unseal(KEY, sink.body(path)) == payload(index)
    # Nothing left the camera unsealed.
    for _, body, _ in sink.objects:
        assert payload(0)[:16] not in body
        assert INIT[:64] not in body
    assert sink.agent == AGENT


async def test_upload_runs_while_the_clip_is_recorded(bench: Bench) -> None:
    """Verify fragments go out as they arrive, before the hub stops the clip."""
    buffer = recording_of(2)
    clip = buffer.clip(T0)
    bench.upload(clip)
    # The newest fragment waits for the next one, or for the stop.
    await wait_until(lambda: len(bench.sink.objects) == 4)
    assert bench.log[3:] == ["started 7", segment(0)]
    buffer.add(T0 + seconds(4.0), 2.0, payload(2))
    await wait_until(lambda: len(bench.sink.objects) == 5)
    assert bench.uploader.running == 1
    clip.stop(T0 + seconds(6.0))
    await bench.idle()
    assert bench.sink.paths()[-2:] == [segment(2), playlist()]
    assert bench.events() == "started 7, stopped 7"
    assert clip.reason == "stopped"


async def test_clip_without_a_sensor(bench: Bench) -> None:
    bench.make(sensor_id=None)
    bench.upload(stopped_clip(recording_of(1)))
    await bench.idle()
    assert b"sensor" not in bench.sink.body(INDEX).lower()


async def test_clip_without_fragments_is_reported_failed(
    bench: Bench, caplog: pytest.LogCaptureFixture
) -> None:
    """Verify a clip of fragments the camera does not hold sends nothing."""
    caplog.set_level(logging.INFO)
    clip = ClipBuffer().clip(T0)
    assert clip.reason == "no recording"
    bench.upload(clip)
    await bench.idle()
    assert bench.log == ["failed 7"]
    assert "Clip 7 has no fragment" in caplog.text


async def test_clip_that_ends_early_is_finished(
    bench: Bench, caplog: pytest.LogCaptureFixture
) -> None:
    """Verify what was sent of a clip whose recording stalls is kept."""
    bench.upload(recording_of(2, fragment_timeout=0.05).clip(T0))
    await bench.idle()
    assert bench.events() == "started 7, stopped 7"
    assert bench.sink.body(playlist()) == media_playlist(2.0, 2.0)
    assert "Clip 7 ended early: no fragment in time" in caplog.text


@pytest.mark.parametrize(
    ("bound", "held", "events"),
    [
        (300.0, 7, "started 7, failed 7"),
        # The part of a cut clip that was complete stays complete.
        (
            2.0,
            101,
            "started 7, stopped 7, continued 7 as 101 at 2 s, started 101, failed 101",
        ),
    ],
)
async def test_clip_that_fell_behind_is_reported_failed(
    bench: Bench, caplog: pytest.LogCaptureFixture, bound: float, held: int, events: str
) -> None:
    """Verify a clip that lost fragments it could not send in time fails."""
    bench.make(max_clip_seconds=bound)
    buffer = recording_of(3, max_bytes=7000)
    clip = buffer.clip(T0)
    gate = bench.hold(segment(0, held))
    bench.upload(clip)
    await bench.held(segment(0, held))
    # More than the clip may keep while a fragment is on its way.
    for index in range(3, 7):
        buffer.add(T0 + seconds(2.0 * index), 2.0, payload(index))
    assert clip.reason == "the reader fell behind"
    gate.set()
    await bench.idle()
    assert bench.events() == events
    # The closing playlist names what is there, the event says it is not all.
    assert bench.sink.body(playlist(held)) == media_playlist(2.0)
    assert (
        f"Dropping clip {held}, its upload failed: the upload fell behind"
        in caplog.text
    )
    assert "Traceback" not in caplog.text


# --- The five minute cut -----------------------------------------------------


async def test_long_clip_is_cut(bench: Bench) -> None:
    """Verify a clip carries on under a new session number at its bound."""
    bench.make(max_clip_seconds=6.0)
    clip = recording_of(5).clip(T0)
    bench.upload(clip)
    # Fragment 3 would end 8 s after the clip's start.
    await bench.logged("started 101")
    events = "started 7, stopped 7, continued 7 as 101 at 6 s, started 101"
    assert bench.events() == events
    sink = bench.sink
    assert sink.body(playlist()) == media_playlist(2.0, 2.0, 2.0)
    assert start_time(sink.body("session_101/index.m3u8")) == (
        cmaf.start_time_text(cmaf.unix_time(T0 + seconds(6.0)))
    )
    init = sink.body("session_101/video/video.init")
    assert unseal(KEY, init) == cmaf.cmaf_header(INIT)
    clip.stop(T0 + seconds(10.0))
    await bench.idle()
    assert bench.events() == f"{events}, stopped 101"
    assert len(bench.sinks) == 1


CUT_AT_2 = "started 7, stopped 7, continued 7 as 101 at 2 s, started 101, stopped 101"


@pytest.mark.parametrize(
    ("lengths", "bound", "events", "clips"),
    [
        (
            [2.0] * 5,
            4.0,
            "started 7, stopped 7, continued 7 as 101 at 4 s, started 101, "
            "stopped 101, continued 101 as 102 at 8 s, started 102, stopped 102",
            [([2.0, 2.0], 15), ([2.0, 2.0], 15), ([2.0], 15)],
        ),
        # A camera that moves its keyframes apart gets one clip, not many.
        (
            [2.0, 8.0, 2.0, 10.0, 2.0],
            300.0,
            "started 7, stopped 7",
            [([2.0, 8.0, 2.0, 10.0, 2.0], 15)],
        ),
        # The target covers the first fragment.
        ([17.5, 17.5], 300.0, "started 7, stopped 7", [([17.5, 17.5], 18)]),
        # The closing playlist must not state a longer target than the opening.
        ([2.0, 18.0], 300.0, CUT_AT_2, [([2.0], 15), ([18.0], 18)]),
        # A playlist counts half a second as a whole one.
        ([2.0, 15.4], 300.0, "started 7, stopped 7", [([2.0, 15.4], 15)]),
        ([2.0, 15.5], 300.0, CUT_AT_2, [([2.0], 15), ([15.5], 16)]),
    ],
    ids=["long", "varying", "first", "longer", "just short", "half a second"],
)
async def test_where_a_clip_is_cut(
    bench: Bench,
    lengths: list[float],
    bound: float,
    events: str,
    clips: list[tuple[list[float], int]],
) -> None:
    """Verify the clips a recording is sent as, and that they meet end to end."""
    bench.make(max_clip_seconds=bound)
    bench.upload(stopped_clip(recording_of(lengths)))
    await bench.idle()
    assert bench.events() == events
    sent = []
    for number, (durations, target) in zip((7, 101, 102), clips, strict=False):
        body = bench.sink.body
        assert body(playlist(number), 0) == media_playlist(target=target)
        assert body(playlist(number)) == media_playlist(*durations, target=target)
        sent += [segment(index, number) for index in range(len(durations))]
    assert [path for path in bench.sink.paths() if "segment" in path] == sent
    assert [unseal(KEY, bench.sink.body(path)) for path in sent] == [
        payload(index) for index in range(len(lengths))
    ]


# --- Failures ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "failure", "events", "message"),
    [
        (INDEX, PutResult(503, 4), "failed 7", "was answered 503"),
        (INIT_NAME, PutResult(503, 4), "failed 7", "was answered 503"),
        (segment(0), PutResult(503, 4), "started 7, failed 7", "was answered 503"),
        (
            segment(0),
            PutResult(0, 4, "ConnectTimeout"),
            "started 7, failed 7",
            "was answered ConnectTimeout",
        ),
        (segment(0), IngestError("no credentials"), "started 7, failed 7", "no cred"),
    ],
)
async def test_object_that_is_not_taken_drops_the_clip(
    bench: Bench,
    caplog: pytest.LogCaptureFixture,
    path: str,
    failure: PutResult | Exception,
    events: str,
    message: str,
) -> None:
    bench.sink.refused[path] = failure
    clip = recording_of(3).clip(T0)
    bench.upload(clip)
    await bench.idle()
    assert bench.events() == events
    # Nothing follows the refused object.
    assert bench.log[-2:] == [path, "failed 7"]
    assert clip.reason == "closed"
    assert "Dropping clip 7, its upload failed" in caplog.text
    assert message in caplog.text
    # An answer says it all.
    assert ("Traceback" in caplog.text) == isinstance(failure, Exception)
    assert TOKEN not in caplog.text
    assert CAMERA_KEY.hex() not in caplog.text


@pytest.mark.parametrize("taken", [True, False])
async def test_failed_clip_is_closed_with_what_was_sent(
    bench: Bench, caplog: pytest.LogCaptureFixture, taken: bool
) -> None:
    """Verify a clip that fails keeps the length of what the service holds."""
    caplog.set_level(logging.DEBUG)
    clip = await half_sent(bench)
    bench.sink.refused[segment(1)] = PutResult(0, 6, "ConnectError")
    if not taken:
        bench.sink.refused[playlist()] = PutResult(503, 6)
    bench.sink.gates[segment(1)].set()
    await bench.idle()
    # Closed before the hub hears that the clip failed.
    assert bench.log[-2:] == [playlist(), "failed 7"]
    assert bench.events() == "started 7, failed 7"
    assert clip.reason == "closed"
    closed = media_playlist(2.0) if taken else media_playlist()
    assert bench.sink.body(playlist()) == closed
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
    clip = await half_sent(bench)
    bench.sink.refused[segment(1)] = PutResult(403)
    bench.hold(playlist())
    bench.sink.gates[segment(1)].set()
    await bench.held(playlist())
    # It keeps no fragments while its playlist is on the way.
    assert clip.ended
    if abort:
        bench.uploader.abort()
    await bench.uploader.close()
    assert bench.events() == ("started 7" if abort else "started 7, failed 7")
    assert bench.uploader.running == 0
    assert bench.sink.closed == 1


async def test_clip_dropped_while_its_connection_closes(bench: Bench) -> None:
    """Verify a connection that is being closed is closed to the end."""
    reached, gate = asyncio.Event(), asyncio.Event()
    closed: list[bool] = []

    async def close() -> None:
        reached.set()
        await gate.wait()
        closed.append(True)

    bench.sink.close = close  # type: ignore[method-assign]
    bench.upload(stopped_clip(recording_of(1)))
    await reached.wait()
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


@pytest.mark.parametrize("path", [INDEX, segment(1)])
async def test_refused_credentials_are_reported(bench: Bench, path: str) -> None:
    """Verify the controller hears of a 401, so it can ask for new credentials."""
    bench.sink.refused[path] = PutResult(401)
    bench.upload(stopped_clip(recording_of(3)))
    await bench.idle()
    # Without a closing playlist, which would be refused as well.
    assert bench.log[-3:] == [path, "failed 7", "unauthorized"]
    assert bench.controller.refused is CREDENTIALS


async def test_credentials_refused_by_the_closing_playlist(bench: Bench) -> None:
    """Verify a 401 counts also when another error had ended the clip."""
    bench.sink.refused[segment(1)] = PutResult(0, 6, "WriteError")
    gate = bench.hold(segment(1))
    bench.upload(stopped_clip(recording_of(3)))
    await bench.held(segment(1))
    bench.sink.refused[playlist()] = PutResult(401)
    gate.set()
    await bench.idle()
    assert bench.controller.refused is CREDENTIALS
    assert bench.events() == "started 7, unauthorized, failed 7"


async def test_failed_closing_playlist_fails_the_clip(bench: Bench) -> None:
    """Verify a cut whose closing playlist is refused ends the whole clip."""
    bench.make(max_clip_seconds=2.0)
    gate = bench.hold(segment(0))
    clip = recording_of(4).clip(T0)
    bench.upload(clip)
    await bench.held(segment(0))
    bench.sink.refused[playlist()] = PutResult(500, 4)
    gate.set()
    await bench.idle()
    assert bench.log[-2:] == [playlist(), "failed 7"]
    assert bench.events() == "started 7, failed 7"
    assert clip.ended


async def test_failed_cut_does_not_fail_the_part_that_is_complete(
    bench: Bench, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify an error between two sessions is not reported for the first."""
    bench.make(max_clip_seconds=4.0)
    monkeypatch.setattr(bench.controller, "continue_upload", None)
    clip = stopped_clip(recording_of(3))
    bench.upload(clip)
    await bench.idle()
    assert bench.events() == "started 7, stopped 7"
    assert "Dropping clip 7, its upload failed" in caplog.text
    assert clip.ended


async def test_failed_report_does_not_crash(
    bench: Bench, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    bench.sink.refused["segment"] = PutResult(500, 4)
    monkeypatch.setattr(bench.controller, "session_failed", None)
    bench.upload(stopped_clip(recording_of(1)))
    await bench.idle()
    assert "Could not report the failed clip 7" in caplog.text
    assert "crashed" not in caplog.text


async def test_crash_of_an_upload_is_logged(
    bench: Bench, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify an error outside the upload's own handling is not lost."""

    async def crash(*_: Any) -> None:
        raise ZeroDivisionError

    monkeypatch.setattr(bench.uploader, "_upload", crash)
    bench.upload(stopped_clip(recording_of(1)))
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
    clip = stopped_clip(recording_of(1))
    bench.upload(clip)
    await bench.idle()
    assert bench.events() == "failed 7"
    assert clip.ended
    assert "Dropping clip 7" in caplog.text


# --- Shutdown and unpairing --------------------------------------------------


async def test_close_ends_the_uploads(
    bench: Bench, caplog: pytest.LogCaptureFixture
) -> None:
    """Verify shutdown ends a started session with the fragments sent."""
    caplog.set_level(logging.INFO)
    started = await half_sent(bench)
    bench.hold("session_8/index")
    opening, waiting = recording_of(3).clip(T0), recording_of(0).clip(T0)
    bench.upload(opening, 8)
    bench.upload(waiting, 9)
    await bench.held("session_8/index.m3u8")
    assert bench.uploader.running == 3
    await bench.uploader.close()
    assert bench.uploader.running == 0
    assert "Clip 7 uploaded: 1 fragments, 2.0 s" in caplog.text
    # Session 8 had not started, clip 9 had no fragment yet.
    assert bench.events() == "started 7, stopped 7, failed 8, failed 9"
    assert bench.sink.body(playlist()) == media_playlist(2.0)
    assert segment(1) not in bench.sink.paths()
    assert started.ended and opening.ended and waiting.ended
    assert [sink.closed for sink in bench.sinks] == [1, 1, 1]
    with pytest.raises(RuntimeError, match="closed"):
        bench.uploader.start(upload_of(10))
    await bench.uploader.close()
    assert [sink.closed for sink in bench.sinks] == [1, 1, 1]


async def test_uploader_takes_clips_again(bench: Bench) -> None:
    """Verify an uploader that is opened again leaves the old clips to end."""
    gate, first = await closing(bench)
    # Whoever closed it gave up waiting and starts it again.
    first.cancel()
    bench.uploader.open()
    bench.upload(recording_of(0).clip(T0), 8)
    again = asyncio.ensure_future(bench.uploader.close())
    await wait_until(lambda: "failed 8" in bench.log or bench.uploader.running == 1)
    assert not again.done()
    gate.set()
    await again
    assert sorted(bench.events().split(", ")) == ["failed 8", "started 7", "stopped 7"]
    assert bench.uploader.running == 0


async def test_close_twice_at_once_ends_the_uploads_once(bench: Bench) -> None:
    """Verify a second close waits for the first and costs no clip."""
    gate, first = await closing(bench)
    second = asyncio.ensure_future(bench.uploader.close())
    # The second close has run as far as it gets.
    await asyncio.sleep(0)
    assert not first.done()
    assert not second.done()
    gate.set()
    await second
    assert first.done()
    assert bench.events() == "started 7, stopped 7"
    assert bench.sink.paths().count(playlist()) == 2
    assert bench.sink.body(playlist()) == media_playlist(2.0, 2.0)
    await bench.uploader.close()
    assert bench.sink.closed == 1


async def test_close_goes_on_when_its_caller_gives_up(bench: Bench) -> None:
    """Verify a cancelled close still ends the clip and the connection."""
    gate, first = await closing(bench)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    gate.set()
    await bench.uploader.close()
    assert bench.events() == "started 7, stopped 7"
    assert bench.sink.closed == 1


async def test_abort_while_the_uploader_closes(bench: Bench) -> None:
    """Verify an unpairing ends a closing playlist that is on its way."""
    _, task = await closing(bench)
    bench.uploader.abort()
    await task
    assert bench.events() == "started 7"
    assert bench.sink.paths().count(playlist()) == 1
    assert bench.sink.closed == 1


@pytest.mark.parametrize("reason", ["was answered 503", "TimeoutError"])
async def test_close_without_the_closing_playlist(
    bench: Bench,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    reason: str,
) -> None:
    """Verify a playlist that is refused or stuck fails the clip."""
    await half_sent(bench)
    if reason == "TimeoutError":
        monkeypatch.setattr(clip_upload, "_CLOSE_TIMEOUT", 0.05)
        bench.hold(playlist())
    else:
        bench.sink.refused[playlist()] = PutResult(503, 4)
    await asyncio.wait_for(bench.uploader.close(), 2)
    assert bench.events() == "started 7, failed 7"
    (warning,) = (record for record in caplog.records if record.levelname == "WARNING")
    message = warning.getMessage()
    assert message.startswith("Clip 7 stays without a closing playlist: ")
    assert message.endswith(reason)
    assert bench.sink.closed == 1


async def test_close_before_the_first_fragment_is_sent(bench: Bench) -> None:
    """Verify a session the publishing point holds no fragment of fails."""
    bench.hold(segment(0))
    bench.upload(recording_of(2).clip(T0))
    await bench.logged("started 7")
    await bench.uploader.close()
    assert bench.events() == "started 7, failed 7"
    assert bench.sink.paths().count(playlist()) == 1


async def test_close_without_uploads(bench: Bench) -> None:
    await bench.uploader.close()
    assert bench.sinks == []


@pytest.mark.parametrize(("abort", "log"), [(False, ["failed 7"]), (True, [])])
async def test_clip_whose_upload_has_not_run_yet(
    bench: Bench, abort: bool, log: Log
) -> None:
    """Verify it is ended, and reported unless the pairing is gone."""
    buffer = recording_of(2)
    clip = buffer.clip(T0)
    bench.upload(clip)
    if abort:
        bench.uploader.abort()
    else:
        await bench.uploader.close()
        assert bench.uploader.running == 0
    assert clip.ended
    # The recording feeds the clip no more.
    assert buffer.clips == ()
    await bench.idle()
    await bench.uploader.close()
    assert bench.log == log
    assert bench.sinks == []


async def test_abort_drops_the_uploads_silently(bench: Bench) -> None:
    """Verify unpairing cancels the uploads and closes their connection."""
    clip = await half_sent(bench)
    bench.uploader.abort()
    await bench.idle()
    await wait_until(lambda: bench.sink.closed == 1)
    assert bench.events() == "started 7"
    assert clip.ended
    # The uploader goes on with the next credentials, on a new connection.
    bench.upload(stopped_clip(recording_of(1)), 8)
    await bench.idle()
    assert bench.events() == "started 7, started 8, stopped 8"
    await bench.uploader.close()
    assert [sink.closed for sink in bench.sinks] == [1, 1]


async def test_abort_twice_drops_the_uploads_once(bench: Bench) -> None:
    """Verify an abort leaves the uploads alone that are on their way out."""
    await half_sent(bench)
    (task,) = bench.uploader._runs
    bench.uploader.abort()
    bench.uploader.abort()
    assert task.cancelling() == 1
    await bench.idle()
    assert bench.events() == "started 7"


async def test_close_right_after_abort_says_nothing(bench: Bench) -> None:
    """Verify the clips an unpairing dropped stay dropped when the camera stops."""
    clip = await half_sent(bench)
    bench.upload(recording_of(1).clip(T0), 8)
    sent = list(bench.log)
    bench.uploader.abort()
    await bench.uploader.close()
    # Nothing went out under the void credentials, no event names a clip.
    assert bench.log == sent
    assert bench.events() == "started 7"
    assert clip.ended
    assert bench.uploader.running == 0
    assert bench.sink.closed == 1


# --- Connections -------------------------------------------------------------


async def test_each_clip_has_its_own_connection(bench: Bench) -> None:
    """Verify a clip that is held up holds up no other clip."""
    buffer = recording_of(3)
    gate = bench.hold(segment(2))
    bench.upload(stopped_clip(buffer))
    await bench.held(segment(2))
    renewed = credentials_of("other")
    bench.upload(stopped_clip(buffer, 2), 8, renewed)
    await bench.logged("stopped 8")
    await wait_until(lambda: bench.uploader.running == 1)
    first, second = bench.sinks
    assert (first.credentials, second.credentials) == (CREDENTIALS, renewed)
    # Closed with its clip, the other one goes on.
    assert (first.closed, second.closed) == (0, 1)
    gate.set()
    await bench.idle()
    assert "stopped 7" in bench.log
    assert (first.closed, second.closed) == (1, 1)
    assert bench.agents == 2


async def test_clips_at_once_are_bounded(bench: Bench) -> None:
    """Verify the uploader refuses a clip while it uploads as many as it may."""
    buffer = recording_of(2)
    gate = bench.hold("segment_1002")
    for number in range(1, _MAX_UPLOADS + 1):
        bench.upload(stopped_clip(buffer), number)
    with pytest.raises(RuntimeError, match="no more clips at once"):
        bench.uploader.start(upload_of(_MAX_UPLOADS + 1))
    assert bench.uploader.running == _MAX_UPLOADS == 8
    gate.set()
    await bench.idle()
    # There is room again once a clip has ended.
    bench.upload(stopped_clip(buffer, 1), _MAX_UPLOADS + 1)
    await bench.idle()
    for number in range(1, _MAX_UPLOADS + 2):
        assert f"stopped {number}" in bench.log
    assert "failed" not in bench.events()


async def test_failing_close_is_not_fatal(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fail() -> None:
        raise OSError("gone")

    monkeypatch.setattr(bench.sink, "close", fail)
    bench.upload(stopped_clip(recording_of(1)))
    await bench.idle()
    await bench.uploader.close()
    assert bench.events() == "started 7, stopped 7"


def test_closing_playlist_has_time_for_a_new_connection() -> None:
    """Verify the time to close a clip covers connecting anew.

    The object that was on its way when the uploader closed was cancelled,
    which costs its connection.
    """
    assert clip_upload._CLOSE_TIMEOUT > ingest.DEFAULT_CONNECT_TIMEOUT
