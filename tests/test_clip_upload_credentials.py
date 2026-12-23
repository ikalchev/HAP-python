"""Tests for what a home hub provisions for the clip upload."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import datetime as dt
import json
import logging
import os
import pathlib
from typing import Any
from unittest.mock import Mock, patch

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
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

from .clip_hub import (
    ADMIN,
    CLIENT,
    INVALID,
    NEEDS_UPDATE,
    REFUSED,
    TOKEN,
    UP_TO_DATE,
    URL,
    USER,
    Hub,
    activity_value,
    attach,
    camera_options,
    controller_fixture,  # noqa: F401 - fixture
    drain,
    driver_fixture,  # noqa: F401 - fixture
    hub_fixture,  # noqa: F401 - fixture
    item,
    needs_update,
    notified,
    pair,
    read,
    read_rep,
    restart,
    short_numbers_fixture,  # noqa: F401 - fixture
    time_numbers_fixture,  # noqa: F401 - fixture
    upload_value,
    uploader_fixture,  # noqa: F401 - fixture
    write,
)


async def test_services_start_unprovisioned(
    controller: cb.ClipUploadController,
) -> None:
    camera = controller.camera
    assert [service.display_name for service in camera.services[-3:]] == [
        "CameraBufferManagement",
        "CameraKeyManagement",
        "CameraClientCertificateManagement",
    ]
    assert await read(controller, controller._status_char) == NEEDS_UPDATE
    for char in (
        controller._key_id_char,
        controller._certificate_char,
        controller._publishing_point_char,
        controller._upload_char,
        controller._event_char,
        controller._csr_char,
    ):
        assert await read(controller, char) == ""
    assert await read(controller, controller._sequence_char) == 1
    assert needs_update(controller)
    assert controller._credentials.for_upload is None
    assert controller._credentials.key_number is None
    # Nothing is stored for a camera no hub provisioned.
    assert cb._STATE_KEY not in camera.driver.accessory_state(1)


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
            controller._publishing_point_char,
            other.publishing_point_value("https://other.example/x/"),
        ),
        (controller._publishing_point_char, b""),
        (controller._key_char, other.key_value()),
        (controller._key_char, b""),
        (controller._certificate_char, b""),
        (controller._csr_char, item(1, b"n" * 32)),
        (controller._upload_char, upload_value(b"session", 1)),
        (controller._activity_char, activity_value()),
        (controller._event_char, item(1, b"\x02")),
    ):
        status, answer = await write(controller, char, value, client=USER)
        assert (status, answer) == (REFUSED, None), char.display_name
    assert controller._credentials.for_upload == before
    assert driver.accessory_state(1)[cb._STATE_KEY] == stored
    assert controller._key_char.value == ""
    uploader.start.assert_not_called()
    assert not needs_update(controller)


async def test_only_an_admin_reads_the_publishing_point(
    controller: cb.ClipUploadController, hub: Hub
) -> None:
    driver = controller.camera.driver
    pair(driver, USER, admin=False)
    await hub.provision(controller)
    char = controller._publishing_point_char
    written = to_base64_str(hub.publishing_point_value())
    assert await read_rep(controller, char, ADMIN) == {
        "aid": 1,
        "iid": controller.camera.iid_manager.get_iid(char),
        "status": 0,
        "value": written,
    }
    rep = await read_rep(controller, char, USER)
    assert rep["status"] == HAP_SERVER_STATUS.INSUFFICIENT_AUTHORIZATION
    assert "value" not in rep
    # The accessory database lists it without its value.
    for client, shown in ((ADMIN, True), (USER, False)):
        database = await driver._get_accessories_for_controller(
            CLIENT, 9.0, client_uuid=client
        )
        assert (written in json.dumps(database)) is shown
    # What is no credential is for every pairing.
    rep = await read_rep(controller, controller._status_char, USER)
    assert (rep["status"], rep["value"]) == (0, UP_TO_DATE)


# --- Certificate request and certificate -------------------------------------


async def test_certificate_request(
    controller: cb.ClipUploadController, hub: Hub
) -> None:
    public_key = await hub.request(controller)
    assert public_key.curve.name == "secp256r1"
    held = controller._credentials.client_key
    assert held is not None
    assert held.public_key().public_numbers() == public_key.public_numbers()
    # The key is stored at once, the next request is on the same key.
    stored = controller.camera.driver.accessory_state(1)[cb._STATE_KEY]
    assert "BEGIN PRIVATE KEY" in stored["client_key"]
    with patch.object(controller, "_save") as save:
        again = await hub.request(controller)
    assert again.public_numbers() == public_key.public_numbers()
    save.assert_not_called()
    # A request alone changes nothing a hub reads.
    assert await read(controller, controller._status_char) == NEEDS_UPDATE


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Cam", "Cam"),
        ("C" * 64 + "amera", "C" * 64),
        ("カメラ" * 8, "カメラ" * 7),
        ("\udc80", "Camera"),
        ("", "Camera"),
    ],
)
async def test_certificate_request_subject(
    driver: AccessoryDriver, name: str, expected: str
) -> None:
    """Verify a camera with any name can be provisioned."""
    camera = Camera(camera_options(), driver, name)
    controller = attach(camera)
    driver.add_accessory(camera)
    status, answer = await write(controller, controller._csr_char, item(1, bytes(32)))
    assert status == 0
    assert answer is not None
    request = x509.load_der_x509_csr(dict(hksv3.decode_items(answer))[1])
    assert request.subject.rfc4514_string() == f"CN={expected}"
    assert len(list(request.attributes)) == 0


async def test_failed_certificate_request_leaves_no_key(
    controller: cb.ClipUploadController, hub: Hub
) -> None:
    driver: Any = controller.camera.driver
    with patch.object(creds, "_certificate_request", side_effect=ValueError("no")):
        status, answer = await write(
            controller, controller._csr_char, item(1, bytes(32))
        )
    assert (status, answer) == (HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE, None)
    assert controller._credentials.client_key is None
    assert cb._STATE_KEY not in driver.accessory_state(1)
    await drain()
    driver.async_persist.assert_not_called()
    await hub.request(controller)
    assert "client_key" in driver.accessory_state(1)[cb._STATE_KEY]


async def test_certificate_request_names_the_first_sensor(
    stream_camera: Callable[..., Camera],
) -> None:
    camera = stream_camera()
    controller = attach(camera)
    bridge = Bridge(camera.driver, "Bridge")
    bridge.add_accessory(camera)
    camera.driver.add_accessory(bridge)
    _, answer = await write(controller, controller._csr_char, item(1, b"n" * 32))
    assert answer is not None
    request = x509.load_der_x509_csr(dict(hksv3.decode_items(answer))[1])
    expected = str(STREAM_SENSOR.sensor_uuid).upper()
    assert request.subject.rfc4514_string() == f"CN={expected}"


@pytest.mark.parametrize("data", [b"", item(2, b"n"), b"\x01\x20short", "%%%"])
async def test_malformed_certificate_request(
    controller: cb.ClipUploadController, data: bytes | str
) -> None:
    status, answer = await write(controller, controller._csr_char, data)
    assert (status, answer) == (INVALID, None)
    assert controller._credentials.client_key is None


async def test_certificate_request_signs_a_nonce_only(
    controller: cb.ClipUploadController, hub: Hub
) -> None:
    """Verify the client key signs nothing that could be another message."""
    await hub.provision(controller)
    handshake = b" " * 64 + b"TLS 1.3, client CertificateVerify\x00" + bytes(32)
    with patch.object(creds, "_sign_nonce", wraps=creds._sign_nonce) as sign:
        for value in (handshake, bytes(31), bytes(33)):
            status, answer = await write(
                controller, controller._csr_char, item(1, value)
            )
            assert (status, answer) == (INVALID, None)
        sign.assert_not_called()
        await hub.request(controller)
        sign.assert_called_once()


async def test_provisioning(controller: cb.ClipUploadController, hub: Hub) -> None:
    public_key = await hub.request(controller)
    certificate = hub.certificate_value(public_key)
    with patch.object(Characteristic, "notify", autospec=True) as notify:
        status, answer = await write(
            controller,
            controller._certificate_char,
            certificate,
            timed=True,
            response=False,
        )
        assert (status, answer) == (0, None)
        # Still short of the Camera Key and the publishing point.
        assert await read(controller, controller._status_char) == NEEDS_UPDATE
        assert controller._credentials.for_upload is None
        status, _ = await write(
            controller, controller._key_char, hub.key_value(), timed=True
        )
        assert status == 0
        assert await read(controller, controller._status_char) == NEEDS_UPDATE
        point = hub.publishing_point_value()
        status, _ = await write(controller, controller._publishing_point_char, point)
        assert status == 0
        assert await read(controller, controller._status_char) == UP_TO_DATE
        told = notified(controller, notify)
    # Key ID once, the status once it changed.
    assert told == [controller._key_id_char, controller._status_char]
    assert not needs_update(controller)
    # A hub reads back what it wrote.
    assert base64_to_bytes(await read(controller, controller._certificate_char)) == (
        certificate
    )
    assert base64_to_bytes(
        await read(controller, controller._publishing_point_char)
    ) == (point)
    assert base64_to_bytes(await read(controller, controller._key_id_char)) == (
        b"\x01\x08" + hub.key_number.to_bytes(8, "little")
    )
    credentials = controller._credentials.for_upload
    assert credentials is not None
    assert credentials.client_key is controller._credentials.client_key
    assert credentials.certificate == dict(hksv3.decode_items(certificate))[1]
    assert credentials.authority == hub.authority
    assert credentials.camera_key == hub.camera_key
    assert credentials.key_number == hub.key_number
    assert credentials.publishing_point == URL
    assert credentials.server_authorities == (hub.authority, hub.authority)
    assert repr(credentials) == (
        f"UploadCredentials(key_number={hub.key_number}, host='ingest.example')"
    )


async def test_repeated_writes_notify_nobody(
    controller: cb.ClipUploadController, hub: Hub
) -> None:
    """A hub writes what the camera holds again and again."""
    await hub.provision(controller)
    certificate = base64_to_bytes(controller._certificate_char.value)
    driver: Any = controller.camera.driver
    await drain()
    saved = driver.async_persist.call_count
    assert saved
    with patch.object(Characteristic, "notify", autospec=True) as notify:
        for char, value in (
            (controller._certificate_char, certificate),
            (controller._key_char, hub.key_value()),
            (controller._publishing_point_char, hub.publishing_point_value()),
        ):
            assert (await write(controller, char, value))[0] == 0
    notify.assert_not_called()
    assert not needs_update(controller)
    # Nor is anything saved again.
    await drain()
    assert driver.async_persist.call_count == saved


async def test_certificate_without_authority(
    controller: cb.ClipUploadController, hub: Hub
) -> None:
    public_key = await hub.request(controller)
    status, _ = await write(
        controller, controller._certificate_char, item(1, hub.issue(public_key))
    )
    assert status == 0
    held = controller._credentials._certificate
    assert held is not None
    assert held[1] is None


@pytest.mark.parametrize("known", [True, False])
async def test_certificate_of_another_authority_is_kept(
    controller: cb.ClipUploadController,
    hub: Hub,
    caplog: pytest.LogCaptureFixture,
    known: bool,
) -> None:
    public_key = await hub.request(controller)
    other = ec.generate_private_key(ec.SECP256R1())
    authority = hub.authority
    if not known:
        # A type of key that cryptography does not know.
        ec_key = bytes.fromhex("06072a8648ce3d0201")
        assert ec_key in authority
        authority = authority.replace(ec_key, ec_key[:-1] + b"\x7f")
    value = item(1, hub.issue(public_key, key=other)) + item(2, authority)
    status, _ = await write(controller, controller._certificate_char, value)
    assert status == 0
    assert controller._credentials._certificate is not None
    assert "not issued by the authority" in caplog.text


async def test_refused_certificates(
    controller: cb.ClipUploadController, hub: Hub, caplog: pytest.LogCaptureFixture
) -> None:
    char = controller._certificate_char
    stranger = ec.generate_private_key(ec.SECP256R1()).public_key()
    # No certificate request was answered yet.
    status, _ = await write(controller, char, hub.certificate_value(stranger))
    assert status == INVALID
    public_key = await hub.request(controller)
    good = hub.certificate_value(public_key)
    assert (await write(controller, char, good))[0] == 0
    for bad in (
        hub.certificate_value(stranger),
        item(1, b"no certificate"),
        item(1, hub.issue(public_key)) + item(2, b"no authority"),
        item(2, hub.authority),
        b"\x01\x05abc",
        "%%%",
    ):
        assert (await write(controller, char, bad))[0] == INVALID
        # The certificate held stays, also for the hub to read.
        assert base64_to_bytes(await read(controller, char)) == good
    assert caplog.text.count("Refusing a CameraClientCertificate write") == 7
    assert controller.camera.driver.accessory_state(1)[cb._STATE_KEY][
        "certificate"
    ] == to_base64_str(good)


async def test_cleared_certificate(
    controller: cb.ClipUploadController, hub: Hub
) -> None:
    await hub.provision(controller)
    with patch.object(Characteristic, "notify", autospec=True) as notify:
        for _ in range(3):
            status, _ = await write(controller, controller._certificate_char, b"")
            assert status == 0
        told = notified(controller, notify)
    # The repeated clear of a hub's round is no news.
    assert told == [controller._status_char]
    assert needs_update(controller)
    assert controller._credentials.for_upload is None
    assert await read(controller, controller._certificate_char) == ""
    stored = controller.camera.driver.accessory_state(1)[cb._STATE_KEY]
    assert "certificate" not in stored
    # The key stays for the next request.
    assert "client_key" in stored


def test_certificate_end_of_an_older_cryptography() -> None:
    naive = dt.datetime(2027, 1, 2, 3, 4, 5)  # noqa: DTZ001

    class Certificate:
        not_valid_after = naive

    certificate: Any = Certificate()
    assert creds._not_valid_after(certificate) == naive.replace(tzinfo=dt.UTC)


# --- Camera Key and publishing point -----------------------------------------


async def test_camera_key(controller: cb.ClipUploadController, hub: Hub) -> None:
    char = controller._key_char
    assert "pr" not in char.properties["Permissions"]
    for timed in (True, False):
        status, answer = await write(controller, char, hub.key_value(), timed=timed)
        assert (status, answer) == (0, None)
        # The key is not left in the characteristic.
        assert char.value == ""
    assert controller._credentials._camera_key == (hub.camera_key, hub.key_number)
    # A new key replaces the one held.
    newer = item(1, bytes(32)) + item(2, b"\x05")
    assert (await write(controller, char, newer))[0] == 0
    held = (bytes(32), 5)
    assert controller._credentials._camera_key == held
    assert base64_to_bytes(await read(controller, controller._key_id_char)) == (
        b"\x01\x08\x05" + bytes(7)
    )
    for bad in (
        item(1, hub.camera_key),
        item(1, b"short") + item(2, b"\x07"),
        # One more than the clips can name.
        item(1, hub.camera_key) + item(2, (1 << 48).to_bytes(8, "little")),
        "%%%",
    ):
        assert (await write(controller, char, bad))[0] == INVALID
        assert char.value == ""
        assert controller._credentials._camera_key == held
    assert (await write(controller, char, b""))[0] == 0
    assert controller._credentials.key_number is None
    assert await read(controller, controller._key_id_char) == ""
    assert (
        "camera_key" not in controller.camera.driver.accessory_state(1)[cb._STATE_KEY]
    )


@pytest.mark.parametrize(
    "name", ["_certificate_char", "_key_char", "_publishing_point_char"]
)
async def test_clear_of_what_is_not_held_saves_nothing(
    controller: cb.ClipUploadController, name: str
) -> None:
    with patch.object(controller, "_save") as save:
        assert (await write(controller, getattr(controller, name), b""))[0] == 0
    save.assert_not_called()
    assert controller._credentials.store() == {}
    assert needs_update(controller)


async def test_publishing_point(controller: cb.ClipUploadController, hub: Hub) -> None:
    char = controller._publishing_point_char
    point = hub.publishing_point_value()
    assert (await write(controller, char, point))[0] == 0
    held = (URL, (hub.authority, hub.authority))
    assert controller._credentials._publishing_point == held
    assert [controller._take_number() for _ in range(3)] == [1, 2, 3]
    # The same address again keeps the numbers.
    assert (await write(controller, char, hub.publishing_point_value()))[0] == 0
    assert controller._take_number() == 4
    # A new address keeps counting, no number is used twice.
    moved = hub.publishing_point_value(URL.replace(TOKEN, "other"), authorities=0)
    assert (await write(controller, char, moved))[0] == 0
    assert controller._take_number() == 5
    assert base64_to_bytes(await read(controller, char)) == moved
    assert (await write(controller, char, b""))[0] == 0
    assert controller._credentials._publishing_point is None
    assert await read(controller, char) == ""
    assert controller._take_number() == 6


async def test_publishing_point_is_for_admins_only(
    tmp_path: pathlib.Path,
    controller: cb.ClipUploadController,
    hub: Hub,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify only an admin's read finds the address, nothing else shows it."""
    caplog.set_level(logging.DEBUG)
    await hub.provision(controller)
    secret = to_base64_str(hub.publishing_point_value())

    async def check(controller: cb.ClipUploadController) -> None:
        char = controller._publishing_point_char
        driver = controller.camera.driver
        # The first read must not leave its answer behind for the others.
        assert await read(controller, char) == secret
        assert await read(controller, char) == secret
        assert char.value == ""
        assert secret not in json.dumps(controller.camera.to_HAP())
        assert secret not in json.dumps(driver.get_accessories())
        assert secret not in json.dumps(await driver.async_get_accessories())
        await drain()
        assert char.value == ""

    await check(controller)
    # A hub repeats its write.
    value = hub.publishing_point_value()
    assert (await write(controller, controller._publishing_point_char, value))[0] == 0
    await check(controller)
    restored = restart(tmp_path, controller.camera.driver)
    await check(restored)
    await restored.close()
    assert "Get accessories response" in caplog.text
    assert secret not in caplog.text


