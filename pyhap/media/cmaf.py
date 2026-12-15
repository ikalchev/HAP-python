"""Packaging of the recordings a camera uploads itself.

Developer Preview: HomeKit Secure Video 17.99 is a preview, so this API is
experimental and may change.

A camera with the Camera Buffer Management service uploads its HomeKit Secure
Video clips as HTTP Live Streaming (RFC 8216) over CMAF: a multivariant
playlist, then per rendition a media playlist, an initialization segment and
the media segments, and the media playlist again once the clip is complete.
This module builds those objects from the fragmented MP4 a recording already
produces. It does no I/O.

Every media segment is sealed whole with AES-256-GCM under a content key
derived from the Camera Key the home hub writes. The playlists name that key
by an identifier, the key itself never leaves the camera. The multivariant
playlist also carries the clip's start time, sealed under the same key, which
is what places the clip in the timeline.

The layout follows the HKSV3 protocol guide of HAP-NodeJS
(https://github.com/homebridge/HAP-NodeJS, ``guides/HKSV3Protocol.md``).
Clips built this way, with the picture and the sound in one rendition, play in
the Home app of iOS 27.
"""

from __future__ import annotations

import base64
from collections.abc import Sequence
from dataclasses import dataclass, field
import datetime as dt
import json
import math
import os
import uuid

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

__all__ = [
    "INIT_CONTENT_TYPE",
    "NTP_UNIX_OFFSET",
    "PLAYLIST_CONTENT_TYPE",
    "PLAYLIST_NAME",
    "SEGMENT_CONTENT_TYPE",
    "START_TIME_DATA_ID",
    "CmafError",
    "ContentKey",
    "FragmentInfo",
    "InitInfo",
    "Rendition",
    "TrackInfo",
    "cmaf_header",
    "content_key",
    "init_name",
    "media_playlist",
    "multivariant_playlist",
    "ntp_time",
    "parse_fragment",
    "parse_init",
    "prft_box",
    "seal",
    "seal_text",
    "segment_name",
    "segment_seconds",
    "start_time_text",
    "unix_time",
    "unseal",
    "unseal_text",
]

CAMERA_KEY_LENGTH = 32
CONTENT_KEY_INFO = b"HomeKit 1.0 CMAF Content"
CONTENT_KEY_TYPE = 0x4000
MAX_KEY_NUMBER = (1 << 48) - 1
IV_LENGTH = 16
TAG_LENGTH = 16

# The protocol version the playlists state.
HLS_VERSION = 11
# The number of a clip's first media segment, in its name and as the media
# sequence number of its playlist.
FIRST_SEGMENT_NUMBER = 1001
START_TIME_DATA_ID = "com.apple.encrypted-datetime.timestamp"
SENSOR_DATA_ID = "com.apple.homekit.sensor-id"

PLAYLIST_NAME = "index.m3u8"
PLAYLIST_CONTENT_TYPE = "application/vnd.apple.mpegurl"
INIT_CONTENT_TYPE = "video/mp4"
SEGMENT_CONTENT_TYPE = "video/iso.segment"

# Seconds between the NTP epoch (1900) and the Unix epoch.
NTP_UNIX_OFFSET = 2208988800
# The flags of the ``prft`` box of a time taken off the wall clock, as ffmpeg
# writes them.
PRFT_FLAGS = 0x18

_TFHD_BASE_DATA_OFFSET = 0x1
_TFHD_SAMPLE_DESCRIPTION_INDEX = 0x2
_TFHD_DEFAULT_SAMPLE_DURATION = 0x8
_TRUN_DATA_OFFSET = 0x1
_TRUN_FIRST_SAMPLE_FLAGS = 0x4
_TRUN_SAMPLE_DURATION = 0x100
_TRUN_SAMPLE_SIZE = 0x200
_TRUN_SAMPLE_FLAGS = 0x400
_TRUN_SAMPLE_COMPOSITION_TIME_OFFSET = 0x800
_VISUAL_SAMPLE_ENTRY_LENGTH = 78
_AUDIO_SAMPLE_ENTRY_LENGTH = 28
_HANDLER_KINDS = {b"vide": "video", b"soun": "audio"}
# The sample entries this module names, with the box that configures each.
# The kind of an entry becomes part of a playlist, so nothing else passes.
_VIDEO_ENTRIES = {
    b"hvc1": b"hvcC",
    b"hev1": b"hvcC",
    b"avc1": b"avcC",
    b"avc3": b"avcC",
}
_AAC_ENTRY = b"mp4a"
_OPUS_ENTRY = b"Opus"


