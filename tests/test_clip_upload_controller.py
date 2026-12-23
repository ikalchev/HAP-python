"""Tests for the events and the stored state of the clip upload."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import pathlib
import threading
import time
from typing import Any
from unittest.mock import patch
import uuid

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
import pytest

from pyhap import hksv3
from pyhap.accessory import Bridge
from pyhap.accessory_driver import AccessoryDriver
from pyhap.camera import Camera
from pyhap.characteristic import Characteristic
from pyhap.const import HAP_SERVER_STATUS
from pyhap.encoder import AccessoryEncoder
from pyhap.errors import HapStatusError
from pyhap.media._clip_upload import controller as cb, events
from pyhap.media._clip_upload.events import (
    Event,
    EventType,
)
from pyhap.state import State
from pyhap.util import base64_to_bytes, to_base64_str
from tests.conftest import client_write

from .clip_hub import (
    ADMIN,
    CLIENT,
    INVALID,
    NEEDS_UPDATE,
    NOT_EC_KEY,
    UP_TO_DATE,
    URL,
    Hub,
    attach,
    build_camera,
    camera_options,
    clip_id,
    command_upload,
    controller_fixture,  # noqa: F401 - fixture
    drain,
    driver_fixture,  # noqa: F401 - fixture
    hub_fixture,  # noqa: F401 - fixture
    item,
    make_driver,
    needs_update,
    pair,
    read,
    reported_upload,
    restart,
    short_numbers_fixture,  # noqa: F401 - fixture
    time_numbers_fixture,  # noqa: F401 - fixture
    upload_value,
    uploader_fixture,  # noqa: F401 - fixture
    write,
)
from .media_peer import wait_until

# --- Events ------------------------------------------------------------------


def _event_command(command: int, **more: int) -> bytes:
    data = item(1, bytes((command,)))
    return data + b"".join(
        item(int(tag[1:]), value.to_bytes(8, "little")) for tag, value in more.items()
    )


async def _events(controller: cb.ClipUploadController, value: bytes) -> list[bytes]:
    status, answer = await write(controller, controller._event_char, value)
    assert status == 0
    assert answer is not None
    return [event for _, event in hksv3.decode_items(answer)]


async def test_event_queue(controller: cb.ClipUploadController) -> None:
    with patch.object(Characteristic, "notify", autospec=True) as notify:
        controller.motion_changed(True)
        controller.motion_changed(True)
        controller.session_started(reported_upload(4))
        controller.session_failed(reported_upload(4))
        controller.session_stopped(reported_upload(4))
        controller.motion_changed(False)
        assert [call.args[0] for call in notify.call_args_list] == (
            [controller._sequence_char] * 5
        )
    # From the current time on, 1 in these tests.
    assert await read(controller, controller._sequence_char) == 6
    expected = [
        Event(2, EventType.MOTION, True),
        Event(3, EventType.SESSION_START, 4),
        Event(4, EventType.SESSION_ERROR, 4),
        Event(5, EventType.SESSION_STOP, 4),
        Event(6, EventType.MOTION, False),
    ]
    assert list(controller._events.events) == expected
    encoded = [event.encode() for event in expected]
    assert await _events(controller, _event_command(1)) == encoded
    assert await _events(controller, _event_command(1, t2=0, t3=10)) == encoded
    assert await _events(controller, _event_command(1, t2=4, t3=2)) == encoded[2:4]
    # Acknowledged events leave the queue.
    assert await _events(controller, _event_command(2, t2=4)) == []
    assert await _events(controller, _event_command(1)) == encoded[3:]
    assert await _events(controller, _event_command(2)) == []
    assert await _events(controller, _event_command(1)) == []
    # The numbers go on.
    controller.motion_changed(True)
    assert controller._events.events[0].number == 7
    for bad in (b"", _event_command(9), "%%%"):
        status, _ = await write(controller, controller._event_char, bad)
        assert status == INVALID


async def test_event_queue_is_bounded(controller: cb.ClipUploadController) -> None:
    for number in range(events._MAX_EVENTS + 3):
        controller.session_started(reported_upload(number))
    assert len(controller._events.events) == events._MAX_EVENTS
    assert controller._events.events[0].number == 5
    await drain()


async def test_motion_of_the_camera_is_queued(
    controller: cb.ClipUploadController,
) -> None:
    camera = controller.camera
    camera.set_motion_detected(True)
    camera.set_motion_detected(True)
    camera.set_motion_detected(False)
    assert [(event.type, event.value) for event in controller._events.events] == [
        (EventType.MOTION, True),
        (EventType.MOTION, False),
    ]


async def test_motion_from_another_thread_is_queued_in_the_loop(
    controller: cb.ClipUploadController,
) -> None:
    """Verify the event queue is only changed in the driver's loop.

    An application may report motion from a thread of its own.
    """
    camera = controller.camera
    threads: list[threading.Thread] = []
    push = controller._push_event

    def note(*args: Any, **kwargs: Any) -> None:
        threads.append(threading.current_thread())
        push(*args, **kwargs)

    with patch.object(controller, "_push_event", side_effect=note):
        await asyncio.to_thread(camera.set_motion_detected, True)
        await wait_until(lambda: len(threads) == 1)
        await asyncio.to_thread(controller.motion_changed, False)
        await wait_until(lambda: len(threads) == 2)
    assert threads == [threading.current_thread()] * 2
    assert [event.value for event in controller._events.events] == [True, False]
    assert controller._sequence_char.value == 3


async def test_motion_after_the_loop_closed_is_dropped(
    controller: cb.ClipUploadController, caplog: pytest.LogCaptureFixture
) -> None:
    """Verify a sensor's thread that outlives the loop does not fail."""
    caplog.set_level(logging.DEBUG)
    closed = asyncio.new_event_loop()
    closed.close()
    with (
        patch.object(controller.camera.driver, "loop", closed),
        patch.object(closed, "is_running", return_value=True),
    ):
        await asyncio.to_thread(controller.motion_changed, True)
    assert "the loop is closed" in caplog.text
    assert not controller._events.events


