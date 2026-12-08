"""SRP-6a pair-setup controllers for tests, one per proof encoding.

Apple's HomeKit ADK (``PAL/Crypto/OpenSSL/HAPOpenSSL.c``) pads A and B to the
group length in ``u`` and pads A in ``HAMK``, but hashes A and B into the proof
``M`` and S into the session key K without leading zero bytes. K is the full
64-byte SHA-512 digest.
"""

from collections.abc import Callable
from dataclasses import dataclass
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
    """How a controller encodes A, B, S, K and M in its hashes.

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


ADK = Convention()


@dataclass(frozen=True)
class Proof:
    A: bytes  # as sent
    M: bytes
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
    return Proof(A, M, digest(c.HAMK_A(A), c.HAMK_M(M), K), K)


# Secrets (a, b) for salt SALT for which exactly one of A, B, S, K and the
# ADK's M and HAMK starts with a zero byte; each case happens 1 time in 256.
# Found by search.
A_SECRET = 10**30
LEADING_ZERO = {
    "A": (A_SECRET + 865, 1),
    "B": (A_SECRET, 1675),
    "S": (A_SECRET, 136),
    "K": (A_SECRET, 362),
    "M": (A_SECRET, 174),
    "HAMK": (A_SECRET, 533),
}
