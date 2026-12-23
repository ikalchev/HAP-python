"""Tests for the upload of a camera's recording option."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
import dataclasses
import os
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
import uuid

import pytest

from pyhap import camera_buffer as cb, hksv_recording
from pyhap.accessory_driver import AccessoryDriver
from pyhap.camera import SETUP_TYPES, Camera
from pyhap.const import HAP_SERVER_STATUS, __version__
from pyhap.hds_recording import RecordingPacket
from pyhap.iid_manager import IIDManager
from pyhap.media import (
    ClipBufferDelegate,
    ClipRecordingMediaDelegate,
    ClipUploader,
    _cmaf as cmaf,
    _ingest as ingest,
    clip_upload,
)
from pyhap.media.clip_buffer import ClipBuffer
from pyhap.media.clip_recording import ClipRecordingProducer
from pyhap.media.clip_upload import _TARGET_DURATION, _UPLOAD_ERROR
from pyhap.media.recording_delegate import RecordingMediaDelegate
from pyhap.util import base64_to_bytes

from .clip_media import INIT, T0, seconds
from .conftest import STREAM_SENSOR
from .media_hap import bridged
from .media_peer import wait_until
from .test_camera_buffer import (
    TOKEN,
    Hub,
    _admin,
    _clip_id,
    _stop_value,
    _upload_value,
    _write,
    driver_fixture,  # noqa: F401 - fixture
    hub_fixture,  # noqa: F401 - fixture
    short_numbers_fixture,  # noqa: F401 - fixture
)
from .test_camera_multi_tier import (
    _setup as setup_multi_tier,
    _streaming_control as multi_tier_control,
)
from .test_media_clip_upload import Sink, payload
from .test_media_recording import selected
from .test_media_recording_delegate import MEDIUM

# The upload needs the Recording extra.
pytest.importorskip("httpx")
pytest.importorskip("h2")

pytestmark = pytest.mark.timeout(30)

SERVICES = (
    "CameraBufferManagement",
    "CameraKeyManagement",
    "CameraClientCertificateManagement",
)
EVENT = cb._BufferEventType


def recording_delegate() -> ClipRecordingMediaDelegate:
    """A recording delegate that is never armed."""
    provider = type("NoProvider", (), {"ffmpeg": "ffmpeg"})()
    return ClipRecordingMediaDelegate(cast(Any, provider), MEDIUM)


def uploading() -> dict[str, Any]:
    """The recording option of a camera that uploads its clips."""
    return {"delegate": recording_delegate(), "upload": True}


def options_of(recording: Any) -> dict[str, Any]:
    return {
        "video": {
            "codec": {"profiles": [], "levels": []},
            "resolutions": [[1920, 1080, 30]],
        },
        "audio": {"codecs": [{"type": "OPUS", "samplerate": 24}]},
        "address": "127.0.0.1",
        "recording": recording,
    }


class Rig:
    """A camera that uploads its clips to a fake publishing point."""

    def __init__(
        self,
        driver: AccessoryDriver,
        monkeypatch: pytest.MonkeyPatch,
        recording: ClipRecordingProducer | None = None,
    ) -> None:
        self.log: list[tuple[Any, ...]] = []
        self.sink = Sink(self.log)
        monkeypatch.setattr(clip_upload, "_ingest_client", self._connect)
        self.recording = recording or recording_delegate()
        self.camera = Camera(
            options_of({"delegate": self.recording, "upload": True}), driver, "Cam"
        )
        self.camera.set_info_service("1.2.3", "Vendor", "Model", "0001")
        driver.add_accessory(self.camera)
        controller = self.camera.buffer_controller
        assert controller is not None
        self.controller = controller
        uploader = self.camera.clip_uploader
        assert uploader is not None
        self.uploader = uploader
        self.clip_buffer = self.recording.clip_buffer

    def _connect(
        self, credentials: cb.UploadCredentials, agent: str, timeout: float
    ) -> Sink:
        self.sink.credentials, self.sink.agent = credentials, agent
        return self.sink

    def record(self, *indexes: int) -> None:
        """Add 2 s fragments to the recording."""
        if self.clip_buffer.init is None:
            self.clip_buffer.begin(INIT)
        for index in indexes:
            self.clip_buffer.add(T0 + seconds(2.0 * index), 2.0, payload(index))

    async def command(self, value: bytes) -> int:
        status, answer = await _write(
            self.controller, self.controller._upload_char, value
        )
        assert status == 0
        return _clip_id(answer)

    async def idle(self) -> None:
        await wait_until(lambda: self.uploader.running == 0)

    def events(self) -> list[tuple[Any, ...]]:
        return [
            (event.type, event.session, event.error)
            for event in self.controller._provisioned.events
        ]

    def segments(self, session: int, key: cmaf.ContentKey) -> list[bytes]:
        return [
            cmaf.unseal(key, body)
            for path, body, _ in self.sink.objects
            if path.startswith(f"session_{session}/video/segment_")
        ]


@pytest.fixture(name="rig")
def rig_fixture(driver: AccessoryDriver, monkeypatch: pytest.MonkeyPatch) -> Rig:
    return Rig(driver, monkeypatch)


# --- The option --------------------------------------------------------------


def test_upload_builds_the_controller_and_the_uploader(rig: Rig) -> None:
    camera, controller = rig.camera, rig.controller
    assert isinstance(controller, cb.BufferController)
    assert camera._recording_media is rig.recording
    delegate = controller.delegate
    assert isinstance(delegate, ClipBufferDelegate)
    assert delegate.clip_buffer is rig.recording.clip_buffer
    assert isinstance(rig.uploader, ClipUploader)
    assert delegate.on_clip == rig.uploader.upload
    assert rig.uploader.controller is controller
    assert rig.uploader.sensor_id is None
    # After every other service.
    assert [service.display_name for service in camera.services[-3:]] == list(SERVICES)


async def test_upload_services_move_no_instance_id(
    stream_camera: Callable[..., Camera],
) -> None:
    """Verify the option changes no instance ID of another service."""
    plain = stream_camera(recording={"delegate": recording_delegate()})
    recording = recording_delegate()
    uploads = stream_camera(recording={"delegate": recording, "upload": True})
    assert uploads.clip_uploader is not None
    assert uploads.clip_uploader.sensor_id == STREAM_SENSOR.sensor_uuid

    def instance_ids(camera: Camera) -> list[tuple[str | None, int | None]]:
        return [
            (item.display_name, camera.iid_manager.get_iid(item))
            for service in camera.services
            for item in (service, *service.characteristics)
        ]

    before, after = instance_ids(plain), instance_ids(uploads)
    assert after[: len(before)] == before
    added = {name for name, _ in after[len(before) :]}
    assert added.issuperset(SERVICES)
    assert all(iid is not None for _, iid in after)


async def test_camera_without_the_option_has_no_upload(
    driver: AccessoryDriver,
) -> None:
    camera = Camera(options_of({"delegate": recording_delegate()}), driver, "Cam")
    assert camera.buffer_controller is None
    assert camera.clip_uploader is None
    assert all(camera.get_service(name) is None for name in SERVICES)


@pytest.mark.parametrize("upload", [recording_delegate(), 1, "yes", {}])
async def test_upload_is_a_switch(driver: AccessoryDriver, upload: Any) -> None:
    """Verify a delegate given as upload is refused, not taken for a yes."""
    options = options_of({"delegate": recording_delegate(), "upload": upload})
    with pytest.raises(TypeError, match="True or False"):
        Camera(options, driver, "Cam")


@pytest.mark.parametrize("upload", [False, None])
async def test_upload_turned_off(driver: AccessoryDriver, upload: Any) -> None:
    recording = recording_delegate()
    camera = Camera(
        options_of({"delegate": recording, "upload": upload}), driver, "Cam"
    )
    assert camera._recording_media is recording
    assert camera.buffer_controller is None
    assert camera.clip_uploader is None


async def test_upload_needs_a_delegate_that_keeps_its_clips(
    driver: AccessoryDriver,
) -> None:
    provider = cast(Any, SimpleNamespace(ffmpeg="ffmpeg"))
    look_alike = SimpleNamespace(clip_buffer=[])
    for recording in (
        {},
        {"delegate": None},
        {"delegate": RecordingMediaDelegate(provider, MEDIUM)},
        {"delegate": look_alike},
    ):
        with pytest.raises(TypeError, match="a delegate that keeps its clips"):
            Camera(options_of({**recording, "upload": True}), driver, "Cam")


class OwnRecorder:
    """A recorder of an application, written as ClipRecordingProducer says."""

    prebuffer_ms = 4000

    def __init__(self) -> None:
        self.clip_buffer = ClipBuffer(stop_grace=0.05)
        # The fragments of each recording, None ends it.
        self.feeds: list[asyncio.Queue[int | None]] = []
        # What a recording waits for as it cleans up.
        self.cleaned_up = asyncio.Event()
        self.cleaned_up.set()
        self._newest: object | None = None

    async def set_armed(self, armed: bool) -> None:
        """Nothing to arm."""

    async def record(
        self, selected: hksv_recording.SelectedRecordingConfiguration, audio: bool
    ) -> AsyncGenerator[RecordingPacket, None]:
        feed: asyncio.Queue[int | None] = asyncio.Queue()
        self.feeds.append(feed)
        recording = object()
        try:
            self._newest = recording
            self.clip_buffer.begin(INIT)
            yield RecordingPacket(INIT)
            while (index := await feed.get()) is not None:
                if self._newest is recording and self.clip_buffer.recording:
                    self.clip_buffer.add(T0 + seconds(2.0 * index), 2.0, payload(index))
                yield RecordingPacket(payload(index))
            yield RecordingPacket(b"", is_last=True)
        finally:
            if self._newest is recording:
                self.clip_buffer.end()
            await self.cleaned_up.wait()

    async def close(self) -> None:
        self.clip_buffer.close()


class OwnRig(Rig):
    """A camera with a recorder of the application."""

    def __init__(
        self, driver: AccessoryDriver, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self.recorder = OwnRecorder()
        super().__init__(driver, monkeypatch, self.recorder)
        self.camera._selected_recording_config = selected()

    async def pull(self, *indexes: int) -> AsyncGenerator[RecordingPacket, None]:
        """Start a recording and read these fragments of it."""
        packets = self.camera.handle_recording_stream(1)
        assert (await anext(packets)).data == INIT
        for index in indexes:
            reading = asyncio.ensure_future(anext(packets))
            await wait_until(lambda: len(self.recorder.feeds) > 0)
            self.recorder.feeds[-1].put_nowait(index)
            assert (await reading).data == payload(index)
        return packets


@pytest.fixture(name="own_rig")
def own_rig_fixture(driver: AccessoryDriver, monkeypatch: pytest.MonkeyPatch) -> OwnRig:
    return OwnRig(driver, monkeypatch)


async def test_own_recorder_whole_recording(own_rig: OwnRig, hub: Hub) -> None:
    """Verify the clips of any producer with a clip buffer are uploaded."""
    producer: ClipRecordingProducer = own_rig.recorder
    assert own_rig.camera._recording_media is producer
    await hub.provision(own_rig.controller)
    packets = await own_rig.pull(0, 1)
    own_rig.recorder.feeds[-1].put_nowait(None)
    assert [packet.is_last async for packet in packets] == [True]
    session = os.urandom(8)
    number = await own_rig.command(_upload_value(session, 1, T0))
    await own_rig.command(_stop_value(session, T0 + seconds(4.0)))
    await own_rig.idle()
    key = cmaf.content_key(hub.camera_key, hub.key_number)
    assert own_rig.segments(number, key) == [payload(0), payload(1)]


async def test_own_recorder_the_hub_closes(own_rig: OwnRig, hub: Hub) -> None:
    """Verify a recording the hub ends midway gives its last fragment too."""
    await hub.provision(own_rig.controller)
    packets = await own_rig.pull(0, 1, 2)
    number = await own_rig.command(_upload_value(os.urandom(8), 1, T0))
    await packets.aclose()
    # The hub never says where the clip stops.
    await own_rig.idle()
    key = cmaf.content_key(hub.camera_key, hub.key_number)
    assert own_rig.segments(number, key) == [payload(0), payload(1), payload(2)]
    assert own_rig.events() == [
        (EVENT.SESSION_START, number, None),
        (EVENT.SESSION_STOP, number, None),
    ]


async def test_own_recorder_overlapping_recordings(own_rig: OwnRig, hub: Hub) -> None:
    """Verify a recording that cleans up late does not end the next one."""
    await hub.provision(own_rig.controller)
    recorder = own_rig.recorder
    first = await own_rig.pull(0)
    recorder.cleaned_up.clear()
    closing = asyncio.ensure_future(first.aclose())
    await wait_until(lambda: not recorder.clip_buffer.recording)
    second = await own_rig.pull(5)
    recorder.cleaned_up.set()
    await closing
    assert recorder.clip_buffer.recording
    assert [fragment.data for fragment in recorder.clip_buffer.fragments] == [
        payload(5)
    ]
    await second.aclose()


@pytest.mark.parametrize("running", [True, False])
async def test_next_home_gets_no_footage_of_the_last(
    own_rig: OwnRig, hub: Hub, driver: AccessoryDriver, running: bool
) -> None:
    """Verify the footage goes with the last pairing, also mid-recording."""
    await hub.provision(own_rig.controller)
    packets = await own_rig.pull(0, 1)
    if not running:
        await packets.aclose()
    assert own_rig.clip_buffer.fragments
    for client in list(driver.state.paired_clients):
        driver.unpair(client)
    assert own_rig.clip_buffer.fragments == ()
    if running:
        # The hub reads on for a moment.
        own_rig.recorder.feeds[-1].put_nowait(2)
        assert (await anext(packets)).data == payload(2)
        await packets.aclose()
    assert own_rig.clip_buffer.fragments == ()
    _admin(driver)
    new = Hub()
    await new.provision(own_rig.controller)
    # Without a start the clip begins with the newest fragment held.
    await own_rig.command(_upload_value(os.urandom(8), 1, None))
    await own_rig.idle()
    assert own_rig.sink.objects == []


async def test_upload_refuses_a_second_sensor(
    stream_camera: Callable[..., Camera],
) -> None:
    second = dataclasses.replace(STREAM_SENSOR, sensor_uuid=uuid.uuid4())
    with pytest.raises(ValueError, match="a camera with one sensor"):
        stream_camera(
            recording=uploading(),
            sensors=[STREAM_SENSOR, second],
        )


async def test_upload_needs_the_recording_extra(
    driver: AccessoryDriver, monkeypatch: pytest.MonkeyPatch
) -> None:
    def missing() -> None:
        raise ImportError("Uploading clips needs the Recording extra")

    monkeypatch.setattr(ingest, "_httpx", missing)
    iids = IIDManager()
    with pytest.raises(ImportError, match="Recording extra"):
        Camera(options_of(uploading()), driver, "Cam", iid_manager=iids)
    # Before the services: a manager that stores its IDs has none of them.
    names = {item.display_name for item in iids.objs.values()}
    assert names.isdisjoint({"CameraRTPStreamManagement", *SERVICES})


@pytest.mark.parametrize("wiring", ["upload", "by hand", "none"])
async def test_multi_tier_warning_is_for_cameras_that_do_not_upload(
    stream_driver: AccessoryDriver,
    stream_camera: Callable[..., Camera],
    caplog: pytest.LogCaptureFixture,
    wiring: str,
) -> None:
    """Verify the warning also knows a controller built on the camera by hand."""
    warning = "do not upload HDS recordings of a camera with multi-tier streams"
    camera = stream_camera(
        recording={"delegate": recording_delegate(), "upload": wiring == "upload"}
    )
    if wiring == "by hand":
        cb.BufferController(camera)
    bridged(stream_driver, camera)
    await camera.run()
    await camera.stop()
    assert (warning in caplog.text) == (wiring == "none")


# --- Without the RTP stream management service -------------------------------


@pytest.mark.parametrize(
    "options",
    [{"video": None, "audio": None}, {"video": None}, {"stream_count": 0}],
)
async def test_uploading_camera_needs_no_rtp_service(
    stream_camera: Callable[..., Camera], options: dict[str, Any]
) -> None:
    camera = stream_camera(recording=uploading(), **options)
    assert camera.get_service("CameraRTPStreamManagement") is None
    assert camera.streaming_status is None
    assert len(camera._multi_tier) == len(camera._webrtc) == 1
    names = [service.display_name for service in camera.services]
    assert names[-3:] == list(SERVICES)
    assert camera.to_HAP()["services"]


async def test_recording_configuration_without_the_rtp_service(
    stream_camera: Callable[..., Camera],
) -> None:
    """Verify the camera still offers the H.264 configuration hubs select."""
    camera = stream_camera(recording=uploading(), video=None, audio=None)
    service = camera.get_service("CameraRecordingManagement")
    assert service is not None
    offered = service.get_characteristic("SupportedVideoRecordingConfiguration")
    (video,) = hksv_recording.decode_supported_video(base64_to_bytes(offered.value))
    assert video.codec_type == hksv_recording.VideoCodecType.H264
    assert video.attributes == [hksv_recording.VideoAttributes(1920, 1080, 30)]


async def test_instance_ids_without_the_rtp_service(
    stream_camera: Callable[..., Camera],
) -> None:
    """Verify leaving the service out changes the instance IDs after it."""
    with_rtp = stream_camera(recording=uploading())
    without = stream_camera(recording=uploading(), video=None, audio=None)

    def instance_ids(camera: Camera) -> dict[str | None, int | None]:
        return {
            service.display_name: camera.iid_manager.get_iid(service)
            for service in camera.services
        }

    before, after = instance_ids(with_rtp), instance_ids(without)
    before.pop("CameraRTPStreamManagement")
    assert before.keys() == after.keys()
    assert before != after


@pytest.mark.parametrize("recording", [True, {"delegate": None}])
async def test_camera_that_does_not_upload_needs_the_rtp_service(
    stream_camera: Callable[..., Camera], recording: Any
) -> None:
    if isinstance(recording, dict):
        recording = {"delegate": recording_delegate()}
    with pytest.raises(ValueError, match="or the upload of the recording option"):
        stream_camera(recording=recording, video=None, audio=None)


@pytest.mark.parametrize("audio", [None, {}])
async def test_video_without_audio_is_refused(
    stream_camera: Callable[..., Camera], audio: Any
) -> None:
    with pytest.raises(ValueError, match="video option needs the audio option"):
        stream_camera(recording=uploading(), audio=audio)


async def test_multi_tier_streams_without_the_rtp_service(
    stream_camera: Callable[..., Camera], multi_tier_delegate: AsyncMock
) -> None:
    camera = stream_camera(recording=uploading(), video=None, audio=None)
    answer = await setup_multi_tier(camera)
    assert answer[SETUP_TYPES["STATUS"]] == b"\x00"
    assert await multi_tier_control(camera) == 0
    multi_tier_delegate.handle_start.assert_awaited_once()
    await camera.stop()
    multi_tier_delegate.handle_end.assert_awaited_once()


# --- Clips -------------------------------------------------------------------


async def test_hub_commands_upload_a_clip(rig: Rig, hub: Hub) -> None:
    """Verify a Start and a Stop of a hub put a sealed clip at its address."""
    await hub.provision(rig.controller)
    key = cmaf.content_key(hub.camera_key, hub.key_number)
    session = os.urandom(8)
    rig.record(0, 1, 2)
    assert await rig.command(_upload_value(session, 1, T0 + seconds(2.0))) == 1
    await wait_until(lambda: len(rig.sink.objects) == 4)
    assert rig.events() == [(EVENT.SESSION_START, 1, None)]
    rig.record(3)
    assert await rig.command(_stop_value(session, T0 + seconds(8.0))) == 1
    await rig.idle()
    assert rig.events() == [
        (EVENT.SESSION_START, 1, None),
        (EVENT.SESSION_STOP, 1, None),
    ]
    assert rig.sink.paths() == [
        "session_1/index.m3u8",
        "session_1/video/index.m3u8",
        "session_1/video/video.init",
        "session_1/video/segment_1001.m4s",
        "session_1/video/segment_1002.m4s",
        "session_1/video/segment_1003.m4s",
        "session_1/video/index.m3u8",
    ]
    assert rig.segments(1, key) == [payload(1), payload(2), payload(3)]
    assert rig.sink.agent == f"HKSV/3.0 HAP-python/{__version__} (Vendor; Model; 1.2.3)"
    credentials = rig.sink.credentials
    assert credentials is not None
    assert credentials == rig.controller.credentials
    assert TOKEN in credentials.publishing_point


async def test_camera_cuts_at_five_minutes(rig: Rig) -> None:
    """Verify the camera's uploader is built with the documented clip length."""
    assert rig.uploader.max_clip_seconds == clip_upload._MAX_CLIP_SECONDS == 300.0