class CmafError(ValueError):
    """The media or the key cannot be packaged."""


# Encryption.


@dataclass(frozen=True)
class ContentKey:
    """The key the segments of a clip are sealed under.

    :ivar key: The 32-byte AES key. Left out of the repr.
    :ivar key_id: The identifier the playlists name the key by.
    """

    key: bytes = field(repr=False)
    key_id: int

    @property
    def hex_id(self) -> str:
        """The identifier as the playlists spell it."""
        return format(self.key_id, "x")

    @property
    def uri(self) -> str:
        """The key's address in ``EXT-X-KEY`` and ``EXT-X-SESSION-KEY``."""
        return f"hksv3:{self.hex_id}.key"


def content_key(camera_key: bytes, key_number: int) -> ContentKey:
    """Derive the content key from the Camera Key the hub wrote.

    :param camera_key: The 32-byte Camera Key.
    :param key_number: The key number written with it.
    """
    if len(camera_key) != CAMERA_KEY_LENGTH:
        raise CmafError(f"the camera key must be {CAMERA_KEY_LENGTH} bytes")
    if not 0 <= key_number <= MAX_KEY_NUMBER:
        raise CmafError("the key number does not fit 48 bits")
    key = HKDF(
        algorithm=hashes.SHA256(),
        length=CAMERA_KEY_LENGTH,
        salt=None,
        info=CONTENT_KEY_INFO,
    ).derive(camera_key)
    return ContentKey(key, key_number << 16 | CONTENT_KEY_TYPE)


def seal(key: ContentKey, data: bytes) -> bytes:
    """Seal an initialization or media segment.

    The result is a fresh 16-byte IV, the AES-256-GCM ciphertext of the whole
    segment and the 16-byte tag. There is no additional authenticated data.
    """
    iv = os.urandom(IV_LENGTH)
    return iv + AESGCM(key.key).encrypt(iv, data, None)


def unseal(key: ContentKey, sealed: bytes) -> bytes:
    """Open what :func:`seal` sealed."""
    if len(sealed) < IV_LENGTH + TAG_LENGTH:
        raise CmafError("the sealed segment is too short")
    try:
        return AESGCM(key.key).decrypt(sealed[:IV_LENGTH], sealed[IV_LENGTH:], None)
    except InvalidTag as err:
        raise CmafError("the sealed segment does not open with this key") from err


def seal_text(key: ContentKey, text: str) -> str:
    """Seal the value of an encrypted ``EXT-X-SESSION-DATA`` line.

    The value is the padded base64 of a JSON object with the method, the IV,
    the ciphertext, the tag and the key identifier, in that order.
    """
    iv = os.urandom(IV_LENGTH)
    sealed = AESGCM(key.key).encrypt(iv, text.encode(), None)
    document = {
        "method": "AES-256-GCM",
        "iv": base64.b64encode(iv).decode(),
        "ciphertext": base64.b64encode(sealed[:-TAG_LENGTH]).decode(),
        "tag": base64.b64encode(sealed[-TAG_LENGTH:]).decode(),
        "kid": key.hex_id,
    }
    return base64.b64encode(
        json.dumps(document, separators=(",", ":")).encode()
    ).decode()


def unseal_text(key: ContentKey, value: str) -> str:
    """Open what :func:`seal_text` sealed."""
    try:
        document = json.loads(base64.b64decode(value, validate=True))
        iv = base64.b64decode(document["iv"], validate=True)
        sealed = base64.b64decode(document["ciphertext"], validate=True)
        sealed += base64.b64decode(document["tag"], validate=True)
        return AESGCM(key.key).decrypt(iv, sealed, None).decode()
    except (InvalidTag, KeyError, TypeError, ValueError) as err:
        raise CmafError("the sealed text does not open with this key") from err


def start_time_text(start: float) -> str:
    """Format a clip's start, Unix seconds, for the sealed start time line.

    :raises CmafError: The time is no date.
    """
    try:
        moment = dt.datetime.fromtimestamp(start, dt.UTC)
    except (OverflowError, OSError, ValueError) as err:
        raise CmafError("the start time is no date") from err
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


