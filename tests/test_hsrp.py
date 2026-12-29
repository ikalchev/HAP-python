"""Tests for pyhap.hsrp."""

from collections.abc import Callable
from dataclasses import replace
import hashlib
from hmac import compare_digest

import pytest

from pyhap.hsrp import Server, bytes_to_long
from pyhap.params import get_srp_context
from pyhap.util import long_to_bytes

from .srp_controller import (
    A_SECRET,
    ADK,
    CONVENTIONS,
    CTX,
    LEADING_ZERO,
    PASSWORD,
    REJECTED,
    SALT,
    USERNAME,
    Proof,
    int_bytes,
    pad,
    prove,
    strip,
)

DUMMY_A = b"Ve\xce\xd4\x90LExKD\x9d7\x16\\@\xb6\xb8\x9f\x01\x1a]\x86\xa4\x1c"


def test_srp_basic() -> None:
    ctx = get_srp_context(3072, hashlib.sha512, 16)
    b = 191304991611724068381190663629083136274
    s = long_to_bytes(227710976386754876301088769828140156049)
    verifier = Server(ctx, b"Pair-Setup", b"123-45-543", s=s, b=b)
    verifier.set_A(DUMMY_A)

    # No session key is held before a proof is accepted.
    assert verifier.K is None
    assert verifier.Kb is None
    assert (
        verifier.k
        == 8891118944006259431156568541843809053371474718154946070525699599564743247786811275097952247025117806925219847643897478119979876683245412022290811230509536  # noqa: E501  # SRP test vector
    )
    assert (
        verifier.M
        == b"\xafnZ\xef\x8e\x84\xbe\xaa\xe2M}5'\x0c\xb8\xb9\x07\x13\xa3t\xbbfOL\x059"
        b"\xa3T\xaf\x021"
        b"\x05\xf7*\xdb]\xa3]\x92\xbc\xa7\x0ed\xc1C\x88W\x0b\xe7n\xe6|\x1e\xb4\xf9pUc"
        b"\xa2\x8d\x05\xd7\xabI"
    )
    assert (
        verifier.S
        == 74327940101639752536537640881643581886247890122995727869092918508085397047960192114187184206420245499227933354038262980545757154896143196917567791395562849790585173129051928488506985432588320936161016609993624725221069849383124728580710793131421162926844621384309691065416908669855286020750380619018007734494245389837285359061649585082978114606737696983003789452193299203880220013003551748645087934186574940836315605161763958706985646740794424371115818479937015467439653789667600114913036877616558029128521276071759153575011083182650027094873442901697309464533625147028860476977419766721379872518101123122550406587162809198793634217353529574423908555799363233330194347012490634061830786590780000201696990820985363093141614397601285773980430681705777477946555312165250133963931282621724675380164859592461132141730419315498467050491890312826221069184134326282895963295397215898192608240385050625017941322853973472354023693355  # noqa: E501  # SRP test vector
    )
    assert verifier.get_challenge() == (
        s,
        2149981971605054722971448928513305504744266471818820776094113337432031877014471028912971746321748621185649001880451734094103311676264091997241948096711710461140721738956497494552388614895831596671069609694220554015991913746528757304239759620571367574036184864989138266792823575841594621160010011666017298902208272126405229578664943728094068949021795802799552486045670159066273942547651088762352104942364707580142387716636468281068738042936130578774565386637668610429058884417819388838110075674266297699354845325023954873162742733169560666501210723876454859556564325607870517213063038111644227553599978606540729093082921723443122696487068510228710655880466038292327450357013882323502992655150615829432843408599038481983277372215619348128412279375677793332715557041679298014663382481619951610899087031959653365603032111634191603851554865349816117884573658915813848292512124719015181912892538210471183790840676306564839828444134,
    )
    assert verifier.b == b
    assert (
        verifier.v
        == 1800954445588585461785592179273284825501707649217210015435034845050179016324355419526711292364866248346582448660643272322280999760562622718989053886869428917425675795172391329924178337579968214001782222575897907780437717763112406095878356902641567396545009429496128133564692965499069074320017151157469160990771527712530637370897276672652870613312504255873634362188551282649472569433062597795005057270622772410668342950279555516133010272639201733492626622809480021268951287298118968011031850511105359580984350020671780470982743318615303989055956125558514263378948829479434245711743458681522240763520911255733079164391662778946744155477806679057949726211652108387739564473209550264487697151825509058193841809273482575660658239177704074882302955007248950743262054925817705066654613816236610736311934089570249355454459951577900707115340781119430461780455828980205046091360390327787803271426555681638302650021637121212829077894589  # noqa: E501  # SRP test vector
    )
    assert (
        verifier.N
        == 5809605995369958062791915965639201402176612226902900533702900882779736177890990861472094774477339581147373410185646378328043729800750470098210924487866935059164371588168047540943981644516632755067501626434556398193186628990071248660819361205119793693985433297036118232914410171876807536457391277857011849897410207519105333355801121109356897459426271845471397952675959440793493071628394122780510124618488232602464649876850458861245784240929258426287699705312584509625419513463605155428017165714465363094021609290561084025893662561222573202082865797821865270991145082200656978177192827024538990239969175546190770645685893438011714430426409338676314743571154537142031573004276428701433036381801705308659830751190352946025482059931306571004727362479688415574702596946457770284148435989129632853918392117997472632693078113129886487399347796982772784615865232621289656944284216824611318709764535152507354116344703769998514148343807  # noqa: E501  # SRP test vector
    )
    assert verifier.g == 5

    # The ADK computes HAMK = H(PAD(A) | M | K), also for a short A.
    assert verifier.verify(verifier.M) == bytes.fromhex(
        "1c2758dfa9779bb7ba40d9c6572c504aeb12fe1957fdec2ab639a5c486db50f2"
        "cf4abb9bb06aa74fe00a142125e24f618821f784649fe63d83e48a19768ef27d"
    )
    # The accepted proof sets the session key...
    assert (
        verifier.K
        == 7776966363435436003301596680621751479448170893927097125414524508260409807602643597201957531811064094375727460485526402929080964822225092649470633176208468  # noqa: E501  # SRP test vector
    )
    # ...and a refused proof clears it again.
    assert verifier.verify(b"wrong") is None
    assert verifier.K is None
    assert verifier.Kb is None