async def test_camera_cut_is_joined_by_the_hubs_cut(rig: Rig, hub: Hub) -> None:
    """Verify a long clip is cut once, by the camera, and the hub's cut joins it."""
    rig.uploader.max_clip_seconds = 6.0
    await hub.provision(rig.controller)
    key = cmaf.content_key(hub.camera_key, hub.key_number)
    old, new = os.urandom(8), os.urandom(8)
    rig.record(0, 1, 2, 3, 4)
    assert await rig.command(_upload_value(old, 1, T0)) == 1
    # Fragment 3 would end 8 s after the clip's start.
    await wait_until(lambda: len(rig.events()) == 3)
    assert rig.events() == [
        (EVENT.SESSION_START, 1, None),
        (EVENT.SESSION_STOP, 1, None),
        (EVENT.SESSION_START, 2, None),
    ]
    cut = T0 + seconds(6.0)
    assert await rig.command(_stop_value(old, cut)) == 1
    assert await rig.command(_upload_value(new, 1, cut)) == 2
    delegate = cast(ClipBufferDelegate, rig.controller.delegate)
    assert len(delegate.clips) == 1
    rig.record(5)
    assert await rig.command(_stop_value(new, T0 + seconds(12.0))) == 2
    await rig.idle()
    assert rig.events()[3:] == [(EVENT.SESSION_STOP, 2, None)]
    assert rig.segments(1, key) == [payload(0), payload(1), payload(2)]
    assert rig.segments(2, key) == [payload(3), payload(4), payload(5)]
    assert rig.controller._provisioned.next_session == 3
    assert delegate.clips == ()


