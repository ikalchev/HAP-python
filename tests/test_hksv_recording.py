"""Tests for classic HomeKit Secure Video recording.

Covers the recording configuration TLV codecs, the recording management service
setup (eligibility characteristics), and the HDS SetupDataStreamTransport
write-response handshake. The HDS fragment transfer itself is covered in
test_hds_recording.py.
"""

import inspect
import math
import os
import time
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from pyhap import camera as camera_module, hds, hds_server, hksv_recording as hr, tlv
from pyhap.accessory import STANDALONE_AID
from pyhap.accessory_driver import AccessoryDriver
from pyhap.camera import Camera
from pyhap.connection import HAPConnectionHandle
from pyhap.const import (
    HAP_REPR_AID,
    HAP_REPR_CHARS,
    HAP_REPR_IID,
    HAP_REPR_VALUE,
    RESPONSE_TIMEOUT,
)
from pyhap.context import CharReadContext, CharWriteContext
from pyhap.hap_protocol import HAPServerProtocol
from pyhap.util import base64_to_bytes, to_base64_str
from tests.conftest import client_write, connection_of


@pytest.fixture(name="recording_camera")
def recording_camera_fixture() -> Camera:
    with (
        patch("pyhap.accessory_driver.AccessoryDriver.persist"),
        patch("pyhap.accessory_driver.AccessoryDriver.load"),
    ):
        driver = AccessoryDriver(loop=MagicMock(), listen_address="127.0.0.1")
        options = {
            "video": {
                "codec": {
                    "profiles": [
                        camera_module.VIDEO_CODEC_PARAM_PROFILE_ID_TYPES["BASELINE"]
                    ],
                    "levels": [camera_module.VIDEO_CODEC_PARAM_LEVEL_TYPES["TYPE3_1"]],
                },
                "resolutions": [[1920, 1080, 30], [1280, 720, 30]],
            },
            "audio": {"codecs": [{"type": "OPUS", "samplerate": 24}]},
            "srtp": True,
            "address": "127.0.0.1",
            "recording": True,
        }
        return Camera(options, driver, "Cam")


# --- Recording configuration TLV codecs ------------------------------------


def test_recording_supported_config_roundtrip() -> None:
    config = hr.SupportedRecordingConfiguration(
        prebuffer_length_ms=4000,
        event_triggers=hr.EventTrigger.MOTION | hr.EventTrigger.DOORBELL,
        media_containers=[hr.MediaContainerConfiguration(fragment_length_ms=4000)],
    )
    decoded = hr.SupportedRecordingConfiguration.decode(config.encode())
    assert decoded == config
    assert decoded.event_triggers == 3


def test_recording_supported_video_roundtrip() -> None:
    configs = [
        hr.VideoCodecConfiguration(
            codec_type=hr.VideoCodecType.H265,
            profile=2,
            level=2,
            bitrate_kbps=2000,
            iframe_interval_ms=4000,
            attributes=[
                hr.VideoAttributes(3840, 2160, 30),
                hr.VideoAttributes(1920, 1080, 30),
            ],
        ),
        hr.VideoCodecConfiguration(
            codec_type=hr.VideoCodecType.H264,
            profile=0,
            level=0,
            bitrate_kbps=800,
            iframe_interval_ms=4000,
            attributes=[hr.VideoAttributes(1280, 720, 24)],
        ),
    ]
    decoded = hr.decode_supported_video(hr.encode_supported_video(configs))
    assert len(decoded) == 2
    assert decoded[0].codec_type == hr.VideoCodecType.H265
    assert decoded[0].profile == 2 and decoded[0].level == 2
    assert [(a.width, a.height, a.frame_rate) for a in decoded[0].attributes] == [
        (3840, 2160, 30),
        (1920, 1080, 30),
    ]
    assert decoded[1].codec_type == hr.VideoCodecType.H264
    assert [(a.width, a.height, a.frame_rate) for a in decoded[1].attributes] == [
        (1280, 720, 24)
    ]
    # The supported advertisement omits per-config bitrate / iframe interval;
    # those only appear in the controller-selected configuration.
    assert decoded[0].bitrate_kbps == 0 and decoded[0].iframe_interval_ms == 0


