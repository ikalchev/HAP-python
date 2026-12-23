"""Clip upload provisioning of a HomeKit Secure Video 17.99 camera.

Developer Preview: HomeKit Secure Video 17.99 is a preview, so this API is
experimental and may change.

A camera that uploads its own clips has three more services. A home hub
provisions the camera through them and then tells it what to upload:

* Camera Client Certificate Management: the hub asks for a certificate
  request, the camera answers it on a key of its own, and the hub writes the
  client certificate the camera uploads with.
* Camera Key Management: the hub writes the Camera Key the clips are sealed
  under.
* Camera Buffer Management: the hub writes the publishing point the clips go
  to, its verdict on each fragment of a recording it pulls (Buffer Activity
  Command) and when a clip starts and stops (Buffer Upload Command).

A :class:`BufferController` adds the three services to a camera, keeps what
the hub provisioned in the accessory's stored state and hands the verdicts
and upload commands to a :class:`BufferDelegate`. Uploading is the
delegate's job, with the :class:`UploadCredentials` each upload comes with.

The field layouts are what home hubs on tvOS 27 were seen to write and to
accept. What a hub does with them follows the HAP-NodeJS write-up of the
protocol (``guides/HKSV3Protocol.md``) and the same observation.
"""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field, replace
import datetime as dt
from enum import IntEnum
import logging
import time
from typing import TYPE_CHECKING, Any, Protocol
import urllib.parse

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.x509.oid import NameOID

from pyhap import hksv3
from pyhap.camera_stream import DEFAULT_HOOK_TIMEOUT, check_hook_timeout
from pyhap.characteristic import ADMIN_ONLY_WRITE, PROP_ADMIN_ONLY_ACCESS
from pyhap.const import HAP_SERVER_STATUS
from pyhap.context import CharReadContext, CharWriteContext
from pyhap.delegates import CharacteristicDelegate
from pyhap.errors import HapStatusError
from pyhap.util import base64_to_bytes, to_base64_str

if TYPE_CHECKING:
    from collections.abc import Awaitable, Iterable

    from pyhap.camera import Camera
    from pyhap.characteristic import Characteristic

__all__ = [
    "BufferActivity",
    "BufferActivityType",
    "BufferController",
    "BufferDelegate",
    "BufferStopAction",
    "BufferUpload",
    "UploadCredentials",
]

logger = logging.getLogger(__name__)

# accessory_state key of what the hub provisioned.
_STATE_KEY = "buffer"
# Bytes of a Camera Key.
_CAMERA_KEY_SIZE = 32
_MAX_KEY_NUMBER = (1 << 48) - 1
# Needs Update is raised this long before the client certificate runs out,
# like HAP-NodeJS does. A hub's certificate is valid for about 60 days.
_RENEWAL_WINDOW = dt.timedelta(days=7)
# Events kept for a hub's Buffer Event Command.
_MAX_EVENTS = 256
# Upload sessions remembered to answer a repeated or late command.
_MAX_UPLOAD_SESSIONS = 64
# A hub adds up the lengths of the fragments itself, so its times are off by
# a rounding error. A time this close to where the camera cut a clip, in
# 64-bit NTP time, counts as the cut: a quarter of a second.
_CUT_TOLERANCE = 1 << 30
# Seconds the Start of a hub's cut may come after its Stop. The HAP-NodeJS
# write-up of the protocol saw it 12 milliseconds later.
_JOIN_TIMEOUT = 5.0
# The stored session number is kept this many numbers ahead of the next one
# handed out, and saved again when half of them are used: what is on disk is
# above every number in use, and a restart carries on from there.
_SESSION_RESERVE = 16
# Anything above is damage: the time in seconds stays far below it.
_MAX_SESSION_NUMBER = (1 << 48) - 1
# Likewise: an event's number has 64 bits, and the count goes on from here.
_MAX_EVENT_SEQUENCE = (1 << 63) - 1
# Characters a common name may have (X.520).
_MAX_COMMON_NAME = 64
# Bytes of the nonce of a certificate request write, as hubs send it. The
# camera signs it with its client key, so nothing longer is taken: a longer
# value could be a message of another protocol that key is used in.
_NONCE_SIZE = 32
# The certificate is checked again at least this often, in seconds.
_RENEWAL_CHECK_INTERVAL = 6 * 3600.0
_UINT64_MAX = (1 << 64) - 1


class BufferActivityType(IntEnum):
    """A hub's verdict on one fragment of a recording."""

    SHOULD_RECORD = 1
    SHOULD_NOT_RECORD = 2


class _BufferUploadCommandType(IntEnum):
    """What a Buffer Upload Command does with a clip."""

    START = 1
    START_AND_STOP = 2
    STOP = 3


class BufferStopAction(IntEnum):
    """The stop action a Buffer Upload Command names for a clip."""

    PAUSE = 1
    FINALIZE = 2


class _BufferEventCommandType(IntEnum):
    """What a Buffer Event Command does with the event queue."""

    QUERY = 1
    ACKNOWLEDGE = 2


class _BufferEventType(IntEnum):
    """The kind of an event of the event queue."""

    SESSION_START = 1
    SESSION_STOP = 2
    MOTION = 3
    SESSION_ERROR = 4


# --- TLV values --------------------------------------------------------------


def _fields(data: bytes) -> dict[int, list[bytes]]:
    fields: dict[int, list[bytes]] = {}
    for tag, value in hksv3.decode_items(data):
        fields.setdefault(tag, []).append(value)
    return fields


def _required(fields: dict[int, list[bytes]], tag: int) -> bytes:
    if tag not in fields:
        raise ValueError(f"Missing TLV type {tag}")
    return fields[tag][0]


def _to_int(data: bytes) -> int:
    if not 0 < len(data) <= 8:
        raise ValueError(f"Invalid integer length {len(data)}")
    return int.from_bytes(data, "little")


def _optional_int(fields: dict[int, list[bytes]], tag: int) -> int | None:
    return _to_int(fields[tag][0]) if tag in fields else None


def _to_enum(enum_type: type[IntEnum], value: int | None) -> Any:
    # Values a newer hub may send are kept as plain ints.
    if value is None:
        return None
    try:
        return enum_type(value)
    except ValueError:
        return value


def _uint64(value: int) -> bytes:
    if not 0 <= value <= _UINT64_MAX:
        raise ValueError("Value does not fit 64 bits")
    return value.to_bytes(8, "little")


def _decode_csr_request(data: bytes) -> bytes:
    """The nonce of a Camera Client CSR write.

    :raises ValueError: Without a nonce, or one that is not 32 bytes long.
    """
    nonce = _required(_fields(data), 1)
    if len(nonce) != _NONCE_SIZE:
        raise ValueError("Invalid nonce size")
    return nonce


def _encode_csr_response(request: bytes, signature: bytes) -> bytes:
    """The answer to a Camera Client CSR write.

    ``request`` is the PKCS #10 certificate request in DER, ``signature``
    the raw signature of the hub's nonce.
    """
    return hksv3.encode_item(1, request) + hksv3.encode_item(2, signature)


