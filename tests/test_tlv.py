"""Tests for pyhap.tlv."""

import pytest

from pyhap import tlv


def test_tlv_round_trip() -> None:
    """Test tlv can round trip TLV8 data."""
    message = tlv.encode(
        b"\x01",
        b"A",
        b"\x01",
        b"B",
        b"\x02",
        b"C",
    )

    decoded = tlv.decode(message)
    assert decoded == {
        b"\x01": b"AB",
        b"\x02": b"C",
    }


def test_tlv_invalid_pairs() -> None:
    """Test we encode fails with an odd amount of args."""
    with pytest.raises(ValueError):
        tlv.encode(b"\x01", b"A", b"\02")


def test_tlv_decode_truncated_record() -> None:
    """Verify a truncated TLV record raises instead of mis-parsing."""
    with pytest.raises(ValueError):
        tlv.decode(b"\x01")


def test_tlv_decode_truncated_value() -> None:
    """Verify a TLV value shorter than its length byte raises."""
    with pytest.raises(ValueError):
        tlv.decode(b"\x01\x05AB")


def test_tlv_decode_full_value() -> None:
    """Verify a value exactly as long as its length byte decodes."""
    assert tlv.decode(b"\x01\x03ABC") == {b"\x01": b"ABC"}


def _fragments(value: bytes, sizes: list[int]) -> bytes:
    """Build the expected TLV fragments of ``value`` with type 1."""
    encoded, offset = b"", 0
    for size in sizes:
        encoded += b"\x01" + bytes([size]) + value[offset : offset + size]
        offset += size
    return encoded


@pytest.mark.parametrize(
    ("length", "fragment_sizes"),
    [
        (0, [0]),
        (1, [1]),
        (254, [254]),
        (255, [255]),
        (256, [255, 1]),
        (509, [255, 254]),
        (510, [255, 255]),
        (511, [255, 255, 1]),
        (765, [255, 255, 255]),
    ],
)
def test_encode_long_values(length: int, fragment_sizes: list[int]) -> None:
    """Test values are split in 255 byte fragments without empty trailing ones."""
    value = (bytes(range(251)) * 4)[:length]

    encoded = tlv.encode(b"\x01", value)

    assert encoded == _fragments(value, fragment_sizes)
    assert tlv.decode(encoded) == {b"\x01": value}


def test_decode_ordered_preserves_order_duplicates_and_delimiters() -> None:
    """The ordered decoder keeps every record, including empty delimiters."""
    assert tlv.decode_ordered(b"\x02\x01\xaa\x01\x01\xbb\x00\x00") == [
        (2, b"\xaa"),
        (1, b"\xbb"),
        (0, b""),
    ]


def test_decode_ordered_rejoins_split_values() -> None:
    """Decoding is the inverse of encoding for values of any length."""
    value = bytes(range(256)) * 2
    encoded = tlv.encode(b"\x07", value)
    assert tlv.decode_ordered(encoded) == [(7, value)]


def test_decode_ordered_rejects_a_truncated_value() -> None:
    """A declared length past the buffer end is an error, not a short read."""
    with pytest.raises(ValueError, match="truncated"):
        tlv.decode_ordered(b"\x01\x05\x00")


def test_decode_ordered_rejects_a_truncated_record() -> None:
    """A lone tag byte is an error, matching :func:`tlv.decode`."""
    with pytest.raises(ValueError, match="Truncated TLV record at offset 0"):
        tlv.decode_ordered(b"\x01")
    # A trailing lone byte after valid records fails at its own offset.
    with pytest.raises(ValueError, match="Truncated TLV record at offset 5"):
        tlv.decode_ordered(b"\x01\x01\xaa\x02\x00\x03")


def test_decode_ordered_chunk_join_boundary() -> None:
    """A same-tag record after a 255-byte value is always merged.

    TLV8 carries no continuation marker, so the decoder cannot tell a
    chunk boundary from two real records: the previous value's length
    being a multiple of 255 is the only signal. One byte shorter and the
    records stay separate.
    """
    value = bytes(range(256))[:255]
    data = bytes([7, 255]) + value + bytes([7, 1, 0xAB])
    assert tlv.decode_ordered(data) == [(7, value + b"\xab")]

    data = bytes([7, 254]) + value[:-1] + bytes([7, 1, 0xAB])
    assert tlv.decode_ordered(data) == [(7, value[:-1]), (7, b"\xab")]
