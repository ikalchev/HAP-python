"""Tests for the clip upload services of an HKSV 17.99 camera."""

import asyncio
from collections.abc import AsyncIterator, Callable
import datetime as dt
import io
import json
import logging
import os
import pathlib
import threading
import time
from typing import Any
from unittest.mock import AsyncMock, patch
import uuid

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.x509.oid import NameOID
import pytest

from pyhap import camera_buffer as cb, hksv3
from pyhap.accessory import Bridge
from pyhap.accessory_driver import AccessoryDriver
from pyhap.camera import Camera
from pyhap.characteristic import Characteristic
from pyhap.const import HAP_SERVER_STATUS
from pyhap.encoder import AccessoryEncoder
from pyhap.errors import HapStatusError
from pyhap.media import ingest
from pyhap.state import State
from pyhap.util import base64_to_bytes, to_base64_str
from tests.conftest import STREAM_SENSOR, client_write

CLIENT = ("10.0.0.9", 5000)
ADMIN = uuid.UUID("7d0d1ee9-46fe-4a56-a115-69df3f6860c1")
USER = uuid.UUID("7d0d1ee9-46fe-4a56-a115-69df3f6860c2")
INVALID = HAP_SERVER_STATUS.INVALID_VALUE_IN_REQUEST
REFUSED = HAP_SERVER_STATUS.INSUFFICIENT_PRIVILEGES
NEEDS_UPDATE = to_base64_str(b"\x01\x01\x01")
UP_TO_DATE = to_base64_str(b"\x01\x01\x00")
TOKEN = "3f9c2a7b5d1e4c8a9b0f1e2d3c4b5a69"
URL = f"https://ingest.example/hksv/{TOKEN}/"
NTP = (3_990_000_000 << 32) | 0x80000000
item = hksv3.encode_item


def _options() -> dict[str, Any]:
    return {
        "video": {
            "codec": {"profiles": [], "levels": []},
            "resolutions": [[1920, 1080, 30]],
        },
        "audio": {"codecs": [{"type": "OPUS", "samplerate": 24}]},
        "address": "127.0.0.1",
        "recording": True,
    }


NOT_EC_KEY = (
    ed25519.Ed25519PrivateKey.generate()
    .private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    .decode()
)


_time_number = cb._time_number


@pytest.fixture(name="short_numbers", autouse=True)
def short_numbers_fixture(monkeypatch: pytest.MonkeyPatch) -> None:
    """Session numbers from 1 on, not from the current time on."""
    monkeypatch.setattr(cb, "_time_number", lambda: 1)


@pytest.fixture(name="time_numbers")
def time_numbers_fixture(short_numbers: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Session numbers from the current time on, as a camera has them."""
    monkeypatch.setattr(cb, "_time_number", _time_number)


def _driver(tmp_path: pathlib.Path) -> AccessoryDriver:
    return AccessoryDriver(
        loop=asyncio.get_running_loop(),
        listen_address="127.0.0.1",
        persist_file=str(tmp_path / "accessory.state"),
    )


def _pair(driver: AccessoryDriver, client: uuid.UUID, admin: bool = True) -> None:
    driver.state.add_paired_client(
        str(client).encode(), bytes(32), b"\x01" if admin else b"\x00"
    )


def _admin(driver: AccessoryDriver) -> uuid.UUID:
    """An admin pairing of the driver, like a hub's. Paired if it has none."""
    state = driver.state
    for client in state.paired_clients:
        if state.is_admin(client):
            return client
    _pair(driver, ADMIN)
    return ADMIN


@pytest.fixture(name="driver")
async def driver_fixture(tmp_path: pathlib.Path) -> AsyncIterator[AccessoryDriver]:
    with patch("pyhap.accessory_driver.AccessoryDriver.async_persist"):
        driver = _driver(tmp_path)
        _pair(driver, ADMIN)
        yield driver


def _build(
    driver: AccessoryDriver, delegate: Any = None, **kwargs: Any
) -> tuple[Camera, cb.BufferController]:
    camera = Camera(_options(), driver, "Cam")
    controller = cb.BufferController(camera, delegate, **kwargs)
    driver.add_accessory(camera)
    return camera, controller


@pytest.fixture(name="delegate")
def delegate_fixture() -> AsyncMock:
    return AsyncMock(spec=cb.BufferDelegate)


@pytest.fixture(name="controller")
def controller_fixture(
    driver: AccessoryDriver, delegate: AsyncMock
) -> cb.BufferController:
    return _build(driver, delegate)[1]


async def _drain() -> None:
    # add_job hops through call_soon_threadsafe, then call_soon.
    for _ in range(3):
        await asyncio.sleep(0)


async def _wait_until(predicate: Callable[[], bool]) -> None:
    """Poll a predicate on the event loop."""
    while not predicate():
        await asyncio.sleep(0.01)


async def _write(
    controller: cb.BufferController,
    char: Characteristic,
    data: bytes | str,
    *,
    timed: bool = False,
    response: bool = True,
    client: uuid.UUID | None = None,
) -> tuple[int, bytes | None]:
    """Write like a hub, return the status and the write response.

    A hub writes with an admin pairing. ``client`` is another pairing.
    """
    camera = controller.camera
    driver = camera.driver
    client = client or _admin(driver)
    value = data if isinstance(data, str) else to_base64_str(data)
    query: dict[str, Any] = {
        "characteristics": [
            {
                "aid": camera.aid,
                "iid": camera.iid_manager.get_iid(char),
                "value": value,
                "r": response,
            }
        ]
    }
    if timed:
        pid = int.from_bytes(os.urandom(4), "big")
        driver.prepare({"ttl": 10000, "pid": pid}, CLIENT)
        query["pid"] = pid
    result = await driver._set_characteristics_for_controller(
        query, CLIENT, 9.0, client_uuid=client
    )
    if result is None:
        return 0, None
    (rep,) = result["characteristics"]
    answer = rep.get("value")
    return int(rep["status"]), None if answer is None else base64_to_bytes(answer)


async def _read_rep(
    controller: cb.BufferController, char: Characteristic, client: uuid.UUID
) -> dict[str, Any]:
    """The answer to a read of one characteristic by ``client``."""
    camera = controller.camera
    response = await camera.driver._get_characteristics_for_controller(
        [f"{camera.aid}.{camera.iid_manager.get_iid(char)}"],
        CLIENT,
        9.0,
        client_uuid=client,
    )
    (rep,) = response["characteristics"]
    return dict(rep)


async def _read(controller: cb.BufferController, char: Characteristic) -> Any:
    """Read like a hub, with an admin pairing."""
    rep = await _read_rep(controller, char, _admin(controller.camera.driver))
    assert rep.get("status", 0) == 0
    return rep["value"]


def _told(controller: cb.BufferController, notify: Any) -> list[Characteristic]:
    """The characteristics the controller notified of, in order.

    Not those the driver tells other connections of because a hub wrote them.
    """
    own = (
        controller._status_char,
        controller._key_id_char,
        controller._sequence_char,
    )
    return [call.args[0] for call in notify.call_args_list if call.args[0] in own]


def _name(common_name: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


class Hub:
    """The hub's side of the provisioning: an authority and its writes."""

    def __init__(self) -> None:
        self.key = ec.generate_private_key(ec.SECP256R1())
        now = dt.datetime.now(dt.UTC)
        self.authority = (
            x509.CertificateBuilder()
            .subject_name(_name("Test Hub Authority"))
            .issuer_name(_name("Test Hub Authority"))
            .public_key(self.key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=1))
            .not_valid_after(now + dt.timedelta(days=3650))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .sign(self.key, hashes.SHA256())
        ).public_bytes(serialization.Encoding.DER)
        self.camera_key = os.urandom(32)
        self.key_number = 0x2A94C1F07BE2

    def issue(self, public_key: Any, days: float = 60, key: Any = None) -> bytes:
        now = dt.datetime.now(dt.UTC)
        return (
            x509.CertificateBuilder()
            .subject_name(_name("Camera"))
            .issuer_name(_name("Test Hub Authority"))
            .public_key(public_key)
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=1))
            .not_valid_after(now + dt.timedelta(days=days))
            .sign(key or self.key, hashes.SHA256())
            .public_bytes(serialization.Encoding.DER)
        )

    async def request(self, controller: cb.BufferController) -> Any:
        """Write a nonce, check the answer, return the request's public key."""
        nonce = os.urandom(32)
        status, answer = await _write(controller, controller._csr_char, item(1, nonce))
        assert status == 0
        assert answer is not None
        fields = dict(hksv3.decode_items(answer))
        request = x509.load_der_x509_csr(fields[1])
        assert request.is_signature_valid
        signature = fields[2]
        assert len(signature) == 64
        r = int.from_bytes(signature[:32], "big")
        s = int.from_bytes(signature[32:], "big")
        public_key = request.public_key()
        assert isinstance(public_key, ec.EllipticCurvePublicKey)
        public_key.verify(encode_dss_signature(r, s), nonce, ec.ECDSA(hashes.SHA256()))
        return public_key

    def certificate_value(self, public_key: Any, days: float = 60) -> bytes:
        return item(1, self.issue(public_key, days)) + item(2, self.authority)

    def key_value(self) -> bytes:
        return item(1, self.camera_key) + item(2, self.key_number.to_bytes(8, "little"))

    def publishing_point_value(self, url: str = URL, authorities: int = 2) -> bytes:
        return item(1, url.encode()) + hksv3.encode_list(
            2, [item(1, self.authority)] * authorities
        )

    async def provision(
        self, controller: cb.BufferController, days: float = 60
    ) -> None:
        """The four writes of a provisioning."""
        public_key = await self.request(controller)
        for char, value, timed in (
            (
                controller._certificate_char,
                self.certificate_value(public_key, days),
                True,
            ),
            (controller._key_char, self.key_value(), True),
            (controller._publishing_point_char, self.publishing_point_value(), False),
        ):
            status, _ = await _write(
                controller, char, value, timed=timed, response=False
            )
            assert status == 0
        # The save the writes scheduled: a write does not wait for it.
        await _drain()


@pytest.fixture(name="hub")
def hub_fixture() -> Hub:
    return Hub()


def _upload_value(
    session_id: bytes, command: int, start: int | None = NTP, **more: bytes
) -> bytes:
    data = item(1, session_id) + item(2, bytes((command,)))
    if start is not None:
        data += item(3, start.to_bytes(8, "little"))
    return data + b"".join(item(int(tag[1:]), value) for tag, value in more.items())


def _clip_id(answer: bytes | None) -> int:
    assert answer is not None
    ((tag, value),) = hksv3.decode_items(answer)
    assert (tag, len(value)) == (1, 8)
    return int.from_bytes(value, "little")


def test_public_names() -> None:
    """Verify the module exports what an application uses and nothing else."""
    assert sorted(cb.__all__) == [
        "BufferActivity",
        "BufferActivityType",
        "BufferController",
        "BufferDelegate",
        "BufferEvent",
        "BufferEventCommand",
        "BufferEventCommandType",
        "BufferEventType",
        "BufferStopAction",
        "BufferUpload",
        "BufferUploadCommand",
        "BufferUploadCommandType",
        "CameraKey",
        "ClientCertificate",
        "PublishingPoint",
        "STATE_KEY",
        "UploadCredentials",
    ]
    own = {
        name
        for name, value in vars(cb).items()
        if not name.startswith("_")
        and getattr(value, "__module__", None) == cb.__name__
    }
    assert own == set(cb.__all__) - {"STATE_KEY"}


# --- TLV values --------------------------------------------------------------


def test_csr_request_and_response() -> None:
    assert cb._decode_csr_request(item(1, b"n" * 32)) == b"n" * 32
    for data in (b"", item(2, b"n" * 32), item(1, b"")):
        with pytest.raises(ValueError):
            cb._decode_csr_request(data)
    # Only the size a hub sends is signed.
    for size in (1, 31, 33, 64, 130, 255):
        with pytest.raises(ValueError, match="nonce size"):
            cb._decode_csr_request(item(1, b"n" * size))
    # A request is longer than one TLV fragment.
    answer = cb._encode_csr_response(b"r" * 300, b"s" * 64)
    assert (
        answer
        == b"\x01\xff"
        + b"r" * 255
        + b"\x01\x2d"
        + b"r" * 45
        + b"\x02\x40"
        + (b"s" * 64)
    )


def test_client_certificate() -> None:
    both = cb.ClientCertificate(b"c" * 300, b"a" * 10)
    assert cb.ClientCertificate.decode(both.encode()) == both
    alone = cb.ClientCertificate(b"c")
    assert alone.encode() == b"\x01\x01c"
    assert cb.ClientCertificate.decode(alone.encode()) == alone
    for data in (b"", item(2, b"a"), item(1, b"")):
        with pytest.raises(ValueError):
            cb.ClientCertificate.decode(data)