@dataclass(frozen=True)
class _ClientCertificate:
    """The value of Camera Client Certificate: DER certificates."""

    certificate: bytes
    authority: bytes | None = None

    def encode(self) -> bytes:
        data = hksv3.encode_item(1, self.certificate)
        if self.authority is not None:
            data += hksv3.encode_item(2, self.authority)
        return data

    @classmethod
    def decode(cls, data: bytes) -> _ClientCertificate:
        fields = _fields(data)
        certificate = _required(fields, 1)
        if not certificate:
            raise ValueError("Empty certificate")
        authority = fields[2][0] if 2 in fields else None
        return cls(certificate, authority or None)


def _encode_certificate_status(needs_update: bool) -> bytes:
    """The value of Camera Client Certificate Status."""
    return hksv3.encode_item(1, bytes((bool(needs_update),)))


@dataclass(frozen=True, repr=False)
class _CameraKey:
    """A Camera Key write: the 32-byte key and its key number.

    The number is no counter, hubs hand out numbers in no order.
    """

    key: bytes
    number: int

    def __repr__(self) -> str:
        return f"CameraKey(number={self.number})"

    @classmethod
    def decode(cls, data: bytes) -> _CameraKey:
        fields = _fields(data)
        key = _required(fields, 1)
        if len(key) != _CAMERA_KEY_SIZE:
            raise ValueError("Invalid Camera Key size")
        number = _to_int(_required(fields, 2))
        if number > _MAX_KEY_NUMBER:
            # The clips name their key in 48 bits.
            raise ValueError("Invalid Camera Key number")
        return cls(key, number)


def _encode_key_id(number: int) -> bytes:
    """The value of Camera Key ID."""
    return hksv3.encode_item(1, _uint64(number))


@dataclass(frozen=True, repr=False)
class _PublishingPoint:
    """The value of Camera Recording Publishing Point.

    ``url`` is the HTTPS address the clips are uploaded below, without
    user information and without a fragment. Its path names the camera's
    place at the service, so it is kept out of the ``repr``.
    ``server_authorities`` are the DER certificates the service's
    certificate must chain to.
    """

    url: str
    server_authorities: tuple[bytes, ...] = ()

    def __repr__(self) -> str:
        return (
            f"PublishingPoint(host={self.host!r}, "
            f"server_authorities={len(self.server_authorities)})"
        )

    @property
    def host(self) -> str | None:
        """The host of the address."""
        return urllib.parse.urlsplit(self.url).hostname

    @classmethod
    def decode(cls, data: bytes) -> _PublishingPoint:
        fields = _fields(data)
        url = _https_url(_required(fields, 1))
        authorities = tuple(_required(_fields(item), 1) for item in fields.get(2, ()))
        return cls(url, authorities)


def _https_url(data: bytes) -> str:
    try:
        url = data.decode()
        parts = urllib.parse.urlsplit(url)
        # What the upload takes, see pyhap.media._ingest: an address it
        # refuses must not look provisioned. Reading the port checks it.
        if (
            parts.scheme == "https"
            and parts.hostname
            and parts.username is None
            and parts.password is None
            and not parts.fragment
            and (parts.port is None or parts.port >= 0)
        ):
            return url
    except ValueError:
        pass
    # Never the address itself, its path is a secret.
    raise ValueError("Publishing point is no HTTPS address") from None


@dataclass(frozen=True)
class BufferActivity:
    """A Buffer Activity Command: the hub's verdict on one fragment.

    ``start`` is the 64-bit NTP timestamp the fragment begins at, counted
    from the time the recording's first fragment states: seconds since 1900
    in the upper 32 bits, the fraction in the lower. ``duration`` is the
    fragment's, in milliseconds.
    """

    start: int
    duration: int
    activity: BufferActivityType | int

    @property
    def should_record(self) -> bool:
        """Whether the hub wants the fragment kept."""
        return self.activity == BufferActivityType.SHOULD_RECORD

    @classmethod
    def _decode(cls, data: bytes) -> BufferActivity:
        fields = _fields(data)
        return cls(
            _to_int(_required(fields, 1)),
            _to_int(_required(fields, 2)),
            _to_enum(BufferActivityType, _to_int(_required(fields, 3))),
        )


@dataclass(frozen=True)
class _BufferUploadCommand:
    """A Buffer Upload Command of the hub.

    ``session_id`` is the hub's name for the clip. ``start`` and ``stop``
    are 64-bit NTP timestamps like those of :class:`BufferActivity`.
    """

    session_id: bytes
    command: _BufferUploadCommandType | int
    start: int | None = None
    stop: int | None = None
    stop_action: BufferStopAction | int | None = None

    @classmethod
    def decode(cls, data: bytes) -> _BufferUploadCommand:
        fields = _fields(data)
        session_id = _required(fields, 1)
        if not session_id:
            raise ValueError("Empty session ID")
        return cls(
            session_id,
            _to_enum(_BufferUploadCommandType, _to_int(_required(fields, 2))),
            _optional_int(fields, 3),
            _optional_int(fields, 4),
            _to_enum(BufferStopAction, _optional_int(fields, 5)),
        )


def _encode_clip_id(clip_id: int) -> bytes:
    """The answer to a Buffer Upload Command."""
    return hksv3.encode_item(1, _uint64(clip_id))


@dataclass(frozen=True)
class _BufferEventCommand:
    """A Buffer Event Command: query the event queue or acknowledge events."""

    command: _BufferEventCommandType | int
    sequence_number: int | None = None
    limit: int | None = None

    @classmethod
    def decode(cls, data: bytes) -> _BufferEventCommand:
        fields = _fields(data)
        return cls(
            _to_enum(_BufferEventCommandType, _to_int(_required(fields, 1))),
            _optional_int(fields, 2),
            _optional_int(fields, 3),
        )


@dataclass(frozen=True)
class _BufferEvent:
    """One event of the queue a hub may read with Buffer Event Command.

    ``session`` is the clip's session number for the session events,
    ``active`` the state for a motion event, ``error`` the code of a
    session error.
    """

    sequence_number: int
    type: _BufferEventType | int
    session: int | None = None
    active: bool | None = None
    error: int | None = None

    def encode(self) -> bytes:
        data = hksv3.encode_item(1, _uint64(self.sequence_number))
        data += hksv3.encode_item(2, bytes((self.type,)))
        if self.type == _BufferEventType.MOTION:
            body = hksv3.encode_item(1, bytes((bool(self.active),)))
            return data + hksv3.encode_item(5, body)
        body = hksv3.encode_item(1, _uint64(self.session or 0))
        if self.type == _BufferEventType.SESSION_START:
            return data + hksv3.encode_item(3, body)
        if self.type == _BufferEventType.SESSION_STOP:
            return data + hksv3.encode_item(4, body)
        if self.type == _BufferEventType.SESSION_ERROR:
            body += hksv3.encode_item(2, bytes((self.error or 0,)))
            return data + hksv3.encode_item(6, body)
        return data


def _stored_event(entry: Any) -> _BufferEvent:
    """The event of an entry of the stored queue.

    :raises Exception: For an entry that is no event or would not encode.
    """
    sequence, kind, session, active, error = entry
    numbers = (sequence, kind, *(n for n in (session, error) if n is not None))
    # A bool is an int, but no number that was stored.
    if any(type(number) is not int for number in numbers) or (
        active is not None and type(active) is not bool
    ):
        raise TypeError("Not a stored event")
    event = _BufferEvent(sequence, kind, session, active, error)
    event.encode()
    return event


