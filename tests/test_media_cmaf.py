"""Tests for pyhap.media.cmaf.

``data/cmaf_fragments.json`` holds two small fragmented MP4 recordings written
by ffmpeg, see ``source`` in the file: the initialization segment and two
fragments each, with the ``mdat`` payloads dropped.
"""

from __future__ import annotations

import base64
import calendar
import contextlib
import json
from types import SimpleNamespace
import uuid

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import pytest

from pyhap.media import cmaf
from pyhap.media.cmaf import CmafError, ContentKey, Rendition

from .webrtc_helpers import load_vectors

MEDIA = load_vectors("cmaf_fragments.json")
CAMERA_KEY = bytes(range(32))
KEY_NUMBER = 0x3A94C1F07BE2
KEY = cmaf.content_key(CAMERA_KEY, KEY_NUMBER)
SENSOR = uuid.UUID("6f1b0d1e-4c2a-4b7e-9d0f-2a1b3c4d5e06")
CODECS = "hvc1.1.6.L150.B0,mp4a.40.2"
RENDITION = Rendition("high", CODECS, 5000000, 4500000, 3840, 2160)

# Known answers for the made-up Camera Key above, none of them computed with
# the code under test or the library it uses. The content key is HKDF-SHA256
# written out with hmac as RFC 5869 has it, and the same from the openssl
# command line. The sealed values are AES-256-GCM written out as NIST SP
# 800-38D has it, on an AES that gives the FIPS 197 and GCM test vectors.
CONTENT_KEY = "bc6ca5e67f07754fd51de3d56c9e9af2f8343636248ae1f1cd74fe09df84a317"
FIXED_IV = bytes.fromhex("a0a1a2a3a4a5a6a7a8a9aaabacadaeaf")
SEGMENT = b"moof and mdat of a made-up segment"
SEALED_SEGMENT = (
    "a0a1a2a3a4a5a6a7a8a9aaabacadaeaf"
    "c5143bb826fcc4a5e323730d3691ab2be37652a2e0f83bf689a4ccba416b940720e1"
    "126787ca8d4b7227e05f0a01b81a850b"
)
START_TEXT = "2026-01-15T18:30:05.321Z"
SEALED_TEXT_DOCUMENT = (
    '{"method":"AES-256-GCM",'
    '"iv":"oKGio6SlpqeoqaqrrK2urw==",'
    '"ciphertext":"mktm6Cutm+zye0Ndeov3ffknR+Gyrm+B",'
    '"tag":"tDataWVElQc7CrSl1Kdyqg==",'
    '"kid":"3a94c1f07be24000"}'
)


def media(name: str) -> tuple[bytes, list[bytes]]:
    """Return a recording's initialization segment and fragments."""
    recording = MEDIA[name]
    return (
        base64.b64decode(recording["init"]),
        [base64.b64decode(fragment) for fragment in recording["fragments"]],
    )


def box(kind: bytes, *parts: bytes) -> bytes:
    """Build an MP4 box."""
    body = b"".join(parts)
    return (8 + len(body)).to_bytes(4, "big") + kind + body


def test_public_names() -> None:
    """Test the module exports what packages a clip and none of its helpers."""
    exported = set(cmaf.__all__)
    assert all(hasattr(cmaf, name) for name in exported)
    assert not [name for name in exported if name.startswith("_")]
    # What the recording and the uploader of the package use.
    assert exported >= {
        "CmafError",
        "ContentKey",
        "InitInfo",
        "Rendition",
        "INIT_CONTENT_TYPE",
        "PLAYLIST_CONTENT_TYPE",
        "PLAYLIST_NAME",
        "SEGMENT_CONTENT_TYPE",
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
        "segment_name",
        "unix_time",
    }
    # Sizes and the fixed parts of the layout are not for callers to rely on.
    assert not exported & {"IV_LENGTH", "TAG_LENGTH", "HLS_VERSION", "PRFT_FLAGS"}


def test_content_key() -> None:
    """Test the content key is derived from the Camera Key and named by its number."""
    assert KEY.key.hex() == CONTENT_KEY
    assert KEY.key_id == 0x3A94C1F07BE24000
    assert KEY.uri == "hksv3:3a94c1f07be24000.key"
    assert cmaf.content_key(CAMERA_KEY, 1).uri == "hksv3:14000.key"
    # The key number names the key, it does not enter the derivation.
    assert cmaf.content_key(CAMERA_KEY, 1).key.hex() == CONTENT_KEY
    assert CONTENT_KEY not in repr(KEY)


