"""Fragmented MP4 for the clip tests: a real init segment, built fragments."""

from __future__ import annotations

import base64
import sys

from .webrtc_helpers import load_vectors

# ffmpeg's H.265 and AAC initialization segment; video is track 1.
INIT = base64.b64decode(load_vectors("cmaf_fragments.json")["hevc_aac"]["init"])
TIMESCALE = 10240
NTP_SECOND = 1 << 32
# 2026-12-05 08:00:00 UTC as a 64-bit NTP timestamp.
T0 = (1796457600 + 2208988800) << 32


def box(kind: bytes, *parts: bytes) -> bytes:
    """Build an MP4 box."""
    body = b"".join(parts)
    return (8 + len(body)).to_bytes(4, "big") + kind + body


def fragment(
    ticks: int | None, duration: int = TIMESCALE, payload: bytes = b"", track: int = 1
) -> bytes:
    """A ``moof`` and ``mdat`` of one sample that lasts ``duration`` ticks.

    ``ticks`` is the decode time of the fragment, ``None`` for no ``tfdt``.
    """
    tfhd = box(
        b"tfhd",
        (0x8).to_bytes(4, "big"),
        track.to_bytes(4, "big"),
        duration.to_bytes(4, "big"),
    )
    tfdt = b""
    if ticks is not None:
        tfdt = box(b"tfdt", (1 << 24).to_bytes(4, "big"), ticks.to_bytes(8, "big"))
    trun = box(b"trun", bytes(4), (1).to_bytes(4, "big"))
    moof = box(b"moof", box(b"mfhd", bytes(8)), box(b"traf", tfhd, tfdt, trun))
    return moof + box(b"mdat", payload)


def seconds(value: float) -> int:
    """Seconds as 64-bit NTP time."""
    return round(value * NTP_SECOND)


# Stands in for ffmpeg: the init segment, then for each input read a fragment
# of one second whose mdat holds the MPEG-TS it read.
_FAKE_TRANSCODER = """
import base64, os, struct, sys
def box(kind, *parts):
    body = b"".join(parts)
    return struct.pack(">I", 8 + len(body)) + kind + body
os.write(1, base64.b64decode(sys.argv[1]))
ticks = 0
while data := os.read(0, 65536):
    tfhd = box(b"tfhd", struct.pack(">III", 8, 1, 10240))
    tfdt = box(b"tfdt", struct.pack(">IQ", 1 << 24, ticks))
    trun = box(b"trun", struct.pack(">II", 0, 1))
    moof = box(b"moof", box(b"mfhd", bytes(8)), box(b"traf", tfhd, tfdt, trun))
    os.write(1, moof + box(b"mdat", data))
    ticks += 10240
"""
FAKE_TRANSCODER = [
    sys.executable,
    "-c",
    _FAKE_TRANSCODER,
    base64.b64encode(INIT).decode(),
]
