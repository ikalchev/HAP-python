"""Tests for the clips a home hub starts and stops."""

from __future__ import annotations

import asyncio
import os
from unittest.mock import Mock

import pytest

from pyhap.const import HAP_SERVER_STATUS
from pyhap.media._clip_upload import controller as cb, sessions

from .clip_hub import (
    INVALID,
    NEEDS_UPDATE,
    NTP,
    TOKEN,
    URL,
    Hub,
    activity_value,
    clip_id,
    command_upload,
    controller_fixture,  # noqa: F401 - fixture
    driver_fixture,  # noqa: F401 - fixture
    hub_fixture,  # noqa: F401 - fixture
    item,
    short_numbers_fixture,  # noqa: F401 - fixture
    stop_value,
    time_numbers_fixture,  # noqa: F401 - fixture
    upload_value,
    uploader_fixture,  # noqa: F401 - fixture
    write,
)
from .media_peer import wait_until


async def test_verdict(controller: cb.ClipUploadController) -> None:
    char = controller._activity_char
    status, answer = await write(controller, char, activity_value(), response=False)
    assert (status, answer) == (0, None)
    # Nothing reads the verdict back.
    assert char.value == ""
    for bad in (item(1, b"\x01"), b"\x01", "%%%"):
        assert (await write(controller, char, bad))[0] == INVALID


async def test_upload(
    controller: cb.ClipUploadController, uploader: Mock, hub: Hub
) -> None:
    await hub.provision(controller)
    char = controller._upload_char
    first, second = os.urandom(16), os.urandom(8)

    status, answer = await write(controller, char, upload_value(first, 1))
    assert (status, clip_id(answer)) == (0, 1)
    (upload,) = uploader.start.call_args.args
    assert isinstance(upload, cb.BufferUpload)
    assert (upload.session_id, upload.number, upload.start) == (first, 1, NTP)
    assert upload.stop is None
    assert upload.credentials.camera_key == hub.camera_key
    assert hub.camera_key.hex() not in repr(upload)
    assert TOKEN not in repr(upload)

    # A repeated Start is the same clip.
    status, answer = await write(controller, char, upload_value(first, 1))
    assert (status, clip_id(answer)) == (0, 1)
    assert uploader.start.call_count == 1
    # Another session is the next clip.
    status, answer = await write(controller, char, upload_value(second, 1, NTP + 9))
    assert (status, clip_id(answer)) == (0, 2)
    assert uploader.start.call_count == 2

    stop = (NTP + 20).to_bytes(8, "little")
    stop_value = upload_value(first, 3, None, t4=stop, t5=b"\x02")
    status, answer = await write(controller, char, stop_value)
    assert (status, clip_id(answer)) == (0, 1)
    uploader.stop.assert_called_once_with(upload)
    assert upload.stop == NTP + 20
    # A repeated Stop is answered and changes nothing.
    status, answer = await write(controller, char, stop_value)
    assert (status, clip_id(answer)) == (0, 1)
    assert uploader.stop.call_count == 1
    # A Stop of a clip the camera does not know.
    status, answer = await write(controller, char, upload_value(os.urandom(8), 3))
    assert (status, clip_id(answer)) == (0, 0)
    assert uploader.stop.call_count == 1
    stored = controller.camera.driver.accessory_state(1)[cb._STATE_KEY]
    assert stored["next_session"] == 3


async def test_clip_outlives_a_new_publishing_point(
    controller: cb.ClipUploadController, uploader: Mock, hub: Hub
) -> None:
    """A hub can provision again in the middle of an event."""
    await hub.provision(controller)
    session = os.urandom(8)
    char = controller._upload_char
    await write(controller, char, upload_value(session, 1))
    moved = hub.publishing_point_value(URL.replace(TOKEN, "other"))
    assert (await write(controller, controller._publishing_point_char, moved))[0] == 0
    status, answer = await write(controller, char, upload_value(session, 3))
    assert (status, clip_id(answer)) == (0, 1)
    (upload,) = uploader.stop.call_args.args
    assert upload.credentials.publishing_point == URL
    # The next clip goes to the new address under the next number.
    answer = (await write(controller, char, upload_value(os.urandom(8), 1)))[1]
    assert clip_id(answer) == 2
    (upload,) = uploader.start.call_args.args
    assert upload.credentials.publishing_point == URL.replace(TOKEN, "other")