@pytest.fixture
def fixed_iv(monkeypatch: pytest.MonkeyPatch) -> bytes:
    """Seal with the IV of the known answers instead of a random one."""

    def urandom(size: int) -> bytes:
        assert size == len(FIXED_IV)
        return FIXED_IV

    monkeypatch.setattr(cmaf, "os", SimpleNamespace(urandom=urandom))
    return FIXED_IV


def test_sealed_segment_known_answer(fixed_iv: bytes) -> None:
    """Test a segment is sealed to the bytes an independent AES-256-GCM gives."""
    sealed = bytes.fromhex(SEALED_SEGMENT)
    assert cmaf.unseal(KEY, sealed) == SEGMENT
    assert cmaf.seal(KEY, SEGMENT) == sealed
    assert sealed[:16] == fixed_iv


def test_sealed_text_known_answer(fixed_iv: bytes) -> None:
    """Test a session data value is the document an independent seal gives."""
    value = base64.b64encode(SEALED_TEXT_DOCUMENT.encode()).decode()
    assert cmaf.unseal_text(KEY, value) == START_TEXT
    assert cmaf.seal_text(KEY, START_TEXT) == value
    assert base64.b64decode(json.loads(SEALED_TEXT_DOCUMENT)["iv"]) == fixed_iv


def test_content_key_rejects_bad_input() -> None:
    """Test a short key and a key number past 48 bits are refused."""
    with pytest.raises(CmafError, match="32 bytes"):
        cmaf.content_key(CAMERA_KEY[:31], KEY_NUMBER)
    for number in (-1, 1 << 48):
        with pytest.raises(CmafError, match="48 bits"):
            cmaf.content_key(CAMERA_KEY, number)


def test_seal_layout() -> None:
    """Test a sealed segment is the IV, the ciphertext and the tag."""
    segment = b"moof and mdat" * 100
    sealed = cmaf.seal(KEY, segment)
    assert len(sealed) == 16 + len(segment) + 16
    assert AESGCM(KEY.key).decrypt(sealed[:16], sealed[16:], None) == segment
    assert cmaf.unseal(KEY, sealed) == segment
    assert cmaf.seal(KEY, segment)[:16] != sealed[:16]


def test_unseal_rejects_tampering() -> None:
    """Test a changed byte, another key and a stub do not open."""
    sealed = bytearray(cmaf.seal(KEY, b"segment"))
    sealed[20] ^= 1
    with pytest.raises(CmafError, match="does not open"):
        cmaf.unseal(KEY, bytes(sealed))
    other = cmaf.content_key(bytes(32), KEY_NUMBER)
    with pytest.raises(CmafError, match="does not open"):
        cmaf.unseal(other, cmaf.seal(KEY, b"segment"))
    with pytest.raises(CmafError, match="too short"):
        cmaf.unseal(KEY, bytes(31))


def test_seal_text() -> None:
    """Test the sealed session data value and its field order."""
    value = cmaf.seal_text(KEY, "2026-01-15T18:30:05.321Z")
    document = json.loads(base64.b64decode(value))
    assert list(document) == ["method", "iv", "ciphertext", "tag", "kid"]
    assert document["method"] == "AES-256-GCM"
    assert document["kid"] == "3a94c1f07be24000"
    assert len(base64.b64decode(document["iv"])) == 16
    assert len(base64.b64decode(document["tag"])) == 16
    assert cmaf.unseal_text(KEY, value) == "2026-01-15T18:30:05.321Z"


@pytest.mark.parametrize("value", ["", "bm8ganNvbg==", "e30=", "not base64!"])
def test_unseal_text_rejects_garbage(value: str) -> None:
    """Test a value that is not a sealed text raises CmafError."""
    with pytest.raises(CmafError):
        cmaf.unseal_text(KEY, value)


def test_unseal_text_rejects_another_key() -> None:
    """Test a text sealed under another key does not open."""
    other = ContentKey(bytes(32), KEY.key_id)
    with pytest.raises(CmafError):
        cmaf.unseal_text(other, cmaf.seal_text(KEY, "text"))