# K, M and HAMK computed by Apple's HomeKit ADK (commit fb201f9): the
# HAP_srp_* functions of PAL/Crypto/OpenSSL/HAPOpenSSL.c, compiled unchanged
# and called as HAP/HAPPairingPairSetup.c calls them, for salt SALT, setup
# code PASSWORD and the secrets in LEADING_ZERO.
ADK_VECTORS = {
    "A": (
        "4b5baa7952b5045bf1b74cfb50ded0b7d9b199de3eb7afcb40d0b800f06cd853"
        "07c7adb2d7d4fd7d9885bc7a0f7e0dc37d3d2fdc473dedef3e3401619eb50535",
        "140fcf4a994cd8e0d3eed07acb88436cc3a451dd39b5f4e7ee1d47e014c098da"
        "1f0dcb76f00b77ced5771d74b7ee36caa01687f2c389b8c85bbd6a60e7043a9d",
        "d15230f64a902fcf33eb0101f95d04155e68f7e37659a484158e7ecb89ff9f53"
        "335a9cc51509579d3cf54b97ef293cbe176ac11ede7345e0ce07989f75fb0d65",
    ),
    "B": (
        "239e9984598404d19ea23e185da80f1888b40865017dd936852e4f4b6358d221"
        "61c16a7f23558dc8b0f179b6caf83f13a47ac1a1651184eca838f2450cef11eb",
        "044c0201c753801e09ee6135fc7cc9c0b22c4750c3cf88077118e250c77d414d"
        "f9bfdbd98611b4dab3fc2ba9ab43385db9fb28a4499804f2bee5a8df1c5072cb",
        "29b00575cb1a75ceabd8be4d18f98e83da6c8e92e2c2dce7be00bf16bd852172"
        "728907a33ec22ecb4d2409b321e166cd179dbd3895d4c92e9733dab2c5539655",
    ),
    "S": (
        "bd7d4e2e39de92ee0e62a527d3d2008301044aaeea099bcfadac17e6ce110e71"
        "f1218070016e575ffc02bde9036e2f5a12410f45b08111aed99e2d39ba51ac06",
        "1803addfe29d9d8dbc04e31d285ec4fc122748e16a3aa026d9508d4102e3f628"
        "906bc9d089044fe5cdbe468bb92011226578777e5bc722a4b08a7e8594876533",
        "d3c49dc2d4841da9699712a0b8d77f0f3b334d1010db11a5da9f159c523bd2c4"
        "a2e1d06c949067e990adb0bf5c14b7a918191bb07fe6a3125be9e091a8a41164",
    ),
    "K": (
        "00ce1cc668a41b660530bf15ea8d812dc2210ed85fc557919f915eeb46b3ae61"
        "bdaa810b428104a21c21c1eff63580caccb51bb40c5672d99bc219341b02213f",
        "79daa0f123e54426f886fdcb3a4bc8e88633321fd58517a2d260982df1f28976"
        "07b51db43492353a6fff3a96944c007bca5db8ed9262b84d51a8e64afd98bf31",
        "e31c52562d1f05a834ce985cac377aadec4008e60e13d763ead408b9ea1bbb2c"
        "87deb545f1de3b8c09f7387d15feca9f3aa705cd031f287f68800b251d412e6d",
    ),
    "M": (
        "b8a3a96f6c2572f4d4a376cfbb4034b5ebc98eb8a41cb0ce9456b75124daec28"
        "b61341390e411fae5e9498d677b9bcd04abed2da1cd232079a418f0dd78b9dd0",
        "00f14a5d00e22046200835ff4e68127ffe6b85fc52e3d307394e6118e6b63111"
        "88ba08c3fcd835c8bbc85a2b2a4119f31632257561aed482792afe914709e576",
        "95a9155a451ec438c4f6102997001c5918c552e9379f409aba999891d2d0ba06"
        "18e61874b9afe311a7a60a04259fa18a8a4992c6bff4b52ae5c2e59cba87f62d",
    ),
    "HAMK": (
        "a7d502b4eec2a12bd459fc1b6c9d8c907e1782fd3bcc78f4b34c49850d4021c1"
        "de13665400771bbad117f3c7cb26596c31b0e646e97b287dca23fabf1a2fc96d",
        "7bfe1aa731819ea73afffd94c255c7f97daa70f64eaf7073f86a395e6975490e"
        "894397a41660d2b337d046f49f7a9bcffab94773ca8737ae01f9af4cca9c871a",
        "00629d7b711cdb242c3331add5ef3fda782f2f5d1dab0b4e560c9a59b08320ed"
        "35e9a7b3894c202652bb8155e7b5493366e1e78e1cc14097815f144eba792ede",
    ),
}