def test_recording_supported_audio_roundtrip() -> None:
    configs = [
        hr.AudioCodecConfiguration(
            codec_type=hr.AudioCodecType.AAC_LC,
            channels=1,
            bitrate_mode=hr.BitRateMode.VARIABLE,
            sample_rate=hr.AudioSampleRate.KHZ_32,
            max_audio_bitrate_kbps=64,
        ),
        hr.AudioCodecConfiguration(
            codec_type=hr.AudioCodecType.AAC_ELD,
            sample_rate=hr.AudioSampleRate.KHZ_24,
        ),
    ]
    decoded = hr.decode_supported_audio(hr.encode_supported_audio(configs))
    assert len(decoded) == 2
    assert decoded[0].codec_type == hr.AudioCodecType.AAC_LC
    assert decoded[0].sample_rate == hr.AudioSampleRate.KHZ_32
    assert decoded[1].codec_type == hr.AudioCodecType.AAC_ELD
    # max-bitrate is omitted from the supported advertisement.
    assert decoded[0].max_audio_bitrate_kbps == 0


def test_recording_supported_video_multi_value_roundtrip() -> None:
    # A supported config advertising several profiles/levels must round-trip
    # faithfully: encode -> decode preserves the full lists (not just the first).
    config = hr.VideoCodecConfiguration(
        codec_type=hr.VideoCodecType.H264,
        profile=[0, 1, 2],
        level=[0, 1, 2],
        bitrate_kbps=2000,
        iframe_interval_ms=4000,
        attributes=[
            hr.VideoAttributes(1920, 1080, 30),
            hr.VideoAttributes(1280, 720, 30),
        ],
    )
    decoded = hr.decode_supported_video(hr.encode_supported_video([config]))[0]
    assert decoded.profile == [0, 1, 2]
    assert decoded.level == [0, 1, 2]
    assert [(a.width, a.height, a.frame_rate) for a in decoded.attributes] == [
        (1920, 1080, 30),
        (1280, 720, 30),
    ]


def test_recording_selected_config_roundtrip() -> None:
    selected = hr.SelectedRecordingConfiguration(
        recording=hr.SupportedRecordingConfiguration(
            prebuffer_length_ms=4000, event_triggers=hr.EventTrigger.MOTION
        ),
        video=hr.VideoCodecConfiguration(
            codec_type=hr.VideoCodecType.H265,
            profile=2,
            level=2,
            bitrate_kbps=2000,
            iframe_interval_ms=4000,
            attributes=[hr.VideoAttributes(1920, 1080, 30)],
        ),
        audio=hr.AudioCodecConfiguration(),
    )
    decoded = hr.SelectedRecordingConfiguration.decode(selected.encode())
    assert decoded == selected


# --- Recording management service setup / eligibility ----------------------


def test_recording_management_service_present(recording_camera: Any) -> None:
    recording = recording_camera.get_service("CameraRecordingManagement")
    assert recording is not None
    # Recording starts inactive.
    assert recording.get_characteristic("Active").get_value() == 0
    for char in (
        "SupportedCameraRecordingConfiguration",
        "SupportedVideoRecordingConfiguration",
        "SupportedAudioRecordingConfiguration",
    ):
        assert recording.get_characteristic(char).get_value()


def test_recording_eligibility_characteristics(recording_camera: Any) -> None:
    # HAP-NodeJS-parity characteristics iOS validates before managing recording.
    stream = recording_camera.get_service("CameraRTPStreamManagement")
    assert stream.get_characteristic("Active").get_value() == 1

    operating_mode = recording_camera.get_service("CameraOperatingMode")
    assert operating_mode.get_characteristic("HomeKitCameraActive").get_value() == 1
    assert operating_mode.get_characteristic("PeriodicSnapshotsActive").get_value() == 1

    motion = recording_camera.get_service("MotionSensor")
    assert motion.get_characteristic("StatusActive").get_value() is True


