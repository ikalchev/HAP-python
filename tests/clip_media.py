"""Fragmented MP4 for the clip tests: a real init segment, built fragments.

Also opens what a camera sealed, as a home hub does.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable
import json
import sys
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import pytest

from pyhap.media._cmaf import ContentKey

from .webrtc_helpers import load_vectors

# ffmpeg's H.265 and AAC initialization segment; video is track 1.
INIT = base64.b64decode(
    load_vectors("cmaf_fragments.json")["hevc_aac"]["init"]
    # Its picture is 64x64: twice as wide, the two sides cannot be mistaken.
).replace(b"\x00\x40\x00\x40", b"\x00\x80\x00\x40")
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


def ntp_of(dated: bytes) -> int:
    """The time the ``prft`` box in front of a fragment states."""
    assert dated[4:8] == b"prft"
    return int.from_bytes(dated[16:24], "big")


def unseal(key: ContentKey, sealed: bytes) -> bytes:
    """Open a sealed segment: the IV, the ciphertext and the tag."""
    return AESGCM(key.key).decrypt(sealed[:16], sealed[16:], None)


def unseal_text(key: ContentKey, value: str) -> str:
    """Open the value of an encrypted ``EXT-X-SESSION-DATA`` line."""
    document = json.loads(base64.b64decode(value, validate=True))
    assert list(document) == ["method", "iv", "ciphertext", "tag", "kid"]
    assert document["method"] == "AES-256-GCM"
    assert document["kid"] == key.hex_id
    iv, ciphertext, tag = (
        base64.b64decode(document[name], validate=True)
        for name in ("iv", "ciphertext", "tag")
    )
    assert (len(iv), len(tag)) == (16, 16)
    return AESGCM(key.key).decrypt(iv, ciphertext + tag, None).decode()


def seconds(value: float) -> int:
    """Seconds as 64-bit NTP time."""
    return round(value * NTP_SECOND)


class Timer:
    """A timer of the event loop that a test runs by hand."""

    def __init__(
        self, delay: float, callback: Callable[..., object], args: tuple[Any, ...]
    ) -> None:
        self.delay = delay
        self.cancelled = False
        self._callback = callback
        self._args = args

    def cancel(self) -> None:
        """Cancel the timer, as the code that set it does."""
        self.cancelled = True

    def fire(self) -> bool:
        """Run the timer as the loop would when it is due, unless cancelled."""
        if self.cancelled:
            return False
        self._callback(*self._args)
        return True


def catch_timers(monkeypatch: pytest.MonkeyPatch) -> list[Timer]:
    """Catch the timers set with ``call_later`` on the running loop.

    None of them runs on its own, so the test decides what is due. That
    includes ``asyncio.sleep``: wait with ``sleep(0)`` only.
    """
    timers: list[Timer] = []

    def call_later(delay: float, callback: Callable[..., object], *args: Any) -> Timer:
        timers.append(Timer(delay, callback, args))
        return timers[-1]

    monkeypatch.setattr(asyncio.get_running_loop(), "call_later", call_later)
    return timers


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