def test_small_answers() -> None:
    assert cb._encode_certificate_status(True) == b"\x01\x01\x01"
    assert cb._encode_certificate_status(False) == b"\x01\x01\x00"
    assert cb._encode_key_id(7) == b"\x01\x08\x07" + bytes(7)
    assert cb._encode_clip_id(0x0102) == b"\x01\x08\x02\x01" + bytes(6)
    for encode in (cb._encode_key_id, cb._encode_clip_id):
        with pytest.raises(ValueError):
            encode(1 << 64)


@pytest.mark.parametrize("number_size", [6, 8])
def test_camera_key_value(number_size: int) -> None:
    key = os.urandom(32)
    number = 0x2A94C1F07BE2
    decoded = cb.CameraKey.decode(
        item(1, key) + item(2, number.to_bytes(number_size, "little"))
    )
    assert decoded == cb.CameraKey(key, number)
    assert repr(decoded) == f"CameraKey(number={number})"
    for data in (
        item(1, key),
        item(2, b"\x07"),
        item(1, key[:31]) + item(2, b"\x07"),
        item(1, key) + item(2, bytes(9)),
        item(1, key) + item(2, b""),
    ):
        with pytest.raises(ValueError) as error:
            cb.CameraKey.decode(data)
        assert key.hex() not in str(error.value)


def test_publishing_point_value() -> None:
    authorities = (b"a" * 700, b"b" * 255)
    data = item(1, URL.encode()) + hksv3.encode_list(
        2, [item(1, authority) for authority in authorities]
    )
    decoded = cb.PublishingPoint.decode(data)
    assert decoded == cb.PublishingPoint(URL, authorities)
    assert decoded.host == "ingest.example"
    assert repr(decoded) == (
        "PublishingPoint(host='ingest.example', server_authorities=2)"
    )
    assert cb.PublishingPoint.decode(item(1, URL.encode())).server_authorities == ()
    for bad in (
        item(1, URL.replace("https", "http").encode()),
        item(1, f"https:///{TOKEN}".encode()),
        item(1, f"https://[{TOKEN}/".encode()),
        item(1, b"\xff" + URL.encode()),
        item(2, item(1, b"a")),
        item(1, URL.encode()) + item(2, item(2, b"a")),
    ):
        with pytest.raises(ValueError) as error:
            cb.PublishingPoint.decode(bad)
        assert TOKEN not in str(error.value)


@pytest.mark.parametrize(
    ("url", "taken"),
    [
        (URL, True),
        (f"https://ingest.example:8443/{TOKEN}?key=value", True),
        (f"https://[2001:db8::1]:8443/{TOKEN}/", True),
        (f"https://user@ingest.example/{TOKEN}/", False),
        (f"https://user:secret@ingest.example/{TOKEN}/", False),
        (f"https://:secret@ingest.example/{TOKEN}/", False),
        (f"https://ingest.example/{TOKEN}/#fragment", False),
        (f"https://ingest.example:65536/{TOKEN}/", False),
        (f"https://ingest.example:port/{TOKEN}/", False),
        (f"https://ingest.example:-1/{TOKEN}/", False),
        (f"http://ingest.example/{TOKEN}/", False),
        (f"https:///{TOKEN}/", False),
    ],
)
def test_publishing_point_is_an_address_the_upload_takes(
    hub: Hub, url: str, taken: bool
) -> None:
    """Verify a camera never looks provisioned with an address it cannot use."""
    key = ec.generate_private_key(ec.SECP256R1())
    try:
        ingest.IngestClient(url, key, hub.issue(key.public_key()), user_agent="test")
    except ValueError as error:
        assert "plain https address" in str(error)
        assert not taken
    else:
        assert taken
    data = item(1, url.encode())
    if taken:
        assert cb.PublishingPoint.decode(data).url == url
        return
    with pytest.raises(ValueError) as refused:
        cb.PublishingPoint.decode(data)
    assert TOKEN not in str(refused.value)
    assert "secret" not in str(refused.value)


def test_buffer_activity() -> None:
    data = item(1, NTP.to_bytes(8, "little")) + item(2, b"\xa0\x0f") + item(3, b"\x01")
    activity = cb.BufferActivity.decode(data)
    assert activity == cb.BufferActivity(NTP, 4000, cb.BufferActivityType.SHOULD_RECORD)
    assert activity.should_record
    other = cb.BufferActivity.decode(data[:-1] + b"\x02")
    assert other.activity is cb.BufferActivityType.SHOULD_NOT_RECORD
    assert not other.should_record
    # A verdict a newer hub may send is kept as it is.
    assert cb.BufferActivity.decode(data[:-1] + b"\x09").activity == 9
    for cut in (3, 4, 10):
        with pytest.raises(ValueError):
            cb.BufferActivity.decode(data[:-cut])


def test_buffer_upload_command() -> None:
    session = os.urandom(16)
    start = cb.BufferUploadCommand.decode(_upload_value(session, 1))
    assert start == cb.BufferUploadCommand(
        session, cb.BufferUploadCommandType.START, NTP
    )
    stop = cb.BufferUploadCommand.decode(
        _upload_value(session, 3, None, t4=(NTP + 5).to_bytes(8, "little"), t5=b"\x02")
    )
    assert stop == cb.BufferUploadCommand(
        session,
        cb.BufferUploadCommandType.STOP,
        None,
        NTP + 5,
        cb.BufferStopAction.FINALIZE,
    )
    assert cb.BufferUploadCommand.decode(_upload_value(session, 9)).command == 9
    for data in (b"", item(1, session), item(1, b"") + item(2, b"\x01")):
        with pytest.raises(ValueError):
            cb.BufferUploadCommand.decode(data)


def test_buffer_event_command() -> None:
    query = cb.BufferEventCommand.decode(
        item(1, b"\x01") + item(2, b"\x05") + item(3, b"\x0a")
    )
    assert query == cb.BufferEventCommand(cb.BufferEventCommandType.QUERY, 5, 10)
    assert cb.BufferEventCommand.decode(item(1, b"\x02")) == cb.BufferEventCommand(
        cb.BufferEventCommandType.ACKNOWLEDGE
    )
    with pytest.raises(ValueError):
        cb.BufferEventCommand.decode(item(2, b"\x05"))


def test_buffer_events() -> None:
    types = cb.BufferEventType
    head = b"\x01\x08\x09" + bytes(7)
    session = b"\x01\x08\x03" + bytes(7)
    assert cb.BufferEvent(9, types.MOTION, active=True).encode() == (
        head + b"\x02\x01\x03" + b"\x05\x03\x01\x01\x01"
    )
    assert cb.BufferEvent(9, types.SESSION_START, session=3).encode() == (
        head + b"\x02\x01\x01" + b"\x03\x0a" + session
    )
    assert cb.BufferEvent(9, types.SESSION_STOP, session=3).encode() == (
        head + b"\x02\x01\x02" + b"\x04\x0a" + session
    )
    assert cb.BufferEvent(9, types.SESSION_ERROR, session=3, error=16).encode() == (
        head + b"\x02\x01\x04" + b"\x06\x0d" + session + b"\x02\x01\x10"
    )
    events = [cb.BufferEvent(n, types.MOTION, active=False) for n in (1, 2)]
    encoded = cb._encode_events(events)
    assert [value for _, value in hksv3.decode_items(encoded)] == [
        event.encode() for event in events
    ]
    assert cb._encode_events([]) == b""


@pytest.mark.parametrize(
    "decode",
    [
        cb._decode_csr_request,
        cb.ClientCertificate.decode,
        cb.CameraKey.decode,
        cb.PublishingPoint.decode,
        cb.BufferActivity.decode,
        cb.BufferUploadCommand.decode,
        cb.BufferEventCommand.decode,
    ],
)
def test_truncated_values(decode: Callable[[bytes], Any]) -> None:
    for data in (b"\x01", b"\x01\x05abc"):
        with pytest.raises(ValueError):
            decode(data)


# --- Services and state ------------------------------------------------------


async def test_services_start_unprovisioned(controller: cb.BufferController) -> None:
    camera = controller.camera
    assert [service.display_name for service in camera.services[-3:]] == [
        "CameraBufferManagement",
        "CameraKeyManagement",
        "CameraClientCertificateManagement",
    ]
    assert await _read(controller, controller._status_char) == NEEDS_UPDATE
    for char in (
        controller._key_id_char,
        controller._certificate_char,
        controller._publishing_point_char,
        controller._upload_char,
        controller._event_char,
        controller._csr_char,
    ):
        assert await _read(controller, char) == ""
    assert await _read(controller, controller._sequence_char) == 0
    assert controller.needs_update
    assert controller.credentials is None
    assert controller.key_number is None
    assert controller.event_sequence_number == 0
    # Nothing is stored for a camera no hub provisioned.
    assert cb.STATE_KEY not in camera.driver.accessory_state(1)


async def test_one_controller_per_camera(controller: cb.BufferController) -> None:
    with pytest.raises(ValueError, match="already"):
        cb.BufferController(controller.camera)


async def test_hook_timeout_is_checked(driver: AccessoryDriver) -> None:
    camera = Camera(_options(), driver, "Cam")
    with pytest.raises(ValueError, match="hook_timeout"):
        cb.BufferController(camera, hook_timeout=0)
    assert camera.buffer_controller is None


async def test_camera_knows_its_controller(driver: AccessoryDriver) -> None:
    camera = Camera(_options(), driver, "Cam")
    assert camera.buffer_controller is None
    controller = cb.BufferController(camera)
    assert camera.buffer_controller is controller


# --- Privileges --------------------------------------------------------------


async def test_only_an_admin_provisions_the_camera(
    controller: cb.BufferController, delegate: AsyncMock, hub: Hub
) -> None:
    """Verify a pairing without admin rights changes nothing a hub wrote."""
    driver = controller.camera.driver
    _pair(driver, USER, admin=False)
    await hub.provision(controller)
    before = controller.credentials
    assert before is not None
    stored = dict(driver.accessory_state(1)[cb.STATE_KEY])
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
        (controller._upload_char, _upload_value(b"session", 1)),
        (controller._activity_char, _activity_value()),
        (controller._event_char, item(1, b"\x02")),
    ):
        status, answer = await _write(controller, char, value, client=USER)
        assert (status, answer) == (REFUSED, None), char.display_name
    assert controller.credentials == before
    assert driver.accessory_state(1)[cb.STATE_KEY] == stored
    assert controller._key_char.value == ""
    delegate.handle_upload_start.assert_not_awaited()
    assert not controller.needs_update


async def test_only_an_admin_reads_the_publishing_point(
    controller: cb.BufferController, hub: Hub
) -> None:
    driver = controller.camera.driver
    _pair(driver, USER, admin=False)
    await hub.provision(controller)
    char = controller._publishing_point_char
    written = to_base64_str(hub.publishing_point_value())
    assert await _read_rep(controller, char, ADMIN) == {
        "aid": 1,
        "iid": controller.camera.iid_manager.get_iid(char),
        "status": 0,
        "value": written,
    }
    rep = await _read_rep(controller, char, USER)
    assert rep["status"] == HAP_SERVER_STATUS.INSUFFICIENT_AUTHORIZATION
    assert "value" not in rep
    # The accessory database lists it without its value.
    for client, shown in ((ADMIN, True), (USER, False)):
        database = await driver._get_accessories_for_controller(
            CLIENT, 9.0, client_uuid=client
        )
        assert (written in json.dumps(database)) is shown
    # What is no credential is for every pairing.
    rep = await _read_rep(controller, controller._status_char, USER)
    assert (rep["status"], rep["value"]) == (0, UP_TO_DATE)


# --- Certificate request and certificate -------------------------------------


async def test_certificate_request(controller: cb.BufferController, hub: Hub) -> None:
    public_key = await hub.request(controller)
    assert public_key.curve.name == "secp256r1"
    held = controller._provisioned.client_key
    assert held is not None
    assert held.public_key().public_numbers() == public_key.public_numbers()
    # The key is stored at once, the next request is on the same key.
    stored = controller.camera.driver.accessory_state(1)[cb.STATE_KEY]
    assert "BEGIN PRIVATE KEY" in stored["client_key"]
    again = await hub.request(controller)
    assert again.public_numbers() == public_key.public_numbers()
    # A request alone changes nothing a hub reads.
    assert await _read(controller, controller._status_char) == NEEDS_UPDATE


@pytest.mark.parametrize(
    ("common_name", "expected"),
    [(None, "Cam"), ("Front Door", "Front Door")],
)
async def test_certificate_request_subject(
    driver: AccessoryDriver, common_name: str | None, expected: str
) -> None:
    controller = _build(driver, common_name=common_name)[1]
    _, answer = await _write(controller, controller._csr_char, item(1, b"n" * 32))
    assert answer is not None
    request = x509.load_der_x509_csr(dict(hksv3.decode_items(answer))[1])
    assert request.subject.rfc4514_string() == f"CN={expected}"
    assert len(list(request.attributes)) == 0


