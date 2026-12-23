"""Tests for the events and the stored state of the clip upload."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import pathlib
import threading
import time
from typing import Any
from unittest.mock import Mock, patch
import uuid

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
from tests.media_peer import wait_until

from .hub import (
    ADMIN,
    CLIENT,
    INVALID,
    NEEDS_UPDATE,
    NTP,
    TOKEN,
    UP_TO_DATE,
    URL,
    Char,
    Hub,
    activity_value,
    attach,
    build_camera,
    camera_options,
    char_of,
    clip_id,
    command_upload,
    drain,
    item,
    make_driver,
    needs_update,
    notified,
    pair,
    read,
    reported_upload,
    restart,
    stop_value,
    upload_value,
    value_of,
    write,
)

# --- Events ------------------------------------------------------------------


def _event_command(command: int, **more: int) -> bytes:
    data = item(1, bytes((command,)))
    return data + b"".join(
        item(int(tag[1:]), value.to_bytes(8, "little")) for tag, value in more.items()
    )


async def _events(controller: cb.ClipUploadController, value: bytes) -> list[bytes]:
    status, answer = await write(controller, Char.EVENT, value)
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
    assert notified(notify) == [Char.SEQUENCE] * 5
    # From the current time on, 1 in these tests.
    assert await read(controller, Char.SEQUENCE) == 6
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
        status, _ = await write(controller, Char.EVENT, bad)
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
    assert value_of(controller, Char.SEQUENCE) == 3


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
    assert notified(notify) == []
    await drain()
    assert controller._credentials.store() == {}
    assert not controller._events.events
    assert value_of(controller, Char.SEQUENCE) == 1
    assert not any(driver.state.accessory_states.values())
    driver.async_persist.assert_not_called()
    # The next home starts with an empty queue.
    await Hub().provision(controller)
    assert await _events(controller, _event_command(1)) == []
    controller.motion_changed(True)
    assert len(controller._events.events) == 1


# --- Upload commands ---------------------------------------------------------


async def test_verdict(controller: cb.ClipUploadController) -> None:
    char = Char.VERDICT
    status, answer = await write(controller, char, activity_value(), response=False)
    assert (status, answer) == (0, None)
    # Nothing reads the verdict back.
    assert value_of(controller, char) == ""
    for bad in (item(1, b"\x01"), b"\x01", "%%%"):
        assert (await write(controller, char, bad))[0] == INVALID


async def test_upload_commands(
    controller: cb.ClipUploadController, uploader: Mock, hub: Hub
) -> None:
    """Verify a hub's commands reach the uploader and are answered the Clip ID."""
    await hub.provision(controller)
    session = os.urandom(16)
    assert await command_upload(controller, upload_value(session, 1)) == 1
    (upload,) = uploader.start.call_args.args
    assert (upload.session_id, upload.number) == (session, 1)
    assert (upload.start, upload.stop) == (NTP, None)
    assert upload.credentials == controller._credentials.for_upload
    assert hub.camera_key.hex() not in repr(upload)
    assert TOKEN not in repr(upload)
    assert await command_upload(controller, stop_value(session, NTP + 20)) == 1
    uploader.stop.assert_called_once_with(upload)
    assert upload.stop == NTP + 20
    # One command can do both.
    stop = (NTP + 9).to_bytes(8, "little")
    both = upload_value(b"other", 2, NTP + 5, t4=stop, t5=b"\x02")
    assert await command_upload(controller, both) == 2
    (upload,) = uploader.stop.call_args.args
    assert (upload.start, upload.stop) == (NTP + 5, NTP + 9)
    # A Stop of a clip the camera does not know.
    assert await command_upload(controller, upload_value(b"unknown", 3)) == 0
    assert (uploader.start.call_count, uploader.stop.call_count) == (2, 2)
    stored = controller.camera.driver.accessory_state(1)[cb._STATE_KEY]
    assert stored["next_session"] == 3


@pytest.mark.parametrize("end", ["stopped", "failed"])
async def test_uploader_ends_a_clip(
    controller: cb.ClipUploadController, uploader: Mock, hub: Hub, end: str
) -> None:
    """Verify what the uploader reports counts for the hub's next commands."""
    await hub.provision(controller)
    start = upload_value(b"session", 1)
    assert await command_upload(controller, start) == 1
    (first,) = uploader.start.call_args.args
    cut = NTP + (300 << 32)
    follow = controller.continue_upload(first, cut)
    assert (follow.number, follow.start) == (2, cut)
    getattr(controller, f"session_{end}")(follow)
    # No Start joins it. The one for its session is only new after a failure.
    assert await command_upload(controller, upload_value(b"new", 1, cut)) == 3
    assert await command_upload(controller, start) == (4 if end == "failed" else 2)
    assert controller._next_session == (5 if end == "failed" else 4)


