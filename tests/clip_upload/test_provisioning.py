"""Tests for how a home hub provisions a camera for the clip upload."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import datetime as dt
import json
import logging
import pathlib
from typing import Any
from unittest.mock import Mock, patch

from cryptography import x509
import pytest

from pyhap import hksv3
from pyhap.accessory import Bridge
from pyhap.accessory_driver import AccessoryDriver
from pyhap.camera import Camera
from pyhap.characteristic import Characteristic
from pyhap.const import HAP_SERVER_STATUS
from pyhap.errors import HapStatusError
from pyhap.media._clip_upload import controller as cb, credentials as creds
from pyhap.util import base64_to_bytes, to_base64_str
from tests.conftest import STREAM_SENSOR

from .hub import (
    ADMIN,
    CLIENT,
    INVALID,
    NEEDS_UPDATE,
    REFUSED,
    TOKEN,
    UP_TO_DATE,
    URL,
    USER,
    Char,
    Hub,
    activity_value,
    attach,
    camera_options,
    char_of,
    drain,
    item,
    needs_update,
    notified,
    pair,
    read,
    read_rep,
    restart,
    upload_value,
    value_of,
    write,
)

# What a hub writes that the camera keeps.
KEPT = (Char.CERTIFICATE, Char.KEY, Char.PUBLISHING_POINT)


async def test_services_start_unprovisioned(
    controller: cb.ClipUploadController,
) -> None:
    empty = set(Char) - {Char.STATUS, Char.SEQUENCE, Char.KEY, Char.VERDICT}
    for char in empty:
        assert await read(controller, char) == "", char
    assert await read(controller, Char.STATUS) == NEEDS_UPDATE
    assert await read(controller, Char.SEQUENCE) == 1
    # Nothing is stored for a camera no hub provisioned.
    assert cb._STATE_KEY not in controller.camera.driver.accessory_state(1)


async def test_provisioning(controller: cb.ClipUploadController, hub: Hub) -> None:
    certificate = hub.certificate_value(await hub.request(controller))
    # The key of a request is stored at once.
    stored = controller.camera.driver.accessory_state(1)[cb._STATE_KEY]
    assert "BEGIN PRIVATE KEY" in stored["client_key"]
    point = hub.publishing_point_value()
    with patch.object(Characteristic, "notify", autospec=True) as notify:
        for char, value, timed in (
            (Char.CERTIFICATE, certificate, True),
            (Char.KEY, hub.key_value(), True),
            (Char.PUBLISHING_POINT, point, False),
        ):
            assert await read(controller, Char.STATUS) == NEEDS_UPDATE
            assert await write(controller, char, value, timed=timed) == (0, None)
        assert await read(controller, Char.STATUS) == UP_TO_DATE
    # Key ID once, the status once it changed.
    assert notified(notify) == [Char.KEY_ID, Char.STATUS]
    assert controller._credentials.for_upload is not None
    # A hub reads back what it wrote, but for the key.
    assert await read(controller, Char.CERTIFICATE) == to_base64_str(certificate)
    assert await read(controller, Char.PUBLISHING_POINT) == to_base64_str(point)
    assert base64_to_bytes(await read(controller, Char.KEY_ID)) == (
        b"\x01\x08" + hub.key_number.to_bytes(8, "little")
    )
    assert "pr" not in char_of(controller, Char.KEY).properties["Permissions"]
    assert value_of(controller, Char.KEY) == ""


async def test_repeated_writes_are_no_news(
    controller: cb.ClipUploadController, hub: Hub
) -> None:
    """A hub writes what the camera holds again and again."""
    await hub.provision(controller)
    certificate = value_of(controller, Char.CERTIFICATE)
    with (
        patch.object(Characteristic, "notify", autospec=True) as notify,
        patch.object(controller, "_save") as save,
    ):
        await hub.request(controller)
        for char, value in (
            (Char.CERTIFICATE, certificate),
            (Char.KEY, hub.key_value()),
            (Char.PUBLISHING_POINT, hub.publishing_point_value()),
        ):
            assert (await write(controller, char, value))[0] == 0
    notify.assert_not_called()
    save.assert_not_called()
    assert not needs_update(controller)


async def test_cleared_values(controller: cb.ClipUploadController, hub: Hub) -> None:
    await hub.provision(controller)
    driver: Any = controller.camera.driver
    with patch.object(Characteristic, "notify", autospec=True) as notify:
        # The repeated clear of a hub's round is no news.
        for char in KEPT * 2:
            assert (await write(controller, char, b""))[0] == 0
    assert notified(notify) == [Char.STATUS, Char.KEY_ID]
    assert needs_update(controller)
    for char in (Char.CERTIFICATE, Char.KEY_ID, Char.PUBLISHING_POINT):
        assert await read(controller, char) == ""
    # The key stays for the next request.
    assert set(driver.accessory_state(1)[cb._STATE_KEY]) == {
        "client_key",
        "next_session",
    }
    await drain()
    driver.async_persist.reset_mock()
    for char in KEPT:
        assert (await write(controller, char, b""))[0] == 0
    await drain()
    driver.async_persist.assert_not_called()


@pytest.mark.parametrize("value", [b"\x01\x20short", item(9, b"x"), "%%%"])
@pytest.mark.parametrize("char", [Char.REQUEST, *KEPT])
async def test_refused_write(
    controller: cb.ClipUploadController,
    hub: Hub,
    caplog: pytest.LogCaptureFixture,
    char: Char,
    value: bytes | str,
) -> None:
    """Verify what a hub reads stays, and so does what the camera stores."""
    await hub.provision(controller)
    before = value_of(controller, char)
    stored = dict(controller.camera.driver.accessory_state(1)[cb._STATE_KEY])
    assert await write(controller, char, value) == (INVALID, None)
    assert f"Refusing a {char} write" in caplog.text
    assert value_of(controller, char) == before
    assert controller.camera.driver.accessory_state(1)[cb._STATE_KEY] == stored
    assert not needs_update(controller)


@pytest.mark.parametrize("value", [0, False, None, [], {}])
async def test_value_that_is_no_text_clears_nothing(
    controller: cb.ClipUploadController, hub: Hub, value: Any
) -> None:
    """Verify only the empty value clears what the hub provisioned."""
    await hub.provision(controller)
    held = controller._credentials.for_upload
    for char in KEPT:
        with pytest.raises(HapStatusError) as refused:
            controller._write(char_of(controller, char), value)
        assert refused.value.status == HAP_SERVER_STATUS.INVALID_VALUE_IN_REQUEST
    assert controller._credentials.for_upload == held is not None


# --- The certificate request -------------------------------------------------


async def _subject(controller: cb.ClipUploadController) -> str:
    """The subject a camera asks for a certificate with."""
    status, answer = await write(controller, Char.REQUEST, item(1, bytes(32)))
    assert status == 0
    assert answer is not None
    request = x509.load_der_x509_csr(dict(hksv3.decode_items(answer))[1])
    assert len(list(request.attributes)) == 0
    return request.subject.rfc4514_string()


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Cam", "Cam"),
        ("C" * 64 + "amera", "C" * 64),
        ("カメラ" * 8, "カメラ" * 7),
        ("\udc80", "Camera"),
        ("", "Camera"),
    ],
    ids=["short", "long", "bytes", "surrogate", "empty"],
)
async def test_certificate_request_subject(
    driver: AccessoryDriver, name: str, expected: str
) -> None:
    """Verify a camera with any name can be provisioned."""
    camera = Camera(camera_options(), driver, name)
    controller = attach(camera)
    driver.add_accessory(camera)
    assert await _subject(controller) == f"CN={expected}"


async def test_certificate_request_names_the_first_sensor(
    stream_camera: Callable[..., Camera],
) -> None:
    camera = stream_camera()
    controller = attach(camera)
    bridge = Bridge(camera.driver, "Bridge")
    bridge.add_accessory(camera)
    camera.driver.add_accessory(bridge)
    expected = str(STREAM_SENSOR.sensor_uuid).upper()
    assert await _subject(controller) == f"CN={expected}"


async def test_certificate_request_signs_a_nonce_only(
    controller: cb.ClipUploadController, hub: Hub
) -> None:
    """Verify the client key signs nothing that could be another message."""
    await hub.provision(controller)
    handshake = b" " * 64 + b"TLS 1.3, client CertificateVerify\x00" + bytes(32)
    with patch.object(creds, "_sign_nonce", wraps=creds._sign_nonce) as sign:
        for value in (handshake, bytes(31), bytes(33)):
            answer = await write(controller, Char.REQUEST, item(1, value))
            assert answer == (INVALID, None)
        sign.assert_not_called()
        await hub.request(controller)
        sign.assert_called_once()


# --- Privileges --------------------------------------------------------------


async def test_only_an_admin_provisions_the_camera(
    controller: cb.ClipUploadController, uploader: Mock, hub: Hub
) -> None:
    """Verify a pairing without admin rights changes nothing a hub wrote."""
    driver = controller.camera.driver
    pair(driver, USER, admin=False)
    await hub.provision(controller)
    before = controller._credentials.for_upload
    assert before is not None
    stored = dict(driver.accessory_state(1)[cb._STATE_KEY])
    other = Hub()
    for char, value in (
        (
            Char.PUBLISHING_POINT,
            other.publishing_point_value("https://other.example/x/"),
        ),
        (Char.PUBLISHING_POINT, b""),
        (Char.KEY, other.key_value()),
        (Char.KEY, b""),
        (Char.CERTIFICATE, b""),
        (Char.REQUEST, item(1, b"n" * 32)),
        (Char.UPLOAD, upload_value(b"session", 1)),
        (Char.VERDICT, activity_value()),
        (Char.EVENT, item(1, b"\x02")),
    ):
        answer = await write(controller, char, value, client=USER)
        assert answer == (REFUSED, None), char
    assert controller._credentials.for_upload == before
    assert driver.accessory_state(1)[cb._STATE_KEY] == stored
    assert value_of(controller, Char.KEY) == ""
    uploader.start.assert_not_called()
    assert not needs_update(controller)


async def test_only_an_admin_reads_the_publishing_point(
    controller: cb.ClipUploadController, hub: Hub
) -> None:
    driver = controller.camera.driver
    pair(driver, USER, admin=False)
    await hub.provision(controller)
    written = to_base64_str(hub.publishing_point_value())
    rep = await read_rep(controller, Char.PUBLISHING_POINT, ADMIN)
    assert (rep["status"], rep["value"]) == (0, written)
    rep = await read_rep(controller, Char.PUBLISHING_POINT, USER)
    assert rep["status"] == HAP_SERVER_STATUS.INSUFFICIENT_AUTHORIZATION
    assert "value" not in rep
    # The accessory database lists it without its value.
    for client, shown in ((ADMIN, True), (USER, False)):
        database = await driver._get_accessories_for_controller(
            CLIENT, 9.0, client_uuid=client
        )
        assert (written in json.dumps(database)) is shown
    # What is no credential is for every pairing.
    rep = await read_rep(controller, Char.STATUS, USER)
    assert (rep["status"], rep["value"]) == (0, UP_TO_DATE)


async def test_publishing_point_is_for_admins_only(
    tmp_path: pathlib.Path,
    controller: cb.ClipUploadController,
    hub: Hub,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify only an admin's read finds the address, nothing else shows it."""
    caplog.set_level(logging.DEBUG)
    await hub.provision(controller)
    value = hub.publishing_point_value()
    secret = to_base64_str(value)

    async def check(controller: cb.ClipUploadController) -> None:
        driver = controller.camera.driver
        # The first read must not leave its answer behind for the others.
        assert await read(controller, Char.PUBLISHING_POINT) == secret
        assert await read(controller, Char.PUBLISHING_POINT) == secret
        assert value_of(controller, Char.PUBLISHING_POINT) == ""
        assert secret not in json.dumps(controller.camera.to_HAP())
        assert secret not in json.dumps(driver.get_accessories())
        assert secret not in json.dumps(await driver.async_get_accessories())
        await drain()
        assert value_of(controller, Char.PUBLISHING_POINT) == ""

    await check(controller)
    # A hub repeats its write.
    assert (await write(controller, Char.PUBLISHING_POINT, value))[0] == 0
    await check(controller)
    restored = restart(tmp_path, controller.camera.driver)
    await check(restored)
    await restored.close()
    assert "Get accessories response" in caplog.text
    assert secret not in caplog.text