def _encode_events(events: Iterable[_BufferEvent]) -> bytes:
    """The answer to a Buffer Event Command."""
    return hksv3.encode_list(1, (event.encode() for event in events))


# --- Certificate request -----------------------------------------------------


def _certificate_request(key: ec.EllipticCurvePrivateKey, common_name: str) -> bytes:
    """A PKCS #10 certificate request in DER: one common name, ECDSA SHA-256.

    A hub does not check what the common name says.
    """
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    request = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(subject)
        .sign(key, hashes.SHA256())
    )
    return request.public_bytes(serialization.Encoding.DER)


def _sign_nonce(key: ec.EllipticCurvePrivateKey, nonce: bytes) -> bytes:
    """Sign the hub's nonce: ECDSA SHA-256 as the raw ``r`` and ``s``, 64 bytes.

    A hub does not take a DER encoded signature.
    """
    r, s = decode_dss_signature(key.sign(nonce, ec.ECDSA(hashes.SHA256())))
    return r.to_bytes(32, "big") + s.to_bytes(32, "big")


def _not_valid_after(certificate: x509.Certificate) -> dt.datetime:
    try:
        return certificate.not_valid_after_utc
    except AttributeError:
        # cryptography before 42 has the naive UTC value only.
        return certificate.not_valid_after.replace(tzinfo=dt.UTC)


def _public_bytes(key: Any) -> bytes:
    return bytes(
        key.public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    )


# --- Uploads -----------------------------------------------------------------


@dataclass(frozen=True, repr=False)
class UploadCredentials:
    """What a clip upload needs, as the hub provisioned it.

    ``client_key``, ``certificate`` and ``authority`` (DER) are the client
    side of the mutual TLS connection to ``publishing_point``, whose
    certificate must chain to one of ``server_authorities`` (DER). The clip
    is sealed under ``camera_key``, named by ``key_number``. All of it but
    the key number is secret and stays out of the ``repr``.
    """

    client_key: ec.EllipticCurvePrivateKey
    certificate: bytes
    authority: bytes | None
    camera_key: bytes
    key_number: int
    publishing_point: str
    server_authorities: tuple[bytes, ...]

    def __repr__(self) -> str:
        host = urllib.parse.urlsplit(self.publishing_point).hostname
        return f"UploadCredentials(key_number={self.key_number}, host={host!r})"


@dataclass(eq=False)
class BufferUpload:
    """One clip a hub told the camera to upload.

    ``session_id`` is the hub's name for the clip, ``number`` the session
    number the camera uploads it under, which is also the Clip ID the hub
    is answered. A session number is used once.
    ``start`` and, once the hub stopped the clip, ``stop`` are 64-bit NTP
    timestamps on the clock of the recording the hub pulled: the clip is
    the run of whole fragments between them. ``credentials`` are the ones
    held when the clip started.

    ``continues`` is set for a clip the camera began itself, see
    :meth:`BufferController.continue_upload`: the clip it carries on. Such a
    clip has the session ID and the credentials of the one it continues.
    """

    session_id: bytes
    number: int
    start: int | None
    credentials: UploadCredentials
    stop: int | None = None
    stop_action: BufferStopAction | int | None = None
    continues: BufferUpload | None = None
    # A Stop can come without a time and without an action.
    _stopped: bool = field(default=False, init=False, repr=False)
    # Its upload failed: a Start for its session begins another clip.
    _failed: bool = field(default=False, init=False, repr=False)
    # The camera ended it itself and carried on: nothing is left to stop.
    _cut: bool = field(default=False, init=False, repr=False)

    @property
    def stopped(self) -> bool:
        """Whether the hub stopped the clip."""
        return self._stopped


class BufferDelegate(Protocol):
    """Acts on a hub's verdicts and upload commands.

    The hooks run in the event loop, each within the controller's
    ``hook_timeout``. A hub writes its commands in the middle of a
    recording, so a hook starts the work and returns.
    """

    async def handle_activity(self, activity: BufferActivity) -> None:
        """The hub judged one fragment of the recording it pulls.

        A failure is logged and does not fail the hub's write.
        """

    async def handle_upload_start(self, upload: BufferUpload) -> None:
        """Start uploading a clip.

        ``upload.stop`` is set already if the hub started and stopped the
        clip in one command. A failure refuses the hub's command, its
        session number is not used again.
        """

    async def handle_upload_stop(self, upload: BufferUpload) -> None:
        """The hub stopped the clip: ``upload.stop`` says where it ends.

        A command can arrive after the recording it is about has ended.
        A failure is logged, the hub is answered the Clip ID regardless.
        """


class _CharDelegate(CharacteristicDelegate):
    """Answers the hub's reads and writes through the controller."""

    def __init__(self, controller: BufferController) -> None:
        self._controller = controller

    async def on_get(self, context: CharReadContext) -> Any:
        controller = self._controller
        char = context.characteristic
        # A camera that joined its bridge since shows what is stored for it.
        controller._sync()
        if char is controller._publishing_point_char and not (
            controller.camera.driver.state.is_admin(context.client_uuid)
        ):
            # The address is a credential. The driver has no admin only
            # reads, and its status for them is not a callback's to answer.
            raise HapStatusError(HAP_SERVER_STATUS.INSUFFICIENT_AUTHORIZATION)
        return self._value(char)

    def _value(self, char: Characteristic) -> Any:
        return char.value

    async def on_set(self, value: Any, context: CharWriteContext) -> Any:
        return await self._controller._write(context.characteristic, value)


class _PublishingPointDelegate(_CharDelegate):
    """Answers admins with the publishing point, which nobody else may see."""

    # Stored on the characteristic it would be in every representation of the
    # accessory, e.g. in ``AccessoryDriver.get_accessories`` and its log.
    store_reads = False

    def _value(self, char: Characteristic) -> Any:
        return self._controller._provisioned.publishing_point_value


def _time_number() -> int:
    """A session number no camera has used yet.

    None uploads a clip a second, so the current time is ahead of the
    numbers used. That also holds for a camera that does not know them: its
    state file is new, damaged or from a backup, or it was unpaired.
    """
    return int(time.time())


@dataclass
class _Provisioned:
    """What the hub handed the camera.

    The key and the values as written stay out of the ``repr``: a traceback
    that shows local variables must not show the publishing point.
    """

    client_key: ec.EllipticCurvePrivateKey | None = field(default=None, repr=False)
    certificate: _ClientCertificate | None = None
    # The value as the hub wrote it, a hub reads back what it wrote.
    certificate_value: str = field(default="", repr=False)
    not_valid_after: dt.datetime | None = None
    camera_key: _CameraKey | None = None
    publishing_point: _PublishingPoint | None = None
    publishing_point_value: str = field(default="", repr=False)
    # The session number of the next clip, from the current time on.
    next_session: int = 0
    # The stored session number: no number from it on was handed out.
    reserved: int = 0
    event_sequence: int = 0
    events: list[_BufferEvent] = field(default_factory=list)
    # The publishing point refused the certificate.
    refused: bool = False

    def __post_init__(self) -> None:
        self.next_session = max(self.next_session, _time_number())
        self.reserved = max(self.reserved, self.next_session)