@pytest.mark.parametrize(
    ("service", "char", "value", "expected"),
    [
        pytest.param(
            "CameraRecordingManagement",
            "Active",
            1,
            {"recording_active": True},
            id="recording",
        ),
        pytest.param(
            "CameraRecordingManagement",
            "RecordingAudioActive",
            1,
            {"recording_audio_active": True},
            id="audio",
        ),
        pytest.param(
            "CameraOperatingMode",
            "HomeKitCameraActive",
            0,
            {"homekit_camera_active": False},
            id="camera_off",
        ),
    ],
)
def test_recording_state_properties(
    recording_camera: Any,
    service: str,
    char: str,
    value: int,
    expected: dict[str, bool],
) -> None:
    defaults = {
        "recording_active": False,
        "recording_audio_active": False,
        "homekit_camera_active": True,
    }
    for name, default in defaults.items():
        assert getattr(recording_camera, name) is default
    recording_camera.get_service(service).get_characteristic(char).set_value(value)
    for name, default in {**defaults, **expected}.items():
        assert getattr(recording_camera, name) is default


def test_recording_state_properties_without_recording() -> None:
    with (
        patch("pyhap.accessory_driver.AccessoryDriver.persist"),
        patch("pyhap.accessory_driver.AccessoryDriver.load"),
    ):
        driver = AccessoryDriver(loop=MagicMock(), listen_address="127.0.0.1")
        camera = Camera({"address": "127.0.0.1"}, driver, "Cam")
    assert camera.recording_active is False
    assert camera.recording_audio_active is False
    assert camera.homekit_camera_active is True


# --- HDS SetupDataStreamTransport write-response handshake ------------------


def test_data_stream_transport_service_present(recording_camera: Any) -> None:
    service = recording_camera.get_service("DataStreamTransportManagement")
    assert service.get_characteristic("Version").get_value() == "1.0"
    assert (
        service.get_characteristic(
            "SupportedDataStreamTransportConfiguration"
        ).get_value()
        is not None
    )


def _write_context(camera: Any, client: tuple[str, int]) -> CharWriteContext:
    """The write context of a SetupDataStreamTransport write of ``client``."""
    char = camera.get_service("DataStreamTransportManagement").get_characteristic(
        "SetupDataStreamTransport"
    )
    return CharWriteContext(
        client_addr=client,
        client_uuid=None,
        connection=HAPConnectionHandle(client, 1),
        deadline=time.monotonic() + RESPONSE_TIMEOUT,
        characteristic=char,
        is_admin=True,
    )


def test_setup_data_stream_transport_without_session_errors(
    recording_camera: Any,
) -> None:
    camera = recording_camera
    # No session key for this client, and no listener started.
    request = tlv.encode(hds.SETUP_TYPES["CONTROLLER_KEY_SALT"], b"\x11" * 32)
    # SetupDataStreamTransport is a write-response characteristic: the encoded
    # response is RETURNED from the handler (so HAP puts it in the write
    # response), not stored on the characteristic.
    value = camera.set_data_stream_transport(
        to_base64_str(request), _write_context(camera, ("10.0.0.9", 5000))
    )
    objs = tlv.decode(base64_to_bytes(value))
    assert objs[hds.SETUP_RESPONSE_TYPES["STATUS"]] == hds.SETUP_STATUS_GENERIC_ERROR


def _hap_connection(
    camera: Any, client: tuple[str, int], shared_key: bytes | None = None
) -> HAPServerProtocol:
    """Register a HAP connection from ``client`` with the camera's driver."""
    driver = camera.driver
    # As driver.add_accessory does for a standalone accessory.
    camera.aid = STANDALONE_AID
    driver.accessory = camera
    transport = MagicMock()
    transport.get_extra_info.return_value = client
    connection = HAPServerProtocol(MagicMock(), driver.http_server.connections, driver)
    connection.connection_made(transport)
    connection._shared_key = shared_key  # as set by pair-verify
    return connection