def test_start_time_text() -> None:
    """Test the start time is UTC with milliseconds."""
    assert cmaf.start_time_text(1796457330.235) == "2026-12-05T07:55:30.235Z"
    assert cmaf.start_time_text(0) == "1970-01-01T00:00:00.000Z"


@pytest.mark.parametrize("start", [1e20, -1e12, float("nan"), float("inf")])
def test_start_time_text_needs_a_date(start: float) -> None:
    """Test a time no calendar holds is refused with CmafError."""
    with pytest.raises(CmafError, match="no date"):
        cmaf.start_time_text(start)
    with pytest.raises(CmafError, match="no date"):
        cmaf.multivariant_playlist([RENDITION], KEY, start)


def test_multivariant_playlist() -> None:
    """Test the multivariant playlist of one rendition."""
    playlist = cmaf.multivariant_playlist([RENDITION], KEY, 1796457330.235, SENSOR)
    lines = playlist.split("\n")
    sealed = (
        lines[4]
        .removeprefix(
            '#EXT-X-SESSION-DATA:DATA-ID="com.apple.encrypted-datetime.timestamp",VALUE="'
        )
        .removesuffix('"')
    )
    assert cmaf.unseal_text(KEY, sealed) == "2026-12-05T07:55:30.235Z"
    assert lines[:4] + lines[5:] == [
        "#EXTM3U",
        "#EXT-X-VERSION:11",
        "#EXT-X-INDEPENDENT-SEGMENTS",
        '#EXT-X-SESSION-KEY:METHOD=AES-256-GCM,URI="hksv3:3a94c1f07be24000.key"',
        '#EXT-X-SESSION-DATA:DATA-ID="com.apple.homekit.sensor-id",'
        'VALUE="6F1B0D1E-4C2A-4B7E-9D0F-2A1B3C4D5E06"',
        "",
        "#EXT-X-STREAM-INF:BANDWIDTH=5000000,AVERAGE-BANDWIDTH=4500000,"
        'RESOLUTION=3840x2160,CODECS="hvc1.1.6.L150.B0,mp4a.40.2"',
        "high/index.m3u8",
        "",
    ]


def test_multivariant_playlist_levels() -> None:
    """Test several renditions, a frame rate and no sensor line."""
    low = Rendition("low", "hvc1.1.6.L63.B0", 214000, 204000, 640, 360, 30000 / 1001)
    playlist = cmaf.multivariant_playlist([RENDITION, low], KEY, 0)
    assert "sensor-id" not in playlist
    assert playlist.split("\n")[6:] == [
        "#EXT-X-STREAM-INF:BANDWIDTH=5000000,AVERAGE-BANDWIDTH=4500000,"
        'RESOLUTION=3840x2160,CODECS="hvc1.1.6.L150.B0,mp4a.40.2"',
        "high/index.m3u8",
        "",
        "#EXT-X-STREAM-INF:BANDWIDTH=214000,AVERAGE-BANDWIDTH=204000,"
        'RESOLUTION=640x360,FRAME-RATE=29.970,CODECS="hvc1.1.6.L63.B0"',
        "low/index.m3u8",
        "",
    ]


def test_multivariant_playlist_needs_a_rendition() -> None:
    """Test a clip without a rendition is refused."""
    with pytest.raises(CmafError, match="needs a rendition"):
        cmaf.multivariant_playlist([], KEY, 0)


def test_media_playlist() -> None:
    """Test the opening and the closing media playlist."""
    head = [
        "#EXTM3U",
        "#EXT-X-VERSION:11",
        "#EXT-X-TARGETDURATION:6",
        "#EXT-X-MEDIA-SEQUENCE:1001",
        "#EXT-X-PLAYLIST-TYPE:EVENT",
        "#EXT-X-INDEPENDENT-SEGMENTS",
        '#EXT-X-KEY:METHOD=AES-256-GCM,URI="hksv3:3a94c1f07be24000.key"',
        '#EXT-X-MAP:URI="high.init"',
    ]
    assert cmaf.media_playlist("high", KEY, 6).split("\n") == [*head, ""]
    closing = cmaf.media_playlist("high", KEY, 6, [5.03203125, 4.0])
    assert closing.split("\n") == [
        *head,
        "#EXTINF:5.03203,",
        "segment_1001.m4s",
        "#EXTINF:4.00000,",
        "segment_1002.m4s",
        "#EXT-X-ENDLIST",
        "",
    ]