async def test_hub_cut_before_the_camera_notices(rig: Rig, hub: Hub) -> None:
    """Verify a hub's Stop and Start at the bound make two plain clips."""
    rig.uploader.max_clip_seconds = 6.0
    await hub.provision(rig.controller)
    key = cmaf.content_key(hub.camera_key, hub.key_number)
    old, new = os.urandom(8), os.urandom(8)
    rig.record(0, 1, 2)
    assert await rig.command(_upload_value(old, 1, T0)) == 1
    cut = T0 + seconds(6.0)
    assert await rig.command(_stop_value(old, cut)) == 1
    assert await rig.command(_upload_value(new, 1, cut)) == 2
    rig.record(3, 4)
    assert await rig.command(_stop_value(new, T0 + seconds(10.0))) == 2
    await rig.idle()
    assert rig.segments(1, key) == [payload(0), payload(1), payload(2)]
    assert rig.segments(2, key) == [payload(3), payload(4)]
    assert rig.controller._provisioned.next_session == 3


@pytest.mark.parametrize("started", [False, True])
async def test_hub_cut_while_the_camera_makes_its_own(
    rig: Rig, hub: Hub, started: bool
) -> None:
    """Verify no fragment behind the hub's Stop is sent for its session."""
    rig.uploader.max_clip_seconds = 6.0
    await hub.provision(rig.controller)
    key = cmaf.content_key(hub.camera_key, hub.key_number)
    old, new = os.urandom(8), os.urandom(8)
    rig.record(0, 1, 2)
    assert await rig.command(_upload_value(old, 1, T0)) == 1
    await wait_until(lambda: len(rig.sink.objects) == 5)
    rig.sink.gates["session_1/video/index"] = gate = asyncio.Event()
    rig.record(3, 4)
    await wait_until(lambda: rig.sink.held != [])
    # The closing playlist of the camera's cut is on its way.
    cut = T0 + seconds(6.0)
    assert await rig.command(_stop_value(old, cut)) == 1
    if started:
        assert await rig.command(_upload_value(new, 1, cut)) == 2
    gate.set()
    if started:
        assert await rig.command(_stop_value(new, T0 + seconds(10.0))) == 2
    await rig.idle()
    assert rig.segments(1, key) == [payload(0), payload(1), payload(2)]
    assert rig.segments(2, key) == ([payload(3), payload(4)] if started else [])
    numbers = [1, 2] if started else [1]
    assert sorted(rig.events()) == sorted(
        (event, number, None)
        for number in numbers
        for event in (EVENT.SESSION_START, EVENT.SESSION_STOP)
    )
    assert rig.controller._provisioned.next_session == len(numbers) + 1