async def _write_setup(
    camera: Any, connection: HAPServerProtocol, controller_key_salt: bytes
) -> dict[bytes, Any]:
    """Write SetupDataStreamTransport through the HAP write-response path."""
    char = camera.get_service("DataStreamTransportManagement").get_characteristic(
        "SetupDataStreamTransport"
    )
    request = tlv.encode(hds.SETUP_TYPES["CONTROLLER_KEY_SALT"], controller_key_salt)
    response = camera.driver._set_characteristics_for_controller(
        {
            HAP_REPR_CHARS: [
                {
                    HAP_REPR_AID: camera.aid,
                    HAP_REPR_IID: char.broker.iid_manager.get_iid(char),
                    HAP_REPR_VALUE: to_base64_str(request),
                    "r": True,
                }
            ]
        },
        connection.peername,
        RESPONSE_TIMEOUT,
        connection=connection.connection_handle,
    )
    assert inspect.isawaitable(response)
    result = await response
    assert result is not None
    return tlv.decode(base64_to_bytes(result[HAP_REPR_CHARS][0][HAP_REPR_VALUE]))


@pytest.mark.asyncio
async def test_setup_data_stream_transport_write_response_plumbing(
    recording_camera: Any,
) -> None:
    # The HAP write path hands the handler the writing connection and
    # forwards its RETURN value. The HDS keys come from that connection's
    # session key.
    camera = recording_camera
    await camera._ensure_hds_listener()
    try:
        client = ("10.0.0.9", 5000)
        shared_key, controller_key_salt = os.urandom(32), os.urandom(32)
        _hap_connection(camera, ("10.0.0.8", 5000), os.urandom(32))
        connection = _hap_connection(camera, client, shared_key)
        objs = await _write_setup(camera, connection, controller_key_salt)
        assert objs[hds.SETUP_RESPONSE_TYPES["STATUS"]] == hds.SETUP_STATUS_SUCCESS
        accessory_key_salt = objs[hds.SETUP_RESPONSE_TYPES["ACCESSORY_KEY_SALT"]]
        (pending,) = camera._hds_listener._pending
        # Same keys as the controller derives from the raw session key.
        assert (pending.encrypt_key, pending.decrypt_key) == hds.derive_keys(
            shared_key, controller_key_salt, accessory_key_salt
        )
    finally:
        await camera.stop()


@pytest.mark.asyncio
async def test_setup_data_stream_transport_unencrypted_connection_errors(
    recording_camera: Any,
) -> None:
    camera = recording_camera
    await camera._ensure_hds_listener()
    try:
        client = ("10.0.0.9", 5000)
        connection = _hap_connection(camera, client)
        objs = await _write_setup(camera, connection, os.urandom(32))
        assert (
            objs[hds.SETUP_RESPONSE_TYPES["STATUS"]] == hds.SETUP_STATUS_GENERIC_ERROR
        )
        assert not camera._hds_listener._pending
    finally:
        await camera.stop()


def test_single_argument_setter_still_called_with_one_argument(
    recording_camera: Any,
) -> None:
    # Regression guard for the characteristic change: a plain single-argument
    # setter must still be invoked with the value alone even when a client
    # address is available.
    mute = recording_camera.get_service("Microphone").get_characteristic("Mute")
    seen = []
    mute.setter_callback = seen.append
    mute.client_update_value(True, connection_of(("10.0.0.9", 5000)))
    assert seen == [True]


@pytest.mark.asyncio
async def test_setup_data_stream_transport_with_session(
    recording_camera: Any,
) -> None:
    camera = recording_camera
    await camera._ensure_hds_listener()
    try:
        client = ("10.0.0.9", 5000)
        _hap_connection(camera, client, os.urandom(32))
        request = tlv.encode(hds.SETUP_TYPES["CONTROLLER_KEY_SALT"], os.urandom(32))
        value = camera.set_data_stream_transport(
            to_base64_str(request), _write_context(camera, client)
        )
        objs = tlv.decode(base64_to_bytes(value))
        assert objs[hds.SETUP_RESPONSE_TYPES["STATUS"]] == hds.SETUP_STATUS_SUCCESS
        assert objs[hds.SETUP_RESPONSE_TYPES["ACCESSORY_KEY_SALT"]]
        # The write response must carry the accessory's TCP listening port so
        # the controller can open the HDS connection.
        session_params = tlv.decode(
            objs[hds.SETUP_RESPONSE_TYPES["TRANSPORT_TYPE_SESSION_PARAMETERS"]]
        )
        port = int.from_bytes(
            session_params[hds.TRANSPORT_SESSION_PARAM_TCP_LISTENING_PORT], "little"
        )
        assert port == camera._hds_listener.port
    finally:
        await camera.stop()