async def test_no_event_without_a_pairing(
    controller: cb.ClipUploadController, hub: Hub
) -> None:
    """Verify nothing is queued or stored for a camera that is not paired."""
    await hub.provision(controller)
    camera = controller.camera
    driver: Any = camera.driver
    assert await command_upload(controller, upload_value(b"session", 1)) == 1
    driver.unpair(ADMIN)
    await drain()
    assert not driver.state.paired
    driver.async_persist.reset_mock()
    with patch.object(Characteristic, "notify", autospec=True) as notify:
        # What an upload that ends with the pairing reports, and a busy scene.
        controller.session_failed(reported_upload(1))
        controller.session_started(reported_upload(2))
        controller.session_stopped(reported_upload(2))
        camera.set_motion_detected(True)
        controller.motion_changed(False)
        assert controller._sequence_char not in [
            call.args[0] for call in notify.call_args_list
        ]
    await drain()
    assert controller._credentials.store() == {}
    assert not controller._events.events
    assert controller._sequence_char.value == 1
    assert not any(driver.state.accessory_states.values())
    driver.async_persist.assert_not_called()
    # The next home starts with an empty queue.
    await Hub().provision(controller)
    assert await _events(controller, _event_command(1)) == []
    controller.motion_changed(True)
    assert len(controller._events.events) == 1


# --- Stored state ------------------------------------------------------------


async def test_state_survives_a_restart(
    tmp_path: pathlib.Path, controller: cb.ClipUploadController, hub: Hub
) -> None:
    await hub.provision(controller)
    controller.motion_changed(True)
    assert controller._take_number() == 1
    before = controller._credentials.for_upload
    assert before is not None
    driver: Any = controller.camera.driver
    await drain()
    assert driver.async_persist.call_count >= 1

    with patch.object(Characteristic, "notify", autospec=True) as notify:
        restored = restart(tmp_path, driver)
        notify.assert_not_called()
    after = restored._credentials.for_upload
    assert after is not None
    assert after.client_key.private_numbers() == before.client_key.private_numbers()
    assert (after.certificate, after.authority) == (
        before.certificate,
        before.authority,
    )
    assert (after.camera_key, after.key_number) == (hub.camera_key, hub.key_number)
    assert after.publishing_point == URL
    assert after.server_authorities == before.server_authorities
    assert not needs_update(restored)
    assert restored._renewal_timer is not None
    for name in (
        "_status_char",
        "_key_id_char",
        "_certificate_char",
        "_publishing_point_char",
    ):
        assert getattr(restored, name).value == getattr(controller, name).value, name
    assert restored._key_char.value == ""
    # The events are not kept.
    assert not restored._events.events
    await restored.close()