# Playlists.


@dataclass(frozen=True)
class Rendition:
    """One video level of a clip, as the multivariant playlist states it.

    :ivar name: The rendition's folder, and the stem of its initialization
        segment, e.g. ``high``.
    :ivar codecs: The ``CODECS`` attribute, see :attr:`InitInfo.codecs`.
    :ivar bandwidth: The peak bit rate in bits per second, sound included.
    :ivar average_bandwidth: The average bit rate in bits per second.
    :ivar width: The picture width in pixels.
    :ivar height: The picture height in pixels.
    :ivar frame_rate: The frames per second, ``None`` leaves it out.
    """

    name: str
    codecs: str
    bandwidth: int
    average_bandwidth: int
    width: int
    height: int
    frame_rate: float | None = None


def segment_name(index: int) -> str:
    """Name the media segment at ``index``, counted from 0."""
    if index < 0:
        raise CmafError("the segments count from 0")
    return f"segment_{FIRST_SEGMENT_NUMBER + index}.m4s"


def segment_seconds(duration: float) -> int:
    """The length of a segment as a target duration counts it.

    Whole seconds, rounded to the nearest and a half up (RFC 8216, section
    4.3.3.1). A segment fits a target duration that is not smaller.

    :raises CmafError: The length is not a time.
    """
    if not math.isfinite(duration) or duration < 0:
        raise CmafError("the length of a segment is not a time")
    return math.floor(duration + 0.5)


def init_name(rendition: str) -> str:
    """Name a rendition's initialization segment."""
    return f"{rendition}.init"


def multivariant_playlist(
    renditions: Sequence[Rendition],
    key: ContentKey,
    start: float,
    sensor_id: uuid.UUID | None = None,
) -> str:
    """Build a clip's multivariant playlist, the first object of an upload.

    :param renditions: The video levels, the preferred one first.
    :param key: The content key the clip is sealed under.
    :param start: When the clip's first picture was taken, Unix seconds.
    :param sensor_id: The sensor the clip comes from, ``None`` leaves the
        line out.
    """
    if not renditions:
        raise CmafError("a clip needs a rendition")
    lines = [
        "#EXTM3U",
        f"#EXT-X-VERSION:{HLS_VERSION}",
        "#EXT-X-INDEPENDENT-SEGMENTS",
        f'#EXT-X-SESSION-KEY:METHOD=AES-256-GCM,URI="{key.uri}"',
        f'#EXT-X-SESSION-DATA:DATA-ID="{START_TIME_DATA_ID}",'
        f'VALUE="{seal_text(key, start_time_text(start))}"',
    ]
    if sensor_id is not None:
        lines.append(
            f'#EXT-X-SESSION-DATA:DATA-ID="{SENSOR_DATA_ID}",'
            f'VALUE="{str(sensor_id).upper()}"'
        )
    lines.append("")
    for rendition in renditions:
        attributes = [
            f"BANDWIDTH={rendition.bandwidth}",
            f"AVERAGE-BANDWIDTH={rendition.average_bandwidth}",
            f"RESOLUTION={rendition.width}x{rendition.height}",
        ]
        if rendition.frame_rate is not None:
            attributes.append(f"FRAME-RATE={rendition.frame_rate:.3f}")
        attributes.append(f'CODECS="{rendition.codecs}"')
        lines += [
            f"#EXT-X-STREAM-INF:{','.join(attributes)}",
            f"{rendition.name}/{PLAYLIST_NAME}",
            "",
        ]
    return "\n".join(lines)