async def test_late_stop_past_the_bound(rig: Rig, hub: Hub) -> None:
    """Verify a Stop past the bound ends the clip the camera carries on in."""
    rig.uploader.max_clip_seconds = 6.0
    await hub.provision(rig.controller)
    key = cmaf.content_key(hub.camera_key, hub.key_number)
    old = os.urandom(8)
    rig.sink.gates["session_1/video/segment_1001"] = gate = asyncio.Event()
    rig.record(0, 1, 2, 3)
    assert await rig.command(_upload_value(old, 1, T0)) == 1
    # The Stop comes while the camera has not read up to the bound.
    assert await rig.command(_stop_value(old, T0 + seconds(8.0))) == 1
    gate.set()
    await rig.idle()
    assert rig.events() == [
        (EVENT.SESSION_START, 1, None),
        (EVENT.SESSION_STOP, 1, None),
        (EVENT.SESSION_START, 2, None),
        (EVENT.SESSION_STOP, 2, None),
    ]
    assert rig.segments(1, key) == [payload(0), payload(1), payload(2)]
    assert rig.segments(2, key) == [payload(3)]
    # The Session ID answers for the clip that ended at its Stop.
    assert await rig.command(_stop_value(old, T0 + seconds(8.0))) == 2
    assert await rig.command(_upload_value(os.urandom(8), 1, T0 + seconds(8.0))) == 3