async def test_long_camera_name_is_cut_for_the_certificate_request(
    driver: AccessoryDriver,
) -> None:
    """Verify a camera with a long name can be provisioned."""
    camera = Camera(_options(), driver, "C" * 64 + "amera")
    controller = cb.BufferController(camera)
    driver.add_accessory(camera)
    status, answer = await _write(controller, controller._csr_char, item(1, bytes(32)))
    assert status == 0
    assert answer is not None
    request = x509.load_der_x509_csr(dict(hksv3.decode_items(answer))[1])
    assert request.subject.rfc4514_string() == "CN=" + "C" * 64


@pytest.mark.parametrize("common_name", ["", "C" * 65])
async def test_unusable_common_name_is_refused(
    driver: AccessoryDriver, common_name: str
) -> None:
    camera = Camera(_options(), driver, "Cam")
    services = list(camera.services)
    with pytest.raises(ValueError, match="1 to 64 characters"):
        cb.BufferController(camera, common_name=common_name)
    assert camera.buffer_controller is None
    assert camera.services == services
    cb.BufferController(camera, common_name="C" * 64)


async def test_failed_certificate_request_leaves_no_key(
    controller: cb.BufferController, hub: Hub
) -> None:
    driver: Any = controller.camera.driver
    with patch.object(cb, "_certificate_request", side_effect=ValueError("no")):
        status, answer = await _write(
            controller, controller._csr_char, item(1, bytes(32))
        )
    assert (status, answer) == (HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE, None)
    assert controller._provisioned.client_key is None
    assert cb.STATE_KEY not in driver.accessory_state(1)
    await _drain()
    driver.async_persist.assert_not_called()
    await hub.request(controller)
    assert "client_key" in driver.accessory_state(1)[cb.STATE_KEY]


async def test_certificate_request_names_the_first_sensor(
    stream_camera: Callable[..., Camera],
) -> None:
    camera = stream_camera()
    controller = cb.BufferController(camera)
    bridge = Bridge(camera.driver, "Bridge")
    bridge.add_accessory(camera)
    camera.driver.add_accessory(bridge)
    _, answer = await _write(controller, controller._csr_char, item(1, b"n" * 32))
    assert answer is not None
    request = x509.load_der_x509_csr(dict(hksv3.decode_items(answer))[1])
    expected = str(STREAM_SENSOR.sensor_uuid).upper()
    assert request.subject.rfc4514_string() == f"CN={expected}"


@pytest.mark.parametrize("data", [b"", item(2, b"n"), b"\x01\x20short", "%%%"])
async def test_malformed_certificate_request(
    controller: cb.BufferController, data: bytes | str
) -> None:
    status, answer = await _write(controller, controller._csr_char, data)
    assert (status, answer) == (INVALID, None)
    assert controller._provisioned.client_key is None


async def test_certificate_request_signs_a_nonce_only(
    controller: cb.BufferController, hub: Hub
) -> None:
    """Verify the client key signs nothing that could be another message."""
    await hub.provision(controller)
    handshake = b" " * 64 + b"TLS 1.3, client CertificateVerify\x00" + bytes(32)
    with patch.object(cb, "_sign_nonce", wraps=cb._sign_nonce) as sign:
        for value in (handshake, bytes(31), bytes(33)):
            status, answer = await _write(
                controller, controller._csr_char, item(1, value)
            )
            assert (status, answer) == (INVALID, None)
        sign.assert_not_called()
        await hub.request(controller)
        sign.assert_called_once()


async def test_provisioning(controller: cb.BufferController, hub: Hub) -> None:
    public_key = await hub.request(controller)
    certificate = hub.certificate_value(public_key)
    with patch.object(Characteristic, "notify", autospec=True) as notify:
        status, answer = await _write(
            controller,
            controller._certificate_char,
            certificate,
            timed=True,
            response=False,
        )
        assert (status, answer) == (0, None)
        # Still short of the Camera Key and the publishing point.
        assert await _read(controller, controller._status_char) == NEEDS_UPDATE
        assert controller.credentials is None
        status, _ = await _write(
            controller, controller._key_char, hub.key_value(), timed=True
        )
        assert status == 0
        assert await _read(controller, controller._status_char) == NEEDS_UPDATE
        point = hub.publishing_point_value()
        status, _ = await _write(controller, controller._publishing_point_char, point)
        assert status == 0
        assert await _read(controller, controller._status_char) == UP_TO_DATE
        told = _told(controller, notify)
    # Key ID once, the status once it changed.
    assert told == [controller._key_id_char, controller._status_char]
    assert not controller.needs_update
    # A hub reads back what it wrote.
    assert base64_to_bytes(await _read(controller, controller._certificate_char)) == (
        certificate
    )
    assert base64_to_bytes(
        await _read(controller, controller._publishing_point_char)
    ) == (point)
    assert base64_to_bytes(await _read(controller, controller._key_id_char)) == (
        b"\x01\x08" + hub.key_number.to_bytes(8, "little")
    )
    assert controller.key_number == hub.key_number

    credentials = controller.credentials
    assert credentials is not None
    assert credentials.client_key is controller._provisioned.client_key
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
    controller: cb.BufferController, hub: Hub
) -> None:
    """A hub writes what the camera holds again and again."""
    await hub.provision(controller)
    certificate = base64_to_bytes(controller._certificate_char.value)
    driver: Any = controller.camera.driver
    await _drain()
    saved = driver.async_persist.call_count
    assert saved
    with patch.object(Characteristic, "notify", autospec=True) as notify:
        for char, value in (
            (controller._certificate_char, certificate),
            (controller._key_char, hub.key_value()),
            (controller._publishing_point_char, hub.publishing_point_value()),
        ):
            assert (await _write(controller, char, value))[0] == 0
    notify.assert_not_called()
    assert not controller.needs_update
    # Nor is anything saved again.
    await _drain()
    assert driver.async_persist.call_count == saved


async def test_certificate_without_authority(
    controller: cb.BufferController, hub: Hub
) -> None:
    public_key = await hub.request(controller)
    status, _ = await _write(
        controller, controller._certificate_char, item(1, hub.issue(public_key))
    )
    assert status == 0
    held = controller._provisioned.certificate
    assert held is not None
    assert held.authority is None


async def test_certificate_of_another_authority_is_kept(
    controller: cb.BufferController, hub: Hub, caplog: pytest.LogCaptureFixture
) -> None:
    public_key = await hub.request(controller)
    other = ec.generate_private_key(ec.SECP256R1())
    value = item(1, hub.issue(public_key, key=other)) + item(2, hub.authority)
    status, _ = await _write(controller, controller._certificate_char, value)
    assert status == 0
    assert controller._provisioned.certificate is not None
    assert "not issued by the authority" in caplog.text


async def test_refused_certificates(
    controller: cb.BufferController, hub: Hub, caplog: pytest.LogCaptureFixture
) -> None:
    char = controller._certificate_char
    stranger = ec.generate_private_key(ec.SECP256R1()).public_key()
    # No certificate request was answered yet.
    status, _ = await _write(controller, char, hub.certificate_value(stranger))
    assert status == INVALID
    public_key = await hub.request(controller)
    good = hub.certificate_value(public_key)
    assert (await _write(controller, char, good))[0] == 0
    for bad in (
        hub.certificate_value(stranger),
        item(1, b"no certificate"),
        item(1, hub.issue(public_key)) + item(2, b"no authority"),
        item(2, hub.authority),
        b"\x01\x05abc",
        "%%%",
    ):
        assert (await _write(controller, char, bad))[0] == INVALID
        # The certificate held stays, also for the hub to read.
        assert base64_to_bytes(await _read(controller, char)) == good
    assert caplog.text.count("Refusing a Camera Client Certificate write") == 6
    assert controller.camera.driver.accessory_state(1)[cb.STATE_KEY][
        "certificate"
    ] == to_base64_str(good)


async def test_cleared_certificate(controller: cb.BufferController, hub: Hub) -> None:
    await hub.provision(controller)
    with patch.object(Characteristic, "notify", autospec=True) as notify:
        for _ in range(3):
            status, _ = await _write(controller, controller._certificate_char, b"")
            assert status == 0
        told = _told(controller, notify)
    # The repeated clear of a hub's round is no news.
    assert told == [controller._status_char]
    assert controller.needs_update
    assert controller.credentials is None
    assert await _read(controller, controller._certificate_char) == ""
    stored = controller.camera.driver.accessory_state(1)[cb.STATE_KEY]
    assert "certificate" not in stored
    # The key stays for the next request.
    assert "client_key" in stored


# --- Camera Key and publishing point -----------------------------------------


async def test_camera_key(controller: cb.BufferController, hub: Hub) -> None:
    char = controller._key_char
    assert "pr" not in char.properties["Permissions"]
    for timed in (True, False):
        status, answer = await _write(controller, char, hub.key_value(), timed=timed)
        assert (status, answer) == (0, None)
        # The key is not left in the characteristic.
        assert char.value == ""
    assert controller._provisioned.camera_key == cb.CameraKey(
        hub.camera_key, hub.key_number
    )
    # A new key replaces the one held.
    newer = item(1, bytes(32)) + item(2, b"\x05")
    assert (await _write(controller, char, newer))[0] == 0
    assert controller.key_number == 5
    assert base64_to_bytes(await _read(controller, controller._key_id_char)) == (
        b"\x01\x08\x05" + bytes(7)
    )
    for bad in (
        item(1, hub.camera_key),
        item(1, b"short") + item(2, b"\x07"),
        # One more than the clips can name.
        item(1, hub.camera_key) + item(2, (1 << 48).to_bytes(8, "little")),
        "%%%",
    ):
        assert (await _write(controller, char, bad))[0] == INVALID
        assert char.value == ""
        assert controller.key_number == 5
    assert (await _write(controller, char, b""))[0] == 0
    assert controller.key_number is None
    assert await _read(controller, controller._key_id_char) == ""
    assert "camera_key" not in controller.camera.driver.accessory_state(1)[cb.STATE_KEY]


@pytest.mark.parametrize(
    "name", ["_certificate_char", "_key_char", "_publishing_point_char"]
)
async def test_clear_of_what_is_not_held_saves_nothing(
    controller: cb.BufferController, name: str
) -> None:
    with patch.object(controller, "_save") as save:
        assert (await _write(controller, getattr(controller, name), b""))[0] == 0
    save.assert_not_called()
    assert controller._provisioned == cb._Provisioned()
    assert controller.needs_update


async def test_publishing_point(controller: cb.BufferController, hub: Hub) -> None:
    char = controller._publishing_point_char
    point = hub.publishing_point_value()
    assert (await _write(controller, char, point))[0] == 0
    held = controller._provisioned.publishing_point
    assert held == cb.PublishingPoint(URL, (hub.authority, hub.authority))
    assert [controller.next_session_number() for _ in range(3)] == [1, 2, 3]
    # The same address again keeps the numbers.
    assert (await _write(controller, char, hub.publishing_point_value()))[0] == 0
    assert controller.next_session_number() == 4
    # A new address keeps counting, no number is used twice.
    moved = hub.publishing_point_value(URL.replace(TOKEN, "other"), authorities=0)
    assert (await _write(controller, char, moved))[0] == 0
    assert controller.next_session_number() == 5
    assert base64_to_bytes(await _read(controller, char)) == moved
    assert (await _write(controller, char, b""))[0] == 0
    assert controller._provisioned.publishing_point is None
    assert await _read(controller, char) == ""
    assert controller.next_session_number() == 6