async def test_clip_outlives_a_new_publishing_point(
    controller: cb.ClipUploadController, uploader: Mock, hub: Hub
) -> None:
    """A hub can provision again in the middle of an event."""
    await hub.provision(controller)
    session = os.urandom(8)
    char = Char.UPLOAD
    await write(controller, char, upload_value(session, 1))
    moved = hub.publishing_point_value(URL.replace(TOKEN, "other"))
    assert (await write(controller, Char.PUBLISHING_POINT, moved))[0] == 0
    status, answer = await write(controller, char, upload_value(session, 3))
    assert (status, clip_id(answer)) == (0, 1)
    (upload,) = uploader.stop.call_args.args
    assert upload.credentials.publishing_point == URL
    # The next clip goes to the new address under the next number.
    answer = (await write(controller, char, upload_value(os.urandom(8), 1)))[1]
    assert clip_id(answer) == 2
    (upload,) = uploader.start.call_args.args
    assert upload.credentials.publishing_point == URL.replace(TOKEN, "other")


@pytest.mark.parametrize("data", [b"", item(1, b"s"), upload_value(b"s", 9), "%%%"])
async def test_malformed_upload_command(
    controller: cb.ClipUploadController, uploader: Mock, hub: Hub, data: bytes | str
) -> None:
    await hub.provision(controller)
    status, answer = await write(controller, Char.UPLOAD, data)
    assert (status, answer) == (INVALID, None)
    uploader.start.assert_not_called()
    assert controller._take_number() == 1