def test_media_playlist_without_segments_ends() -> None:
    """Test a closing playlist of no segments still ends the clip."""
    assert cmaf.media_playlist("high", KEY, 6, []).endswith("#EXT-X-ENDLIST\n")


def test_media_playlist_checks_the_target_duration() -> None:
    """Test a segment longer than the stated target duration is refused."""
    cmaf.media_playlist("high", KEY, 5, [5.4])
    with pytest.raises(CmafError, match="target duration"):
        cmaf.media_playlist("high", KEY, 5, [4.0, 5.6])


@pytest.mark.parametrize("target", [4, 5, 6, 7])
def test_half_a_second_rounds_up_for_every_target(target: int) -> None:
    """Test a segment half a second over is too long, for even and odd targets."""
    cmaf.media_playlist("high", KEY, target, [target + 0.49])
    with pytest.raises(CmafError, match="target duration"):
        cmaf.media_playlist("high", KEY, target, [1.0, target + 0.5])
    assert cmaf.segment_seconds(target + 0.5) == target + 1
    assert cmaf.segment_seconds(target + 0.49) == target


@pytest.mark.parametrize("duration", [float("nan"), float("inf"), -1.0])
def test_media_playlist_needs_segment_lengths(duration: float) -> None:
    """Test a length that is no time is refused with CmafError."""
    with pytest.raises(CmafError, match="not a time"):
        cmaf.media_playlist("high", KEY, 6, [4.0, duration])
    with pytest.raises(CmafError, match="not a time"):
        cmaf.segment_seconds(duration)


def test_parse_init_hevc_aac() -> None:
    """Test the tracks of ffmpeg's HEVC and AAC initialization segment."""
    init, _ = media("hevc_aac")
    info = cmaf.parse_init(init)
    assert [(t.track_id, t.kind, t.timescale) for t in info.tracks] == [
        (1, "video", 10240),
        (2, "audio", 16000),
    ]
    assert info.video.codecs == "hvc1.1.6.L30.90"
    assert (info.video.width, info.video.height) == (64, 64)
    assert info.codecs == "hvc1.1.6.L30.90,mp4a.40.2"


def test_parse_init_h264_opus() -> None:
    """Test the tracks of ffmpeg's H.264 and Opus initialization segment."""
    init, _ = media("h264_opus")
    info = cmaf.parse_init(init)
    assert info.codecs == "avc1.42c00a,Opus"
    assert info.tracks[1].timescale == 48000


def test_parse_fragment_hevc_aac() -> None:
    """Test a fragment's length, decode time and wall clock."""
    init, fragments = media("hevc_aac")
    info = cmaf.parse_init(init)
    first, second = (cmaf.parse_fragment(fragment, info) for fragment in fragments)
    assert (first.duration, first.decode_time) == (1.0, 0.0)
    assert (second.duration, second.decode_time) == (1.0, 1.0)
    assert first.wall_clock is not None
    assert second.wall_clock is not None
    assert 1.7e9 < first.wall_clock <= second.wall_clock < 1.9e9
    whole = cmaf.parse_fragment(fragments[0] + fragments[1], info)
    assert (whole.duration, whole.decode_time) == (2.0, 0.0)
    assert whole.wall_clock == first.wall_clock


def test_ntp_time_round_trip() -> None:
    """Test a Unix time becomes seconds since 1900 and a 32-bit fraction."""
    assert cmaf.ntp_time(0) == cmaf.NTP_UNIX_OFFSET << 32
    assert cmaf.ntp_time(1796457600.5) == (4005446400 << 32) + (1 << 31)
    assert cmaf.unix_time(cmaf.ntp_time(1796457600.25)) == 1796457600.25


def test_ntp_time_wraps_at_the_end_of_an_era() -> None:
    """Test a time after 2036-02-07 06:28:16 UTC counts from there again."""
    era_end = calendar.timegm((2036, 2, 7, 6, 28, 16))
    assert cmaf.ntp_time(era_end - 0.5) == (1 << 64) - (1 << 31)
    assert cmaf.ntp_time(era_end) == 0
    assert cmaf.ntp_time(era_end + 1.5) == (1 << 32) + (1 << 31)
    # Both eras read back: a timestamp is a time between 1968 and 2104.
    for time in (-61e6, 0.0, 1796457600.25, era_end - 0.5, era_end, 3e9, 4.2e9):
        assert cmaf.unix_time(cmaf.ntp_time(time)) == time
    # 1968-01-20 03:14:08 and a second before 2104-02-26 09:42:24.
    assert cmaf.unix_time(1 << 63) == -61505152.0
    assert cmaf.unix_time((1 << 63) - (1 << 32)) == 4233462143.0


