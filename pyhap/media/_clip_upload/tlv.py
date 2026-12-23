"""The TLV values of the clip upload services (internal).

The field layouts are what home hubs on tvOS 27 were seen to write and to
accept.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum
import urllib.parse

from pyhap.hksv3 import (
    _fields,
    _optional_int,
    _required,
    _to_int,
    encode_item,
)

_CAMERA_KEY_SIZE = 32
_MAX_KEY_NUMBER = (1 << 48) - 1
# Bytes of the nonce of a certificate request write, as hubs send it. The
# camera signs it with its client key, so nothing longer is taken: a longer
# value could be a message of another protocol that key is used in.
_NONCE_SIZE = 32


def encode_uint64(value: int) -> bytes:
    """A number as the value of a TLV."""
    return value.to_bytes(8, "little")


def decode_csr_request(data: bytes) -> bytes:
    """The nonce of a Camera Client CSR write."""
    nonce = _required(_fields(data), 1)
    if len(nonce) != _NONCE_SIZE:
        raise ValueError("Invalid nonce size")
    return nonce


def encode_csr_response(request: bytes, signature: bytes) -> bytes:
    """The answer: the certificate request in DER and the nonce's signature."""
    return encode_item(1, request) + encode_item(2, signature)


def decode_certificate(data: bytes) -> tuple[bytes, bytes | None]:
    """The DER certificate of a Camera Client Certificate and its authority."""
    fields = _fields(data)
    certificate = _required(fields, 1)
    if not certificate:
        raise ValueError("Empty certificate")
    return certificate, fields.get(2, [b""])[0] or None


def encode_certificate_status(needs_update: bool) -> bytes:
    """The value of Camera Client Certificate Status."""
    return encode_item(1, bytes((needs_update,)))


def decode_camera_key(data: bytes) -> tuple[bytes, int]:
    """The 32-byte Camera Key and its key number.

    The number is no counter, hubs hand out numbers in no order.
    """
    fields = _fields(data)
    key = _required(fields, 1)
    if len(key) != _CAMERA_KEY_SIZE:
        raise ValueError("Invalid Camera Key size")
    number = _to_int(_required(fields, 2))
    if number > _MAX_KEY_NUMBER:
        # The clips name their key in 48 bits.
        raise ValueError("Invalid Camera Key number")
    return key, number


def encode_key_id(number: int) -> bytes:
    """The value of Camera Key ID."""
    return encode_item(1, encode_uint64(number))


def decode_publishing_point(data: bytes) -> tuple[str, tuple[bytes, ...]]:
    """The HTTPS address the clips are uploaded below, and DER authorities.

    The certificate of the service must chain to one of the authorities.
    """
    fields = _fields(data)
    url = _https_url(_required(fields, 1))
    return url, tuple(_required(_fields(item), 1) for item in fields.get(2, ()))


def _https_url(data: bytes) -> str:
    try:
        url = data.decode()
        parts = urllib.parse.urlsplit(url)
        # Nothing checks the address after this: one the upload cannot use
        # must not look provisioned. Reading the port checks it.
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


def decode_activity(data: bytes) -> tuple[int, int, int]:
    """The start, the milliseconds and the verdict of a Buffer Activity Command."""
    fields = _fields(data)
    start, duration, activity = (_to_int(_required(fields, tag)) for tag in (1, 2, 3))
    return start, duration, activity


class UploadCommandType(IntEnum):
    """What a Buffer Upload Command does with a clip."""

    START = 1
    START_AND_STOP = 2
    STOP = 3


@dataclass(frozen=True)
class UploadCommand:
    """A Buffer Upload Command of the hub.

    ``session_id`` is the hub's name for the clip. ``start`` and ``stop``
    are 64-bit NTP timestamps on the clock of the recording: seconds since
    1900 in the upper 32 bits, the fraction in the lower. The stop action,
    pause or finalize, changes nothing here and is not read.
    """

    type: UploadCommandType
    session_id: bytes
    start: int | None = None
    stop: int | None = None

    @classmethod
    def decode(cls, data: bytes) -> UploadCommand:
        """Read a write of the hub."""
        fields = _fields(data)
        session_id = _required(fields, 1)
        if not session_id:
            raise ValueError("Empty session ID")
        return cls(
            UploadCommandType(_to_int(_required(fields, 2))),
            session_id,
            _optional_int(fields, 3),
            _optional_int(fields, 4),
        )


def encode_clip_id(clip_id: int) -> bytes:
    """The answer to a Buffer Upload Command."""
    return encode_item(1, encode_uint64(clip_id))
