"""A home hub and a camera that uploads its clips, for the tests of both."""

import asyncio
from collections.abc import AsyncIterator
import datetime as dt
import os
import pathlib
from typing import Any
from unittest.mock import Mock, create_autospec, patch
import uuid

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.x509.oid import NameOID
import pytest

from pyhap import hksv3
from pyhap.accessory_driver import AccessoryDriver
from pyhap.camera import Camera
from pyhap.characteristic import Characteristic
from pyhap.const import HAP_SERVER_STATUS
from pyhap.media._clip_upload import controller as cb
from pyhap.media._clip_upload.sessions import BufferUpload
from pyhap.media._clip_upload.uploader import ClipUploader
from pyhap.media.clip_buffer import ClipBuffer
from pyhap.util import base64_to_bytes, to_base64_str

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


def camera_options() -> dict[str, Any]:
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


def make_driver(tmp_path: pathlib.Path) -> AccessoryDriver:
    return AccessoryDriver(
        loop=asyncio.get_running_loop(),
        listen_address="127.0.0.1",
        persist_file=str(tmp_path / "accessory.state"),
    )


def pair(driver: AccessoryDriver, client: uuid.UUID, admin: bool = True) -> None:
    driver.state.add_paired_client(
        str(client).encode(), bytes(32), b"\x01" if admin else b"\x00"
    )


def admin_of(driver: AccessoryDriver) -> uuid.UUID:
    """An admin pairing of the driver, like a hub's. Paired if it has none."""
    state = driver.state
    for client in state.paired_clients:
        if state.is_admin(client):
            return client
    pair(driver, ADMIN)
    return ADMIN


@pytest.fixture(name="driver")
async def driver_fixture(tmp_path: pathlib.Path) -> AsyncIterator[AccessoryDriver]:
    with patch("pyhap.accessory_driver.AccessoryDriver.async_persist"):
        driver = make_driver(tmp_path)
        pair(driver, ADMIN)
        yield driver


def attach(camera: Camera, uploader: Mock | None = None) -> cb.ClipUploadController:
    """The controller the upload option gives a camera, on a mocked uploader."""
    uploader = uploader or create_autospec(ClipUploader, instance=True)
    with patch.object(cb, "ClipUploader", return_value=uploader):
        controller = cb.ClipUploadController(camera, ClipBuffer())
    camera._clip_upload = controller
    return controller


def build_camera(
    driver: AccessoryDriver, uploader: Mock | None = None
) -> tuple[Camera, cb.ClipUploadController]:
    camera = Camera(camera_options(), driver, "Cam")
    controller = attach(camera, uploader)
    driver.add_accessory(camera)
    return camera, controller


@pytest.fixture(name="uploader")
def uploader_fixture() -> Mock:
    uploader: Mock = create_autospec(ClipUploader, instance=True)
    return uploader


@pytest.fixture(name="controller")
def controller_fixture(
    driver: AccessoryDriver, uploader: Mock
) -> cb.ClipUploadController:
    return build_camera(driver, uploader)[1]


def reported_upload(number: int) -> BufferUpload:
    """The upload of a clip as the uploader reports it."""
    credentials: Any = None
    return BufferUpload(b"session", number, None, credentials)


async def drain() -> None:
    # add_job hops through call_soon_threadsafe, then call_soon.
    for _ in range(3):
        await asyncio.sleep(0)


async def write(
    controller: cb.ClipUploadController,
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
    client = client or admin_of(driver)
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


async def read_rep(
    controller: cb.ClipUploadController, char: Characteristic, client: uuid.UUID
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


async def read(controller: cb.ClipUploadController, char: Characteristic) -> Any:
    """Read like a hub, with an admin pairing."""
    rep = await read_rep(controller, char, admin_of(controller.camera.driver))
    assert rep.get("status", 0) == 0
    return rep["value"]


def needs_update(controller: cb.ClipUploadController) -> bool:
    """Whether the camera asks a hub for new credentials."""
    return bool(controller._status_char.value == NEEDS_UPDATE)


def notified(controller: cb.ClipUploadController, notify: Any) -> list[Characteristic]:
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

    async def request(self, controller: cb.ClipUploadController) -> Any:
        """Write a nonce, check the answer, return the request's public key."""
        nonce = os.urandom(32)
        status, answer = await write(controller, controller._csr_char, item(1, nonce))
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
        self, controller: cb.ClipUploadController, days: float = 60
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
            status, _ = await write(
                controller, char, value, timed=timed, response=False
            )
            assert status == 0
        # The save the writes scheduled: a write does not wait for it.
        await drain()


@pytest.fixture(name="hub")
def hub_fixture() -> Hub:
    return Hub()


def upload_value(
    session_id: bytes, command: int, start: int | None = NTP, **more: bytes
) -> bytes:
    data = item(1, session_id) + item(2, bytes((command,)))
    if start is not None:
        data += item(3, start.to_bytes(8, "little"))
    return data + b"".join(item(int(tag[1:]), value) for tag, value in more.items())


def clip_id(answer: bytes | None) -> int:
    assert answer is not None
    ((tag, value),) = hksv3.decode_items(answer)
    assert (tag, len(value)) == (1, 8)
    return int.from_bytes(value, "little")


def stop_value(session_id: bytes, stop: int) -> bytes:
    return upload_value(session_id, 3, None, t4=stop.to_bytes(8, "little"), t5=b"\x02")


async def command_upload(controller: cb.ClipUploadController, value: bytes) -> int:
    """Write an upload command, return the Clip ID of the answer."""
    status, answer = await write(controller, controller._upload_char, value)
    assert status == 0
    return clip_id(answer)


def activity_value(verdict: int = 1) -> bytes:
    return (
        item(1, NTP.to_bytes(8, "little"))
        + item(2, (4000).to_bytes(4, "little"))
        + item(3, bytes((verdict,)))
    )


def restart(tmp_path: pathlib.Path, driver: AccessoryDriver) -> cb.ClipUploadController:
    """Save the state and build the camera again on a new driver."""
    driver.persist()
    return build_camera(make_driver(tmp_path))[1]