async def test_refused_object_is_reported_to_the_hub(
    rig: Rig, hub: Hub, caplog: pytest.LogCaptureFixture
) -> None:
    await hub.provision(rig.controller)
    rig.sink.refused["segment_1002"] = ingest.PutResult(403)
    rig.record(0, 1, 2)
    session = os.urandom(8)
    assert await rig.command(_upload_value(session, 1, T0)) == 1
    await rig.idle()
    assert rig.events() == [
        (EVENT.SESSION_START, 1, None),
        (EVENT.SESSION_ERROR, 1, _UPLOAD_ERROR),
    ]
    assert "Dropping clip 1" in caplog.text
    assert TOKEN not in caplog.text
    assert hub.camera_key.hex() not in caplog.text
    # The hub's Stop finds nothing left to stop.
    assert await rig.command(_stop_value(session, T0 + seconds(6.0))) == 1
    assert rig.uploader.running == 0


# --- Shutdown and unpairing --------------------------------------------------


@pytest.mark.parametrize("stop", ["stop", "stop_recording_transport"])
async def test_stop_ends_the_uploads(rig: Rig, hub: Hub, stop: str) -> None:
    """Verify nothing goes on after either, an application may override stop."""
    await hub.provision(rig.controller)
    timer = rig.controller._renewal_timer
    assert timer is not None
    rig.sink.gates["segment_1002"] = asyncio.Event()
    rig.record(0, 1, 2)
    assert await rig.command(_upload_value(os.urandom(8), 1, T0)) == 1
    await wait_until(lambda: len(rig.sink.objects) == 4)
    delegate = cast(ClipBufferDelegate, rig.controller.delegate)
    (clip,) = delegate.clips
    await getattr(rig.camera, stop)()
    assert rig.uploader.running == 0
    assert clip.ended
    assert rig.sink.closed == 1
    assert timer.cancelled()
    assert rig.controller._renewal_timer is None
    # The clip ends with the fragment the publishing point holds.
    assert rig.events() == [
        (EVENT.SESSION_START, 1, None),
        (EVENT.SESSION_STOP, 1, None),
    ]
    key = cmaf.content_key(hub.camera_key, hub.key_number)
    assert rig.segments(1, key) == [payload(0)]
    assert rig.sink.body("session_1/video/index.m3u8") == (
        cmaf.media_playlist("video", key, _TARGET_DURATION, [2.0]).encode()
    )
    assert rig.clip_buffer.init is None


