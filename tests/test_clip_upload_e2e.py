"""Clip uploads end to end: an uploader against a local HTTP/2 server."""

from __future__ import annotations

from typing import cast

import pytest

from pyhap.media import _cmaf as cmaf
from pyhap.media._clip_upload.controller import ClipUploadController
from pyhap.media._clip_upload.credentials import UploadCredentials
from pyhap.media._clip_upload.ingest import user_agent
from pyhap.media._clip_upload.uploader import _TARGET_DURATION, ClipUploader
from pyhap.media.clip_buffer import ClipBuffer

from .clip_media import INIT, T0, unseal
from .media_peer import wait_until
from .test_clip_upload_ingest import (
    HANG,
    PATH_SECRET,
    QUERY_SECRET,
    IngestServer,
    Pki,
    der,
    pki_fixture,  # noqa: F401 - fixture
    server_fixture,  # noqa: F401 - fixture
)
from .test_clip_upload_uploader import (
    CAMERA_KEY,
    KEY,
    KEY_NUMBER,
    Controller,
    payload,
    recording_of,
    start_clip,
    start_time,
    stopped_clip,
    upload_of,
)

pytestmark = pytest.mark.timeout(30)

AGENT = user_agent("pyhap-test/1.0", "Vendor", "Model", "1.2.3")


def credentials_of(pki: Pki, server: IngestServer) -> UploadCredentials:
    """What a hub provisions for the test's publishing point."""
    return UploadCredentials(
        pki.client_key,
        der(pki.client_certificate),
        der(pki.client_authority[1]),
        CAMERA_KEY,
        KEY_NUMBER,
        server.url(),
        (der(pki.server_authority[1]),),
    )


def uploader_of(controller: Controller) -> ClipUploader:
    return ClipUploader(
        cast(ClipUploadController, controller), ClipBuffer(), user_agent=lambda: AGENT
    )


async def test_clips_reach_the_publishing_point(
    pki: Pki, server: IngestServer, caplog: pytest.LogCaptureFixture
) -> None:
    """Verify two clips arrive sealed, in order, each on one connection."""
    caplog.set_level("DEBUG", logger="pyhap")
    controller = Controller([])
    uploader = uploader_of(controller)
    credentials = credentials_of(pki, server)
    buffer = recording_of(3)
    start_clip(uploader, upload_of(7, credentials), stopped_clip(buffer, 3))
    await wait_until(lambda: uploader.running == 0)
    start_clip(uploader, upload_of(8, credentials), stopped_clip(buffer, 1))
    await wait_until(lambda: uploader.running == 0)
    await uploader.close()
    assert controller.log == [
        ("started", 7),
        ("stopped", 7),
        ("started", 8),
        ("stopped", 8),
    ]
    assert server.connections == 2
    base = f"/v1/{PATH_SECRET}/"
    assert [request.path for request in server.requests] == [
        f"{base}{name}?auth={QUERY_SECRET}"
        for name in (
            "session_7/index.m3u8",
            "session_7/video/index.m3u8",
            "session_7/video/video.init",
            "session_7/video/segment_1001.m4s",
            "session_7/video/segment_1002.m4s",
            "session_7/video/segment_1003.m4s",
            "session_7/video/index.m3u8",
            "session_8/index.m3u8",
            "session_8/video/index.m3u8",
            "session_8/video/video.init",
            "session_8/video/segment_1001.m4s",
            "session_8/video/index.m3u8",
        )
    ]
    requests = server.requests
    assert {request.method for request in requests} == {"PUT"}
    assert {request.headers["user-agent"] for request in requests} == {AGENT}
    assert {request.client_certificate for request in requests} == {
        der(pki.client_certificate)
    }
    assert [request.headers["content-type"] for request in requests[:7]] == [
        cmaf.PLAYLIST_CONTENT_TYPE,
        cmaf.PLAYLIST_CONTENT_TYPE,
        cmaf.INIT_CONTENT_TYPE,
        *[cmaf.SEGMENT_CONTENT_TYPE] * 3,
        cmaf.PLAYLIST_CONTENT_TYPE,
    ]
    assert start_time(requests[0].body) == cmaf.start_time_text(cmaf.unix_time(T0))
    assert unseal(KEY, requests[2].body) == cmaf.cmaf_header(INIT)
    assert [unseal(KEY, request.body) for request in requests[3:6]] == [
        payload(0),
        payload(1),
        payload(2),
    ]
    assert requests[6].body == (
        cmaf.media_playlist("video", KEY, _TARGET_DURATION, [2.0, 2.0, 2.0]).encode()
    )
    for secret in (PATH_SECRET, QUERY_SECRET, CAMERA_KEY.hex(), KEY.key.hex()):
        assert secret not in caplog.text


async def test_refused_segment_fails_the_clip(
    pki: Pki, server: IngestServer, caplog: pytest.LogCaptureFixture
) -> None:
    """Verify a segment the publishing point refuses ends the clip."""
    server.statuses["segment_1002"] = [403]
    controller = Controller([])
    uploader = uploader_of(controller)
    clip = stopped_clip(recording_of(3), 3)
    start_clip(uploader, upload_of(7, credentials_of(pki, server)), clip)
    await wait_until(lambda: uploader.running == 0)
    await uploader.close()
    assert controller.log == [("started", 7), ("failed", 7)]
    refused, last = server.requests[-2:]
    assert refused.path.startswith(
        f"/v1/{PATH_SECRET}/session_7/video/segment_1002.m4s"
    )
    # The clip ends with the segment before it.
    assert last.path.startswith(f"/v1/{PATH_SECRET}/session_7/video/index.m3u8")
    assert (
        last.body == cmaf.media_playlist("video", KEY, _TARGET_DURATION, [2.0]).encode()
    )
    assert clip.ended
    assert "video/segment_1002.m4s (2032 bytes) was answered 403" in caplog.text
    assert PATH_SECRET not in caplog.text
    assert QUERY_SECRET not in caplog.text


async def test_close_while_a_segment_is_on_its_way(
    pki: Pki, server: IngestServer
) -> None:
    """Verify a clip is closed over a new connection when the uploader closes."""
    server.statuses["segment_1002"] = [HANG]
    controller = Controller([])
    uploader = uploader_of(controller)
    clip = recording_of(3).clip(T0)
    start_clip(uploader, upload_of(7, credentials_of(pki, server)), clip)
    await wait_until(
        lambda: any("segment_1002" in request.path for request in server.requests)
    )
    assert server.connections == 1
    await uploader.close()
    assert controller.log == [("started", 7), ("stopped", 7)]
    assert clip.ended
    # The segment that got no answer is not part of the clip.
    last = server.requests[-1]
    assert last.path.startswith(f"/v1/{PATH_SECRET}/session_7/video/index.m3u8")
    assert (
        last.body == cmaf.media_playlist("video", KEY, _TARGET_DURATION, [2.0]).encode()
    )
    # Its connection was not used again.
    assert server.connections == 2
    await wait_until(lambda: all(t.is_closing() for t in server.transports))