@pytest.mark.parametrize(
    ("case", "send_A"),
    [("A", pad), ("A", strip), *((case, pad) for case in ("B", "S", "K", "M", "HAMK"))],
    ids=["A-padded", "A-stripped", "B", "S", "K", "M", "HAMK"],
)
def test_srp_matches_adk(case: str, send_A: Callable[[bytes], bytes]) -> None:
    """Verify K, M and HAMK match the ADK when one value starts with a zero byte."""
    a, b = LEADING_ZERO[case]
    server = Server(CTX, USERNAME, PASSWORD, s=SALT, b=b)
    server.set_A(send_A(int_bytes(pow(CTX["g"], a, CTX["N"]))))
    K, M, HAMK = (bytes.fromhex(value) for value in ADK_VECTORS[case])
    # The proofs are public and set by set_A; the session key is held only
    # once the proof is verified.
    assert (server.M, server.HAMK) == (M, HAMK)
    assert server.Kb is None
    assert server.verify(M) == HAMK
    assert (server.Kb, server.K) == (K, int.from_bytes(K, "big"))


PAIRING_CASES = [
    pytest.param(name, case, id=f"{name}-{case}")
    for name in CONVENTIONS
    for case in LEADING_ZERO
    if (name, case) not in REJECTED
]


def _server_and_proof(name: str, case: str) -> tuple[Server, Proof]:
    a, b = LEADING_ZERO[case]
    server = Server(CTX, USERNAME, PASSWORD, s=SALT, b=b)
    proof = prove(CONVENTIONS[name], a, server.s, server.Bb)
    server.set_A(proof.A)
    return server, proof