async def test_camera_uploads_again_after_a_restart(rig: Rig, hub: Hub) -> None:
    """Verify the recording transport takes the clip upload up again."""
    await hub.provision(rig.controller)
    await rig.camera.start_recording_transport()
    # The first start leaves the uploader of the options in place.
    assert rig.camera.clip_uploader is rig.uploader
    await rig.camera.stop_recording_transport()
    rig.record(0)
    status, _ = await _write(
        rig.controller, rig.controller._upload_char, _upload_value(os.urandom(8), 1, T0)
    )
    assert status == HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE
    await rig.camera.start_recording_transport()
    uploader = rig.camera.clip_uploader
    assert uploader is not None and uploader is not rig.uploader
    assert rig.camera.buffer_controller is rig.controller
    assert rig.controller._renewal_timer is not None
    session = os.urandom(8)
    number = await rig.command(_upload_value(session, 1, T0))
    assert await rig.command(_stop_value(session, T0 + seconds(2.0))) == number
    await wait_until(lambda: uploader.running == 0)
    assert rig.events() == [
        (EVENT.SESSION_START, number, None),
        (EVENT.SESSION_STOP, number, None),
    ]
    await rig.camera.stop_recording_transport()


async def _stop_with_a_clip(rig: Rig) -> tuple[asyncio.Task[None], asyncio.Event]:
    """Stop the transport, with the closing playlist of a clip on its way.

    Returns the stop and what lets the playlist through.
    """
    rig.record(0, 1, 2)
    await rig.command(_upload_value(os.urandom(8), 1, T0))
    await wait_until(lambda: len(rig.sink.objects) == 5)
    rig.sink.gates["video/index"] = gate = asyncio.Event()
    stopping = asyncio.create_task(rig.camera.stop_recording_transport())
    await wait_until(lambda: rig.sink.held != [])
    return stopping, gate