async def test_state_is_restored_for_a_camera_built_with_its_aid(
    driver: AccessoryDriver, controller: cb.ClipUploadController, hub: Hub
) -> None:
    await hub.provision(controller)
    camera = Camera(camera_options(), driver, "Cam", aid=1)
    restored = attach(camera)
    assert restored._credentials.for_upload is not None
    assert not needs_update(restored)


async def test_stored_state_is_json(
    controller: cb.ClipUploadController, hub: Hub
) -> None:
    await hub.provision(controller)
    controller.session_failed(reported_upload(1))
    state = controller.camera.driver.state
    buffer = io.StringIO()
    AccessoryEncoder().persist(buffer, state)
    stored = json.loads(buffer.getvalue())["accessory_states"]["1"][cb._STATE_KEY]
    assert sorted(stored) == [
        "camera_key",
        "certificate",
        "client_key",
        "next_session",
        "publishing_point",
    ]
    buffer.seek(0)
    loaded = State()
    AccessoryEncoder().load_into(buffer, loaded)
    assert loaded.accessory_states[1][cb._STATE_KEY] == stored


@pytest.mark.parametrize(
    ("damage", "kept"),
    [
        ({"client_key": "no key"}, {"camera_key", "publishing_point"}),
        ({"client_key": 7}, {"camera_key", "publishing_point"}),
        ({"client_key": NOT_EC_KEY}, {"camera_key", "publishing_point"}),
        ({"certificate": "AQFj"}, {"client_key", "camera_key", "publishing_point"}),
        ({"certificate": 7}, {"client_key", "camera_key", "publishing_point"}),
        ({"camera_key": "AQFj"}, {"client_key", "certificate", "publishing_point"}),
        ({"publishing_point": "%%%"}, {"client_key", "certificate", "camera_key"}),
        ({"publishing_point": 7}, {"client_key", "certificate", "camera_key"}),
        (
            {"next_session": "x"},
            {"client_key", "certificate", "camera_key", "publishing_point"},
        ),
        (
            {"next_session": 1 << 70},
            {"client_key", "certificate", "camera_key", "publishing_point"},
        ),
    ],
)
@pytest.mark.usefixtures("time_numbers")
async def test_damaged_state_is_asked_for_again(
    tmp_path: pathlib.Path,
    controller: cb.ClipUploadController,
    hub: Hub,
    damage: dict[str, Any],
    kept: set[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    await hub.provision(controller)
    controller.motion_changed(True)
    before = int(time.time())
    driver = controller.camera.driver
    driver.accessory_state(1)[cb._STATE_KEY].update(damage)
    restored = restart(tmp_path, driver)
    assert set(restored._credentials.store()) == kept
    assert "Ignoring the stored" in caplog.text
    complete = len(kept) == 4
    assert needs_update(restored) is not complete
    assert (restored._credentials.for_upload is not None) is complete
    assert restored._status_char.value == (UP_TO_DATE if complete else NEEDS_UPDATE)
    if "next_session" in damage:
        # The numbers used are lost with it, the time is ahead of them.
        assert "Ignoring the stored session number of aid 1" in caplog.text
        assert before <= restored._take_number() <= time.time()
    await restored.close()


@pytest.mark.usefixtures("time_numbers")
async def test_restored_backup_skips_the_numbers_used_since(
    tmp_path: pathlib.Path, controller: cb.ClipUploadController, hub: Hub
) -> None:
    """Verify an old state file does not lead to numbers in use."""
    clock = 1_800_000_000
    await hub.provision(controller)
    driver = controller.camera.driver
    driver.persist()
    backup = pathlib.Path(driver.persist_file).read_bytes()
    with patch.object(cb.time, "time", return_value=clock):
        first = restart(tmp_path, driver)
        used = [first._take_number() for _ in range(100)]
        await first.close()
    assert used[0] == clock
    pathlib.Path(driver.persist_file).write_bytes(backup)
    # A clip takes longer than a second.
    with patch.object(cb.time, "time", return_value=clock + 200):
        restored = build_camera(make_driver(tmp_path))[1]
        assert restored._take_number() > used[-1]
    await restored.close()


@pytest.mark.parametrize("clock", [0, 5])
@pytest.mark.usefixtures("time_numbers")
async def test_wrong_clock_keeps_the_stored_number(
    tmp_path: pathlib.Path, controller: cb.ClipUploadController, hub: Hub, clock: int
) -> None:
    """Verify a clock that is not set yet does not lead back."""
    await hub.provision(controller)
    used = [controller._take_number() for _ in range(40)]
    with patch.object(cb.time, "time", return_value=clock):
        restored = restart(tmp_path, controller.camera.driver)
    assert restored._take_number() > used[-1]
    await restored.close()


async def test_certificate_of_a_lost_key_is_dropped(
    tmp_path: pathlib.Path, controller: cb.ClipUploadController, hub: Hub
) -> None:
    await hub.provision(controller)
    driver = controller.camera.driver
    other = ec.generate_private_key(ec.SECP256R1())
    driver.accessory_state(1)[cb._STATE_KEY]["client_key"] = other.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    restored = restart(tmp_path, driver)
    assert restored._credentials.written("certificate") == ""
    assert needs_update(restored)
    assert restored._certificate_char.value == ""


@pytest.mark.parametrize("stored", [[], "x", {"next_session": 0}])
async def test_unusable_stored_state(
    tmp_path: pathlib.Path, driver: AccessoryDriver, stored: Any
) -> None:
    driver.accessory_state(1)[cb._STATE_KEY] = stored
    controller = restart(tmp_path, driver)
    assert needs_update(controller)
    assert controller._take_number() >= 1


async def test_nothing_is_stored_without_a_pairing(tmp_path: pathlib.Path) -> None:
    """Verify a camera nobody paired puts nothing into the state file."""
    controller = build_camera(make_driver(tmp_path))[1]
    assert [controller._take_number() for _ in range(40)][-1] == 40
    controller.session_started(reported_upload(1))
    assert cb._STATE_KEY not in controller.camera.driver.accessory_state(1)
    assert not controller._events.events


async def test_last_unpair_forgets_everything(
    controller: cb.ClipUploadController, hub: Hub
) -> None:
    camera = controller.camera
    driver = camera.driver
    clients = [uuid.uuid4(), ADMIN]
    pair(driver, clients[0])
    await hub.provision(controller)
    controller.motion_changed(True)
    await write(controller, controller._upload_char, upload_value(b"session", 1))

    driver.unpair(clients[0])
    assert controller._credentials.for_upload is not None

    with patch.object(Characteristic, "notify", autospec=True) as notify:
        driver.unpair(clients[1])
        assert controller._sequence_char not in [
            call.args[0] for call in notify.call_args_list
        ]
    assert controller._credentials.for_upload is None
    # The numbers count on: the ones used are the camera's, not the home's.
    assert controller._credentials.store() == {}
    assert not controller._sessions._sessions
    assert needs_update(controller)
    assert controller._status_char.value == NEEDS_UPDATE
    assert controller._renewal_timer is None
    for char in (
        controller._key_id_char,
        controller._certificate_char,
        controller._publishing_point_char,
    ):
        assert char.value == ""
    assert not controller._events.events
    await drain()
    assert not any(driver.state.accessory_states.values())
    # The next home gets a key of its own.
    former = hub.camera_key
    await Hub().provision(controller)
    credentials = controller._credentials.for_upload
    assert credentials is not None
    assert credentials.camera_key != former
    assert controller._take_number() == 2


async def test_pairings_removed_from_the_state_forget_everything(
    controller: cb.ClipUploadController, hub: Hub
) -> None:
    """Verify an application may remove the pairings itself, like Home Assistant."""
    await hub.provision(controller)
    driver = controller.camera.driver
    assert await command_upload(controller, upload_value(b"session", 1)) == 1
    driver.state.remove_paired_client(ADMIN)
    assert controller._credentials.for_upload is None
    assert needs_update(controller)
    assert not controller._sessions._sessions
    # The next home provisions the camera, nothing of the old one comes back.
    client = uuid.uuid4()
    pair(driver, client)
    await write(controller, controller._csr_char, item(1, bytes(32)))
    stored = driver.accessory_state(1)[cb._STATE_KEY]
    assert sorted(stored) == ["client_key", "next_session"]
    status, _ = await write(
        controller, controller._upload_char, upload_value(b"session2", 1)
    )
    assert status == HAP_SERVER_STATUS.RESOURCE_DOES_NOT_EXIST


@pytest.mark.usefixtures("time_numbers")
async def test_session_numbers_begin_at_the_current_time(
    tmp_path: pathlib.Path, controller: cb.ClipUploadController, hub: Hub
) -> None:
    """Verify a camera that was unpaired or lost its state uses no number again."""
    clock = 1_800_000_000
    with patch.object(cb.time, "time", return_value=clock):
        controller.reset()
        await hub.provision(controller)
        used = [controller._take_number() for _ in range(3)]
        assert used == [clock, clock + 1, clock + 2]
        controller.camera.driver.unpair(ADMIN)
        # Within the same second.
        assert controller._take_number() == clock + 3
    with patch.object(cb.time, "time", return_value=clock + 60):
        lost = build_camera(make_driver(tmp_path))[1]
        assert lost._take_number() == clock + 60
    await lost.close()


async def test_camera_before_its_driver_loaded_the_state(
    tmp_path: pathlib.Path, controller: cb.ClipUploadController, hub: Hub
) -> None:
    """A camera built before add_accessory gets its state when it is added."""
    await hub.provision(controller)
    assert [controller._take_number() for _ in range(2)] == [1, 2]
    controller.camera.driver.persist()
    stored = controller.camera.driver.accessory_state(1)[cb._STATE_KEY]["next_session"]
    driver = make_driver(tmp_path)
    camera = Camera(camera_options(), driver, "Cam")
    restored = attach(camera)
    assert camera.aid is None
    assert needs_update(restored)
    assert restored._credentials.for_upload is None
    driver.add_accessory(camera)
    assert not needs_update(restored)
    assert restored._credentials.for_upload is not None
    assert restored._take_number() >= stored > 2
    await restored.close()


@pytest.mark.parametrize("bridged", [False, True])
async def test_nothing_is_saved_before_the_driver_loaded_the_state(
    tmp_path: pathlib.Path, controller: cb.ClipUploadController, hub: Hub, bridged: bool
) -> None:
    """Verify a camera that reports before it is added keeps the stored state.

    A save ahead of the driver's load would replace the state file, and the
    pairings with it.
    """
    await hub.provision(controller)
    first: Any = controller.camera.driver
    if bridged:
        # The entry a bridged camera with this aid would have.
        first.accessory_state(2)[cb._STATE_KEY] = first.accessory_state(1)[
            cb._STATE_KEY
        ]
    first.persist()
    path = tmp_path / "accessory.state"
    before = path.read_bytes()
    first.async_persist.reset_mock()

    driver = make_driver(tmp_path)
    assert not driver.state.paired
    top: Any
    if bridged:
        top = Bridge(driver, "Bridge")
        camera = Camera(camera_options(), driver, "Cam")
        restored = attach(camera)
        top.add_accessory(camera)
    else:
        top = camera = Camera(camera_options(), driver, "Cam", aid=1)
        restored = attach(camera)
    camera.set_motion_detected(True)
    restored.session_failed(reported_upload(1))
    restored.reset()
    with pytest.raises(HapStatusError) as refused:
        await client_write(
            restored._csr_char, to_base64_str(item(1, bytes(32))), CLIENT
        )
    assert refused.value.status == HAP_SERVER_STATUS.RESOURCE_BUSY
    await drain()
    first.async_persist.assert_not_called()
    assert not any(driver.state.accessory_states.values())
    assert restored._credentials.store() == {}

    driver.add_accessory(top)
    assert path.read_bytes() == before
    assert driver.state.paired
    assert restored._credentials.for_upload is not None
    assert not needs_update(restored)
    await restored.close()


def _bridged(
    driver: AccessoryDriver, camera_first: bool
) -> tuple[Camera, cb.ClipUploadController]:
    """A camera on a bridge, added before or after the bridge is on its driver."""
    bridge = Bridge(driver, "Bridge")
    if not camera_first:
        driver.add_accessory(bridge)
    camera = Camera(camera_options(), driver, "Cam")
    controller = attach(camera)
    bridge.add_accessory(camera)
    if camera_first:
        driver.add_accessory(bridge)
    return camera, controller


async def test_camera_added_to_a_bridge_that_is_on_its_driver(
    tmp_path: pathlib.Path, driver: AccessoryDriver, hub: Hub
) -> None:
    """Verify a camera that gets its aid after the driver's load is restored.

    Nobody restores such a camera, and its first save would replace what
    is stored for it.
    """
    camera, controller = _bridged(driver, camera_first=True)
    await hub.provision(controller)
    before = controller._credentials.for_upload
    assert before is not None
    assert [controller._take_number() for _ in range(5)] == [1, 2, 3, 4, 5]
    driver.persist()
    aid = camera.aid
    assert aid == 2
    stored = dict(driver.accessory_state(aid)[cb._STATE_KEY])
    await controller.close()

    driver = make_driver(tmp_path)
    camera, restored = _bridged(driver, camera_first=False)
    assert camera.aid == aid
    assert driver.accessory_state(aid)[cb._STATE_KEY] == stored
    # A hub reads what is stored, whatever it reads first.
    assert await read(restored, restored._status_char) == UP_TO_DATE
    assert base64_to_bytes(await read(restored, restored._key_id_char)) == (
        b"\x01\x08" + hub.key_number.to_bytes(8, "little")
    )
    after = restored._credentials.for_upload
    assert after is not None
    assert after.client_key.private_numbers() == before.client_key.private_numbers()
    assert (after.camera_key, after.publishing_point) == (hub.camera_key, URL)
    assert restored._renewal_timer is not None
    # No number is used again and a save keeps what was stored.
    assert restored._take_number() == 6
    kept = driver.accessory_state(aid)[cb._STATE_KEY]
    for name in ("client_key", "certificate", "camera_key", "publishing_point"):
        assert kept[name] == stored[name], name
    assert kept["next_session"] == 7
    await restored.close()


@pytest.mark.parametrize("first", ["read", "write", "event"])
async def test_late_bridged_camera_loads_before_anything_else(
    tmp_path: pathlib.Path, driver: AccessoryDriver, hub: Hub, first: str
) -> None:
    """Verify whatever comes first finds the stored state of the camera."""
    camera, controller = _bridged(driver, camera_first=True)
    await hub.provision(controller)
    assert controller._take_number() == 1
    driver.persist()
    stored = dict(driver.accessory_state(2)[cb._STATE_KEY])
    await controller.close()

    driver = make_driver(tmp_path)
    camera, restored = _bridged(driver, camera_first=False)
    if first == "read":
        assert await read(restored, restored._status_char) == UP_TO_DATE
    elif first == "write":
        value = upload_value(b"session", 1)
        status, answer = await write(restored, restored._upload_char, value)
        assert status == 0
        assert clip_id(answer) >= stored["next_session"]
    else:
        restored.session_started(reported_upload(1))
    assert restored._credentials.for_upload is not None
    kept = driver.accessory_state(2)[cb._STATE_KEY]
    assert kept["client_key"] == stored["client_key"]
    assert kept["next_session"] >= stored["next_session"]
    await restored.close()