@pytest.mark.parametrize(("name", "case"), PAIRING_CASES)
def test_srp_accepts_controller_encoding(name: str, case: str) -> None:
    """Verify the proof is accepted and K and HAMK follow the matched encoding."""
    server, proof = _server_and_proof(name, case)
    assert server.verify(proof.M) == proof.HAMK
    assert (server.M, server.Kb, server.HAMK) == (proof.M, proof.K, proof.HAMK)
    assert server.K == int.from_bytes(proof.K, "big")


@pytest.mark.parametrize(("name", "case"), PAIRING_CASES)
def test_srp_rejects_corrupted_proof(name: str, case: str) -> None:
    """Verify a proof with one changed byte is rejected and changes nothing."""
    server, proof = _server_and_proof(name, case)
    before = (server.M, server.Kb, server.HAMK)
    for i in (0, len(proof.M) - 1):
        corrupted = bytearray(proof.M)
        corrupted[i] ^= 1
        assert server.verify(bytes(corrupted)) is None
    assert server.verify(proof.M[:-1]) is None
    assert (server.M, server.Kb, server.HAMK) == before


def test_srp_refused_proof_leaves_no_session_key() -> None:
    """Verify no session key is held without an accepted proof.

    GHSA-pf94-f6m7-88cc: ``set_A`` stored the session key before the proof
    was checked and a refused proof kept it, so the pair-setup M5 step -
    which only checks the key - completed pairing after a refused M3 and
    served as an oracle for guessing the setup code, uncounted by the
    pair-setup lockout.
    """
    server, proof = _server_and_proof("ADK", "A")
    assert server.K is None
    assert server.Kb is None
    assert server.verify(proof.M) == proof.HAMK
    assert server.Kb == proof.K
    # A proof refused afterwards clears the key again.
    assert server.verify(bytes(64)) is None
    assert server.K is None
    assert server.Kb is None
    # A new A starts without a key as well.
    server.set_A(proof.A)
    assert server.K is None
    assert server.Kb is None


def test_srp_rejects_padding_a_sent_short() -> None:
    """Verify a proof over a padded A is rejected if A was sent without padding.

    The accessory hashes A as received in the padded-A encodings, so it does
    not accept an encoding that pads an A the controller sent without padding.
    """
    a, b = LEADING_ZERO["A"]
    server = Server(CTX, USERNAME, PASSWORD, s=SALT, b=b)
    proof = prove(replace(ADK, send_A=strip, M_A=pad), a, SALT, server.Bb)
    server.set_A(proof.A)
    assert server.verify(proof.M) is None


def test_srp_verify_before_set_a() -> None:
    """Verify a proof before A is received is rejected, as before."""
    assert Server(CTX, USERNAME, PASSWORD, s=SALT).verify(b"\x00" * 64) is None


def test_srp_short_a_gets_adk_hamk() -> None:
    """Verify a proof that fits two transcripts gets the ADK transcript's HAMK.

    For an A sent without its leading zero byte, earlier HAP-python's M and K
    equal the ADK's, but it hashed the short A into HAMK and the ADK hashes it
    padded. The proof cannot tell them apart, so the ADK transcript wins and a
    controller that hashes the short A into HAMK now rejects the reply.
    """
    a, b = LEADING_ZERO["A"]
    server = Server(CTX, USERNAME, PASSWORD, s=SALT, b=b)
    adk = prove(replace(ADK, send_A=strip), a, SALT, server.Bb)
    earlier = replace(CONVENTIONS["earlier-HAP-python"], send_A=strip)
    legacy = prove(earlier, a, SALT, server.Bb)
    assert (legacy.A, legacy.M, legacy.K) == (adk.A, adk.M, adk.K)
    server.set_A(adk.A)
    assert server.verify(legacy.M) == adk.HAMK != legacy.HAMK


@pytest.mark.parametrize(("send_A", "accepted"), [(pad, True), (strip, False)])
def test_srp_padded_s_needs_full_width_a(
    send_A: Callable[[bytes], bytes], accepted: bool
) -> None:
    """Verify the K = H(PAD(S)) transcript is accepted only for a 384-byte A.

    aiohomekit 4.0.1 and fast-srp-hap send A padded; the accessory does not
    accept their encoding over an A sent without padding.
    """
    a, b = LEADING_ZERO["A"][0], 132  # A and S start with a zero byte
    server = Server(CTX, USERNAME, PASSWORD, s=SALT, b=b)
    proof = prove(replace(CONVENTIONS["fast-srp"], send_A=send_A), a, SALT, server.Bb)
    server.set_A(proof.A)
    assert len(proof.A) == (384 if accepted else 383)
    assert server.verify(proof.M) == (proof.HAMK if accepted else None)


