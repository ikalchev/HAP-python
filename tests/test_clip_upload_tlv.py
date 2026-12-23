"""Tests for the TLV values of the clip upload services."""

from __future__ import annotations

from collections.abc import Callable
import os
from typing import Any

import pytest

from pyhap import hksv3
from pyhap.media._clip_upload import tlv
from pyhap.media._clip_upload.events import (
    Event,
    EventCommand,
    EventCommandType,
    EventType,
)

from .clip_hub import NTP, TOKEN, URL, item, upload_value


def test_csr_request_and_response() -> None:
    assert tlv.decode_csr_request(item(1, b"n" * 32)) == b"n" * 32
    for data in (b"", item(2, b"n" * 32), item(1, b"")):
        with pytest.raises(ValueError):
            tlv.decode_csr_request(data)
    # Only the size a hub sends is signed.
    for size in (1, 31, 33, 64, 130, 255):
        with pytest.raises(ValueError, match="nonce size"):
            tlv.decode_csr_request(item(1, b"n" * size))
    # A request is longer than one TLV fragment.
    answer = tlv.encode_csr_response(b"r" * 300, b"s" * 64)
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
    both = item(1, b"c" * 300) + item(2, b"a" * 10)
    assert tlv.decode_certificate(both) == (b"c" * 300, b"a" * 10)
    for alone in (b"\x01\x01c", b"\x01\x01c\x02\x00"):
        assert tlv.decode_certificate(alone) == (b"c", None)
    for data in (b"", item(2, b"a"), item(1, b"")):
        with pytest.raises(ValueError):
            tlv.decode_certificate(data)


def test_small_answers() -> None:
    assert tlv.encode_certificate_status(needs_update=True) == b"\x01\x01\x01"
    assert tlv.encode_certificate_status(needs_update=False) == b"\x01\x01\x00"
    assert tlv.encode_key_id(7) == b"\x01\x08\x07" + bytes(7)
    assert tlv.encode_clip_id(0x0102) == b"\x01\x08\x02\x01" + bytes(6)


@pytest.mark.parametrize("number_size", [6, 8])
def test_camera_key_value(number_size: int) -> None:
    key = os.urandom(32)
    number = 0x2A94C1F07BE2
    data = item(1, key) + item(2, number.to_bytes(number_size, "little"))
    assert tlv.decode_camera_key(data) == (key, number)
    for bad in (
        item(1, key),
        item(2, b"\x07"),
        item(1, key[:31]) + item(2, b"\x07"),
        item(1, key) + item(2, bytes(9)),
        item(1, key) + item(2, b""),
        # The clips name their key in 48 bits.
        item(1, key) + item(2, (1 << 48).to_bytes(8, "little")),
    ):
        with pytest.raises(ValueError):
            tlv.decode_camera_key(bad)


def test_publishing_point_value() -> None:
    authorities = (b"a" * 700, b"b" * 255)
    data = item(1, URL.encode()) + hksv3.encode_list(
        2, [item(1, authority) for authority in authorities]
    )
    assert tlv.decode_publishing_point(data) == (URL, authorities)
    assert tlv.decode_publishing_point(item(1, URL.encode())) == (URL, ())
    for bad in (
        item(1, f"https://[{TOKEN}/".encode()),
        item(1, b"\xff" + URL.encode()),
        item(2, item(1, b"a")),
        item(1, URL.encode()) + item(2, item(2, b"a")),
    ):
        with pytest.raises(ValueError) as error:
            tlv.decode_publishing_point(bad)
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
def test_publishing_point_is_a_plain_https_address(url: str, taken: bool) -> None:
    """Verify a camera never looks provisioned with an address it cannot use."""
    data = item(1, url.encode())
    if taken:
        assert tlv.decode_publishing_point(data) == (url, ())
        return
    with pytest.raises(ValueError) as refused:
        tlv.decode_publishing_point(data)
    assert TOKEN not in str(refused.value)
    assert "secret" not in str(refused.value)


def test_activity() -> None:
    data = item(1, NTP.to_bytes(8, "little")) + item(2, b"\xa0\x0f") + item(3, b"\x01")
    assert tlv.decode_activity(data) == (NTP, 4000, 1)
    for cut in (3, 4, 10):
        with pytest.raises(ValueError):
            tlv.decode_activity(data[:-cut])


def test_upload_command() -> None:
    session = os.urandom(16)
    types = tlv.UploadCommandType
    start = tlv.UploadCommand.decode(upload_value(session, 1))
    assert start == tlv.UploadCommand(types.START, session, NTP)
    stop = tlv.UploadCommand.decode(
        upload_value(session, 3, None, t4=(NTP + 5).to_bytes(8, "little"), t5=b"\x02")
    )
    assert stop == tlv.UploadCommand(types.STOP, session, None, NTP + 5)
    for data in (
        b"",
        item(1, session),
        item(1, b"") + item(2, b"\x01"),
        upload_value(session, 9),
    ):
        with pytest.raises(ValueError):
            tlv.UploadCommand.decode(data)


def test_event_command() -> None:
    query = EventCommand.decode(item(1, b"\x01") + item(2, b"\x05") + item(3, b"\x0a"))
    assert query == EventCommand(EventCommandType.QUERY, 5, 10)
    acknowledge = EventCommand.decode(item(1, b"\x02"))
    assert acknowledge == EventCommand(EventCommandType.ACKNOWLEDGE)
    for data in (item(2, b"\x05"), item(1, b"\x09")):
        with pytest.raises(ValueError):
            EventCommand.decode(data)


def test_events() -> None:
    head = b"\x01\x08\x09" + bytes(7)
    session = b"\x01\x08\x03" + bytes(7)
    assert Event(9, EventType.MOTION, True).encode() == (
        head + b"\x02\x01\x03" + b"\x05\x03\x01\x01\x01"
    )
    assert Event(9, EventType.SESSION_START, 3).encode() == (
        head + b"\x02\x01\x01" + b"\x03\x0a" + session
    )
    assert Event(9, EventType.SESSION_STOP, 3).encode() == (
        head + b"\x02\x01\x02" + b"\x04\x0a" + session
    )
    assert Event(9, EventType.SESSION_ERROR, 3).encode() == (
        head + b"\x02\x01\x04" + b"\x06\x0d" + session + b"\x02\x01\x01"
    )


@pytest.mark.parametrize(
    "decode",
    [
        tlv.decode_csr_request,
        tlv.decode_certificate,
        tlv.decode_camera_key,
        tlv.decode_publishing_point,
        tlv.decode_activity,
        tlv.UploadCommand.decode,
        EventCommand.decode,
    ],
)
def test_truncated_values(decode: Callable[[bytes], Any]) -> None:
    for data in (b"\x01", b"\x01\x05abc"):
        with pytest.raises(ValueError):
            decode(data)