async def test_start_while_the_transport_stops_waits_for_its_end(
    rig: Rig, hub: Hub
) -> None:
    """Verify a stop that takes its time does not undo a later start."""
    await hub.provision(rig.controller)
    await rig.camera.start_recording_transport()
    stopping, gate = await _stop_with_a_clip(rig)
    # No hub connects while the clip ends.
    assert rig.camera.recording_transport_port is None
    starting = asyncio.create_task(rig.camera.start_recording_transport())
    await asyncio.sleep(0.01)
    assert not starting.done()
    assert rig.camera.recording_transport_port is None
    gate.set()
    await stopping
    await starting
    assert rig.camera.recording_transport_port is not None
    assert not rig.controller._closed
    assert rig.camera._recording_media_running
    await rig.camera.stop_recording_transport()


@pytest.mark.parametrize("saved", [False, True])
async def test_old_camera_leaves_the_state_of_the_new_one(
    rig: Rig, hub: Hub, saved: bool
) -> None:
    """Verify a clip that ends late does not undo what a hub gave the new one.

    An application can replace a camera while the old one still stops.
    """
    await hub.provision(rig.controller)
    stopping, gate = await _stop_with_a_clip(rig)
    driver = rig.camera.driver
    new = Camera(options_of(uploading()), driver, "Cam")
    new.aid = rig.camera.aid
    driver.accessory = new
    controller = new.buffer_controller
    assert controller is not None
    assert new.aid is not None
    state = driver.accessory_state(new.aid)
    new_hub = Hub()
    if saved:
        await new_hub.provision(controller)
    before = state[cb._STATE_KEY]
    gate.set()
    await stopping
    # Without a new state the end of the clip is kept for the hub.
    assert (state[cb._STATE_KEY] is before) is saved
    assert rig.events()[-1] == (EVENT.SESSION_STOP, 1, None)
    if not saved:
        # What the old camera saved does not keep the new one from it.
        await new_hub.provision(controller)
    assert (
        state[cb._STATE_KEY]["certificate"] == controller._provisioned.certificate_value
    )
    controller._close()