def _invalid() -> HapStatusError:
    return HapStatusError(HAP_SERVER_STATUS.INVALID_VALUE_IN_REQUEST)


def _decode_value(value: Any) -> bytes:
    """The bytes of a written tlv8 value."""
    try:
        return base64.b64decode(value, validate=True)
    except (TypeError, ValueError):
        raise _invalid() from None


class BufferController:
    """The clip upload services of a camera and what the hub provisioned.

    Adds Camera Buffer Management, Camera Key Management and Camera Client
    Certificate Management to ``camera``, so build it before the camera is
    added to its driver or bridge. One per camera.

    The client key, the certificate, the Camera Key, the publishing point,
    the next session number and the event queue live in the accessory's
    stored state and are gone when the last pairing is removed. The session
    numbers still count on, see :meth:`next_session_number`.

    Camera Client Certificate Status reads Needs Update while any of
    certificate, Camera Key and publishing point is missing, from seven
    days before the certificate runs out and once the publishing point
    refused the credentials, which makes a hub provision the camera again.

    The stored state is loaded once the camera has its aid and its driver
    has loaded the state file, also for a camera that joins a bridge later.
    Until then the controller holds nothing, refuses a hub's write, queues
    no event and saves nothing.

    Only a pairing with admin rights may write the certificate request, the
    client certificate, the Camera Key, the publishing point and the three
    commands (upload, activity, event), and read the publishing point: whoever
    provisions the camera gets its clips. Hubs were seen to write with an
    admin pairing.

    ``delegate`` gets the hub's verdicts and upload commands. Without one,
    and without a complete set of credentials, an upload command is
    refused: a clip is never uploaded unsealed. ``common_name`` is the
    subject of the certificate request, by default the UUID of the camera's
    first sensor or the first 64 characters of its name.

    :raises ValueError: For a ``common_name`` that is empty or longer than
        the 64 characters a certificate request takes.
    """

    def __init__(
        self,
        camera: Camera,
        delegate: BufferDelegate | None = None,
        *,
        common_name: str | None = None,
        hook_timeout: float = DEFAULT_HOOK_TIMEOUT,
    ) -> None:
        check_hook_timeout(hook_timeout)
        if camera._buffer is not None:
            raise ValueError("The camera has a BufferController already")
        self.camera = camera
        self.delegate = delegate
        self._hook_timeout = hook_timeout
        if common_name is None:
            sensors = camera._sensors
            common_name = (
                str(sensors[0].sensor_uuid).upper()
                if sensors
                else str(camera.display_name)[:_MAX_COMMON_NAME]
            )
        self._common_name = str(common_name)
        if not 0 < len(self._common_name) <= _MAX_COMMON_NAME:
            # Here, not at every certificate request of a hub.
            raise ValueError(
                f"common_name must have 1 to {_MAX_COMMON_NAME} characters"
            )
        self._provisioned = _Provisioned()
        # The clip that answers for each Session ID of the hub, the newest
        # one where the camera cut a clip and carried on.
        self._uploads: dict[bytes, BufferUpload] = {}
        # The clip each Session ID began with: its Start made or joined it.
        self._named: dict[bytes, BufferUpload] = {}
        # Clips the camera carried on by itself that no hub session joined.
        self._continued: list[BufferUpload] = []
        # The outcome of each Start whose hook has not returned yet.
        self._starting: dict[bytes, asyncio.Future[None]] = {}
        # Stops at a cut of the camera that wait for the hub's next Start.
        self._waiting: set[asyncio.Task[None]] = set()
        self._motion = False
        # The aid whose stored state is held, None while none is.
        self._loaded_aid: int | None = None
        # The stored state as this controller loaded or saved it last.
        self._last_stored: Any = None
        self._renewal_timer: asyncio.TimerHandle | None = None
        self._closed = False

        buffer = self.buffer_service = camera.add_preload_service(
            "CameraBufferManagement"
        )
        keys = self.key_service = camera.add_preload_service("CameraKeyManagement")
        certificates = self.certificate_service = camera.add_preload_service(
            "CameraClientCertificateManagement"
        )
        self._upload_char = buffer.get_characteristic("BufferUploadCommand")
        self._activity_char = buffer.get_characteristic("BufferActivityCommand")
        self._event_char = buffer.get_characteristic("BufferEventCommand")
        self._sequence_char = buffer.get_characteristic("BufferEventSequenceNumber")
        self._publishing_point_char = buffer.get_characteristic(
            "CameraRecordingPublishingPoint"
        )
        self._key_char = keys.get_characteristic("CameraKey")
        self._key_id_char = keys.get_characteristic("CameraKeyID")
        self._csr_char = certificates.get_characteristic("CameraClientCSR")
        self._certificate_char = certificates.get_characteristic(
            "CameraClientCertificate"
        )
        self._status_char = certificates.get_characteristic(
            "CameraClientCertificateStatus"
        )
        char_delegate = _CharDelegate(self)
        self._handlers = {
            self._upload_char: self._set_upload,
            self._activity_char: self._set_activity,
            self._event_char: self._set_event_command,
            self._publishing_point_char: self._set_publishing_point,
            self._key_char: self._set_camera_key,
            self._csr_char: self._set_csr,
            self._certificate_char: self._set_certificate,
        }
        for char in (
            *self._handlers,
            self._sequence_char,
            self._key_id_char,
            self._status_char,
        ):
            char.delegate = char_delegate
        self._publishing_point_char.delegate = _PublishingPointDelegate(self)
        # Whoever provisions the camera gets its clips, so only an admin may.
        # The driver refuses the write of anybody else before it is stored.
        for char in (
            self._upload_char,
            self._activity_char,
            self._event_char,
            self._publishing_point_char,
            self._key_char,
            self._csr_char,
            self._certificate_char,
        ):
            char.override_properties({PROP_ADMIN_ONLY_ACCESS: [ADMIN_ONLY_WRITE]})
        camera._buffer = self
        self.restore()

    # --- State ---------------------------------------------------------------

    @property
    def needs_update(self) -> bool:
        """Whether the camera asks the hub for new credentials."""
        self._sync()
        held = self._provisioned
        if (
            held.certificate is None
            or held.camera_key is None
            or held.publishing_point is None
            or held.not_valid_after is None
            or held.refused
        ):
            return True
        now = dt.datetime.now(dt.UTC)
        return now >= held.not_valid_after - _RENEWAL_WINDOW

    @property
    def credentials(self) -> UploadCredentials | None:
        """The credentials of the next clip, None until the set is complete."""
        self._sync()
        held = self._provisioned
        if (
            held.client_key is None
            or held.certificate is None
            or held.camera_key is None
            or held.publishing_point is None
        ):
            return None
        return UploadCredentials(
            held.client_key,
            held.certificate.certificate,
            held.certificate.authority,
            held.camera_key.key,
            held.camera_key.number,
            held.publishing_point.url,
            held.publishing_point.server_authorities,
        )

    @property
    def key_number(self) -> int | None:
        """The number of the Camera Key held, if any."""
        self._sync()
        key = self._provisioned.camera_key
        return None if key is None else key.number

    @property
    def event_sequence_number(self) -> int:
        """The sequence number of the newest event."""
        self._sync()
        return self._provisioned.event_sequence

    def restore(self) -> None:
        """Load what the stored state holds, without notifying.

        The camera calls this when its driver loaded the state file.
        """
        self._adopt(self._stored_aid())

    def _adopt(self, aid: int | None) -> None:
        """Hold the stored state of ``aid``, nothing without one."""
        self._loaded_aid = aid
        self._last_stored = (
            None
            if aid is None
            else self.camera.driver.accessory_state(aid).get(_STATE_KEY)
        )
        self._provisioned = self._load(aid)
        self._forget_uploads()
        self._show(notify=False)
        self._arm_renewal_check()
        if self.credentials is not None:
            # Reserve session numbers before a hub commands the first clip.
            self._save()

    def _sync(self) -> int | None:
        """The aid whose stored state is held, loaded first if it is not.

        None while there is no stored state to use, see :meth:`_stored_aid`.
        A camera gets its aid when it joins a bridge. If that bridge is on
        its driver already nobody restores the camera, so whatever reads or
        changes the state comes through here first. A save without it would
        replace the stored credentials and session number by empty ones.
        """
        aid = self._stored_aid()
        if aid is not None and aid != self._loaded_aid:
            self._adopt(aid)
        return aid

    def reset(self) -> None:
        """Forget everything the hub provisioned, without notifying.

        The camera calls this when its last pairing is removed.
        """
        # The next home's clips count on: the numbers are the camera's.
        self._provisioned = _Provisioned(next_session=self._provisioned.next_session)
        self._forget_uploads()
        self._motion = False
        self._loaded_aid = aid = self._stored_aid()
        if aid is not None:
            self.camera.driver.accessory_state(aid).pop(_STATE_KEY, None)
            self.camera._schedule_save("camera")
        self._show(notify=False)
        self._arm_renewal_check()

    def _forget_uploads(self) -> None:
        self._uploads.clear()
        self._named.clear()
        self._continued.clear()
        self._starting.clear()
        self._stop_waiting()

    def _stop_waiting(self) -> None:
        for task in self._waiting:
            task.cancel()

    @property
    def closed(self) -> bool:
        """Whether :meth:`close` was called, and :meth:`open` not since."""
        return self._closed

    def open(self) -> None:
        """Check the certificate again. The camera calls this when it restarts."""
        self._closed = False
        self.check_certificate()

    def close(self) -> None:
        """Stop checking the certificate. The camera calls this when it stops.

        What still changes is saved until another camera with the same aid
        has saved its state, then that one is left alone.
        """
        self._closed = True
        self._stop_waiting()
        if self._renewal_timer is not None:
            self._renewal_timer.cancel()
            self._renewal_timer = None

    def check_certificate(self) -> None:
        """Raise or clear Needs Update, telling the hub if it changed.

        Runs by itself when the certificate enters its last seven days.
        """
        self._sync()
        self._show()
        self._arm_renewal_check()

    def credentials_refused(self, credentials: UploadCredentials) -> None:
        """Raise Needs Update: the publishing point refused ``credentials``.

        It stays raised until a hub writes another certificate or publishing
        point, or until the camera restarts. Until then clips are still tried
        under the credentials held. Does nothing once the hub has replaced
        ``credentials``. A new Camera Key alone does not replace them.

        :param credentials: The credentials of the clip that was refused.
        """
        current = self.credentials
        if current is None or credentials != replace(
            current,
            camera_key=credentials.camera_key,
            key_number=credentials.key_number,
        ):
            return
        held = self._provisioned
        if not held.refused:
            held.refused = True
            logger.warning(
                "The publishing point refused the camera's credentials, "
                "asking the hub for new ones"
            )
            self.check_certificate()

    def next_session_number(self) -> int:
        """Take the next session number.

        Each clip is uploaded under a number of its own. The numbers begin
        at the current Unix time, count up and are never used twice, also
        not across restarts, for a new publishing point or after the camera
        was unpaired: the service takes numbers with gaps (observed), and a
        number used again could hit a clip that is there already.

        The stored number is kept ahead of the numbers handed out and a
        restart carries on from it, so a camera that stops without saving
        skips numbers instead of using one again. A restart also skips to
        the current time: a state file put back from a backup does not know
        the numbers used since.

        :raises RuntimeError: Before the camera is on a driver that has
            loaded its state file: the numbers used are not known yet.
        """
        if self._sync() is None:
            raise RuntimeError("The camera's stored state is not loaded yet")
        held = self._provisioned
        number = held.next_session
        held.next_session = number + 1
        if held.reserved - held.next_session < _SESSION_RESERVE // 2:
            self._save()
        return number

    def continue_upload(self, upload: BufferUpload, start: int) -> BufferUpload:
        """Carry a clip on in a new one, for a camera that cut it itself.

        A camera ends a clip that grows too long and uploads what follows
        as a new clip. This takes the new clip's session number and returns
        its upload, which has the Session ID and the credentials of
        ``upload``. From then on the hub's commands treat the two as one
        run:

        * A Stop for the hub's session whose time lies after ``start`` ends
          the new clip. A Stop the hub wrote before the camera cut the clip
          is the new clip's too.
        * A hub cuts a long recording too: it writes Stop for the running
          clip and Start under a new Session ID at the same instant. A Stop
          at ``start``, a quarter of a second either way, is that cut: it
          changes nothing, the part before is complete. The Start at
          ``start`` then does not begin another clip while the new one has
          no Stop. It joins the new one and is answered its Clip ID, and
          from then on only the Stop for that Session ID ends it. A Start
          without a time joins as well, one for a later time begins a clip
          of its own. If no Start follows within a few seconds, the hub
          ended the clip there, and the new one is stopped.
        * A Stop whose time lies before ``start`` by more than that says
          the clip ended before the camera cut it. It ends the new clip
          too, which no Start joins then.

        Report the end of the new clip with :meth:`session_stopped` or
        :meth:`session_failed`: a clip that has ended is not joined.

        :param upload: The clip that was cut.
        :param start: The 64-bit NTP timestamp the new clip begins at.
        """
        follow = BufferUpload(
            upload.session_id,
            self.next_session_number(),
            start,
            upload.credentials,
            stop=upload.stop,
            stop_action=upload.stop_action,
            continues=upload,
        )
        follow._stopped = upload._stopped
        upload._cut = True
        for session_id, known in self._uploads.items():
            if known is upload:
                self._uploads[session_id] = follow
        if upload in self._continued:
            self._continued.remove(upload)
        self._continued.append(follow)
        del self._continued[:-_MAX_UPLOAD_SESSIONS]
        return follow

    def _join(self, start: int | None) -> BufferUpload | None:
        """The clip the camera carried on that a Start at ``start`` is for."""
        for follow in reversed(self._continued):
            if follow._stopped:
                continue
            # Only the Start of the hub's own cut. One for a later time is
            # another clip: joined, it would get what came since the cut.
            if (
                start is None
                or follow.start is None
                or abs(start - follow.start) <= _CUT_TOLERANCE
            ):
                self._continued.remove(follow)
                # The session it carried on ends with the part before: a
                # Stop that comes late for it must not end the hub's new one.
                assert follow.continues is not None  # noqa: S101
                for session_id, known in self._uploads.items():
                    if known is follow:
                        self._uploads[session_id] = follow.continues
                return follow
        return None

    def _ended(self, number: int) -> None:
        """Session ``number`` is over: no Start joins it anymore."""
        self._continued = [u for u in self._continued if u.number != number]

    def _stored_aid(self) -> int | None:
        """The aid the camera's stored state is under, once it can be used.

        None before the camera has its aid, and before its driver has an
        accessory: the driver loads its state file when it is given one. A
        save before that replaces the file with a state that was never
        loaded, pairings included.
        """
        camera = self.camera
        return None if camera.driver.accessory is None else camera.aid

    def _stored(self, aid: int | None) -> dict[str, Any]:
        """The stored state of ``aid`` to read, empty if there is none."""
        if aid is None:
            return {}
        stored = self.camera.driver.accessory_state(aid).get(_STATE_KEY)
        return stored if isinstance(stored, dict) else {}

    def _load(self, aid: int | None) -> _Provisioned:  # noqa: C901
        """The stored state of ``aid``, without whatever of it is damaged."""
        stored = self._stored(aid)
        held = _Provisioned()
        if not stored:
            return held
        # A damaged state file must not fail the accessory. What does not
        # load is asked for again with Needs Update.
        try:
            if pem := stored.get("client_key"):
                key = serialization.load_pem_private_key(pem.encode(), password=None)
                if not isinstance(key, ec.EllipticCurvePrivateKey):
                    raise ValueError("Not an EC key")  # noqa: TRY301
                held.client_key = key
        except Exception:  # noqa: BLE001
            logger.warning("Ignoring the stored client key of aid %s", aid)
        try:
            if (value := stored.get("certificate")) and held.client_key is not None:
                certificate = _ClientCertificate.decode(base64_to_bytes(value))
                held.not_valid_after = _check_certificate(certificate, held.client_key)
                held.certificate = certificate
                held.certificate_value = value
        except Exception:  # noqa: BLE001
            logger.warning("Ignoring the stored client certificate of aid %s", aid)
        try:
            if value := stored.get("camera_key"):
                held.camera_key = _CameraKey.decode(base64_to_bytes(value))
        except Exception:  # noqa: BLE001
            logger.warning("Ignoring the stored Camera Key of aid %s", aid)
        try:
            if value := stored.get("publishing_point"):
                held.publishing_point = _check_publishing_point(base64_to_bytes(value))
                held.publishing_point_value = value
        except Exception:  # noqa: BLE001
            logger.warning("Ignoring the stored publishing point of aid %s", aid)
        try:
            number = int(stored.get("next_session", 1))
            if not 0 < number <= _MAX_SESSION_NUMBER:
                raise ValueError("Not a session number")  # noqa: TRY301
            held.next_session = held.reserved = max(number, held.next_session)
        except Exception:  # noqa: BLE001
            logger.warning("Ignoring the stored session number of aid %s", aid)
        try:
            sequence = int(stored.get("event_sequence", 0))
            if not 0 <= sequence <= _MAX_EVENT_SEQUENCE:
                raise ValueError("Not a sequence number")  # noqa: TRY301
            held.event_sequence = sequence
            entries = list(stored.get("events", ()))[-_MAX_EVENTS:]
        except Exception:  # noqa: BLE001
            entries = []
            logger.warning("Ignoring the stored event queue of aid %s", aid)
        for entry in entries:
            try:
                held.events.append(_stored_event(entry))
            except Exception:  # noqa: BLE001, PERF203
                # Kept, it would fail every query of a hub.
                logger.warning("Ignoring a stored event of aid %s", aid)
        return held

    def _paired(self) -> bool:
        """Whether the camera has a pairing, and so a stored state to keep.

        The stored state is gone with the last pairing. Nothing may put it
        back before the next one: a new home must not get the old one's.
        """
        return self.camera.driver.state.paired

    def _save(self, write: bool = True) -> None:
        """Put the state into the accessory's stored state and save it.

        Without ``write`` the state file is not written for it: the change
        is saved with whatever saves the state next.
        """
        # Never over a stored state that was not loaded.
        if (aid := self._sync()) is None or not self._paired():
            return
        state = self.camera.driver.accessory_state(aid)
        if self._closed and state.get(_STATE_KEY) is not self._last_stored:
            # A new camera uses it by now, the application replaced this one.
            return
        held = self._provisioned
        if write:
            # The mark only moves with a save that puts it on disk.
            held.reserved = max(held.reserved, held.next_session + _SESSION_RESERVE)
        stored: dict[str, Any] = {
            "next_session": held.reserved,
            "event_sequence": held.event_sequence,
            "events": [
                [e.sequence_number, int(e.type), e.session, e.active, e.error]
                for e in held.events
            ],
        }
        if held.client_key is not None:
            stored["client_key"] = held.client_key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ).decode()
        if held.certificate is not None:
            stored["certificate"] = held.certificate_value
        if held.camera_key is not None:
            key = held.camera_key
            stored["camera_key"] = to_base64_str(
                hksv3.encode_item(1, key.key)
                + hksv3.encode_item(2, _uint64(key.number))
            )
        if held.publishing_point is not None:
            stored["publishing_point"] = held.publishing_point_value
        state[_STATE_KEY] = self._last_stored = stored
        if write:
            self.camera._schedule_save("camera")

    def _show(self, notify: bool = True) -> None:
        """Put the state into the readable characteristics.

        Only what changed: a hub repeats its writes, and a notification of
        Needs Update makes it provision the camera again.
        """
        held = self._provisioned
        # Nobody subscribes to it.
        self._certificate_char.value = held.certificate_value
        for char, value in (
            (self._sequence_char, held.event_sequence & 0xFFFFFFFF),
            (
                self._key_id_char,
                ""
                if held.camera_key is None
                else to_base64_str(_encode_key_id(held.camera_key.number)),
            ),
            (
                self._status_char,
                to_base64_str(_encode_certificate_status(self.needs_update)),
            ),
        ):
            if char.value != value:
                char.set_value(value, should_notify=notify)

    def _arm_renewal_check(self) -> None:
        """Check again when the certificate enters its last days."""
        if self._renewal_timer is not None:
            self._renewal_timer.cancel()
            self._renewal_timer = None
        expires = self._provisioned.not_valid_after
        if self._closed or expires is None or self.needs_update:
            return
        due = expires - _RENEWAL_WINDOW - dt.datetime.now(dt.UTC)
        # In steps: the loop's clock stands still while the host sleeps.
        delay = min(max(due.total_seconds(), 0.0) + 1.0, _RENEWAL_CHECK_INTERVAL)
        self._renewal_timer = self.camera.driver.loop.call_later(
            delay, self.check_certificate
        )

    # --- Writes --------------------------------------------------------------

    async def _write(self, char: Characteristic, value: Any) -> Any:
        """Answer a write of one of the services' characteristics."""
        if self._sync() is None:
            # Nothing is taken or answered ahead of the stored state.
            raise HapStatusError(HAP_SERVER_STATUS.RESOURCE_BUSY)
        return await self._handlers[char](value)

    async def _set_csr(self, value: Any) -> str:
        """Answer the certificate request and the nonce's signature."""
        try:
            nonce = _decode_csr_request(_decode_value(value))
        except ValueError:
            logger.warning("Ignoring a malformed Camera Client CSR write")
            raise _invalid() from None
        held = self._provisioned
        key = held.client_key or ec.generate_private_key(ec.SECP256R1())
        request = _certificate_request(key, self._common_name)
        signature = _sign_nonce(key, nonce)
        if held.client_key is None:
            # Kept once it has answered: a failure leaves no key behind.
            held.client_key = key
            self._save()
        return to_base64_str(_encode_csr_response(request, signature))

    async def _set_certificate(self, value: Any) -> None:
        """Keep the client certificate. An empty value clears it."""
        data = _decode_value(value)
        held = self._provisioned
        if not data:
            if held.certificate is not None:
                held.certificate = held.not_valid_after = None
                held.certificate_value = ""
                self._save()
            self.check_certificate()
            return
        if held.certificate is not None and value == held.certificate_value:
            # A hub writes what the camera holds again and again.
            return
        try:
            certificate = _ClientCertificate.decode(data)
            if held.client_key is None:
                raise ValueError("No certificate request was answered")  # noqa: TRY301
            not_valid_after = _check_certificate(certificate, held.client_key)
        except ValueError as err:
            logger.warning("Refusing a Camera Client Certificate write: %s", err)
            raise _invalid() from None
        held.certificate = certificate
        held.certificate_value = value
        held.not_valid_after = not_valid_after
        held.refused = False
        self._save()
        self.check_certificate()

    async def _set_camera_key(self, value: Any) -> None:
        """Keep the Camera Key. An empty value clears it."""
        # Write only: the key must not stay in the characteristic.
        self._key_char.value = ""
        data = _decode_value(value)
        held = self._provisioned
        if not data:
            if held.camera_key is not None:
                held.camera_key = None
                self._save()
        else:
            try:
                key = _CameraKey.decode(data)
            except ValueError:
                # Never the value, it is the key.
                logger.warning("Ignoring a malformed Camera Key write")
                raise _invalid() from None
            if key == held.camera_key:
                return
            held.camera_key = key
            self._save()
        self.check_certificate()

    async def _set_publishing_point(self, value: Any) -> None:
        """Keep the publishing point. An empty value clears it."""
        # Read back through the delegate only.
        self._publishing_point_char.value = ""
        data = _decode_value(value)
        held = self._provisioned
        if not data:
            if held.publishing_point is not None:
                held.publishing_point = None
                held.publishing_point_value = ""
                self._save()
            self.check_certificate()
            return
        if held.publishing_point is not None and value == held.publishing_point_value:
            return
        try:
            publishing_point = _check_publishing_point(data)
        except ValueError as err:
            logger.warning(
                "Refusing a Camera Recording Publishing Point write: %s", err
            )
            raise _invalid() from None
        # Clips that run keep the credentials they started with.
        held.publishing_point = publishing_point
        held.publishing_point_value = value
        held.refused = False
        self._save()
        self.check_certificate()

    async def _set_activity(self, value: Any) -> None:
        """Hand the hub's verdict to the delegate."""
        # Write only, nothing reads the verdict back.
        self._activity_char.value = ""
        try:
            activity = BufferActivity._decode(_decode_value(value))
        except ValueError:
            logger.warning("Ignoring a malformed Buffer Activity Command write")
            raise _invalid() from None
        if self.delegate is None:
            return
        try:
            await self._hook(self.delegate.handle_activity(activity))
        except Exception:
            logger.warning("The buffer delegate failed a verdict", exc_info=True)

    async def _set_upload(self, value: Any) -> str:
        """Start or stop a clip and answer its Clip ID."""
        try:
            command = _BufferUploadCommand.decode(_decode_value(value))
        except ValueError:
            logger.warning("Ignoring a malformed Buffer Upload Command write")
            raise _invalid() from None
        if command.command == _BufferUploadCommandType.STOP:
            return to_base64_str(_encode_clip_id(await self._stop_upload(command)))
        if command.command not in (
            _BufferUploadCommandType.START,
            _BufferUploadCommandType.START_AND_STOP,
        ):
            logger.warning("Ignoring an unknown Buffer Upload Command")
            raise _invalid()
        known = self._uploads.get(command.session_id)
        if known is not None and not known._failed:
            # A repeated Start is the clip that runs already. One that comes
            # while the first is being started is answered like the first.
            if (starting := self._starting.get(command.session_id)) is not None:
                await asyncio.shield(starting)
            number = known.number
            if command.command == _BufferUploadCommandType.START_AND_STOP:
                number = await self._stop_upload(command)
            return to_base64_str(_encode_clip_id(number))
        if (joined := self._join(command.start)) is not None:
            # The hub's own cut of a clip the camera has cut already.
            self._uploads[command.session_id] = joined
            self._named[command.session_id] = joined
            self._trim_uploads()
            if command.command == _BufferUploadCommandType.START_AND_STOP:
                await self._stop(joined, command)
            return to_base64_str(_encode_clip_id(joined.number))
        credentials = self.credentials
        if self.delegate is None or credentials is None:
            if credentials is None:
                logger.warning(
                    "Refusing an upload command, the camera is not provisioned"
                )
            raise HapStatusError(HAP_SERVER_STATUS.RESOURCE_DOES_NOT_EXIST)
        number = self.next_session_number()
        upload = BufferUpload(command.session_id, number, command.start, credentials)
        if command.command == _BufferUploadCommandType.START_AND_STOP:
            upload.stop = command.stop
            upload.stop_action = command.stop_action
            upload._stopped = True
        # Known before the hook runs, a repeated Start must not start it twice.
        self._uploads[command.session_id] = upload
        self._named[command.session_id] = upload
        started: asyncio.Future[None] = self.camera.driver.loop.create_future()
        self._starting[command.session_id] = started
        refusal = HapStatusError(HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE)
        try:
            await self._hook(self.delegate.handle_upload_start(upload))
            started.set_result(None)
        except HapStatusError as err:
            refusal = err
            raise
        except Exception:
            logger.warning("The buffer delegate failed an upload", exc_info=True)
            raise refusal from None
        finally:
            # Also for a write that is cancelled while the hook runs: a
            # clip that did not start must not answer the hub's next Start.
            if self._starting.get(command.session_id) is started:
                del self._starting[command.session_id]
            if not started.done():
                if self._named.get(command.session_id) is upload:
                    del self._uploads[command.session_id]
                    del self._named[command.session_id]
                started.set_exception(refusal)
                # Nobody may be waiting for it.
                started.exception()
        self._trim_uploads()
        return to_base64_str(_encode_clip_id(number))

    def _trim_uploads(self) -> None:
        for session_id in list(self._uploads)[:-_MAX_UPLOAD_SESSIONS]:
            del self._uploads[session_id]
            self._named.pop(session_id, None)

    async def _stop_upload(self, command: _BufferUploadCommand) -> int:
        """Stop a clip and return its Clip ID, 0 for a clip not known."""
        upload = self._uploads.get(command.session_id)
        if upload is None or self.delegate is None:
            return 0
        if command.stop is not None:
            # Where the camera cut the clip, the Stop is for the part its
            # time lies in. A part before the newest one is complete.
            newest = upload
            named = self._named.get(command.session_id)
            while (
                upload is not named
                and upload.continues is not None
                and upload.start is not None
                and command.stop <= upload.start + _CUT_TOLERANCE
            ):
                upload = upload.continues
            if upload is not newest:
                # At the cut it is the hub's own cut, whose Start joins the
                # newest part. Before the cut the clip ended there, and the
                # newest part would carry on with nobody to stop it.
                if (
                    newest.start is not None
                    and command.stop < newest.start - _CUT_TOLERANCE
                ):
                    await self._stop(newest, command)
                else:
                    waiting = self.camera.driver.loop.create_task(
                        self._stop_unless_joined(command)
                    )
                    self._waiting.add(waiting)
                    waiting.add_done_callback(self._waiting.discard)
                return upload.number
        await self._stop(upload, command)
        return upload.number

    async def _stop_unless_joined(self, command: _BufferUploadCommand) -> None:
        """Stop the clip the camera carried on if the hub has let go of it.

        A Stop at the camera's cut is the hub's own cut if its Start follows.
        Without one the recording's event ended just there, and nothing else
        would stop the clip before the recording ends.
        """
        await asyncio.sleep(_JOIN_TIMEOUT)
        upload = self._uploads.get(command.session_id)
        if upload is not None and upload in self._continued:
            await self._stop(upload, command)

    async def _stop(self, upload: BufferUpload, command: _BufferUploadCommand) -> None:
        """Stop ``upload`` as ``command`` says. A repeated Stop changes nothing."""
        if upload._stopped or upload._cut or self.delegate is None:
            return
        upload.stop = command.stop
        upload.stop_action = command.stop_action
        upload._stopped = True
        if upload in self._continued:
            self._continued.remove(upload)
        try:
            await self._hook(self.delegate.handle_upload_stop(upload))
        except Exception:
            logger.warning("The buffer delegate failed a stop", exc_info=True)

    async def _hook(self, hook: Awaitable[None]) -> None:
        async with asyncio.timeout(self._hook_timeout):
            await hook

    # --- Events --------------------------------------------------------------

    def motion_changed(self, active: bool) -> None:
        """Queue a motion event if the motion state changed.

        The camera calls this with what Motion Detected reads. A motion
        event does not write the state file: it is saved with the next
        session event or whatever else saves the state. Like every event
        it is dropped while the camera has no pairing.

        Safe to call from any thread, like ``set_value``: from another
        thread than the one of the driver's loop the event is queued in
        the loop.
        """
        loop = self.camera.driver.loop
        try:
            in_loop = asyncio.get_running_loop() is loop
        except RuntimeError:
            # Nothing runs beside the caller before the loop does.
            in_loop = not loop.is_running()
        if not in_loop:
            try:
                loop.call_soon_threadsafe(self.motion_changed, active)
            except RuntimeError:
                logger.debug("Dropping a motion event, the loop is closed")
            return
        active = bool(active)
        if active != self._motion:
            self._motion = active
            self._push_event(_BufferEventType.MOTION, active=active)

    def session_started(self, number: int) -> None:
        """Queue the event that the upload of session ``number`` started."""
        self._push_event(_BufferEventType.SESSION_START, session=number)

    def session_stopped(self, number: int) -> None:
        """Queue the event that the upload of session ``number`` is complete."""
        self._ended(number)
        self._push_event(_BufferEventType.SESSION_STOP, session=number)

    def session_failed(self, number: int, error: int) -> None:
        """Queue the event that session ``number`` failed with ``error``.

        The hub's clip is over then: a repeated Start begins another one.

        :param error: The code of the event, one byte. The camera's own
            uploads give 1, no hub was seen to read it.
        :raises ValueError: ``error`` does not fit one byte.
        """
        if not 0 <= error <= 255:
            raise ValueError("The error code must fit one byte")
        self._ended(number)
        for upload in self._uploads.values():
            if upload.number == number:
                upload._failed = True
        self._push_event(_BufferEventType.SESSION_ERROR, session=number, error=error)

    def _push_event(
        self,
        kind: _BufferEventType,
        session: int | None = None,
        active: bool | None = None,
        error: int | None = None,
    ) -> None:
        if self._sync() is None or not self._paired():
            # The queue it belongs to is not loaded yet, or gone with the
            # last pairing: the next home must not find the event.
            return
        held = self._provisioned
        held.event_sequence += 1
        held.events.append(
            _BufferEvent(held.event_sequence, kind, session, active, error)
        )
        del held.events[:-_MAX_EVENTS]
        # A busy scene must not write the state file with every motion edge.
        self._save(write=kind != _BufferEventType.MOTION)
        self._sequence_char.set_value(held.event_sequence & 0xFFFFFFFF)

    async def _set_event_command(self, value: Any) -> str:
        """Answer the queued events, or drop the acknowledged ones."""
        try:
            command = _BufferEventCommand.decode(_decode_value(value))
        except ValueError:
            logger.warning("Ignoring a malformed Buffer Event Command write")
            raise _invalid() from None
        held = self._provisioned
        answer: list[_BufferEvent] = []
        if command.command == _BufferEventCommandType.ACKNOWLEDGE:
            acknowledged = command.sequence_number
            if acknowledged is None:
                acknowledged = held.event_sequence
            kept = [e for e in held.events if e.sequence_number > acknowledged]
            if len(kept) != len(held.events):
                held.events = kept
                self._save()
        elif command.command == _BufferEventCommandType.QUERY:
            first = command.sequence_number or 0
            answer = [e for e in held.events if e.sequence_number >= first]
            if command.limit:
                answer = answer[: command.limit]
        else:
            logger.warning("Ignoring an unknown Buffer Event Command")
            raise _invalid()
        return to_base64_str(_encode_events(answer))