async def test_refused_publishing_points(
    controller: cb.ClipUploadController, hub: Hub, caplog: pytest.LogCaptureFixture
) -> None:
    char = controller._publishing_point_char
    good = hub.publishing_point_value()
    assert (await write(controller, char, good))[0] == 0
    for bad in (
        hub.publishing_point_value(URL.replace("https", "http")),
        hub.publishing_point_value(URL.replace("//", "//user:secret@")),
        hub.publishing_point_value(URL + "#fragment"),
        hub.publishing_point_value(URL.replace(".example", ".example:65536")),
        item(1, URL.encode()) + item(2, item(1, b"no authority")),
        item(2, item(1, hub.authority)),
        "%%%",
    ):
        assert (await write(controller, char, bad))[0] == INVALID
        assert base64_to_bytes(await read(controller, char)) == good
    assert caplog.text.count("Refusing a CameraRecordingPublishingPoint write") == 7
    assert TOKEN not in caplog.text
    assert "secret" not in caplog.text
    held = (URL, (hub.authority, hub.authority))
    assert controller._credentials._publishing_point == held


# --- Renewal -----------------------------------------------------------------


@pytest.mark.parametrize("value", [0, False, None, [], {}])
async def test_value_that_is_no_text_clears_nothing(
    controller: cb.ClipUploadController, hub: Hub, value: Any
) -> None:
    """Verify only the empty value clears what the hub provisioned."""
    await hub.provision(controller)
    held = controller._credentials.for_upload
    for char in (
        controller._certificate_char,
        controller._key_char,
        controller._publishing_point_char,
    ):
        with pytest.raises(HapStatusError) as refused:
            controller._write(char, value)
        assert refused.value.status == HAP_SERVER_STATUS.INVALID_VALUE_IN_REQUEST
    assert controller._credentials.for_upload == held is not None