def media_playlist(
    rendition: str,
    key: ContentKey,
    target_duration: int,
    durations: Sequence[float] | None = None,
) -> str:
    """Build a rendition's media playlist for a sealed initialization segment.

    A clip sends it twice. The opening playlist, without ``durations``, goes
    out before the initialization segment and lists no segment. The closing
    one lists every segment and ends the clip.

    :param rendition: The rendition's name.
    :param key: The content key the clip is sealed under.
    :param target_duration: The longest segment in whole seconds. State the
        same number in the opening and the closing playlist.
    :param durations: The length of each segment sent, in seconds.
    :raises CmafError: A segment is longer than the target duration, see
        :func:`segment_seconds`.
    """
    if any(segment_seconds(duration) > target_duration for duration in durations or ()):
        raise CmafError("a segment is longer than the target duration")
    lines = [
        "#EXTM3U",
        f"#EXT-X-VERSION:{HLS_VERSION}",
        f"#EXT-X-TARGETDURATION:{target_duration}",
        f"#EXT-X-MEDIA-SEQUENCE:{FIRST_SEGMENT_NUMBER}",
        "#EXT-X-PLAYLIST-TYPE:EVENT",
        "#EXT-X-INDEPENDENT-SEGMENTS",
        # The key line stands before the map: the map is sealed as well.
        f'#EXT-X-KEY:METHOD=AES-256-GCM,URI="{key.uri}"',
        f'#EXT-X-MAP:URI="{init_name(rendition)}"',
    ]
    if durations is not None:
        for index, duration in enumerate(durations):
            lines += [f"#EXTINF:{duration:.5f},", segment_name(index)]
        lines.append("#EXT-X-ENDLIST")
    lines.append("")
    return "\n".join(lines)


# Fragmented MP4.


@dataclass(frozen=True)
class _Box:
    kind: bytes
    start: int
    content: int
    end: int


def _uint(data: bytes, offset: int, width: int) -> int:
    if offset < 0 or offset + width > len(data):
        raise CmafError("truncated MP4 box")
    return int.from_bytes(data[offset : offset + width], "big")


def _field(data: bytes, box: _Box, offset: int, width: int) -> int:
    """Read an unsigned field of a box, ``offset`` bytes into its content."""
    position = box.content + offset
    if position + width > box.end:
        raise CmafError("truncated MP4 box")
    return int.from_bytes(data[position : position + width], "big")


def _boxes(data: bytes, start: int = 0, end: int | None = None) -> list[_Box]:
    end = len(data) if end is None else end
    found = []
    position = start
    while position + 8 <= end:
        size = _uint(data, position, 4)
        content = position + 8
        if size == 1:
            size = _uint(data, position + 8, 8)
            content += 8
        elif size == 0:
            size = end - position
        if size < content - position or position + size > end:
            raise CmafError("truncated MP4 box")
        found.append(
            _Box(data[position + 4 : position + 8], position, content, position + size)
        )
        position += size
    return found


def _children(data: bytes, parent: _Box, skip: int = 0) -> list[_Box]:
    return _boxes(data, parent.content + skip, parent.end)


def _child(data: bytes, parent: _Box | None, kind: bytes, skip: int = 0) -> _Box | None:
    if parent is None:
        return None
    return next((b for b in _children(data, parent, skip) if b.kind == kind), None)


def _version_offset(data: bytes, box: _Box) -> int:
    """Offset of the field after the two times in a ``tkhd`` or ``mdhd``."""
    return 20 if _field(data, box, 0, 1) == 1 else 12


def _hevc_codecs(data: bytes, entry: _Box, record: _Box) -> str:
    """The RFC 6381 name of an HEVC sample entry (ISO/IEC 14496-15 E.3).

    ``entry`` is one of the kinds in ``_VIDEO_ENTRIES``.
    """
    general = _field(data, record, 1, 1)
    space = ("", "A", "B", "C")[general >> 6]
    tier = "H" if general & 0x20 else "L"
    flags = _field(data, record, 2, 4)
    # The compatibility flags are written in reverse bit order.
    compatibility = int(f"{flags:032b}"[::-1], 2)
    level = _field(data, record, 12, 1)
    constraints = data[record.content + 6 : record.content + 12].rstrip(b"\0")
    parts = [
        f"{entry.kind.decode('ascii')}.{space}{general & 0x1F}",
        f"{compatibility:X}",
        f"{tier}{level}",
        *(f"{byte:02X}" for byte in constraints),
    ]
    return ".".join(parts)


def _video_codecs(data: bytes, entry: _Box) -> str:
    configuration = _VIDEO_ENTRIES.get(entry.kind)
    record = (
        _child(data, entry, configuration, _VISUAL_SAMPLE_ENTRY_LENGTH)
        if configuration is not None
        else None
    )
    if record is None:
        raise CmafError(f"unsupported video sample entry {entry.kind!r}")
    if configuration == b"hvcC":
        return _hevc_codecs(data, entry, record)
    return f"{entry.kind.decode('ascii')}.{_field(data, record, 1, 3):06x}"