@pytest.mark.parametrize("time", [float("nan"), float("inf"), float("-inf")])
def test_ntp_time_needs_a_number(time: float) -> None:
    """Test a time that is no number is refused with CmafError."""
    with pytest.raises(CmafError, match="finite"):
        cmaf.ntp_time(time)


def test_prft_box_layout() -> None:
    """Test the box states track, NTP time and media time in 64 bits."""
    ntp = cmaf.ntp_time(1796457600.5)
    assert cmaf.prft_box(ntp, 0x2A300) == bytes.fromhex(
        "00000020" + b"prft".hex() + "01000018" + "00000001"
        "eebe430080000000" + "000000000002a300"
    )
    assert cmaf.prft_box(ntp, 0, track_id=2)[12:16] == bytes.fromhex("00000002")
    with pytest.raises(CmafError, match="out of range"):
        cmaf.prft_box(1 << 64, 0)
    with pytest.raises(CmafError, match="out of range"):
        cmaf.prft_box(ntp, -1)
    for track_id in (-1, 1 << 32):
        with pytest.raises(CmafError, match="track ID out of range"):
            cmaf.prft_box(ntp, 0, track_id)


def test_prft_box_is_read_back() -> None:
    """Test parse_fragment reads the time a written prft box states."""
    init, fragments = media("h264_opus")
    info = cmaf.parse_init(init)
    plain = cmaf.parse_fragment(fragments[1], info)
    assert plain.ntp is None
    assert plain.decode_ticks is not None
    ntp = cmaf.ntp_time(1796457600.75)
    dated = cmaf.parse_fragment(
        cmaf.prft_box(ntp, plain.decode_ticks) + fragments[1], info
    )
    assert dated.ntp == ntp
    assert dated.wall_clock == 1796457600.75
    assert (dated.duration, dated.decode_ticks) == (
        plain.duration,
        plain.decode_ticks,
    )


def test_parse_fragment_reads_ffmpeg_prft() -> None:
    """Test the exact time and the decode time in ticks of ffmpeg's fragments."""
    init, fragments = media("hevc_aac")
    info = cmaf.parse_init(init)
    second = cmaf.parse_fragment(fragments[1], info)
    assert second.decode_ticks == info.video.timescale
    assert second.ntp == int.from_bytes(fragments[1][16:24], "big")
    assert second.wall_clock == cmaf.unix_time(second.ntp)


def test_parse_fragment_without_prft() -> None:
    """Test a fragment without a prft box has no wall clock."""
    init, fragments = media("h264_opus")
    info = cmaf.parse_init(init)
    first, second = (cmaf.parse_fragment(fragment, info) for fragment in fragments)
    assert first.wall_clock is None
    assert first.decode_time == 0.0
    assert second.decode_time == pytest.approx(first.duration)
    assert first.duration + second.duration == pytest.approx(2.0, abs=0.05)


def test_parse_fragment_default_sample_duration() -> None:
    """Test a run without sample durations falls back to tfhd, then trex."""
    info = cmaf.InitInfo((cmaf.TrackInfo(1, "video", 1000, "hvc1", 64, 64, 40),))
    run = box(b"trun", bytes(4), (25).to_bytes(4, "big"))
    plain = box(b"tfhd", bytes(4), (1).to_bytes(4, "big"))
    stated = box(
        b"tfhd",
        (0x8).to_bytes(4, "big"),
        (1).to_bytes(4, "big"),
        (20).to_bytes(4, "big"),
    )
    moof = box(b"moof", box(b"traf", plain, run))
    assert cmaf.parse_fragment(moof, info) == cmaf.FragmentInfo(1.0, None, None)
    moof = box(b"moof", box(b"traf", stated, run))
    assert cmaf.parse_fragment(moof, info).duration == 0.5


def test_fields_stay_inside_their_box() -> None:
    """Test a short box is refused, not read into the next one."""
    init, fragments = media("hevc_aac")
    info = cmaf.parse_init(init)
    short_prft = box(b"prft", bytes(12))
    with pytest.raises(CmafError, match="truncated"):
        cmaf.parse_fragment(short_prft + fragments[0], info)
    with pytest.raises(CmafError, match="no video track"):
        _ = cmaf.InitInfo(info.tracks[1:]).video