async def test_certificate_in_its_last_week(
    controller: cb.ClipUploadController, hub: Hub
) -> None:
    await hub.provision(controller, days=6.5)
    assert needs_update(controller)
    assert await read(controller, controller._status_char) == NEEDS_UPDATE
    # The set is complete, the camera uploads until the hub renews it.
    assert controller._credentials.for_upload is not None
    assert controller._renewal_timer is None


async def test_needs_update_is_raised_in_time(
    controller: cb.ClipUploadController, hub: Hub
) -> None:
    await hub.provision(controller, days=8)
    assert not needs_update(controller)
    timer = controller._renewal_timer
    assert timer is not None
    loop = asyncio.get_running_loop()
    # A day ahead, in steps of at most six hours.
    assert 0 < timer.when() - loop.time() <= 6 * 3600
    with (
        patch.object(creds, "_RENEWAL_WINDOW", dt.timedelta(days=9)),
        patch.object(Characteristic, "notify", autospec=True) as notify,
    ):
        controller._show()
        controller._show()
        assert [call.args[0] for call in notify.call_args_list] == [
            controller._status_char
        ]
        assert controller._status_char.value == NEEDS_UPDATE
        assert controller._renewal_timer is None
    assert timer.cancelled()


async def test_renewal_check_is_soon_when_due(
    controller: cb.ClipUploadController, hub: Hub
) -> None:
    await hub.provision(controller, days=7.001)
    timer = controller._renewal_timer
    assert timer is not None
    assert timer.when() - asyncio.get_running_loop().time() < 120