async def test_stop_that_is_cancelled_closes_everything(rig: Rig, hub: Hub) -> None:
    await hub.provision(rig.controller)
    await rig.camera.start_recording_transport()
    stopping, gate = await _stop_with_a_clip(rig)
    stopping.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stopping
    assert rig.camera.recording_transport_port is None
    assert not rig.camera._recording_media_running
    assert rig.controller._closed
    assert rig.controller._renewal_timer is None
    # The clip still ends as far as the publishing point takes it.
    gate.set()
    await rig.idle()
    assert rig.events()[-1] == (EVENT.SESSION_STOP, 1, None)


async def test_stop_while_the_transport_starts_leaves_the_upload_closed(
    rig: Rig, hub: Hub
) -> None:
    await hub.provision(rig.controller)
    await rig.camera.stop_recording_transport()
    starting = asyncio.ensure_future(rig.camera.start_recording_transport())
    await asyncio.sleep(0)
    await rig.camera.stop_recording_transport()
    await starting
    assert rig.controller._closed
    assert rig.controller._renewal_timer is None
    assert rig.camera.recording_transport_port is None


async def test_stop_ends_the_uploads_after_a_failure(
    rig: Rig, hub: Hub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify a stream that cannot be closed keeps no upload open."""
    await hub.provision(rig.controller)
    rig.sink.gates["segment_1002"] = asyncio.Event()
    rig.record(0, 1, 2)
    assert await rig.command(_upload_value(os.urandom(8), 1, T0)) == 1
    await wait_until(lambda: len(rig.sink.objects) == 4)
    delegate = cast(ClipBufferDelegate, rig.controller.delegate)
    (clip,) = delegate.clips

    async def fail(session_info: dict[str, Any]) -> None:
        raise OSError("close")

    monkeypatch.setattr(rig.camera, "stop_stream", fail)
    rig.camera.sessions["stream"] = {"id": "stream"}
    with pytest.raises(OSError, match="close"):
        await rig.camera.stop()
    assert rig.uploader.running == 0
    assert clip.ended
    assert rig.sink.closed == 1
    assert rig.camera.recording_transport_port is None


@pytest.mark.parametrize("by", ["driver", "application"])
async def test_unpairing_drops_the_uploads(rig: Rig, hub: Hub, by: str) -> None:
    """Verify the clips on their way end with the credentials."""
    await hub.provision(rig.controller)
    rig.sink.gates["segment_1002"] = asyncio.Event()
    rig.record(0, 1, 2)
    assert await rig.command(_upload_value(os.urandom(8), 1, T0)) == 1
    await wait_until(lambda: len(rig.sink.objects) == 4)
    delegate = cast(ClipBufferDelegate, rig.controller.delegate)
    (clip,) = delegate.clips
    # The hub's pairing is the only one: removing it unpairs the camera.
    (client,) = rig.camera.driver.state.paired_clients
    if by == "driver":
        rig.camera.driver.unpair(client)
    else:
        rig.camera.driver.state.remove_paired_client(client)
    assert rig.controller.credentials is None
    assert clip.ended
    await rig.idle()
    await wait_until(lambda: rig.sink.closed == 1)
    # Nothing was written into the state of the next pairing.
    assert rig.events() == []
    assert len(rig.sink.objects) == 4
    # The camera uploads again once a hub has provisioned it.
    await hub.provision(rig.controller)
    assert await rig.command(_upload_value(os.urandom(8), 1, T0)) == 2
    assert await rig.command(_stop_value(os.urandom(8), T0)) == 0
    await rig.camera.stop()


async def test_user_agent_without_an_information_service(
    driver: AccessoryDriver, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify a camera that does not say what it is still has a User-Agent."""
    rig = Rig(driver, monkeypatch)
    info = rig.camera.get_service("AccessoryInformation")
    assert info is not None
    model = info.get_characteristic("Model")
    info.characteristics.remove(model)
    unknown = rig.camera._clip_upload_user_agent()
    assert unknown == f"HKSV/3.0 HAP-python/{__version__} (Vendor; unknown; 1.2.3)"
    monkeypatch.setattr(rig.camera, "get_service", lambda _: None)
    unknown = rig.camera._clip_upload_user_agent()
    assert unknown == (f"HKSV/3.0 HAP-python/{__version__} (unknown; unknown; unknown)")