def _descriptor(data: bytes, position: int, end: int) -> tuple[int, int, int]:
    """Read an MPEG-4 descriptor header: tag, content start and length."""
    tag = _uint(data, position, 1)
    position += 1
    length = 0
    for _ in range(4):
        byte = _uint(data, position, 1)
        position += 1
        length = length << 7 | byte & 0x7F
        if not byte & 0x80:
            break
    if position + length > end:
        raise CmafError("truncated MP4 descriptor")
    return tag, position, length


def _aac_codecs(data: bytes, esds: _Box) -> str:
    """The RFC 6381 name of an MPEG-4 audio sample entry."""
    tag, position, _ = _descriptor(data, esds.content + 4, esds.end)
    if tag != 0x03:
        raise CmafError("esds without an elementary stream descriptor")
    flags = _uint(data, position + 2, 1)
    position += 3
    if flags & 0x80:
        position += 2
    if flags & 0x40:
        position += 1 + _uint(data, position, 1)
    if flags & 0x20:
        position += 2
    tag, position, _ = _descriptor(data, position, esds.end)
    if tag != 0x04:
        raise CmafError("esds without a decoder configuration")
    object_type = _uint(data, position, 1)
    tag, position, length = _descriptor(data, position + 13, esds.end)
    if tag != 0x05 or not length:
        raise CmafError("esds without an audio configuration")
    audio_object_type = _uint(data, position, 1) >> 3
    if audio_object_type == 31:
        audio_object_type = 32 + (_uint(data, position, 2) >> 5 & 0x3F)
    return f"mp4a.{object_type:x}.{audio_object_type}"


def _audio_codecs(data: bytes, entry: _Box) -> str:
    if entry.kind == _OPUS_ENTRY:
        return "Opus"
    esds = (
        _child(data, entry, b"esds", _AUDIO_SAMPLE_ENTRY_LENGTH)
        if entry.kind == _AAC_ENTRY
        else None
    )
    if esds is None:
        raise CmafError(f"unsupported audio sample entry {entry.kind!r}")
    return _aac_codecs(data, esds)


@dataclass(frozen=True)
class TrackInfo:
    """One track of an initialization segment.

    :ivar track_id: The track's ID.
    :ivar kind: ``video`` or ``audio``.
    :ivar timescale: The units per second of the track's times.
    :ivar codecs: The track's RFC 6381 codec name.
    :ivar width: The picture width, 0 for audio.
    :ivar height: The picture height, 0 for audio.
    :ivar default_sample_duration: The sample duration fragments fall back
        to, from the track's ``trex`` box.
    """

    track_id: int
    kind: str
    timescale: int
    codecs: str
    width: int = 0
    height: int = 0
    default_sample_duration: int = 0


@dataclass(frozen=True)
class InitInfo:
    """What an initialization segment says about its tracks."""

    tracks: tuple[TrackInfo, ...]

    @property
    def video(self) -> TrackInfo:
        """The video track."""
        for track in self.tracks:
            if track.kind == "video":
                return track
        raise CmafError("no video track")

    @property
    def codecs(self) -> str:
        """The ``CODECS`` attribute of the rendition, video first."""
        ordered = sorted(self.tracks, key=lambda track: track.kind != "video")
        return ",".join(track.codecs for track in ordered)


def _track(data: bytes, trak: _Box, defaults: dict[int, int]) -> TrackInfo | None:
    mdia = _child(data, trak, b"mdia")
    hdlr = _child(data, mdia, b"hdlr")
    mdhd = _child(data, mdia, b"mdhd")
    tkhd = _child(data, trak, b"tkhd")
    if hdlr is None or mdhd is None or tkhd is None:
        raise CmafError("incomplete trak box")
    kind = _HANDLER_KINDS.get(_field(data, hdlr, 8, 4).to_bytes(4, "big"))
    if kind is None:
        return None
    stbl = _child(data, _child(data, mdia, b"minf"), b"stbl")
    stsd = _child(data, stbl, b"stsd")
    entries = _children(data, stsd, 8) if stsd is not None else []
    if not entries:
        raise CmafError("trak box without a sample entry")
    entry = entries[0]
    track_id = _field(data, tkhd, _version_offset(data, tkhd), 4)
    timescale = _field(data, mdhd, _version_offset(data, mdhd), 4)
    if not timescale:
        raise CmafError("track without a timescale")
    if kind == "audio":
        return TrackInfo(
            track_id,
            kind,
            timescale,
            _audio_codecs(data, entry),
            default_sample_duration=defaults.get(track_id, 0),
        )
    return TrackInfo(
        track_id,
        kind,
        timescale,
        _video_codecs(data, entry),
        _field(data, entry, 24, 2),
        _field(data, entry, 26, 2),
        defaults.get(track_id, 0),
    )