async def test_upload_started_and_stopped_at_once(
    controller: cb.ClipUploadController, uploader: Mock, hub: Hub
) -> None:
    await hub.provision(controller)
    session = os.urandom(8)
    value = upload_value(session, 2, t4=(NTP + 4).to_bytes(8, "little"), t5=b"\x02")
    status, answer = await write(controller, controller._upload_char, value)
    assert (status, clip_id(answer)) == (0, 1)
    (upload,) = uploader.start.call_args.args
    uploader.stop.assert_called_once_with(upload)
    assert (upload.start, upload.stop) == (NTP, NTP + 4)


async def test_repeated_stop_without_time_changes_nothing(
    controller: cb.ClipUploadController, uploader: Mock, hub: Hub
) -> None:
    """Verify a Stop that names no time and no action stops the clip once."""
    await hub.provision(controller)
    session = os.urandom(8)
    assert await command_upload(controller, upload_value(session, 1)) == 1
    for _ in range(3):
        assert await command_upload(controller, upload_value(session, 3, None)) == 1
    (upload,) = uploader.stop.call_args.args
    assert uploader.stop.call_count == 1
    assert upload.stop is None
    # Nor does a later Stop with a time move the end.
    assert await command_upload(controller, stop_value(session, NTP + 9)) == 1
    assert uploader.stop.call_count == 1
    assert upload.stop is None
    # The clip that carries it on is stopped too: no Start joins it.
    follow = controller.continue_upload(upload, NTP + 5)
    assert await command_upload(controller, upload_value(session, 3, None)) == 2
    assert (
        await command_upload(controller, upload_value(os.urandom(8), 1, NTP + 5)) == 3
    )
    assert uploader.stop.call_count == 1
    assert (follow.stopped, follow.stop) == (True, None)


@pytest.mark.parametrize("data", [b"", item(1, b"s"), upload_value(b"s", 9), "%%%"])
async def test_malformed_upload_command(
    controller: cb.ClipUploadController, uploader: Mock, hub: Hub, data: bytes | str
) -> None:
    await hub.provision(controller)
    status, answer = await write(controller, controller._upload_char, data)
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
        "certificate": controller._certificate_char,
        "camera key": controller._key_char,
        "publishing point": controller._publishing_point_char,
    }[missing]
    assert (await write(controller, char, b""))[0] == 0
    for command in (1, 2):
        status, answer = await write(
            controller, controller._upload_char, upload_value(os.urandom(8), command)
        )
        assert status == HAP_SERVER_STATUS.RESOURCE_DOES_NOT_EXIST
        assert answer is None
    uploader.start.assert_not_called()
    assert "the camera is not provisioned" in caplog.text
    assert controller._status_char.value == NEEDS_UPDATE
    # No session number was used.
    assert controller._next_session == 1


async def test_start_after_a_failed_clip_begins_another(
    controller: cb.ClipUploadController, uploader: Mock, hub: Hub
) -> None:
    """Verify a failed clip does not answer the Start of its session again."""
    await hub.provision(controller)
    value = upload_value(b"session1", 1)
    assert await command_upload(controller, value) == 1
    (first,) = uploader.start.call_args.args
    controller.session_started(first)
    assert await command_upload(controller, value) == 1
    controller.session_failed(first)
    # A late Stop is still answered with the clip it was for.
    assert await command_upload(controller, upload_value(b"session1", 3, None)) == 1
    for _ in range(2):
        assert await command_upload(controller, value) == 2
    assert uploader.start.call_count == 2


