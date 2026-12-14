"""SRP-6a pair-setup controllers for tests, one per proof encoding.

Apple's HomeKit ADK (``PAL/Crypto/OpenSSL/HAPOpenSSL.c``) pads A and B to the
group length in ``u`` and pads A in ``HAMK``, but hashes A and B into the proof
``M`` and S into the session key K without leading zero bytes. K is the full
64-byte SHA-512 digest.
"""

from collections.abc import Callable
from dataclasses import dataclass, replace
import hashlib

from pyhap.params import get_srp_context

CTX = get_srp_context(3072, hashlib.sha512, 16)
N, G = CTX["N"], CTX["g"]
WIDTH = CTX["N_len"] // 8  # 384 bytes
USERNAME, PASSWORD = b"Pair-Setup", b"123-45-543"
SALT = bytes(range(1, 17))

Encode = Callable[[bytes], bytes]


def digest(*parts: bytes) -> bytes:
    return hashlib.sha512(b"".join(parts)).digest()


def pad(value: bytes) -> bytes:
    """Return value padded to the group length."""
    return value.rjust(WIDTH, b"\x00")


def strip(value: bytes) -> bytes:
    """Return value without leading zero bytes."""
    return value.lstrip(b"\x00")


def same(value: bytes) -> bytes:
    """Return value as sent or received."""
    return value


@dataclass(frozen=True)
class Convention:
    """How a controller encodes A, B, S, K and M in its hashes and on the wire.

    Each field applies to the bytes the controller sends or receives (A, B,
    salt), to S padded to the group length, or to a 64-byte digest (K, M).
    """

    send_A: Encode = pad
    u_A: Encode = pad
    u_B: Encode = pad
    salt: Encode = same
    S_in_K: Encode = strip
    K: Encode = same  # in M, in HAMK and in the HKDF keys
    M_A: Encode = strip
    M_B: Encode = strip
    HAMK_A: Encode = pad
    HAMK_M: Encode = same
    send_M: Encode = same


ADK = Convention()

# Controllers, by the encoding their source code uses.
CONVENTIONS = {
    "ADK": ADK,
    "ADK-short-A": replace(ADK, send_A=strip),
    # Mirrors HAP-python's accessory before the ADK encoding.
    "earlier-HAP-python": replace(ADK, K=strip, M_A=same, M_B=same, HAMK_A=same),
    # aiohomekit 4.0.1 crypto/srp.py SrpClient.
    "aiohomekit-4.0.1": replace(
        ADK, u_B=same, S_in_K=pad, M_A=same, M_B=same, HAMK_A=same
    ),
    # fast-srp-hap 2.0.5 src/srp.ts Client.
    "fast-srp": replace(ADK, S_in_K=pad, M_A=same, M_B=same, HAMK_A=same),
    # aiohomekit main after Jc2k/aiohomekit#628.
    "aiohomekit-main": replace(ADK, S_in_K=pad, M_A=same, M_B=pad, HAMK_A=same),
    # homekit_python homekit/crypto/srp.py SrpClient and protocol/__init__.py.
    "homekit_python": Convention(
        send_A=strip,
        u_A=strip,
        u_B=strip,
        salt=strip,
        K=strip,
        HAMK_A=strip,
        HAMK_M=strip,
        send_M=strip,  # in M3, protocol/__init__.py
    ),
    # Sends A padded and hashes it padded, otherwise like the ADK.
    "padded-A": replace(ADK, M_A=same, HAMK_A=same),
}

# Pairings the accessory rejects. homekit_python hashes a short A into u
# without padding (RFC 5054 and the ADK pad it), so S differs. The accessory
# never sends a short B when it draws b itself; the B cases send one through
# an explicit b, and these controllers then hash it differently: into u as
# received (aiohomekit 4.0.1, homekit_python) or padded into M (aiohomekit main).
# homekit_python also sends M without leading zero bytes, and the accessory
# compares 64-byte proofs. All of these were rejected before this change too.
REJECTED = {
    ("homekit_python", "A"),
    ("homekit_python", "AK"),
    ("homekit_python", "M"),
    ("aiohomekit-4.0.1", "B"),
    ("aiohomekit-4.0.1", "BS"),
    ("aiohomekit-main", "B"),
    ("aiohomekit-main", "BS"),
    ("homekit_python", "B"),
    ("homekit_python", "BS"),
}


@dataclass(frozen=True)
class Proof:
    A: bytes  # as sent
    M: bytes  # as sent
    HAMK: bytes  # as the controller expects it
    K: bytes  # as the controller derives the HKDF keys from it


def int_bytes(value: int) -> bytes:
    return value.to_bytes(WIDTH, "big")


def prove(convention: Convention, a: int, salt: bytes, wire_B: bytes) -> Proof:
    """Return the controller's proof for secret a and the accessory's salt and B."""
    c = convention
    A = c.send_A(int_bytes(pow(G, a, N)))
    B = int.from_bytes(wire_B, "big")
    k = int.from_bytes(digest(int_bytes(N), pad(b"\x05")), "big")
    x = int.from_bytes(digest(c.salt(salt), digest(USERNAME, b":", PASSWORD)), "big")
    u = int.from_bytes(digest(c.u_A(A), c.u_B(wire_B)), "big")
    S = pow(B - k * pow(G, x, N), a + u * x, N)
    K = c.K(digest(c.S_in_K(int_bytes(S))))
    group = bytes(
        n ^ g for n, g in zip(digest(int_bytes(N)), digest(b"\x05"), strict=True)
    )
    M = digest(group, digest(USERNAME), c.salt(salt), c.M_A(A), c.M_B(wire_B), K)
    return Proof(A, c.send_M(M), digest(c.HAMK_A(A), c.HAMK_M(M), K), K)


# Secrets (a, b) for salt SALT for which exactly the named values among A, B,
# S, K and the ADK's M and HAMK start with a zero byte; each one happens 1
# time in 256. Found by search.
A_SECRET = 10**30
LEADING_ZERO = {
    "A": (A_SECRET + 865, 1),
    "B": (A_SECRET, 1675),
    "S": (A_SECRET, 136),
    "K": (A_SECRET, 362),
    "AK": (A_SECRET + 865, 15),
    "BS": (A_SECRET, 17820),
    "M": (A_SECRET, 174),
    "HAMK": (A_SECRET, 533),
}