def _moov(init: bytes) -> tuple[_Box | None, _Box]:
    top = _boxes(init)
    moov = next((box for box in top if box.kind == b"moov"), None)
    if moov is None:
        raise CmafError("initialization segment without a moov box")
    return next((box for box in top if box.kind == b"ftyp"), None), moov


def parse_init(init: bytes) -> InitInfo:
    """Read the tracks of a fragmented MP4 initialization segment.

    :raises CmafError: The segment is malformed, has no video track or has a
        sample entry other than ``hvc1``, ``hev1``, ``avc1``, ``avc3``,
        ``mp4a`` and ``Opus``.
    """
    _, moov = _moov(init)
    defaults = {
        _field(init, trex, 4, 4): _field(init, trex, 12, 4)
        for trex in (
            box
            for mvex in _children(init, moov)
            if mvex.kind == b"mvex"
            for box in _children(init, mvex)
            if box.kind == b"trex"
        )
    }
    tracks = tuple(
        track
        for trak in _children(init, moov)
        if trak.kind == b"trak"
        if (track := _track(init, trak, defaults)) is not None
    )
    if sum(track.kind == "video" for track in tracks) != 1:
        raise CmafError("a rendition needs exactly one video track")
    return InitInfo(tracks)


def cmaf_header(init: bytes) -> bytes:
    """Mark an initialization segment as a CMAF header.

    The ``ftyp`` box gains the ``iso6`` and ``cmfc`` brands, the ``moov`` box
    is kept as it is and anything else is dropped.
    """
    ftyp, moov = _moov(init)
    major = b"iso6\0\0\0\0"
    brands: dict[bytes, None] = {}
    if ftyp is not None:
        if ftyp.end - ftyp.content < 8:
            raise CmafError("truncated ftyp box")
        major = init[ftyp.content : ftyp.content + 8]
        for position in range(ftyp.content + 8, ftyp.end - 3, 4):
            brands[init[position : position + 4]] = None
    brands[b"iso6"] = None
    brands[b"cmfc"] = None
    body = major + b"".join(brands)
    header = (8 + len(body)).to_bytes(4, "big") + b"ftyp" + body
    return header + init[moov.start : moov.end]


def ntp_time(unix_time: float) -> int:
    """The 64-bit NTP timestamp of a Unix time.

    Seconds since 1900 in the upper 32 bits, the fraction of a second in the
    lower. The seconds wrap as those of an NTP timestamp do: the first era
    ends on 2036-02-07 at 06:28:16 UTC, and a later time counts from there.

    :raises CmafError: The time is not a finite number.
    """
    if not math.isfinite(unix_time):
        raise CmafError("the time is not a finite number")
    return round((unix_time + NTP_UNIX_OFFSET) * (1 << 32)) % (1 << 64)


def unix_time(ntp: int) -> float:
    """The Unix time of a 64-bit NTP timestamp.

    A timestamp does not tell its era. One whose first bit is clear is taken
    for a time of the era that begins in 2036, as RFC 4330 reads it, so the
    times from 1968 to 2104 come back as :func:`ntp_time` got them.
    """
    if ntp < 1 << 63:
        ntp += 1 << 64
    return ntp / (1 << 32) - NTP_UNIX_OFFSET


def prft_box(ntp: int, media_time: int, track_id: int = 1) -> bytes:
    """A ``prft`` box: when the media of a fragment was recorded.

    Goes in front of the fragment's ``moof`` box. It states that the track's
    decode time ``media_time`` is the wall clock time ``ntp``, which is how a
    fragment gets a date: a home hub names the fragments of a recording by
    these times in its verdicts and upload commands (observed with tvOS 27).

    :param ntp: The 64-bit NTP timestamp, see :func:`ntp_time`.
    :param media_time: The decode time in the track's timescale, the
        ``tfdt`` of the fragment for its start.
    :param track_id: The track the media time is of, the video track.
    """
    if not 0 <= ntp < 1 << 64 or not 0 <= media_time < 1 << 64:
        raise CmafError("prft time out of range")
    if not 0 <= track_id < 1 << 32:
        raise CmafError("prft track ID out of range")
    body = (
        (1 << 24 | PRFT_FLAGS).to_bytes(4, "big")
        + track_id.to_bytes(4, "big")
        + ntp.to_bytes(8, "big")
        + media_time.to_bytes(8, "big")
    )
    return (8 + len(body)).to_bytes(4, "big") + b"prft" + body