# --- Renewal -----------------------------------------------------------------


async def test_needs_update_is_raised_in_time(
    controller: cb.ClipUploadController, hub: Hub
) -> None:
    await hub.provision(controller, days=8)
    assert not needs_update(controller)
    timer = controller._renewal_timer
    assert timer is not None
    # A day ahead, in steps of at most six hours.
    assert 0 < timer.when() - asyncio.get_running_loop().time() <= 6 * 3600
    with (
        patch.object(creds, "_RENEWAL_WINDOW", dt.timedelta(days=9)),
        patch.object(Characteristic, "notify", autospec=True) as notify,
    ):
        controller._show()
        controller._show()
    assert notified(notify) == [Char.STATUS]
    assert needs_update(controller)
    assert controller._renewal_timer is None
    assert timer.cancelled()


async def test_renewal_check_is_soon_when_due(
    controller: cb.ClipUploadController, hub: Hub
) -> None:
    await hub.provision(controller, days=7.001)
    timer = controller._renewal_timer
    assert timer is not None
    assert timer.when() - asyncio.get_running_loop().time() < 120


async def test_refused_credentials_raise_needs_update(
    controller: cb.ClipUploadController, hub: Hub, caplog: pytest.LogCaptureFixture
) -> None:
    """Verify a hub is asked for new credentials once, until it writes them."""
    await hub.provision(controller)
    refused = controller._credentials.for_upload
    assert refused is not None
    with patch.object(Characteristic, "notify", autospec=True) as notify:
        for _ in range(2):
            controller.credentials_refused(refused)
            assert needs_update(controller)
            assert controller._renewal_timer is None
        renewed = hub.publishing_point_value(URL + "new/")
        await write(controller, Char.PUBLISHING_POINT, renewed)
        assert not needs_update(controller)
        assert controller._renewal_timer is not None
        controller.credentials_refused(refused)
    assert notified(notify) == [Char.STATUS] * 2
    assert caplog.text.count("refused the camera's credentials") == 1