@pytest.mark.parametrize(
    ("name", "accepted"), [("ADK", True), ("homekit_python", False)]
)
def test_srp_salt_with_leading_zero(name: str, accepted: bool) -> None:
    """Verify a salt that starts with a zero byte, as before.

    homekit_python hashes the salt without leading zero bytes, so it fails;
    this was so before the ADK encoding too.
    """
    salt = b"\x00" + SALT[1:]
    server = Server(CTX, USERNAME, PASSWORD, s=salt, b=1)
    proof = prove(CONVENTIONS[name], A_SECRET, salt, server.Bb)
    server.set_A(proof.A)
    assert server.verify(proof.M) == (proof.HAMK if accepted else None)


def test_srp_compares_every_transcript(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify verify() compares M with every transcript's proof, whichever matches."""
    calls = []

    def recording_compare_digest(a: bytes, b: bytes) -> bool:
        calls.append((a, b))
        return compare_digest(a, b)

    monkeypatch.setattr("pyhap.hsrp.compare_digest", recording_compare_digest)
    # With A and K starting with a zero byte, the three transcripts differ.
    server, _ = _server_and_proof("ADK", "AK")
    a = LEADING_ZERO["AK"][0]
    names = ("ADK", "earlier-HAP-python", "fast-srp")
    proofs = [prove(CONVENTIONS[name], a, SALT, server.Bb).M for name in names]
    assert len(set(proofs)) == 3
    for M in (*proofs, bytes(64)):
        calls.clear()
        assert (server.verify(M) is None) == (M not in proofs)
        assert calls == [(M, proof) for proof in proofs]


def test_srp_redraws_b_with_leading_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify a random b whose B starts with a zero byte is drawn again."""
    # B for these b starts 00 6d and 00 84: the second byte's top bit set or not.
    short_b, short_b_high, full_b = LEADING_ZERO["B"][1], 2774, LEADING_ZERO["A"][1]
    draws = [short_b, short_b_high, full_b]
    monkeypatch.setattr("pyhap.hsrp._random_secret", lambda length: draws.pop(0))
    server = Server(CTX, USERNAME, PASSWORD, s=SALT)
    assert (server.b, len(server.Bb), draws) == (full_b, CTX["N_len"] // 8, [])
    # A given b is kept, so tests can still send a short B.
    assert len(Server(CTX, USERNAME, PASSWORD, s=SALT, b=short_b).Bb) == 383


def test_srp_rejects_invalid_a() -> None:
    """Verify A values divisible by N are rejected (RFC 5054 section 2.5.1.3).

    A == 0 (or any multiple of N) makes the premaster secret publicly known,
    which lets an attacker forge the SRP proof and bypass pairing entirely.
    """
    ctx = get_srp_context(3072, hashlib.sha512, 16)
    verifier = Server(ctx, b"Pair-Setup", b"123-45-543")

    with pytest.raises(ValueError):
        verifier.set_A(b"")

    with pytest.raises(ValueError):
        verifier.set_A(b"\x00")

    with pytest.raises(ValueError):
        verifier.set_A(long_to_bytes(verifier.N))

    # A valid A is still accepted.
    verifier.set_A(DUMMY_A)
    assert verifier.A == bytes_to_long(DUMMY_A)


def test_srp_rejects_oversized_a() -> None:
    """Verify an A longer than the group is rejected.

    TLV fragments let a peer send arbitrarily large values, whose big-int
    arithmetic in the modexp only burns CPU.
    """
    ctx = get_srp_context(3072, hashlib.sha512, 16)
    verifier = Server(ctx, b"Pair-Setup", b"123-45-543")

    with pytest.raises(ValueError):
        verifier.set_A(b"\x01" * (verifier.N_len // 8 + 1))

    # A value padded to exactly the group length is still accepted.
    full_a = b"\x01" * (verifier.N_len // 8)
    verifier.set_A(full_a)
    assert verifier.A == bytes_to_long(full_a)