def _check_certificate(
    certificate: _ClientCertificate, key: ec.EllipticCurvePrivateKey
) -> dt.datetime:
    """Make sure the certificate is the camera's, return when it runs out.

    :raises ValueError: If it does not decode or is on another key. The
        message never has certificate data.
    """
    try:
        leaf = x509.load_der_x509_certificate(certificate.certificate)
        ours = _public_bytes(leaf.public_key()) == _public_bytes(key.public_key())
    except Exception:  # noqa: BLE001
        raise ValueError("the certificate does not decode") from None
    if not ours:
        raise ValueError("the certificate is not on the camera's key")
    if certificate.authority is not None:
        try:
            authority = x509.load_der_x509_certificate(certificate.authority)
        except Exception:  # noqa: BLE001
            raise ValueError("the issuing authority does not decode") from None
        try:
            leaf.verify_directly_issued_by(authority)
        except (ValueError, TypeError, InvalidSignature):
            # Kept: the service decides whether it takes the chain.
            logger.warning(
                "The client certificate is not issued by the authority it came with"
            )
    return _not_valid_after(leaf)


def _check_publishing_point(data: bytes) -> _PublishingPoint:
    """Decode a publishing point and make sure its authorities decode.

    :raises ValueError: Otherwise. The message never has the address.
    """
    publishing_point = _PublishingPoint.decode(data)
    for authority in publishing_point.server_authorities:
        try:
            x509.load_der_x509_certificate(authority)
        except Exception:  # noqa: BLE001
            raise ValueError("a server authority does not decode") from None
    return publishing_point