async def test_publishing_point_is_for_admins_only(
    tmp_path: pathlib.Path,
    controller: cb.BufferController,
    hub: Hub,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify only an admin's read finds the address, nothing else shows it."""
    caplog.set_level(logging.DEBUG)
    await hub.provision(controller)
    secret = to_base64_str(hub.publishing_point_value())

    async def check(controller: cb.BufferController) -> None:
        char = controller._publishing_point_char
        driver = controller.camera.driver
        # The first read must not leave its answer behind for the others.
        assert await _read(controller, char) == secret
        assert await _read(controller, char) == secret
        assert char.value == ""
        assert secret not in json.dumps(controller.camera.to_HAP())
        assert secret not in json.dumps(driver.get_accessories())
        assert secret not in json.dumps(await driver.async_get_accessories())
        await _drain()
        assert char.value == ""

    await check(controller)
    # A hub repeats its write.
    value = hub.publishing_point_value()
    assert (await _write(controller, controller._publishing_point_char, value))[0] == 0
    await check(controller)
    restored = _restart(tmp_path, controller.camera.driver)
    await check(restored)
    restored.close()
    assert "Get accessories response" in caplog.text
    assert secret not in caplog.text


async def test_refused_publishing_points(
    controller: cb.BufferController, hub: Hub, caplog: pytest.LogCaptureFixture
) -> None:
    char = controller._publishing_point_char
    good = hub.publishing_point_value()
    assert (await _write(controller, char, good))[0] == 0
    for bad in (
        hub.publishing_point_value(URL.replace("https", "http")),
        hub.publishing_point_value(URL.replace("//", "//user:secret@")),
        hub.publishing_point_value(URL + "#fragment"),
        hub.publishing_point_value(URL.replace(".example", ".example:65536")),
        item(1, URL.encode()) + item(2, item(1, b"no authority")),
        item(2, item(1, hub.authority)),
        "%%%",
    ):
        assert (await _write(controller, char, bad))[0] == INVALID
        assert base64_to_bytes(await _read(controller, char)) == good
    assert caplog.text.count("Refusing a Camera Recording Publishing Point") == 6
    assert TOKEN not in caplog.text
    assert "secret" not in caplog.text
    assert controller._provisioned.publishing_point == cb.PublishingPoint(
        URL, (hub.authority, hub.authority)
    )


# --- Renewal -----------------------------------------------------------------


@pytest.mark.parametrize("value", [0, False, None, [], {}])
async def test_value_that_is_no_text_clears_nothing(
    controller: cb.BufferController, hub: Hub, value: Any
) -> None:
    """Verify only the empty value clears what the hub provisioned."""
    await hub.provision(controller)
    held = controller.credentials
    for char in (
        controller._certificate_char,
        controller._key_char,
        controller._publishing_point_char,
    ):
        with pytest.raises(HapStatusError) as refused:
            await controller._write(char, value)
        assert refused.value.status == HAP_SERVER_STATUS.INVALID_VALUE_IN_REQUEST
    assert controller.credentials == held is not None


async def test_certificate_in_its_last_week(
    controller: cb.BufferController, hub: Hub
) -> None:
    await hub.provision(controller, days=6.5)
    assert controller.needs_update
    assert await _read(controller, controller._status_char) == NEEDS_UPDATE
    # The set is complete, the camera uploads until the hub renews it.
    assert controller.credentials is not None
    assert controller._renewal_timer is None


async def test_needs_update_is_raised_in_time(
    controller: cb.BufferController, hub: Hub
) -> None:
    await hub.provision(controller, days=8)
    assert not controller.needs_update
    timer = controller._renewal_timer
    assert timer is not None
    loop = asyncio.get_running_loop()
    # A day ahead, in steps of at most six hours.
    assert 0 < timer.when() - loop.time() <= 6 * 3600
    with (
        patch.object(cb, "_RENEWAL_WINDOW", dt.timedelta(days=9)),
        patch.object(Characteristic, "notify", autospec=True) as notify,
    ):
        controller.check_certificate()
        controller.check_certificate()
        assert [call.args[0] for call in notify.call_args_list] == [
            controller._status_char
        ]
        assert controller._status_char.value == NEEDS_UPDATE
        assert controller._renewal_timer is None
    assert timer.cancelled()


async def test_renewal_check_is_soon_when_due(
    controller: cb.BufferController, hub: Hub
) -> None:
    await hub.provision(controller, days=7.001)
    timer = controller._renewal_timer
    assert timer is not None
    assert timer.when() - asyncio.get_running_loop().time() < 120


@pytest.mark.parametrize("renewed", ["certificate", "publishing point"])
async def test_refused_credentials_raise_needs_update(
    controller: cb.BufferController, hub: Hub, renewed: str
) -> None:
    """Verify a hub is asked for new credentials once, until it writes them."""
    await hub.provision(controller)
    refused = controller.credentials
    assert refused is not None
    with patch.object(Characteristic, "notify", autospec=True) as notify:
        controller.credentials_refused(refused)
        controller.credentials_refused(refused)
        assert _told(controller, notify) == [controller._status_char]
    assert controller.needs_update
    assert await _read(controller, controller._status_char) == NEEDS_UPDATE
    assert controller._renewal_timer is None
    # Not certain, so the next clip is tried all the same.
    assert controller.credentials == refused
    # What a hub writes again on a new connection is not new.
    assert refused.publishing_point == URL
    status, _ = await _write(
        controller, controller._publishing_point_char, hub.publishing_point_value()
    )
    assert status == 0
    assert controller.needs_update
    if renewed == "certificate":
        public_key = await hub.request(controller)
        value = hub.certificate_value(public_key)
        await _write(controller, controller._certificate_char, value)
    else:
        value = hub.publishing_point_value(URL + "new/")
        await _write(controller, controller._publishing_point_char, value)
    assert not controller.needs_update
    assert controller._renewal_timer is not None
    # The answer to a clip that began before does not count anymore.
    controller.credentials_refused(refused)
    assert not controller.needs_update


async def test_new_camera_key_leaves_credentials_refused(
    controller: cb.BufferController, hub: Hub
) -> None:
    """Verify a 401 counts if only the Camera Key changed during the clip."""
    await hub.provision(controller)
    refused = controller.credentials
    assert refused is not None
    hub.camera_key, hub.key_number = os.urandom(32), hub.key_number + 1
    status, _ = await _write(controller, controller._key_char, hub.key_value())
    assert status == 0
    assert controller.credentials != refused
    controller.credentials_refused(refused)
    assert controller.needs_update


async def test_stop_ends_the_renewal_check(
    controller: cb.BufferController, hub: Hub
) -> None:
    await hub.provision(controller)
    timer = controller._renewal_timer
    assert timer is not None
    await controller.camera.stop()
    assert timer.cancelled()
    controller.check_certificate()
    assert controller._renewal_timer is None


async def test_restart_checks_the_certificate_again(
    driver: AccessoryDriver, hub: Hub
) -> None:
    """Verify it also does for a camera that does not record over HDS."""
    options = _options()
    del options["recording"]
    camera = Camera(options, driver, "Cam")
    controller = cb.BufferController(camera)
    driver.add_accessory(camera)
    await hub.provision(controller)
    await camera.stop_recording_transport()
    assert controller.closed
    assert controller._renewal_timer is None
    await camera.start_recording_transport()
    assert not controller.closed
    assert controller._renewal_timer is not None
    await camera.stop()


# --- Verdicts and upload commands --------------------------------------------


def _activity_value(verdict: int = 1) -> bytes:
    return (
        item(1, NTP.to_bytes(8, "little"))
        + item(2, (4000).to_bytes(4, "little"))
        + item(3, bytes((verdict,)))
    )


async def test_verdict(controller: cb.BufferController, delegate: AsyncMock) -> None:
    char = controller._activity_char
    status, answer = await _write(controller, char, _activity_value(), response=False)
    assert (status, answer) == (0, None)
    delegate.handle_activity.assert_awaited_once_with(
        cb.BufferActivity(NTP, 4000, cb.BufferActivityType.SHOULD_RECORD)
    )
    assert char.value == ""
    for bad in (item(1, b"\x01"), b"\x01", "%%%"):
        assert (await _write(controller, char, bad))[0] == INVALID
    assert delegate.handle_activity.await_count == 1


async def test_failed_verdict_hook_does_not_fail_the_write(
    controller: cb.BufferController,
    delegate: AsyncMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    delegate.handle_activity.side_effect = OSError("disk full")
    status, _ = await _write(controller, controller._activity_char, _activity_value(2))
    assert status == 0
    assert "The buffer delegate failed a verdict" in caplog.text


async def test_verdict_without_delegate(driver: AccessoryDriver) -> None:
    controller = _build(driver)[1]
    status, _ = await _write(controller, controller._activity_char, _activity_value())
    assert status == 0


async def test_upload(
    controller: cb.BufferController, delegate: AsyncMock, hub: Hub
) -> None:
    await hub.provision(controller)
    char = controller._upload_char
    first, second = os.urandom(16), os.urandom(8)

    status, answer = await _write(controller, char, _upload_value(first, 1))
    assert (status, _clip_id(answer)) == (0, 1)
    (upload,) = delegate.handle_upload_start.await_args.args
    assert isinstance(upload, cb.BufferUpload)
    assert (upload.session_id, upload.number, upload.start) == (first, 1, NTP)
    assert (upload.stop, upload.stop_action) == (None, None)
    assert upload.credentials.camera_key == hub.camera_key
    assert hub.camera_key.hex() not in repr(upload)
    assert TOKEN not in repr(upload)

    # A repeated Start is the same clip.
    status, answer = await _write(controller, char, _upload_value(first, 1))
    assert (status, _clip_id(answer)) == (0, 1)
    assert delegate.handle_upload_start.await_count == 1
    # Another session is the next clip.
    status, answer = await _write(controller, char, _upload_value(second, 1, NTP + 9))
    assert (status, _clip_id(answer)) == (0, 2)
    assert delegate.handle_upload_start.await_count == 2

    stop = (NTP + 20).to_bytes(8, "little")
    stop_value = _upload_value(first, 3, None, t4=stop, t5=b"\x02")
    status, answer = await _write(controller, char, stop_value)
    assert (status, _clip_id(answer)) == (0, 1)
    delegate.handle_upload_stop.assert_awaited_once_with(upload)
    assert upload.stop == NTP + 20
    assert upload.stop_action is cb.BufferStopAction.FINALIZE
    # A repeated Stop is answered and changes nothing.
    status, answer = await _write(controller, char, stop_value)
    assert (status, _clip_id(answer)) == (0, 1)
    assert delegate.handle_upload_stop.await_count == 1
    # A Stop of a clip the camera does not know.
    status, answer = await _write(controller, char, _upload_value(os.urandom(8), 3))
    assert (status, _clip_id(answer)) == (0, 0)
    assert delegate.handle_upload_stop.await_count == 1
    # What is stored is ahead of the numbers used.
    assert controller.camera.driver.accessory_state(1)[cb.STATE_KEY]["next_session"] > 2


async def test_clip_outlives_a_new_publishing_point(
    controller: cb.BufferController, delegate: AsyncMock, hub: Hub
) -> None:
    """A hub can provision again in the middle of an event."""
    await hub.provision(controller)
    session = os.urandom(8)
    char = controller._upload_char
    await _write(controller, char, _upload_value(session, 1))
    moved = hub.publishing_point_value(URL.replace(TOKEN, "other"))
    assert (await _write(controller, controller._publishing_point_char, moved))[0] == 0
    status, answer = await _write(controller, char, _upload_value(session, 3))
    assert (status, _clip_id(answer)) == (0, 1)
    (upload,) = delegate.handle_upload_stop.await_args.args
    assert upload.credentials.publishing_point == URL
    # The next clip goes to the new address under the next number.
    answer = (await _write(controller, char, _upload_value(os.urandom(8), 1)))[1]
    assert _clip_id(answer) == 2
    (upload,) = delegate.handle_upload_start.await_args.args
    assert upload.credentials.publishing_point == URL.replace(TOKEN, "other")


async def test_upload_started_and_stopped_at_once(
    controller: cb.BufferController, delegate: AsyncMock, hub: Hub
) -> None:
    await hub.provision(controller)
    session = os.urandom(8)
    value = _upload_value(session, 2, t4=(NTP + 4).to_bytes(8, "little"), t5=b"\x02")
    status, answer = await _write(controller, controller._upload_char, value)
    assert (status, _clip_id(answer)) == (0, 1)
    (upload,) = delegate.handle_upload_start.await_args.args
    assert (upload.start, upload.stop) == (NTP, NTP + 4)
    assert upload.stop_action is cb.BufferStopAction.FINALIZE
    delegate.handle_upload_stop.assert_not_awaited()


async def test_repeated_stop_without_time_changes_nothing(
    controller: cb.BufferController, delegate: AsyncMock, hub: Hub
) -> None:
    """Verify a Stop that names no time and no action stops the clip once."""
    await hub.provision(controller)
    session = os.urandom(8)
    assert await _command(controller, _upload_value(session, 1)) == 1
    for _ in range(3):
        assert await _command(controller, _upload_value(session, 3, None)) == 1
    (upload,) = delegate.handle_upload_stop.await_args.args
    assert delegate.handle_upload_stop.await_count == 1
    assert (upload.stop, upload.stop_action) == (None, None)
    # Nor does a later Stop with a time move the end.
    assert await _command(controller, _stop_value(session, NTP + 9)) == 1
    assert delegate.handle_upload_stop.await_count == 1
    assert upload.stop is None
    # The clip that carries it on is stopped too: no Start joins it.
    follow = controller.continue_upload(upload, NTP + 5)
    assert await _command(controller, _upload_value(session, 3, None)) == 2
    assert await _command(controller, _upload_value(os.urandom(8), 1, NTP + 5)) == 3
    assert delegate.handle_upload_stop.await_count == 1
    assert follow.continues is upload


async def test_failed_stop_hook_still_answers(
    controller: cb.BufferController,
    delegate: AsyncMock,
    hub: Hub,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await hub.provision(controller)
    session = os.urandom(8)
    char = controller._upload_char
    await _write(controller, char, _upload_value(session, 1))
    delegate.handle_upload_stop.side_effect = OSError("gone")
    status, answer = await _write(controller, char, _upload_value(session, 3))
    assert (status, _clip_id(answer)) == (0, 1)
    assert "The buffer delegate failed a stop" in caplog.text


@pytest.mark.parametrize("data", [b"", item(1, b"s"), _upload_value(b"s", 9), "%%%"])
async def test_malformed_upload_command(
    controller: cb.BufferController, delegate: AsyncMock, hub: Hub, data: bytes | str
) -> None:
    await hub.provision(controller)
    status, answer = await _write(controller, controller._upload_char, data)
    assert (status, answer) == (INVALID, None)
    delegate.handle_upload_start.assert_not_awaited()
    assert controller.next_session_number() == 1


@pytest.mark.parametrize("missing", ["certificate", "camera key", "publishing point"])
async def test_upload_is_refused_until_provisioned(
    controller: cb.BufferController,
    delegate: AsyncMock,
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
    assert (await _write(controller, char, b""))[0] == 0
    for command in (1, 2):
        status, answer = await _write(
            controller, controller._upload_char, _upload_value(os.urandom(8), command)
        )
        assert status == HAP_SERVER_STATUS.RESOURCE_DOES_NOT_EXIST
        assert answer is None
    delegate.handle_upload_start.assert_not_awaited()
    assert "the camera is not provisioned" in caplog.text
    assert controller._status_char.value == NEEDS_UPDATE
    # No session number was used.
    assert controller._provisioned.next_session == 1


async def test_upload_is_refused_without_delegate(
    driver: AccessoryDriver, hub: Hub
) -> None:
    controller = _build(driver)[1]
    await hub.provision(controller)
    status, _ = await _write(
        controller, controller._upload_char, _upload_value(os.urandom(8), 1)
    )
    assert status == HAP_SERVER_STATUS.RESOURCE_DOES_NOT_EXIST
    assert controller._provisioned.next_session == 1


# --- Clips the camera cuts itself ---------------------------------------------

SECOND = 1 << 32
CUT = NTP + 300 * SECOND


def _stop_value(session_id: bytes, stop: int) -> bytes:
    return _upload_value(session_id, 3, None, t4=stop.to_bytes(8, "little"), t5=b"\x02")


async def _command(controller: cb.BufferController, value: bytes) -> int:
    """Write an upload command, return the Clip ID of the answer."""
    status, answer = await _write(controller, controller._upload_char, value)
    assert status == 0
    return _clip_id(answer)


async def _cut_clip(
    controller: cb.BufferController, delegate: AsyncMock, hub: Hub, session_id: bytes
) -> tuple[cb.BufferUpload, cb.BufferUpload]:
    """A clip a hub started and the clip the camera carries it on in."""
    await hub.provision(controller)
    assert await _command(controller, _upload_value(session_id, 1)) == 1
    (first,) = delegate.handle_upload_start.await_args.args
    assert isinstance(first, cb.BufferUpload)
    return first, controller.continue_upload(first, CUT)


@pytest.mark.parametrize("off", [0, SECOND // 8, -SECOND // 8])
async def test_hub_cut_joins_the_clip_the_camera_carried_on(
    controller: cb.BufferController, delegate: AsyncMock, hub: Hub, off: int
) -> None:
    """Verify a hub's Stop and Start at a cut the camera made start no clip."""
    old, new = os.urandom(8), os.urandom(8)
    first, follow = await _cut_clip(controller, delegate, hub, old)
    assert (follow.number, follow.start, follow.continues) == (2, CUT, first)
    assert (follow.session_id, follow.credentials) == (old, first.credentials)
    assert (follow.stop, follow.stop_action) == (None, None)
    assert controller._provisioned.next_session == 3
    # The Stop is for the part before the cut, which is complete.
    assert await _command(controller, _stop_value(old, CUT + off)) == 1
    # The Start is another write, it comes a little later.
    await asyncio.sleep(0.01)
    delegate.handle_upload_stop.assert_not_awaited()
    assert (first.stop, follow.stop) == (None, None)
    # The Start under a new Session ID joins the camera's clip.
    assert await _command(controller, _upload_value(new, 1, CUT + off)) == 2
    assert await _command(controller, _upload_value(new, 1, CUT + off)) == 2
    assert delegate.handle_upload_start.await_count == 1
    # Only the new Session ID stops it, whatever comes late for the old one.
    stop = CUT + 20 * SECOND
    for late in (CUT - 10 * SECOND, CUT, stop):
        assert await _command(controller, _stop_value(old, late)) == 1
    assert await _command(controller, _upload_value(old, 3, None)) == 1
    delegate.handle_upload_stop.assert_not_awaited()
    assert await _command(controller, _stop_value(new, stop)) == 2
    delegate.handle_upload_stop.assert_awaited_once_with(follow)
    assert (follow.stop, follow.stop_action) == (stop, cb.BufferStopAction.FINALIZE)
    assert first.stop is None
    assert controller._provisioned.next_session == 3


@pytest.mark.parametrize("command", [2, 3])
async def test_stop_at_the_cut_without_a_start_ends_the_clip(
    controller: cb.BufferController,
    delegate: AsyncMock,
    hub: Hub,
    monkeypatch: pytest.MonkeyPatch,
    command: int,
) -> None:
    """Verify a clip the hub ended just where the camera cut it does not go on."""
    monkeypatch.setattr(cb, "_JOIN_TIMEOUT", 0.05)
    old = os.urandom(8)
    first, follow = await _cut_clip(controller, delegate, hub, old)
    value = _upload_value(old, command, None, t4=CUT.to_bytes(8, "little"), t5=b"\x02")
    assert await _command(controller, value) == 1
    delegate.handle_upload_stop.assert_not_awaited()
    await _wait_until(lambda: delegate.handle_upload_stop.await_count == 1)
    delegate.handle_upload_stop.assert_awaited_once_with(follow)
    assert (first.stop, follow.stop) == (None, CUT)
    # A Start at the cut is a clip of its own from now on.
    assert await _command(controller, _upload_value(os.urandom(8), 1, CUT)) == 3


@pytest.mark.parametrize("end", ["joined", "ended", "reset", "closed"])
async def test_stop_at_the_cut_waits_for_the_start(
    controller: cb.BufferController,
    delegate: AsyncMock,
    hub: Hub,
    monkeypatch: pytest.MonkeyPatch,
    end: str,
) -> None:
    """Verify the clip is left alone once a Start joined it or it is over."""
    monkeypatch.setattr(cb, "_JOIN_TIMEOUT", 0.05)
    old = os.urandom(8)
    _, follow = await _cut_clip(controller, delegate, hub, old)
    assert await _command(controller, _stop_value(old, CUT)) == 1
    (waiting,) = controller._waiting
    if end == "joined":
        assert await _command(controller, _upload_value(os.urandom(8), 1, CUT)) == 2
    elif end == "ended":
        controller.session_stopped(follow.number)
    elif end == "reset":
        controller.reset()
    else:
        controller.close()
    await asyncio.wait([waiting])
    assert waiting.cancelled() is (end in ("reset", "closed"))
    await _wait_until(lambda: not controller._waiting)
    delegate.handle_upload_stop.assert_not_awaited()
    assert follow.stop is None


async def test_cut_leaves_the_other_clips_alone(
    controller: cb.BufferController, delegate: AsyncMock, hub: Hub
) -> None:
    await hub.provision(controller)
    assert await _command(controller, _upload_value(b"session1", 1)) == 1
    (first,) = delegate.handle_upload_start.await_args.args
    assert await _command(controller, _upload_value(b"session2", 1)) == 2
    (second,) = delegate.handle_upload_start.await_args.args
    follow = controller.continue_upload(first, CUT)
    stop = CUT + SECOND
    assert await _command(controller, _stop_value(b"session2", stop)) == 2
    delegate.handle_upload_stop.assert_awaited_once_with(second)
    assert (second.stop, follow.stop) == (stop, None)


async def test_stop_after_the_cut_ends_the_clip_the_camera_carried_on(
    controller: cb.BufferController, delegate: AsyncMock, hub: Hub
) -> None:
    old, new = os.urandom(8), os.urandom(8)
    first, follow = await _cut_clip(controller, delegate, hub, old)
    stop = CUT + 10 * SECOND
    assert await _command(controller, _stop_value(old, stop)) == 2
    delegate.handle_upload_stop.assert_awaited_once_with(follow)
    assert (first.stop, follow.stop) == (None, stop)
    # A clip with a Stop is not joined: the hub starts another one.
    assert await _command(controller, _upload_value(new, 1, stop)) == 3
    assert delegate.handle_upload_start.await_count == 2
    (third,) = delegate.handle_upload_start.await_args.args
    assert (third.session_id, third.continues) == (new, None)


async def test_cut_takes_over_a_stop_written_before_it(
    controller: cb.BufferController, delegate: AsyncMock, hub: Hub
) -> None:
    """Verify a Stop past the clip's bound ends the clip that carries it on."""
    await hub.provision(controller)
    old, new = os.urandom(8), os.urandom(8)
    stop = CUT + 5 * SECOND
    assert await _command(controller, _upload_value(old, 1)) == 1
    assert await _command(controller, _stop_value(old, stop)) == 1
    (first,) = delegate.handle_upload_stop.await_args.args
    follow = controller.continue_upload(first, CUT)
    assert (follow.stop, follow.stop_action) == (stop, cb.BufferStopAction.FINALIZE)
    assert await _command(controller, _stop_value(old, stop)) == 2
    assert delegate.handle_upload_stop.await_count == 1
    assert await _command(controller, _upload_value(new, 1, stop)) == 3
    assert delegate.handle_upload_start.await_count == 2


async def test_start_before_the_cut_starts_its_own_clip(
    controller: cb.BufferController, delegate: AsyncMock, hub: Hub
) -> None:
    first, follow = await _cut_clip(controller, delegate, hub, os.urandom(8))
    start = CUT - 10 * SECOND
    assert await _command(controller, _upload_value(os.urandom(8), 1, start)) == 3
    assert delegate.handle_upload_start.await_count == 2
    # The camera's clip is still there for the hub's cut.
    assert await _command(controller, _upload_value(os.urandom(8), 1, CUT)) == 2
    assert (first.stop, follow.stop) == (None, None)


@pytest.mark.parametrize("end", ["stopped", "failed", "reset"])
async def test_ended_clip_is_not_joined(
    controller: cb.BufferController, delegate: AsyncMock, hub: Hub, end: str
) -> None:
    _, follow = await _cut_clip(controller, delegate, hub, os.urandom(8))
    if end == "stopped":
        controller.session_stopped(follow.number)
    elif end == "failed":
        controller.session_failed(follow.number, 1)
    else:
        controller.reset()
        await hub.provision(controller)
    number = await _command(controller, _upload_value(os.urandom(8), 1, CUT))
    assert number == 3
    assert delegate.handle_upload_start.await_count == 2


async def test_start_and_stop_joins_and_ends_the_clip(
    controller: cb.BufferController, delegate: AsyncMock, hub: Hub
) -> None:
    """Verify the clip the camera carried on ends if one command does both."""
    old, new = os.urandom(8), os.urandom(8)
    _, follow = await _cut_clip(controller, delegate, hub, old)
    stop = CUT + SECOND
    value = _upload_value(new, 2, CUT, t4=stop.to_bytes(8, "little"), t5=b"\x02")
    assert await _command(controller, _stop_value(old, CUT)) == 1
    for _ in range(2):
        assert await _command(controller, value) == 2
        # The first one does it, the repeated one changes nothing.
        delegate.handle_upload_stop.assert_awaited_once_with(follow)
    assert delegate.handle_upload_start.await_count == 1
    assert (follow.stop, follow.stop_action) == (stop, cb.BufferStopAction.FINALIZE)


async def test_start_and_stop_for_a_clip_that_runs_stops_it(
    controller: cb.BufferController, delegate: AsyncMock, hub: Hub
) -> None:
    await hub.provision(controller)
    session = os.urandom(8)
    assert await _command(controller, _upload_value(session, 1)) == 1
    (upload,) = delegate.handle_upload_start.await_args.args
    stop = NTP + 8 * SECOND
    value = _upload_value(session, 2, NTP, t4=stop.to_bytes(8, "little"), t5=b"\x02")
    for _ in range(2):
        assert await _command(controller, value) == 1
    assert delegate.handle_upload_start.await_count == 1
    delegate.handle_upload_stop.assert_awaited_once_with(upload)
    assert (upload.stop, upload.stop_action) == (stop, cb.BufferStopAction.FINALIZE)


async def test_clip_cut_twice(
    controller: cb.BufferController, delegate: AsyncMock, hub: Hub
) -> None:
    """Verify each Session ID answers for the parts from its own Start on."""
    old, new = os.urandom(8), os.urandom(8)
    first, second = await _cut_clip(controller, delegate, hub, old)
    assert await _command(controller, _upload_value(new, 1, CUT)) == 2
    again = CUT + 300 * SECOND
    third = controller.continue_upload(second, again)
    assert (third.number, third.session_id, third.continues) == (3, old, second)
    # The second hub cut: the Stop is for the part the Start joined.
    assert await _command(controller, _stop_value(new, again)) == 2
    delegate.handle_upload_stop.assert_not_awaited()
    newest = os.urandom(8)
    assert await _command(controller, _upload_value(newest, 1, again)) == 3
    assert delegate.handle_upload_start.await_count == 1
    assert await _command(controller, _stop_value(newest, again + SECOND)) == 3
    delegate.handle_upload_stop.assert_awaited_once_with(third)
    # A Stop for an earlier part is answered that part's Clip ID.
    assert await _command(controller, _stop_value(new, CUT)) == 2
    assert await _command(controller, _stop_value(old, CUT)) == 1
    assert delegate.handle_upload_stop.await_count == 1
    assert (first.stop, second.stop) == (None, None)


async def test_stop_before_the_cut_ends_the_clip_the_camera_carried_on(
    controller: cb.BufferController, delegate: AsyncMock, hub: Hub
) -> None:
    """Verify a late Stop for a time before the cut stops what follows the cut.

    The hub ended the clip there and starts no clip at the cut, so nothing
    else would stop the camera's clip.
    """
    old, new = os.urandom(8), os.urandom(8)
    first, follow = await _cut_clip(controller, delegate, hub, old)
    stop = CUT - 10 * SECOND
    for _ in range(2):
        assert await _command(controller, _stop_value(old, stop)) == 1
    delegate.handle_upload_stop.assert_awaited_once_with(follow)
    assert (follow.stop, follow.stop_action) == (stop, cb.BufferStopAction.FINALIZE)
    assert first.stop is None
    assert follow not in controller._continued
    # No Start joins it, not one at the cut either.
    assert await _command(controller, _upload_value(new, 1, CUT)) == 3
    assert delegate.handle_upload_start.await_count == 2
    (third,) = delegate.handle_upload_start.await_args.args
    assert (third.session_id, third.continues) == (new, None)


async def test_stop_before_an_earlier_cut_ends_the_newest_clip(
    controller: cb.BufferController, delegate: AsyncMock, hub: Hub
) -> None:
    old = os.urandom(8)
    first, second = await _cut_clip(controller, delegate, hub, old)
    third = controller.continue_upload(second, CUT + 300 * SECOND)
    assert await _command(controller, _stop_value(old, CUT - SECOND)) == 1
    delegate.handle_upload_stop.assert_awaited_once_with(third)
    assert (first.stop, second.stop, third.stop) == (None, None, CUT - SECOND)


@pytest.mark.parametrize(
    ("start", "joins"),
    [
        (CUT + cb._CUT_TOLERANCE, True),
        (CUT - cb._CUT_TOLERANCE, True),
        (None, True),
        (CUT + cb._CUT_TOLERANCE + 1, False),
        (CUT + 300 * SECOND, False),
    ],
)
async def test_only_a_start_at_the_cut_joins(
    controller: cb.BufferController,
    delegate: AsyncMock,
    hub: Hub,
    start: int | None,
    joins: bool,
) -> None:
    """Verify a Start for a later time is a clip of its own.

    Joined, it would be answered a clip that holds everything since the cut.
    """
    _, follow = await _cut_clip(controller, delegate, hub, os.urandom(8))
    number = await _command(controller, _upload_value(os.urandom(8), 1, start))
    assert number == (2 if joins else 3)
    assert delegate.handle_upload_start.await_count == (1 if joins else 2)
    # The camera's clip stays open for the hub's cut.
    assert (follow in controller._continued) is not joins


@pytest.mark.parametrize(
    ("failure", "status"),
    [
        (OSError("no room"), HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE),
        (
            HapStatusError(HAP_SERVER_STATUS.RESOURCE_BUSY),
            HAP_SERVER_STATUS.RESOURCE_BUSY,
        ),
    ],
)
async def test_failed_start_hook_refuses_the_upload(
    controller: cb.BufferController,
    delegate: AsyncMock,
    hub: Hub,
    failure: Exception,
    status: int,
) -> None:
    await hub.provision(controller)
    session = os.urandom(8)
    char = controller._upload_char
    delegate.handle_upload_start.side_effect = failure
    assert (await _write(controller, char, _upload_value(session, 1)))[0] == status
    # The number stays used and the session is not known.
    assert controller._provisioned.next_session == 2
    assert _clip_id((await _write(controller, char, _upload_value(session, 3)))[1]) == 0
    delegate.handle_upload_start.side_effect = None
    answer = (await _write(controller, char, _upload_value(session, 1)))[1]
    assert _clip_id(answer) == 2


class GatedStart:
    """A start hook that waits for the test to let it return."""

    def __init__(self, delegate: AsyncMock, failure: Exception | None = None) -> None:
        self.running = asyncio.Event()
        self.gate = asyncio.Event()
        self.failure = failure
        delegate.handle_upload_start.side_effect = self.run

    async def run(self, _upload: cb.BufferUpload) -> None:
        self.running.set()
        await self.gate.wait()
        if self.failure is not None:
            raise self.failure


def _seen_commands(controller: cb.BufferController) -> list[Any]:
    """The upload commands the controller has begun to answer, as they come."""
    seen: list[Any] = []
    handlers: Any = controller._handlers
    answer = handlers[controller._upload_char]

    async def note(value: Any) -> Any:
        seen.append(value)
        return await answer(value)

    handlers[controller._upload_char] = note
    return seen


async def test_slow_start_hook_refuses_the_upload(
    driver: AccessoryDriver, delegate: AsyncMock, hub: Hub
) -> None:
    controller = _build(driver, delegate, hook_timeout=0.01)[1]
    await hub.provision(controller)
    # The hook never returns, so only the timeout ends the write.
    GatedStart(delegate)
    session = os.urandom(8)
    char = controller._upload_char
    status, answer = await _write(controller, char, _upload_value(session, 1))
    assert (status, answer) == (HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE, None)
    assert controller._provisioned.next_session == 2
    assert not controller._uploads
    assert not controller._starting


@pytest.mark.parametrize(
    ("failure", "status"),
    [
        (None, 0),
        (OSError("no room"), HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE),
        (
            HapStatusError(HAP_SERVER_STATUS.RESOURCE_BUSY),
            HAP_SERVER_STATUS.RESOURCE_BUSY,
        ),
    ],
)
async def test_repeated_start_is_answered_like_the_first(
    controller: cb.BufferController,
    delegate: AsyncMock,
    hub: Hub,
    failure: Exception | None,
    status: int,
) -> None:
    """Verify a Start repeated while its clip is being started waits for it.

    Answered at once it would name a Clip ID for a clip that may be refused.
    """
    await hub.provision(controller)
    hook = GatedStart(delegate, failure)
    seen = _seen_commands(controller)
    value = _upload_value(os.urandom(8), 1)
    char = controller._upload_char
    first = asyncio.ensure_future(_write(controller, char, value))
    await hook.running.wait()
    again = asyncio.ensure_future(_write(controller, char, value))
    await _wait_until(lambda: len(seen) == 2)
    assert not again.done()
    hook.gate.set()
    answers = [await first, await again]
    assert [answer[0] for answer in answers] == [status, status]
    if failure is None:
        assert [_clip_id(answer[1]) for answer in answers] == [1, 1]
    else:
        assert not controller._uploads
    assert delegate.handle_upload_start.await_count == 1
    assert not controller._starting
    assert controller._provisioned.next_session == 2


@pytest.mark.parametrize("through_driver", [True, False])
async def test_cancelled_start_leaves_no_clip(
    controller: cb.BufferController,
    delegate: AsyncMock,
    hub: Hub,
    through_driver: bool,
) -> None:
    """Verify a Start whose connection closes while the hook runs is forgotten.

    The hub's next Start for the session must start the clip, not be
    answered the Clip ID of one that never started.
    """
    await hub.provision(controller)
    hook = GatedStart(delegate)
    seen = _seen_commands(controller)
    session = os.urandom(8)
    char = controller._upload_char
    value = _upload_value(session, 1)
    write: Any = (
        _write(controller, char, value)
        if through_driver
        else controller._set_upload(to_base64_str(value))
    )
    first = asyncio.ensure_future(write)
    await hook.running.wait()
    # A Start repeated meanwhile is refused with it.
    again = asyncio.ensure_future(_write(controller, char, value))
    await _wait_until(lambda: len(seen) == 1 + through_driver)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    await _wait_until(lambda: not controller._uploads)
    assert not controller._named
    assert not controller._starting
    status, answer = await again
    assert (status, answer) == (HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE, None)
    # A Stop finds nothing, the next Start is a clip of its own.
    assert await _command(controller, _upload_value(session, 3)) == 0
    hook.gate.set()
    assert await _command(controller, value) == 2
    assert delegate.handle_upload_start.await_count == 2
    assert session in controller._uploads


async def test_start_that_fails_after_a_reset_leaves_the_new_clip(
    controller: cb.BufferController, delegate: AsyncMock, hub: Hub
) -> None:
    """Verify a Start from before the last unpair does not end a later clip."""
    await hub.provision(controller)
    old = GatedStart(delegate, OSError("no room"))
    char = controller._upload_char
    value = _upload_value(os.urandom(8), 1)
    late = asyncio.ensure_future(_write(controller, char, value))
    await old.running.wait()
    controller.reset()
    # The next home uses the same Session ID while the old hook still runs.
    await hub.provision(controller)
    new = GatedStart(delegate)
    seen = _seen_commands(controller)
    first = asyncio.ensure_future(_command(controller, value))
    await new.running.wait()
    old.gate.set()
    assert await late == (HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE, None)
    # A repeated Start still waits for the new hook and names its clip.
    again = asyncio.ensure_future(_command(controller, value))
    await _wait_until(lambda: len(seen) == 2)
    assert not again.done()
    new.gate.set()
    assert await first == await again
    assert delegate.handle_upload_start.await_count == 2


async def test_upload_sessions_are_bounded(
    controller: cb.BufferController, hub: Hub
) -> None:
    await hub.provision(controller)
    sessions = [n.to_bytes(8, "big") for n in range(cb._MAX_UPLOAD_SESSIONS + 2)]
    for session in sessions:
        await _write(controller, controller._upload_char, _upload_value(session, 1))
    assert list(controller._uploads) == sessions[2:]


# --- Events ------------------------------------------------------------------


def _event_command(command: int, **more: int) -> bytes:
    data = item(1, bytes((command,)))
    return data + b"".join(
        item(int(tag[1:]), value.to_bytes(8, "little")) for tag, value in more.items()
    )


async def _events(controller: cb.BufferController, value: bytes) -> list[bytes]:
    status, answer = await _write(controller, controller._event_char, value)
    assert status == 0
    assert answer is not None
    return [event for _, event in hksv3.decode_items(answer)]


async def test_event_queue(controller: cb.BufferController) -> None:
    types = cb.BufferEventType
    with patch.object(Characteristic, "notify", autospec=True) as notify:
        controller.motion_changed(True)
        controller.motion_changed(True)
        controller.session_started(4)
        controller.session_failed(4, 16)
        controller.session_stopped(4)
        controller.motion_changed(False)
        assert [call.args[0] for call in notify.call_args_list] == (
            [controller._sequence_char] * 5
        )
    assert controller.event_sequence_number == 5
    assert await _read(controller, controller._sequence_char) == 5
    expected = [
        cb.BufferEvent(1, types.MOTION, active=True),
        cb.BufferEvent(2, types.SESSION_START, session=4),
        cb.BufferEvent(3, types.SESSION_ERROR, session=4, error=16),
        cb.BufferEvent(4, types.SESSION_STOP, session=4),
        cb.BufferEvent(5, types.MOTION, active=False),
    ]
    assert controller._provisioned.events == expected
    encoded = [event.encode() for event in expected]
    assert await _events(controller, _event_command(1)) == encoded
    assert await _events(controller, _event_command(1, t2=0, t3=10)) == encoded
    assert await _events(controller, _event_command(1, t2=3, t3=2)) == encoded[2:4]
    # Acknowledged events leave the queue.
    assert await _events(controller, _event_command(2, t2=3)) == []
    assert await _events(controller, _event_command(1)) == encoded[3:]
    assert await _events(controller, _event_command(2)) == []
    assert await _events(controller, _event_command(1)) == []
    assert controller.event_sequence_number == 5
    with pytest.raises(ValueError):
        controller.session_failed(4, 256)
    for bad in (b"", _event_command(9), "%%%"):
        status, _ = await _write(controller, controller._event_char, bad)
        assert status == INVALID


async def test_repeated_acknowledgement_saves_nothing(
    controller: cb.BufferController,
) -> None:
    controller.session_started(4)
    controller.session_stopped(4)
    assert await _events(controller, _event_command(2, t2=1)) == []
    held = list(controller._provisioned.events)
    with patch.object(controller, "_save") as save:
        assert await _events(controller, _event_command(2, t2=1)) == []
    save.assert_not_called()
    assert [event.sequence_number for event in held] == [2]
    assert controller._provisioned.events == held


async def test_event_queue_is_bounded(controller: cb.BufferController) -> None:
    for number in range(cb._MAX_EVENTS + 3):
        controller.session_started(number)
    events = controller._provisioned.events
    assert len(events) == cb._MAX_EVENTS
    assert events[0].sequence_number == 4
    await _drain()


async def test_motion_of_the_camera_is_queued(controller: cb.BufferController) -> None:
    camera = controller.camera
    camera.set_motion_detected(True)
    camera.set_motion_detected(True)
    camera.set_motion_detected(False)
    assert [(event.type, event.active) for event in controller._provisioned.events] == [
        (cb.BufferEventType.MOTION, True),
        (cb.BufferEventType.MOTION, False),
    ]


async def test_motion_from_another_thread_is_queued_in_the_loop(
    controller: cb.BufferController,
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
        await _wait_until(lambda: len(threads) == 1)
        await asyncio.to_thread(controller.motion_changed, False)
        await _wait_until(lambda: len(threads) == 2)
    assert threads == [threading.current_thread()] * 2
    assert [event.active for event in controller._provisioned.events] == [True, False]
    assert controller._sequence_char.value == 2


async def test_motion_after_the_loop_closed_is_dropped(
    controller: cb.BufferController, caplog: pytest.LogCaptureFixture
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
    assert not controller._provisioned.events


async def test_motion_alone_writes_no_state_file(
    controller: cb.BufferController, hub: Hub
) -> None:
    """Verify a motion event waits for the next save of the state."""
    await hub.provision(controller)
    camera = controller.camera
    driver: Any = camera.driver
    await _drain()
    saved = driver.async_persist.call_count
    for edge in range(50):
        camera.set_motion_detected(edge % 2 == 0)
        await _drain()
    assert len(controller._provisioned.events) == 50
    assert controller._sequence_char.value == 50
    assert driver.async_persist.call_count == saved
    # The queue is in the stored state for the next save all the same.
    stored = driver.accessory_state(1)[cb.STATE_KEY]
    assert (stored["event_sequence"], len(stored["events"])) == (50, 50)
    controller.session_started(1)
    await _drain()
    assert driver.async_persist.call_count == saved + 1


async def test_no_event_without_a_pairing(
    controller: cb.BufferController, hub: Hub
) -> None:
    """Verify nothing is queued or stored for a camera that is not paired."""
    await hub.provision(controller)
    camera = controller.camera
    driver: Any = camera.driver
    assert await _command(controller, _upload_value(b"session", 1)) == 1
    driver.unpair(ADMIN)
    await _drain()
    assert not driver.state.paired
    driver.async_persist.reset_mock()
    with patch.object(Characteristic, "notify", autospec=True) as notify:
        # What an upload that ends with the pairing reports, and a busy scene.
        controller.session_failed(1, 16)
        controller.session_started(2)
        controller.session_stopped(2)
        camera.set_motion_detected(True)
        controller.motion_changed(False)
        assert controller._sequence_char not in [
            call.args[0] for call in notify.call_args_list
        ]
    await _drain()
    assert controller._provisioned == cb._Provisioned(next_session=2)
    assert controller.event_sequence_number == 0
    assert controller._sequence_char.value == 0
    assert not any(driver.state.accessory_states.values())
    driver.async_persist.assert_not_called()
    # The next home starts with an empty queue.
    await Hub().provision(controller)
    assert await _events(controller, _event_command(1)) == []
    controller.motion_changed(True)
    assert controller.event_sequence_number == 1


# --- Stored state ------------------------------------------------------------


def _restart(tmp_path: pathlib.Path, driver: AccessoryDriver) -> cb.BufferController:
    """Save the state and build the camera again on a new driver."""
    driver.persist()
    return _build(_driver(tmp_path))[1]


async def test_state_survives_a_restart(
    tmp_path: pathlib.Path, controller: cb.BufferController, hub: Hub
) -> None:
    await hub.provision(controller)
    controller.motion_changed(True)
    assert controller.next_session_number() == 1
    before = controller.credentials
    assert before is not None
    driver: Any = controller.camera.driver
    await _drain()
    assert driver.async_persist.call_count >= 1

    with patch.object(Characteristic, "notify", autospec=True) as notify:
        restored = _restart(tmp_path, driver)
        notify.assert_not_called()
    after = restored.credentials
    assert after is not None
    assert after.client_key.private_numbers() == before.client_key.private_numbers()
    assert (after.certificate, after.authority) == (
        before.certificate,
        before.authority,
    )
    assert (after.camera_key, after.key_number) == (hub.camera_key, hub.key_number)
    assert after.publishing_point == URL
    assert after.server_authorities == before.server_authorities
    assert not restored.needs_update
    assert restored._renewal_timer is not None
    for name in (
        "_status_char",
        "_key_id_char",
        "_certificate_char",
        "_publishing_point_char",
        "_sequence_char",
    ):
        assert getattr(restored, name).value == getattr(controller, name).value, name
    assert restored._provisioned.events == controller._provisioned.events
    assert restored._key_char.value == ""
    restored.close()


async def test_session_numbers_are_reserved_ahead(
    controller: cb.BufferController, hub: Hub
) -> None:
    """Verify what is stored is above a number before it is handed out."""
    await hub.provision(controller)
    driver: Any = controller.camera.driver
    stored = driver.accessory_state(1)
    await _drain()
    saved = driver.async_persist.call_count
    for expected in range(1, 101):
        # The mark the last save put down, at the latest half a reserve ago.
        mark = stored[cb.STATE_KEY]["next_session"]
        assert controller.next_session_number() == expected < mark
        assert stored[cb.STATE_KEY]["next_session"] - expected > (
            cb._SESSION_RESERVE // 2
        )
        await _drain()
    # A save when the mark moves, not one for each number.
    assert (
        0 < driver.async_persist.call_count - saved <= 100 // (cb._SESSION_RESERVE // 2)
    )


async def test_camera_that_stops_without_saving_skips_numbers(
    tmp_path: pathlib.Path, controller: cb.BufferController, hub: Hub
) -> None:
    """Verify a number handed out is not handed out again after a crash."""
    await hub.provision(controller)
    driver: Any = controller.camera.driver
    # The save the provisioning scheduled.
    driver.persist()
    used = [controller.next_session_number() for _ in range(3)]
    assert used == [1, 2, 3]
    # No save since: the state file is what a crash leaves.
    driver.async_persist.reset_mock()
    restored = _build(_driver(tmp_path))[1]
    assert restored.credentials is not None
    # The restart reserves again before the first clip.
    await _drain()
    driver.async_persist.assert_called_once()
    mark = restored.camera.driver.accessory_state(1)[cb.STATE_KEY]["next_session"]
    number = restored.next_session_number()
    assert max(used) < number < mark
    restored.close()


async def test_state_is_restored_for_a_camera_built_with_its_aid(
    driver: AccessoryDriver, controller: cb.BufferController, hub: Hub
) -> None:
    await hub.provision(controller)
    camera = Camera(_options(), driver, "Cam", aid=1)
    restored = cb.BufferController(camera)
    assert restored.credentials is not None
    assert not restored.needs_update


async def test_stored_state_is_json(controller: cb.BufferController, hub: Hub) -> None:
    await hub.provision(controller)
    controller.session_failed(1, 16)
    state = controller.camera.driver.state
    buffer = io.StringIO()
    AccessoryEncoder().persist(buffer, state)
    stored = json.loads(buffer.getvalue())["accessory_states"]["1"][cb.STATE_KEY]
    assert sorted(stored) == [
        "camera_key",
        "certificate",
        "client_key",
        "event_sequence",
        "events",
        "next_session",
        "publishing_point",
    ]
    buffer.seek(0)
    loaded = State()
    AccessoryEncoder().load_into(buffer, loaded)
    assert loaded.accessory_states[1][cb.STATE_KEY] == stored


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
            {"events": [[1]], "next_session": "x"},
            {"client_key", "certificate", "camera_key", "publishing_point"},
        ),
        (
            {"next_session": 1 << 70},
            {"client_key", "certificate", "camera_key", "publishing_point"},
        ),
        (
            {"event_sequence": 1 << 64},
            {"client_key", "certificate", "camera_key", "publishing_point"},
        ),
    ],
)
@pytest.mark.usefixtures("time_numbers")
async def test_damaged_state_is_asked_for_again(
    tmp_path: pathlib.Path,
    controller: cb.BufferController,
    hub: Hub,
    damage: dict[str, Any],
    kept: set[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    await hub.provision(controller)
    controller.motion_changed(True)
    before = int(time.time())
    driver = controller.camera.driver
    driver.accessory_state(1)[cb.STATE_KEY].update(damage)
    restored = _restart(tmp_path, driver)
    held = restored._provisioned
    assert {
        name
        for name, value in (
            ("client_key", held.client_key),
            ("certificate", held.certificate),
            ("camera_key", held.camera_key),
            ("publishing_point", held.publishing_point),
        )
        if value is not None
    } == kept
    assert "Ignoring the stored" in caplog.text
    complete = len(kept) == 4
    assert restored.needs_update is not complete
    assert (restored.credentials is not None) is complete
    assert restored._status_char.value == (UP_TO_DATE if complete else NEEDS_UPDATE)
    if "next_session" in damage:
        # The numbers used are lost with it, the time is ahead of them.
        assert "Ignoring the stored session number of aid 1" in caplog.text
        assert before <= restored.next_session_number() <= time.time()
    restored.close()


@pytest.mark.usefixtures("time_numbers")
async def test_restored_backup_skips_the_numbers_used_since(
    tmp_path: pathlib.Path, controller: cb.BufferController, hub: Hub
) -> None:
    """Verify an old state file does not lead to numbers in use."""
    clock = 1_800_000_000
    await hub.provision(controller)
    driver = controller.camera.driver
    driver.persist()
    backup = pathlib.Path(driver.persist_file).read_bytes()
    with patch("pyhap.camera_buffer.time.time", return_value=clock):
        first = _restart(tmp_path, driver)
        used = [first.next_session_number() for _ in range(100)]
        first.close()
    assert used[0] == clock
    pathlib.Path(driver.persist_file).write_bytes(backup)
    # A clip takes longer than a second.
    with patch("pyhap.camera_buffer.time.time", return_value=clock + 200):
        restored = _build(_driver(tmp_path))[1]
        assert restored.next_session_number() > used[-1]
    restored.close()


@pytest.mark.parametrize("clock", [0, 5])
@pytest.mark.usefixtures("time_numbers")
async def test_wrong_clock_keeps_the_stored_number(
    tmp_path: pathlib.Path, controller: cb.BufferController, hub: Hub, clock: int
) -> None:
    """Verify a clock that is not set yet does not lead back."""
    await hub.provision(controller)
    used = [controller.next_session_number() for _ in range(40)]
    with patch("pyhap.camera_buffer.time.time", return_value=clock):
        restored = _restart(tmp_path, controller.camera.driver)
    assert restored.next_session_number() > used[-1]
    restored.close()


async def test_events_after_a_damaged_sequence_number(
    tmp_path: pathlib.Path, controller: cb.BufferController, hub: Hub
) -> None:
    """Verify a sequence number no event can carry does not fail the queries."""
    await hub.provision(controller)
    driver = controller.camera.driver
    driver.accessory_state(1)[cb.STATE_KEY]["event_sequence"] = 1 << 64
    restored = _restart(tmp_path, driver)
    restored.motion_changed(True)
    assert len(await _events(restored, _event_command(1))) == 1
    restored.close()


async def test_start_after_a_failed_clip_begins_another(
    controller: cb.BufferController, delegate: AsyncMock, hub: Hub
) -> None:
    """Verify a failed clip does not answer the Start of its session again."""
    await hub.provision(controller)
    char = controller._upload_char
    value = _upload_value(b"session1", 1)
    first = _clip_id((await _write(controller, char, value))[1])
    controller.session_started(first)
    assert _clip_id((await _write(controller, char, value))[1]) == first
    controller.session_failed(first, 1)
    # A late Stop is still answered with the clip it was for.
    stop = _upload_value(b"session1", 3, None)
    assert _clip_id((await _write(controller, char, stop))[1]) == first
    second = _clip_id((await _write(controller, char, value))[1])
    assert second == first + 1
    assert delegate.handle_upload_start.await_count == 2
    assert _clip_id((await _write(controller, char, value))[1]) == second


async def test_failed_clip_leaves_the_other_clips_alone(
    controller: cb.BufferController, delegate: AsyncMock, hub: Hub
) -> None:
    await hub.provision(controller)
    one, two = _upload_value(b"session1", 1), _upload_value(b"session2", 1)
    assert [await _command(controller, value) for value in (one, two)] == [1, 2]
    controller.session_failed(2, 1)
    # Only the Start for the failed clip begins another one.
    assert [await _command(controller, value) for value in (one, two)] == [1, 3]
    assert delegate.handle_upload_start.await_count == 3


async def test_damaged_stored_events_are_dropped(
    tmp_path: pathlib.Path,
    controller: cb.BufferController,
    hub: Hub,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify a stored event that would not encode fails no query of a hub."""
    await hub.provision(controller)
    driver = controller.camera.driver
    types = cb.BufferEventType
    stored = driver.accessory_state(1)[cb.STATE_KEY]
    stored["event_sequence"] = 9
    stored["events"] = [
        [1, 1, "x", None, None],
        [2, 3, None, True, None],
        [3, 4, 1, None, 999],
        [4, 3, None, "yes", None],
        [5],
        "junk",
        None,
        [6, 2, 7, None, None],
        [1 << 64, 3, None, True, None],
        [7, 700, None, None, None],
        [True, 3, None, True, None],
        [8, 4, -1, None, 16],
        [9, 4, 7, None, 16],
    ]
    restored = _restart(tmp_path, driver)
    assert restored._provisioned.events == [
        cb.BufferEvent(2, types.MOTION, active=True),
        cb.BufferEvent(6, types.SESSION_STOP, session=7),
        cb.BufferEvent(9, types.SESSION_ERROR, session=7, error=16),
    ]
    assert caplog.text.count("Ignoring a stored event of aid 1") == 10
    assert await _events(restored, _event_command(1)) == [
        event.encode() for event in restored._provisioned.events
    ]
    # The credentials and the count of events are not lost with them.
    assert restored.credentials is not None
    restored.session_started(8)
    assert restored.event_sequence_number == 10
    restored.close()


async def test_certificate_of_a_lost_key_is_dropped(
    tmp_path: pathlib.Path, controller: cb.BufferController, hub: Hub
) -> None:
    await hub.provision(controller)
    driver = controller.camera.driver
    other = ec.generate_private_key(ec.SECP256R1())
    driver.accessory_state(1)[cb.STATE_KEY]["client_key"] = other.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    restored = _restart(tmp_path, driver)
    assert restored._provisioned.certificate is None
    assert restored.needs_update
    assert restored._certificate_char.value == ""


@pytest.mark.parametrize("stored", [[], "x", {"events": 5}])
async def test_unusable_stored_state(
    tmp_path: pathlib.Path, driver: AccessoryDriver, stored: Any
) -> None:
    driver.accessory_state(1)[cb.STATE_KEY] = stored
    controller = _restart(tmp_path, driver)
    assert controller.needs_update
    assert controller.next_session_number() >= 1


async def test_nothing_is_stored_without_a_pairing(tmp_path: pathlib.Path) -> None:
    """Verify a camera nobody paired puts nothing into the state file."""
    controller = _build(_driver(tmp_path))[1]
    assert [controller.next_session_number() for _ in range(40)][-1] == 40
    controller.session_started(1)
    assert cb.STATE_KEY not in controller.camera.driver.accessory_state(1)
    assert not controller._provisioned.events


async def test_last_unpair_forgets_everything(
    controller: cb.BufferController, hub: Hub
) -> None:
    camera = controller.camera
    driver = camera.driver
    clients = [uuid.uuid4(), ADMIN]
    _pair(driver, clients[0])
    await hub.provision(controller)
    controller.motion_changed(True)
    await _write(controller, controller._upload_char, _upload_value(b"session", 1))

    driver.unpair(clients[0])
    assert controller.credentials is not None

    with patch.object(Characteristic, "notify", autospec=True) as notify:
        driver.unpair(clients[1])
        assert controller._sequence_char not in [
            call.args[0] for call in notify.call_args_list
        ]
    assert controller.credentials is None
    # The numbers count on: the ones used are the camera's, not the home's.
    assert controller._provisioned == cb._Provisioned(next_session=2)
    assert not controller._uploads
    assert controller.needs_update
    assert controller._status_char.value == NEEDS_UPDATE
    assert controller._renewal_timer is None
    for char in (
        controller._key_id_char,
        controller._certificate_char,
        controller._publishing_point_char,
    ):
        assert char.value == ""
    assert controller._sequence_char.value == 0
    await _drain()
    assert not any(driver.state.accessory_states.values())
    # The next home gets a key of its own.
    former = hub.camera_key
    await Hub().provision(controller)
    credentials = controller.credentials
    assert credentials is not None
    assert credentials.camera_key != former
    assert controller.next_session_number() == 2


async def test_pairings_removed_from_the_state_forget_everything(
    controller: cb.BufferController, hub: Hub
) -> None:
    """Verify an application may remove the pairings itself, like Home Assistant."""
    await hub.provision(controller)
    driver = controller.camera.driver
    assert await _command(controller, _upload_value(b"session", 1)) == 1
    driver.state.remove_paired_client(ADMIN)
    assert controller.credentials is None
    assert controller.needs_update
    assert not controller._uploads
    # The next home provisions the camera, nothing of the old one comes back.
    client = uuid.uuid4()
    _pair(driver, client)
    controller.session_started(1)
    await _drain()
    stored = driver.accessory_state(1)[cb.STATE_KEY]
    assert sorted(stored) == ["event_sequence", "events", "next_session"]
    status, _ = await _write(
        controller, controller._upload_char, _upload_value(b"session2", 1)
    )
    assert status == HAP_SERVER_STATUS.RESOURCE_DOES_NOT_EXIST


@pytest.mark.usefixtures("time_numbers")
async def test_session_numbers_begin_at_the_current_time(
    tmp_path: pathlib.Path, controller: cb.BufferController, hub: Hub
) -> None:
    """Verify a camera that was unpaired or lost its state uses no number again."""
    clock = 1_800_000_000
    with patch("pyhap.camera_buffer.time.time", return_value=clock):
        controller.reset()
        await hub.provision(controller)
        used = [controller.next_session_number() for _ in range(3)]
        assert used == [clock, clock + 1, clock + 2]
        controller.camera.driver.unpair(ADMIN)
        # Within the same second.
        assert controller.next_session_number() == clock + 3
    with patch("pyhap.camera_buffer.time.time", return_value=clock + 60):
        lost = _build(_driver(tmp_path))[1]
        assert lost.next_session_number() == clock + 60
    lost.close()


# --- Secrets -----------------------------------------------------------------


async def test_secrets_stay_out_of_logs_and_messages(
    tmp_path: pathlib.Path,
    controller: cb.BufferController,
    delegate: AsyncMock,
    hub: Hub,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    await hub.provision(controller)
    credentials = controller.credentials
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
    delegate.handle_upload_start.side_effect = OSError("no room")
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
        (controller._upload_char, _upload_value(b"session", 1)),
    ):
        assert (await _write(controller, char, value))[0] != 0
    controller.motion_changed(True)
    await _drain()
    restored = _restart(tmp_path, controller.camera.driver)
    restored.close()
    shown = "\n".join(
        [
            caplog.text,
            repr(credentials),
            repr(controller._provisioned.camera_key),
            repr(controller._provisioned.publishing_point),
            repr(controller._provisioned),
            repr(restored._provisioned),
        ]
    )
    assert "PublishingPoint(host='ingest.example'" in repr(controller._provisioned)
    for secret in secrets:
        assert secret not in shown, secret[:6]
    # The logger of this module said something at all.
    assert any(record.name == cb.logger.name for record in caplog.records)


async def test_camera_before_its_driver_loaded_the_state(
    tmp_path: pathlib.Path, controller: cb.BufferController, hub: Hub
) -> None:
    """A camera built before add_accessory gets its state when it is added."""
    await hub.provision(controller)
    assert [controller.next_session_number() for _ in range(2)] == [1, 2]
    controller.camera.driver.persist()
    stored = controller.camera.driver.accessory_state(1)[cb.STATE_KEY]["next_session"]
    driver = _driver(tmp_path)
    camera = Camera(_options(), driver, "Cam")
    restored = cb.BufferController(camera)
    assert camera.aid is None
    assert restored.needs_update
    assert restored.credentials is None
    # No number before the numbers used are known.
    with pytest.raises(RuntimeError, match="not loaded"):
        restored.next_session_number()
    driver.add_accessory(camera)
    assert not restored.needs_update
    assert restored.credentials is not None
    assert restored.next_session_number() >= stored > 2
    restored.close()


@pytest.mark.parametrize("bridged", [False, True])
async def test_nothing_is_saved_before_the_driver_loaded_the_state(
    tmp_path: pathlib.Path, controller: cb.BufferController, hub: Hub, bridged: bool
) -> None:
    """Verify a camera that reports before it is added keeps the stored state.

    A save ahead of the driver's load would replace the state file, and the
    pairings with it.
    """
    await hub.provision(controller)
    first: Any = controller.camera.driver
    if bridged:
        # The entry a bridged camera with this aid would have.
        first.accessory_state(2)[cb.STATE_KEY] = first.accessory_state(1)[cb.STATE_KEY]
    first.persist()
    path = tmp_path / "accessory.state"
    before = path.read_bytes()
    first.async_persist.reset_mock()

    driver = _driver(tmp_path)
    assert not driver.state.paired
    top: Any
    if bridged:
        top = Bridge(driver, "Bridge")
        camera = Camera(_options(), driver, "Cam")
        restored = cb.BufferController(camera)
        top.add_accessory(camera)
    else:
        top = camera = Camera(_options(), driver, "Cam", aid=1)
        restored = cb.BufferController(camera)
    camera.set_motion_detected(True)
    restored.session_failed(1, 16)
    restored.reset()
    with pytest.raises(HapStatusError) as refused:
        await client_write(
            restored._csr_char, to_base64_str(item(1, bytes(32))), CLIENT
        )
    assert refused.value.status == HAP_SERVER_STATUS.RESOURCE_BUSY
    await _drain()
    first.async_persist.assert_not_called()
    assert not any(driver.state.accessory_states.values())
    assert restored._provisioned == cb._Provisioned()

    driver.add_accessory(top)
    assert path.read_bytes() == before
    assert driver.state.paired
    assert restored.credentials is not None
    assert not restored.needs_update
    restored.close()


def _bridged(
    driver: AccessoryDriver, camera_first: bool
) -> tuple[Camera, cb.BufferController]:
    """A camera on a bridge, added before or after the bridge is on its driver."""
    bridge = Bridge(driver, "Bridge")
    if not camera_first:
        driver.add_accessory(bridge)
    camera = Camera(_options(), driver, "Cam")
    controller = cb.BufferController(camera, AsyncMock(spec=cb.BufferDelegate))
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
    before = controller.credentials
    assert before is not None
    assert [controller.next_session_number() for _ in range(5)] == [1, 2, 3, 4, 5]
    controller.motion_changed(True)
    driver.persist()
    aid = camera.aid
    assert aid == 2
    stored = dict(driver.accessory_state(aid)[cb.STATE_KEY])
    controller.close()

    driver = _driver(tmp_path)
    camera, restored = _bridged(driver, camera_first=False)
    assert camera.aid == aid
    assert driver.accessory_state(aid)[cb.STATE_KEY] == stored
    # A hub reads what is stored, whatever it reads first.
    assert await _read(restored, restored._status_char) == UP_TO_DATE
    assert await _read(restored, restored._sequence_char) == 1
    assert base64_to_bytes(await _read(restored, restored._key_id_char)) == (
        b"\x01\x08" + hub.key_number.to_bytes(8, "little")
    )
    after = restored.credentials
    assert after is not None
    assert after.client_key.private_numbers() == before.client_key.private_numbers()
    assert (after.camera_key, after.publishing_point) == (hub.camera_key, URL)
    assert restored._renewal_timer is not None
    # No number is used again and a save keeps what was stored.
    assert restored.next_session_number() >= 6
    restored.session_started(6)
    kept = driver.accessory_state(aid)[cb.STATE_KEY]
    for name in ("client_key", "certificate", "camera_key", "publishing_point"):
        assert kept[name] == stored[name], name
    assert [event[0] for event in kept["events"]] == [1, 2]
    restored.close()


@pytest.mark.parametrize("first", ["property", "write", "event", "number"])
async def test_late_bridged_camera_loads_before_anything_else(
    tmp_path: pathlib.Path, driver: AccessoryDriver, hub: Hub, first: str
) -> None:
    """Verify whatever comes first finds the stored state of the camera."""
    camera, controller = _bridged(driver, camera_first=True)
    await hub.provision(controller)
    assert controller.next_session_number() == 1
    driver.persist()
    stored = dict(driver.accessory_state(2)[cb.STATE_KEY])
    controller.close()

    driver = _driver(tmp_path)
    camera, restored = _bridged(driver, camera_first=False)
    if first == "property":
        assert not restored.needs_update
    elif first == "write":
        value = _upload_value(b"session", 1)
        status, answer = await _write(restored, restored._upload_char, value)
        assert status == 0
        assert _clip_id(answer) >= stored["next_session"]
    elif first == "event":
        restored.session_started(1)
    else:
        assert restored.next_session_number() >= stored["next_session"]
    assert restored.credentials is not None
    kept = driver.accessory_state(2)[cb.STATE_KEY]
    assert kept["client_key"] == stored["client_key"]
    assert kept["next_session"] >= stored["next_session"]
    restored.close()


def test_event_of_an_unknown_type_has_no_body() -> None:
    assert cb.BufferEvent(1, 9).encode() == b"\x01\x08\x01" + bytes(7) + b"\x02\x01\x09"


def test_certificate_end_of_an_older_cryptography() -> None:
    naive = dt.datetime(2027, 1, 2, 3, 4, 5)  # noqa: DTZ001

    class Certificate:
        not_valid_after = naive

    certificate: Any = Certificate()
    assert cb._not_valid_after(certificate) == naive.replace(tzinfo=dt.UTC)