async def test_camera_off_in_home_app_marks_sensor_inactive(
    recording_camera: Any,
) -> None:
    camera_active = recording_camera.get_service(
        "CameraOperatingMode"
    ).get_characteristic("HomeKitCameraActive")
    status_active = recording_camera.get_service("MotionSensor").get_characteristic(
        "StatusActive"
    )
    recording_camera.homekit_camera_active_changed = MagicMock()

    with patch.object(recording_camera, "publish") as publish:
        await client_write(camera_active, 0)
    # Subscribed controllers learn about the inactive sensor, exactly once.
    events = [
        call.args[0] for call in publish.call_args_list if call.args[1] is status_active
    ]
    assert events == [False]
    assert status_active.get_value() is False
    recording_camera.homekit_camera_active_changed.assert_called_once_with(False)

    await client_write(camera_active, 1)
    assert status_active.get_value() is True
    recording_camera.homekit_camera_active_changed.assert_called_with(True)


async def test_sensor_follows_camera_active_set_without_write(
    recording_camera: Any,
) -> None:
    """E.g. a restored or locally set value, which runs no setter.

    A sync ``get_value`` answers the stored value until a read runs: a
    delegate answers the reads, deriving the sensor status from the
    camera's active state.
    """
    camera = recording_camera
    camera.get_service("CameraOperatingMode").get_characteristic(
        "HomeKitCameraActive"
    ).set_value(0)
    status_active = camera.get_service("MotionSensor").get_characteristic(
        "StatusActive"
    )

    assert status_active.get_value() is True

    context = CharReadContext(
        client_addr=None,
        client_uuid=None,
        connection=HAPConnectionHandle(None, 1),
        deadline=math.inf,
        characteristic=status_active,
    )
    assert status_active.delegate is not None
    assert await status_active.delegate.on_get(context) is False


async def test_sensor_event_after_restored_camera_off(recording_camera: Any) -> None:
    """A restore sets the value without a write, the next write still notifies."""
    camera_active = recording_camera.get_service(
        "CameraOperatingMode"
    ).get_characteristic("HomeKitCameraActive")
    status_active = recording_camera.get_service("MotionSensor").get_characteristic(
        "StatusActive"
    )
    camera_active.set_value(0, should_notify=False)

    with patch.object(recording_camera, "publish") as publish:
        await client_write(camera_active, 1)
    events = [
        call.args[0] for call in publish.call_args_list if call.args[1] is status_active
    ]
    assert events == [True]


@pytest.mark.asyncio
async def test_hds_snapshot_asks_the_snapshot_methods(recording_camera: Any) -> None:
    """A snapshot over HDS is served like one over /resource."""
    camera = recording_camera
    asked = []

    def get_snapshot(image_size: dict[str, Any]) -> bytes:
        asked.append(image_size)
        return b"sync"

    async def async_get_snapshot(image_size: dict[str, Any]) -> bytes:
        asked.append(image_size)
        return b"async"

    camera.get_snapshot = get_snapshot
    assert await camera._hds_snapshot(640, 360) == b"sync"
    camera.async_get_snapshot = async_get_snapshot
    assert await camera._hds_snapshot(1280, 720) == b"async"
    assert asked == [
        {
            "aid": camera.aid,
            "resource-type": "image",
            "image-width": width,
            "image-height": height,
        }
        for width, height in ((640, 360), (1280, 720))
    ]


def test_hds_connection_serves_snapshots(recording_camera: Any) -> None:
    """Every HDS connection of the camera answers snapshot streams."""
    connection = hds_server.HDSConnection(hds_server.HDSListener())
    with patch.object(camera_module.hds_recording, "RecordingStreamManager") as manager:
        recording_camera._on_hds_connection(connection)
    assert manager.call_args.args[0] is connection
    assert (
        manager.call_args.kwargs["snapshot_delegate"] == recording_camera._hds_snapshot
    )