def test_parse_fragment_needs_video() -> None:
    """Test a fragment of another track only is refused."""
    init, fragments = media("hevc_aac")
    tracks = cmaf.parse_init(init).tracks
    other = cmaf.InitInfo((cmaf.TrackInfo(9, "video", 10240, "hvc1", 64, 64),))
    with pytest.raises(CmafError, match="without video"):
        cmaf.parse_fragment(fragments[0], other)
    with pytest.raises(CmafError, match="without video"):
        cmaf.parse_fragment(box(b"mdat"), cmaf.InitInfo(tracks))


@pytest.mark.parametrize("name", ["hevc_aac", "h264_opus"])
def test_truncated_media(name: str) -> None:
    """Test every cut of the media raises CmafError and nothing else."""
    init, fragments = media(name)
    info = cmaf.parse_init(init)
    for end in range(len(init)):
        with pytest.raises(CmafError):
            cmaf.parse_init(init[:end])
    fragment = fragments[0]
    moof_end = fragment.index(b"mdat") - 4
    for end in range(1, moof_end):
        with pytest.raises(CmafError):
            cmaf.parse_fragment(fragment[:end], info)


def test_audio_configuration_cut_at_the_end_of_the_data() -> None:
    """Test an object type cut off in its second byte is refused, not guessed."""

    def esds(configuration: bytes) -> bytes:
        specific = bytes((0x05, len(configuration))) + configuration
        decoder = b"\x40" + bytes(12) + specific
        stream = bytes(3) + bytes((0x04, len(decoder))) + decoder
        return box(b"esds", bytes(4), bytes((0x03, len(stream))), stream)

    whole = esds(b"\xf9\x40")
    assert cmaf._aac_codecs(whole, cmaf._boxes(whole)[0]) == "mp4a.40.42"
    cut = esds(b"\xf9")
    with pytest.raises(CmafError, match="truncated"):
        cmaf._aac_codecs(cut, cmaf._boxes(cut)[0])


def test_parse_init_needs_one_video_track() -> None:
    """Test an initialization segment without or with two video tracks."""
    init, _ = media("hevc_aac")
    top = cmaf._boxes(init)
    moov = next(b for b in top if b.kind == b"moov")
    parts = [init[b.start : b.end] for b in cmaf._children(init, moov)]
    traks = [part for part in parts if part[4:8] == b"trak"]
    rest = [part for part in parts if part[4:8] != b"trak"]
    with pytest.raises(CmafError, match="one video track"):
        cmaf.parse_init(box(b"moov", *rest, traks[1]))
    with pytest.raises(CmafError, match="one video track"):
        cmaf.parse_init(box(b"moov", *rest, traks[0], traks[0]))
    with pytest.raises(CmafError, match="without a moov"):
        cmaf.parse_init(init[: moov.start])


def test_parse_init_rejects_other_codecs() -> None:
    """Test a sample entry the module cannot name is refused."""
    init, _ = media("hevc_aac")
    with pytest.raises(CmafError, match="unsupported video"):
        cmaf.parse_init(init.replace(b"hvcC", b"xxxx"))
    with pytest.raises(CmafError, match="unsupported audio"):
        cmaf.parse_init(init.replace(b"esds", b"xxxx"))
    # A kind that is not one of the known ones, whatever configures it.
    with pytest.raises(CmafError, match="unsupported video"):
        cmaf.parse_init(init.replace(b"hvc1", b"dvh1"))
    with pytest.raises(CmafError, match="unsupported audio"):
        cmaf.parse_init(init.replace(b"mp4a", b"enca"))
    # A known kind with the configuration of another codec.
    h264, _ = media("h264_opus")
    with pytest.raises(CmafError, match="unsupported video"):
        cmaf.parse_init(h264.replace(b"avc1", b"hvc1"))


@pytest.mark.parametrize(
    ("name", "kind", "other", "codecs"),
    [
        ("hevc_aac", b"hvc1", b"hev1", "hev1.1.6.L30.90,mp4a.40.2"),
        ("h264_opus", b"avc1", b"avc3", "avc3.42c00a,Opus"),
    ],
)
def test_parse_init_names_both_kinds_of_a_codec(
    name: str, kind: bytes, other: bytes, codecs: str
) -> None:
    """Test parameter sets in the samples make the same codec under its other name."""
    init, _ = media(name)
    assert cmaf.parse_init(init.replace(kind, other)).codecs == codecs