async def test_failed_clip_leaves_the_other_clips_alone(
    controller: cb.ClipUploadController, uploader: Mock, hub: Hub
) -> None:
    await hub.provision(controller)
    one, two = upload_value(b"session1", 1), upload_value(b"session2", 1)
    assert [await command_upload(controller, value) for value in (one, two)] == [1, 2]
    controller.session_failed(uploader.start.call_args.args[0])
    # Only the Start for the failed clip begins another one.
    assert [await command_upload(controller, value) for value in (one, two)] == [1, 3]
    assert uploader.start.call_count == 3


# --- Clips the camera cuts itself ---------------------------------------------

SECOND = 1 << 32
CUT = NTP + 300 * SECOND


async def _cut_clip(
    controller: cb.ClipUploadController,
    uploader: Mock,
    hub: Hub,
    session_id: bytes,
    number: int = 1,
) -> tuple[cb.BufferUpload, cb.BufferUpload]:
    """A clip a hub started and the clip the camera carries it on in."""
    await hub.provision(controller)
    assert await command_upload(controller, upload_value(session_id, 1)) == number
    (first,) = uploader.start.call_args.args
    assert isinstance(first, cb.BufferUpload)
    return first, controller.continue_upload(first, CUT)


@pytest.mark.parametrize("off", [0, SECOND // 8, -SECOND // 8])
async def test_hub_cut_joins_the_clip_the_camera_carried_on(
    controller: cb.ClipUploadController, uploader: Mock, hub: Hub, off: int
) -> None:
    """Verify a hub's Stop and Start at a cut the camera made start no clip."""
    old, new = os.urandom(8), os.urandom(8)
    first, follow = await _cut_clip(controller, uploader, hub, old)
    assert (follow.number, follow.start) == (2, CUT)
    assert (follow.session_id, follow.credentials) == (old, first.credentials)
    assert follow.stop is None
    assert controller._next_session == 3
    # The Stop is for the part before the cut, which is complete.
    assert await command_upload(controller, stop_value(old, CUT + off)) == 1
    # The Start is another write, it comes a little later.
    await asyncio.sleep(0.01)
    uploader.stop.assert_not_called()
    assert (first.stop, follow.stop) == (None, None)
    # The Start under a new Session ID joins the camera's clip.
    assert await command_upload(controller, upload_value(new, 1, CUT + off)) == 2
    assert await command_upload(controller, upload_value(new, 1, CUT + off)) == 2
    assert uploader.start.call_count == 1
    # Only the new Session ID stops it, whatever comes late for the old one.
    stop = CUT + 20 * SECOND
    for late in (CUT - 10 * SECOND, CUT, stop):
        assert await command_upload(controller, stop_value(old, late)) == 1
    assert await command_upload(controller, upload_value(old, 3, None)) == 1
    uploader.stop.assert_not_called()
    assert await command_upload(controller, stop_value(new, stop)) == 2
    uploader.stop.assert_called_once_with(follow)
    assert follow.stop == stop
    assert first.stop is None
    assert controller._next_session == 3


@pytest.mark.parametrize("command", [2, 3])
async def test_stop_at_the_cut_without_a_start_ends_the_clip(
    controller: cb.ClipUploadController,
    uploader: Mock,
    hub: Hub,
    monkeypatch: pytest.MonkeyPatch,
    command: int,
) -> None:
    """Verify a clip the hub ended just where the camera cut it does not go on."""
    monkeypatch.setattr(sessions, "_JOIN_TIMEOUT", 0.05)
    old = os.urandom(8)
    first, follow = await _cut_clip(controller, uploader, hub, old)
    value = upload_value(old, command, None, t4=CUT.to_bytes(8, "little"), t5=b"\x02")
    assert await command_upload(controller, value) == 1
    uploader.stop.assert_not_called()
    await wait_until(lambda: uploader.stop.call_count == 1)
    uploader.stop.assert_called_once_with(follow)
    assert (first.stop, follow.stop) == (None, CUT)
    # A Start at the cut is a clip of its own from now on.
    assert await command_upload(controller, upload_value(os.urandom(8), 1, CUT)) == 3


@pytest.mark.parametrize("end", ["joined", "ended", "reset"])
async def test_stop_at_the_cut_waits_for_the_start(
    controller: cb.ClipUploadController,
    uploader: Mock,
    hub: Hub,
    monkeypatch: pytest.MonkeyPatch,
    end: str,
) -> None:
    """Verify the clip is left alone once a Start joined it or it is over."""
    monkeypatch.setattr(sessions, "_JOIN_TIMEOUT", 0.05)
    old = os.urandom(8)
    _, follow = await _cut_clip(controller, uploader, hub, old)
    assert await command_upload(controller, stop_value(old, CUT)) == 1
    if end == "joined":
        assert (
            await command_upload(controller, upload_value(os.urandom(8), 1, CUT)) == 2
        )
    elif end == "ended":
        controller.session_stopped(follow)
    else:
        controller.reset()
        # The same session again, for the next hub.
        _, follow = await _cut_clip(controller, uploader, hub, old, 3)
    await asyncio.sleep(0.1)
    uploader.stop.assert_not_called()
    assert follow.stop is None


async def test_cut_leaves_the_other_clips_alone(
    controller: cb.ClipUploadController, uploader: Mock, hub: Hub
) -> None:
    await hub.provision(controller)
    assert await command_upload(controller, upload_value(b"session1", 1)) == 1
    (first,) = uploader.start.call_args.args
    assert await command_upload(controller, upload_value(b"session2", 1)) == 2
    (second,) = uploader.start.call_args.args
    follow = controller.continue_upload(first, CUT)
    stop = CUT + SECOND
    assert await command_upload(controller, stop_value(b"session2", stop)) == 2
    uploader.stop.assert_called_once_with(second)
    assert (second.stop, follow.stop) == (stop, None)


async def test_stop_after_the_cut_ends_the_clip_the_camera_carried_on(
    controller: cb.ClipUploadController, uploader: Mock, hub: Hub
) -> None:
    old, new = os.urandom(8), os.urandom(8)
    first, follow = await _cut_clip(controller, uploader, hub, old)
    stop = CUT + 10 * SECOND
    assert await command_upload(controller, stop_value(old, stop)) == 2
    uploader.stop.assert_called_once_with(follow)
    assert (first.stop, follow.stop) == (None, stop)
    # A clip with a Stop is not joined: the hub starts another one.
    assert await command_upload(controller, upload_value(new, 1, stop)) == 3
    assert uploader.start.call_count == 2
    (third,) = uploader.start.call_args.args
    assert third.session_id == new


async def test_cut_takes_over_a_stop_written_before_it(
    controller: cb.ClipUploadController, uploader: Mock, hub: Hub
) -> None:
    """Verify a Stop past the clip's bound ends the clip that carries it on."""
    await hub.provision(controller)
    old, new = os.urandom(8), os.urandom(8)
    stop = CUT + 5 * SECOND
    assert await command_upload(controller, upload_value(old, 1)) == 1
    assert await command_upload(controller, stop_value(old, stop)) == 1
    (first,) = uploader.stop.call_args.args
    follow = controller.continue_upload(first, CUT)
    assert follow.stop == stop
    assert await command_upload(controller, stop_value(old, stop)) == 2
    assert uploader.stop.call_count == 1
    assert await command_upload(controller, upload_value(new, 1, stop)) == 3
    assert uploader.start.call_count == 2


async def test_start_before_the_cut_starts_its_own_clip(
    controller: cb.ClipUploadController, uploader: Mock, hub: Hub
) -> None:
    first, follow = await _cut_clip(controller, uploader, hub, os.urandom(8))
    start = CUT - 10 * SECOND
    assert await command_upload(controller, upload_value(os.urandom(8), 1, start)) == 3
    assert uploader.start.call_count == 2
    # The camera's clip is still there for the hub's cut.
    assert await command_upload(controller, upload_value(os.urandom(8), 1, CUT)) == 2
    assert (first.stop, follow.stop) == (None, None)


@pytest.mark.parametrize("end", ["stopped", "failed", "reset"])
async def test_ended_clip_is_not_joined(
    controller: cb.ClipUploadController, uploader: Mock, hub: Hub, end: str
) -> None:
    _, follow = await _cut_clip(controller, uploader, hub, os.urandom(8))
    if end == "stopped":
        controller.session_stopped(follow)
    elif end == "failed":
        controller.session_failed(follow)
    else:
        controller.reset()
        await hub.provision(controller)
    number = await command_upload(controller, upload_value(os.urandom(8), 1, CUT))
    assert number == 3
    assert uploader.start.call_count == 2


async def test_start_and_stop_joins_and_ends_the_clip(
    controller: cb.ClipUploadController, uploader: Mock, hub: Hub
) -> None:
    """Verify the clip the camera carried on ends if one command does both."""
    old, new = os.urandom(8), os.urandom(8)
    _, follow = await _cut_clip(controller, uploader, hub, old)
    stop = CUT + SECOND
    value = upload_value(new, 2, CUT, t4=stop.to_bytes(8, "little"), t5=b"\x02")
    assert await command_upload(controller, stop_value(old, CUT)) == 1
    for _ in range(2):
        assert await command_upload(controller, value) == 2
        # The first one does it, the repeated one changes nothing.
        uploader.stop.assert_called_once_with(follow)
    assert uploader.start.call_count == 1
    assert follow.stop == stop


async def test_start_and_stop_for_a_clip_that_runs_stops_it(
    controller: cb.ClipUploadController, uploader: Mock, hub: Hub
) -> None:
    await hub.provision(controller)
    session = os.urandom(8)
    assert await command_upload(controller, upload_value(session, 1)) == 1
    (upload,) = uploader.start.call_args.args
    stop = NTP + 8 * SECOND
    value = upload_value(session, 2, NTP, t4=stop.to_bytes(8, "little"), t5=b"\x02")
    for _ in range(2):
        assert await command_upload(controller, value) == 1
    assert uploader.start.call_count == 1
    uploader.stop.assert_called_once_with(upload)
    assert upload.stop == stop


async def test_clip_cut_twice(
    controller: cb.ClipUploadController, uploader: Mock, hub: Hub
) -> None:
    """Verify each Session ID answers for the parts from its own Start on."""
    old, new = os.urandom(8), os.urandom(8)
    first, second = await _cut_clip(controller, uploader, hub, old)
    assert await command_upload(controller, upload_value(new, 1, CUT)) == 2
    again = CUT + 300 * SECOND
    third = controller.continue_upload(second, again)
    assert (third.number, third.session_id) == (3, new)
    # The second hub cut: the Stop is for the part the Start joined.
    assert await command_upload(controller, stop_value(new, again)) == 2
    uploader.stop.assert_not_called()
    newest = os.urandom(8)
    assert await command_upload(controller, upload_value(newest, 1, again)) == 3
    assert uploader.start.call_count == 1
    assert await command_upload(controller, stop_value(newest, again + SECOND)) == 3
    uploader.stop.assert_called_once_with(third)
    # A Stop for an earlier part is answered that part's Clip ID.
    assert await command_upload(controller, stop_value(new, CUT)) == 2
    assert await command_upload(controller, stop_value(old, CUT)) == 1
    assert uploader.stop.call_count == 1
    assert (first.stop, second.stop) == (None, None)


async def test_stop_before_the_cut_ends_the_clip_the_camera_carried_on(
    controller: cb.ClipUploadController, uploader: Mock, hub: Hub
) -> None:
    """Verify a late Stop for a time before the cut stops what follows the cut.

    The hub ended the clip there and starts no clip at the cut, so nothing
    else would stop the camera's clip.
    """
    old, new = os.urandom(8), os.urandom(8)
    first, follow = await _cut_clip(controller, uploader, hub, old)
    stop = CUT - 10 * SECOND
    for _ in range(2):
        assert await command_upload(controller, stop_value(old, stop)) == 1
    uploader.stop.assert_called_once_with(follow)
    assert follow.stop == stop
    assert first.stop is None
    # No Start joins it, not one at the cut either.
    assert await command_upload(controller, upload_value(new, 1, CUT)) == 3
    assert uploader.start.call_count == 2
    (third,) = uploader.start.call_args.args
    assert third.session_id == new


async def test_stop_before_an_earlier_cut_ends_the_newest_clip(
    controller: cb.ClipUploadController, uploader: Mock, hub: Hub
) -> None:
    old = os.urandom(8)
    first, second = await _cut_clip(controller, uploader, hub, old)
    third = controller.continue_upload(second, CUT + 300 * SECOND)
    assert await command_upload(controller, stop_value(old, CUT - SECOND)) == 1
    uploader.stop.assert_called_once_with(third)
    assert (first.stop, second.stop, third.stop) == (None, None, CUT - SECOND)


@pytest.mark.parametrize(
    ("start", "joins"),
    [
        (CUT + sessions._CUT_TOLERANCE, True),
        (CUT - sessions._CUT_TOLERANCE, True),
        (None, True),
        (CUT + sessions._CUT_TOLERANCE + 1, False),
        (CUT + 300 * SECOND, False),
    ],
)
async def test_only_a_start_at_the_cut_joins(
    controller: cb.ClipUploadController,
    uploader: Mock,
    hub: Hub,
    start: int | None,
    joins: bool,
) -> None:
    """Verify a Start for a later time is a clip of its own.

    Joined, it would be answered a clip that holds everything since the cut.
    """
    old, new = os.urandom(8), os.urandom(8)
    _, follow = await _cut_clip(controller, uploader, hub, old)
    number = await command_upload(controller, upload_value(new, 1, start))
    assert number == (2 if joins else 3)
    assert uploader.start.call_count == (1 if joins else 2)
    # The camera's clip stays open for the hub's cut.
    assert follow.session_id == (new if joins else old)
    assert await command_upload(controller, upload_value(b"cut", 1, CUT)) == (
        3 if joins else 2
    )


async def test_start_the_uploader_does_not_take_is_refused(
    controller: cb.ClipUploadController, uploader: Mock, hub: Hub
) -> None:
    await hub.provision(controller)
    session = os.urandom(8)
    char = controller._upload_char
    uploader.start.side_effect = RuntimeError("no room")
    status, answer = await write(controller, char, upload_value(session, 1))
    assert (status, answer) == (HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE, None)
    # The number stays used and the session is not known.
    assert controller._next_session == 2
    assert await command_upload(controller, upload_value(session, 3)) == 0
    uploader.start.side_effect = None
    assert await command_upload(controller, upload_value(session, 1)) == 2


async def test_upload_sessions_are_bounded(
    controller: cb.ClipUploadController, uploader: Mock, hub: Hub
) -> None:
    """Verify the oldest sessions are forgotten, but none whose clip runs."""
    await hub.provision(controller)
    most = sessions._MAX_SESSIONS
    names = [n.to_bytes(8, "big") for n in range(most + 3)]
    for index, name in enumerate(names):
        await command_upload(controller, upload_value(name, 1))
        if index:
            controller.session_stopped(uploader.start.call_args.args[0])
    assert list(controller._sessions._sessions) == [names[0], *names[4:]]