@pytest.mark.parametrize("missing", ["certificate", "camera key", "publishing point"])
async def test_upload_is_refused_until_provisioned(
    controller: cb.ClipUploadController,
    uploader: Mock,
    hub: Hub,
    missing: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A clip is never uploaded unsealed or without its credentials."""
    await hub.provision(controller)
    char = {
        "certificate": Char.CERTIFICATE,
        "camera key": Char.KEY,
        "publishing point": Char.PUBLISHING_POINT,
    }[missing]
    assert (await write(controller, char, b""))[0] == 0
    for command in (1, 2):
        status, answer = await write(
            controller, Char.UPLOAD, upload_value(os.urandom(8), command)
        )
        assert status == HAP_SERVER_STATUS.RESOURCE_DOES_NOT_EXIST
        assert answer is None
    uploader.start.assert_not_called()
    assert "the camera is not provisioned" in caplog.text
    assert value_of(controller, Char.STATUS) == NEEDS_UPDATE
    # No session number was used.
    assert controller._next_session == 1


async def test_start_the_uploader_does_not_take_is_refused(
    controller: cb.ClipUploadController, uploader: Mock, hub: Hub
) -> None:
    await hub.provision(controller)
    session = os.urandom(8)
    char = Char.UPLOAD
    uploader.start.side_effect = RuntimeError("no room")
    status, answer = await write(controller, char, upload_value(session, 1))
    assert (status, answer) == (HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE, None)
    # The number stays used and the session is not known.
    assert controller._next_session == 2
    assert await command_upload(controller, upload_value(session, 3)) == 0
    uploader.start.side_effect = None
    assert await command_upload(controller, upload_value(session, 1)) == 2


# --- Stored state ------------------------------------------------------------


async def test_state_survives_a_restart(
    tmp_path: pathlib.Path, controller: cb.ClipUploadController, hub: Hub
) -> None:
    await hub.provision(controller)
    controller.motion_changed(True)
    assert controller._take_number() == 1
    driver: Any = controller.camera.driver
    await drain()
    assert driver.async_persist.call_count >= 1

    with patch.object(Characteristic, "notify", autospec=True) as notify:
        restored = restart(tmp_path, driver)
        notify.assert_not_called()
    assert restored._credentials.store() == controller._credentials.store()
    assert restored._credentials.for_upload is not None
    assert not needs_update(restored)
    assert restored._renewal_timer is not None
    for char in set(Char) - {Char.SEQUENCE}:
        assert value_of(restored, char) == value_of(controller, char), char
    # The events are not kept.
    assert not restored._events.events
    await restored.close()


async def test_certificate_is_checked_in_the_loop(
    tmp_path: pathlib.Path, controller: cb.ClipUploadController, hub: Hub
) -> None:
    """Verify a camera restored in an executor sets its timer in the loop.

    A loop that sleeps does not notice a timer another thread sets.
    """
    await hub.provision(controller)
    restored = restart(tmp_path, controller.camera.driver)
    restored._cancel_renewal_check()
    loop = asyncio.get_running_loop()
    threads: list[threading.Thread] = []
    call_later = loop.call_later

    def note(*args: Any) -> asyncio.TimerHandle:
        threads.append(threading.current_thread())
        return call_later(*args)

    with patch.object(loop, "call_later", side_effect=note):
        await asyncio.to_thread(restored.restore)
        await drain()
    assert threads == [threading.current_thread()]
    assert restored._renewal_timer is not None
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


async def test_damaged_credentials_are_asked_for_again(
    tmp_path: pathlib.Path, controller: cb.ClipUploadController, hub: Hub
) -> None:
    await hub.provision(controller)
    driver = controller.camera.driver
    driver.accessory_state(1)[cb._STATE_KEY]["certificate"] = 7
    restored = restart(tmp_path, driver)
    assert set(restored._credentials.store()) == {
        "client_key",
        "camera_key",
        "publishing_point",
    }
    assert value_of(restored, Char.CERTIFICATE) == ""
    assert needs_update(restored)


@pytest.mark.parametrize("number", ["x", 1 << 70])
@pytest.mark.usefixtures("time_numbers")
async def test_damaged_session_number(
    tmp_path: pathlib.Path,
    controller: cb.ClipUploadController,
    hub: Hub,
    caplog: pytest.LogCaptureFixture,
    number: Any,
) -> None:
    """Verify the current time stands in for the numbers that were used."""
    await hub.provision(controller)
    before = int(time.time())
    driver = controller.camera.driver
    driver.accessory_state(1)[cb._STATE_KEY]["next_session"] = number
    restored = restart(tmp_path, driver)
    assert "Ignoring the stored session number of aid 1" in caplog.text
    assert before <= restored._take_number() <= time.time()
    assert not needs_update(restored)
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
    await write(controller, Char.UPLOAD, upload_value(b"session", 1))

    driver.unpair(clients[0])
    assert controller._credentials.for_upload is not None

    with patch.object(Characteristic, "notify", autospec=True) as notify:
        driver.unpair(clients[1])
    assert notified(notify) == []
    assert controller._credentials.for_upload is None
    # The numbers count on: the ones used are the camera's, not the home's.
    assert controller._credentials.store() == {}
    assert not controller._sessions._sessions
    assert needs_update(controller)
    assert value_of(controller, Char.STATUS) == NEEDS_UPDATE
    assert controller._renewal_timer is None
    assert value_of(controller, Char.KEY_ID) == ""
    assert value_of(controller, Char.CERTIFICATE) == ""
    assert not controller._events.events
    await drain()
    assert not any(driver.state.accessory_states.values())
    # The next home gets a key of its own.
    former = hub.camera_key
    await Hub().provision(controller)
    credentials = controller._credentials.for_upload
    assert credentials is not None
    assert credentials.camera_key != former
    # It hears of motion that began before it.
    controller.motion_changed(True)
    assert [event.type for event in controller._events.events] == [EventType.MOTION]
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
    await write(controller, Char.REQUEST, item(1, bytes(32)))
    stored = driver.accessory_state(1)[cb._STATE_KEY]
    assert sorted(stored) == ["client_key", "next_session"]
    status, _ = await write(controller, Char.UPLOAD, upload_value(b"session2", 1))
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
            char_of(restored, Char.REQUEST), to_base64_str(item(1, bytes(32))), CLIENT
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
    assert await read(restored, Char.STATUS) == UP_TO_DATE
    assert base64_to_bytes(await read(restored, Char.KEY_ID)) == (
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


@pytest.mark.parametrize("first", ["read", "secret", "write", "event"])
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
        assert await read(restored, Char.STATUS) == UP_TO_DATE
    elif first == "secret":
        written = to_base64_str(hub.publishing_point_value())
        assert await read(restored, Char.PUBLISHING_POINT) == written
    elif first == "write":
        value = upload_value(b"session", 1)
        status, answer = await write(restored, Char.UPLOAD, value)
        assert status == 0
        assert clip_id(answer) >= stored["next_session"]
    else:
        restored.session_started(reported_upload(1))
    assert restored._credentials.for_upload is not None
    kept = driver.accessory_state(2)[cb._STATE_KEY]
    assert kept["client_key"] == stored["client_key"]
    assert kept["next_session"] >= stored["next_session"]
    await restored.close()