@pytest.mark.parametrize("renewed", ["certificate", "publishing point"])
async def test_refused_credentials_raise_needs_update(
    controller: cb.ClipUploadController, hub: Hub, renewed: str
) -> None:
    """Verify a hub is asked for new credentials once, until it writes them."""
    await hub.provision(controller)
    refused = controller._credentials.for_upload
    assert refused is not None
    with patch.object(Characteristic, "notify", autospec=True) as notify:
        controller.credentials_refused(refused)
        controller.credentials_refused(refused)
        assert notified(controller, notify) == [controller._status_char]
    assert needs_update(controller)
    assert await read(controller, controller._status_char) == NEEDS_UPDATE
    assert controller._renewal_timer is None
    # Not certain, so the next clip is tried all the same.
    assert controller._credentials.for_upload == refused
    # What a hub writes again on a new connection is not new.
    assert refused.publishing_point == URL
    status, _ = await write(
        controller, controller._publishing_point_char, hub.publishing_point_value()
    )
    assert status == 0
    assert needs_update(controller)
    if renewed == "certificate":
        public_key = await hub.request(controller)
        value = hub.certificate_value(public_key)
        await write(controller, controller._certificate_char, value)
    else:
        value = hub.publishing_point_value(URL + "new/")
        await write(controller, controller._publishing_point_char, value)
    assert not needs_update(controller)
    assert controller._renewal_timer is not None
    # The answer to a clip that began before does not count anymore.
    controller.credentials_refused(refused)
    assert not needs_update(controller)