@dataclass(frozen=True)
class FragmentInfo:
    """What a media fragment says about its video.

    :ivar duration: The length of the video in seconds.
    :ivar decode_time: The decode time of the first picture in seconds,
        ``None`` without a ``tfdt`` box.
    :ivar wall_clock: The Unix time the fragment's ``prft`` box states,
        ``None`` without one.
    :ivar ntp: That time as the 64-bit NTP timestamp the box holds.
    :ivar decode_ticks: The decode time in the video track's timescale.
    """

    duration: float
    decode_time: float | None
    wall_clock: float | None
    ntp: int | None = None
    decode_ticks: int | None = None


def _run_ticks(data: bytes, trun: _Box, default_duration: int) -> int:
    flags = _field(data, trun, 0, 4) & 0xFFFFFF
    count = _field(data, trun, 4, 4)
    if not flags & _TRUN_SAMPLE_DURATION:
        return count * default_duration
    position = trun.content + 8
    position += 4 if flags & _TRUN_DATA_OFFSET else 0
    position += 4 if flags & _TRUN_FIRST_SAMPLE_FLAGS else 0
    step = 4 + sum(
        4
        for flag in (
            _TRUN_SAMPLE_SIZE,
            _TRUN_SAMPLE_FLAGS,
            _TRUN_SAMPLE_COMPOSITION_TIME_OFFSET,
        )
        if flags & flag
    )
    if position + count * step > trun.end:
        raise CmafError("truncated trun box")
    return sum(_uint(data, position + index * step, 4) for index in range(count))


def _fragment_ticks(
    data: bytes, traf: _Box, tfhd: _Box, track: TrackInfo
) -> tuple[int, int | None]:
    flags = _field(data, tfhd, 0, 4) & 0xFFFFFF
    offset = 8
    offset += 8 if flags & _TFHD_BASE_DATA_OFFSET else 0
    offset += 4 if flags & _TFHD_SAMPLE_DESCRIPTION_INDEX else 0
    default_duration = track.default_sample_duration
    if flags & _TFHD_DEFAULT_SAMPLE_DURATION:
        default_duration = _field(data, tfhd, offset, 4)
    ticks = 0
    decode_time = None
    for box in _children(data, traf):
        if box.kind == b"trun":
            ticks += _run_ticks(data, box, default_duration)
        elif box.kind == b"tfdt":
            width = 8 if _field(data, box, 0, 1) == 1 else 4
            decode_time = _field(data, box, 4, width)
    return ticks, decode_time


def parse_fragment(fragment: bytes, init: InitInfo) -> FragmentInfo:
    """Measure a media fragment: one or more ``moof`` and ``mdat`` pairs.

    :param fragment: The fragment, with a ``prft`` box in front of a
        ``moof`` box if the recording writes one.
    :param init: The tracks of the fragment's initialization segment.
    :raises CmafError: The fragment is malformed or holds no video.
    """
    video = init.video
    ticks = 0
    decode_time: int | None = None
    ntp: int | None = None
    seen = False
    for box in _boxes(fragment):
        if box.kind == b"prft" and ntp is None:
            ntp = _field(fragment, box, 8, 8)
        if box.kind != b"moof":
            continue
        for traf in _children(fragment, box):
            tfhd = _child(fragment, traf, b"tfhd") if traf.kind == b"traf" else None
            if tfhd is None or _field(fragment, tfhd, 4, 4) != video.track_id:
                continue
            run, start = _fragment_ticks(fragment, traf, tfhd, video)
            ticks += run
            if not seen:
                decode_time = start
            seen = True
    if not seen or not ticks:
        raise CmafError("media fragment without video")
    return FragmentInfo(
        ticks / video.timescale,
        None if decode_time is None else decode_time / video.timescale,
        None if ntp is None else unix_time(ntp),
        ntp,
        decode_time,
    )