def test_sample_entry_kind_that_is_no_text() -> None:
    """Test a damaged kind of an HEVC sample entry is refused as any other."""
    init, _ = media("hevc_aac")
    with pytest.raises(CmafError, match="unsupported video"):
        cmaf.parse_init(init.replace(b"hvc1", b"h\xffc1"))


def test_sample_entry_kind_does_not_reach_a_playlist() -> None:
    """Test a kind that would break out of the CODECS attribute is refused."""
    init, _ = media("h264_opus")
    with pytest.raises(CmafError, match="unsupported video") as error:
        cmaf.parse_init(init.replace(b"avc1", b'"\n#X'))
    assert "\n" not in str(error.value)
    with pytest.raises(CmafError, match="unsupported audio") as error:
        cmaf.parse_init(init.replace(b"Opus", b'"\n#X'))
    assert "\n" not in str(error.value)


@pytest.mark.parametrize("name", ["hevc_aac", "h264_opus"])
@pytest.mark.parametrize("value", [0x00, 0x22, 0x80, 0xFF])
def test_damaged_media(name: str, value: int) -> None:
    """Test a changed byte anywhere raises CmafError and nothing else."""
    init, fragments = media(name)
    info = cmaf.parse_init(init)
    for position in range(len(init)):
        damaged = bytearray(init)
        damaged[position] = value
        with contextlib.suppress(CmafError):
            cmaf.cmaf_header(bytes(damaged))
        with contextlib.suppress(CmafError):
            codecs = cmaf.parse_init(bytes(damaged)).codecs
            # What still parses names its codecs in plain text.
            assert codecs.isascii()
            assert codecs.replace(",", "").replace(".", "").isalnum()
    fragment = fragments[0]
    for position in range(fragment.index(b"mdat") - 4):
        damaged = bytearray(fragment)
        damaged[position] = value
        with contextlib.suppress(CmafError):
            cmaf.parse_fragment(bytes(damaged), info)


def test_cmaf_header() -> None:
    """Test the header gains the CMAF brands and keeps the moov box."""
    init, _ = media("hevc_aac")
    header = cmaf.cmaf_header(init + box(b"free", bytes(4)))
    ftyp, moov = cmaf._boxes(header)
    assert (ftyp.kind, moov.kind) == (b"ftyp", b"moov")
    brands = header[ftyp.content + 8 : ftyp.end]
    listed = [brands[i : i + 4] for i in range(0, len(brands), 4)]
    assert listed.count(b"cmfc") == listed.count(b"iso6") == 1
    old = cmaf._boxes(init)[0]
    major = slice(ftyp.content, ftyp.content + 8)
    assert header[major] == init[old.content : old.content + 8]
    assert header[moov.start :] == init[old.end :]
    assert cmaf.cmaf_header(header) == header
    assert cmaf.parse_init(header) == cmaf.parse_init(init)


def test_cmaf_header_without_ftyp() -> None:
    """Test a bare moov box gets an ftyp box."""
    init, _ = media("hevc_aac")
    moov = init[cmaf._boxes(init)[0].end :]
    header = cmaf.cmaf_header(moov)
    assert header == box(b"ftyp", b"iso6", bytes(4), b"iso6", b"cmfc") + moov


@pytest.mark.parametrize("ftyp", [b"", b"iso6", b"iso6" + bytes(3)])
def test_cmaf_header_with_a_truncated_ftyp(ftyp: bytes) -> None:
    """Test an ftyp box without its brand and version raises CmafError."""
    init, _ = media("hevc_aac")
    moov = init[cmaf._boxes(init)[0].end :]
    with pytest.raises(CmafError, match="ftyp"):
        cmaf.cmaf_header(box(b"ftyp", ftyp) + moov)


def test_names() -> None:
    """Test the object names of a rendition."""
    assert cmaf.segment_name(0) == "segment_1001.m4s"
    assert cmaf.segment_name(9) == "segment_1010.m4s"
    assert cmaf.init_name("high") == "high.init"
    with pytest.raises(CmafError, match="count from 0"):
        cmaf.segment_name(-1)