async def test_new_camera_key_leaves_credentials_refused(
    controller: cb.ClipUploadController, hub: Hub
) -> None:
    """Verify a 401 counts if only the Camera Key changed during the clip."""
    await hub.provision(controller)
    refused = controller._credentials.for_upload
    assert refused is not None
    hub.camera_key, hub.key_number = os.urandom(32), hub.key_number + 1
    status, _ = await write(controller, controller._key_char, hub.key_value())
    assert status == 0
    assert controller._credentials.for_upload != refused
    controller.credentials_refused(refused)
    assert needs_update(controller)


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
    pem = credentials.client_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    key_value = hub.key_value()
    secrets = [
        hub.camera_key.hex(),
        to_base64_str(hub.camera_key),
        to_base64_str(key_value),
        pem.splitlines()[1],
        TOKEN,
        to_base64_str(hub.publishing_point_value())[:60],
    ]
    # Refusals and failures on top of the writes that worked.
    uploader.start.side_effect = RuntimeError("no room")
    for char, value in (
        (controller._key_char, key_value[:-3]),
        (controller._key_char, item(1, hub.camera_key)),
        (
            controller._publishing_point_char,
            hub.publishing_point_value(URL.replace("https", "http")),
        ),
        (
            controller._publishing_point_char,
            item(1, URL.encode()) + item(2, item(1, b"none")),
        ),
        (controller._certificate_char, item(1, b"none")),
        (controller._upload_char, upload_value(b"session", 1)),
    ):
        assert (await write(controller, char, value))[0] != 0
    controller.motion_changed(True)
    await drain()
    restored = restart(tmp_path, controller.camera.driver)
    await restored.close()
    shown = "\n".join(
        [
            caplog.text,
            repr(credentials),
            repr(controller._credentials),
            repr(restored._credentials),
        ]
    )
    for secret in secrets:
        assert secret not in shown, secret[:6]
    # The logger of this module said something at all.
    assert any(record.name == cb.logger.name for record in caplog.records)