async def test_stop_ends_the_renewal_check(
    controller: cb.ClipUploadController, hub: Hub
) -> None:
    await hub.provision(controller)
    timer = controller._renewal_timer
    assert timer is not None
    await controller.camera.stop()
    assert timer.cancelled()
    controller._show()
    assert controller._renewal_timer is None


async def test_restart_checks_the_certificate_again(
    driver: AccessoryDriver, hub: Hub
) -> None:
    """Verify it also does for a camera that does not record over HDS."""
    options = camera_options()
    del options["recording"]
    camera = Camera(options, driver, "Cam")
    controller = attach(camera)
    driver.add_accessory(camera)
    await hub.provision(controller)
    await camera.stop_recording_transport()
    assert controller._closed
    assert controller._renewal_timer is None
    await camera.start_recording_transport()
    assert not controller._closed
    assert controller._renewal_timer is not None
    await camera.stop()


# --- Secrets -----------------------------------------------------------------


async def test_secrets_stay_out_of_logs_and_messages(
    tmp_path: pathlib.Path,
    controller: cb.ClipUploadController,
    uploader: Mock,
    hub: Hub,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    await hub.provision(controller)
    credentials = controller._credentials.for_upload
    assert credentials is not None
    key_value = hub.key_value()
    secrets = [
        hub.camera_key.hex(),
        to_base64_str(hub.camera_key),
        to_base64_str(key_value),
        controller._credentials.store()["client_key"].splitlines()[1],
        TOKEN,
        to_base64_str(hub.publishing_point_value())[:60],
    ]
    # Refusals and failures on top of the writes that worked.
    uploader.start.side_effect = RuntimeError("no room")
    plain = hub.publishing_point_value(URL.replace("https", "http"))
    for char, value in (
        (Char.KEY, key_value[:-3]),
        (Char.KEY, item(1, hub.camera_key)),
        (Char.PUBLISHING_POINT, plain),
        (Char.PUBLISHING_POINT, item(1, URL.encode()) + item(2, item(1, b"none"))),
        (Char.CERTIFICATE, item(1, b"none")),
        (Char.UPLOAD, upload_value(b"session", 1)),
    ):
        assert (await write(controller, char, value))[0] != 0
    controller.motion_changed(True)
    await drain()
    restored = restart(tmp_path, controller.camera.driver)
    await restored.close()
    held = (credentials, controller._credentials, restored._credentials)
    shown = "\n".join([caplog.text, *map(repr, held)])
    for secret in secrets:
        assert secret not in shown, secret[:6]
    # The logger of this module said something at all.
    assert any(record.name == cb.logger.name for record in caplog.records)
