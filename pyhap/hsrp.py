# Server Side SRP implementation

import os
from typing import Any, cast

from .util import long_to_bytes


def bytes_to_long(s: bytes) -> int:
    # Bytes should be interpreted from left to right, hence the byteorder
    return int.from_bytes(s, byteorder="big")


# b    Secret ephemeral values (long)
# A    Public ephemeral values (long)
# Ab   Public ephemeral values (bytes)
# B    Public ephemeral values (long)
# Bb   Public ephemeral values (bytes)
# g    A generator modulo N (long)
# gb   A generator modulo N (bytes)
# I    Username (bytes)
# k    Multiplier parameter (long)
# N    Large safe prime (long)
# Nb   Large safe prime (bytes)
# p    Cleartext Password (bytes)
# s    Salt (bytes)
# u    Random scrambling parameter (bytes)
# v    Password verifier (long)


class Server:
    """Server side of SRP-6a pair-setup, in the encoding of Apple's HomeKit ADK.

    After ``set_A()``, ``Kb`` holds the session key bytes: the full 64-byte
    digest, which can start with a zero byte. Callers derive the pair-setup
    keys from ``Kb``; ``get_session_key()`` returns the same key as an integer,
    which loses leading zero bytes.
    """

    def __init__(
        self,
        ctx: dict[str, Any],
        u: bytes,
        p: bytes,
        s: bytes | None = None,
        v: int | None = None,
        b: int | None = None,
    ) -> None:
        self.hashfunc = ctx["hashfunc"]
        self.N = ctx["N"]
        self.Nb = long_to_bytes(self.N)
        self.g = ctx["g"]
        self.gb = long_to_bytes(self.g)
        self.N_len = ctx["N_len"]
        self.s: bytes = s or os.urandom(ctx["salt_len"])
        self.I = u  # noqa: E741
        self.p = p
        self.v = v or self._get_verifier()
        self.k = self._get_k()
        self.b = b or bytes_to_long(os.urandom(ctx["secret_len"]))
        self.B = self._derive_B()
        self.Bb = long_to_bytes(self.B)

        self.Ab = None
        self.A = None
        self.S = None
        self.Sb = None
        self.K: Any | None = None
        self.Kb = None
        self.M = None
        self.u = None
        self.HAMK: Any | None = None

    def _digest(self, data: bytes) -> bytes:
        return cast(bytes, self.hashfunc(data).digest())

    def _hexdigest_int16(self, data: Any) -> int:
        return int(cast(str, self.hashfunc(data).hexdigest()), 16)

    def _derive_B(self) -> Any:
        return (self.k * self.v + pow(self.g, self.b, self.N)) % self.N

    def _get_private_key(self) -> Any:
        return self._hexdigest_int16(self.s + self._digest(self.I + b":" + self.p))

    def _get_verifier(self) -> Any:
        return pow(self.g, self._get_private_key(), self.N)

    def _get_k(self) -> int:
        return self._hexdigest_int16(self.Nb + self._padN(self.gb))

    def _padN(self, bytestr: Any) -> Any:
        return bytestr.rjust(self.N_len // 8, b"\x00")

    def _derive_premaster_secret(self) -> Any:
        self.u = self._hexdigest_int16(self._padN(self.Ab) + self._padN(self.Bb))
        Avu = self.A * pow(self.v, self.u, self.N)
        return pow(Avu, self.b, self.N)

    def _get_M(self, A: bytes, B: bytes, K: bytes) -> bytes:
        hN = self._digest(self.Nb)
        hG = self._digest(self.gb)
        hGroup = bytes(hN[i] ^ hG[i] for i in range(0, len(hN)))
        hU = self._digest(self.I)
        return self._digest(hGroup + hU + self.s + A + B + K)

    def set_A(self, bytes_A: bytes) -> None:
        if len(bytes_A) > self.N_len // 8:
            # A must be a single group element padded to the group length;
            # TLV fragments let a peer send arbitrarily large values whose
            # big-int arithmetic only burns CPU.
            raise ValueError(f"Client public key A longer than {self.N_len // 8} bytes")
        A = bytes_to_long(bytes_A)
        if A % self.N == 0:
            # RFC 5054 section 2.5.1.3: the server MUST abort if A % N == 0.
            # With A == 0 the premaster secret S = pow(A * v**u, b, N) is 0
            # and the session key becomes public knowledge, letting an
            # attacker forge the SRP proof and bypass pairing entirely.
            raise ValueError("Invalid client public key A: A mod N == 0")
        self.A = A
        self.Ab = bytes_A
        self.S = self._derive_premaster_secret()
        self.Sb = long_to_bytes(self.S)
        # Like Apple's HomeKit ADK: K is the full 64-byte digest of S without
        # leading zero bytes; M hashes A and B without leading zero bytes, and
        # HAMK hashes A padded to the group length.
        self.Kb = self._digest(self.Sb)
        self.K = bytes_to_long(self.Kb)
        self.M = self._get_M(bytes_A.lstrip(b"\x00"), self.Bb, self.Kb)
        self.HAMK = self._get_HAMK(self._padN(bytes_A), self.M, self.Kb)

    def _get_HAMK(self, A: bytes, M: bytes, K: bytes) -> bytes:
        return self._digest(A + M + K)

    def get_challenge(self) -> tuple[bytes, Any]:
        return (self.s, self.B)

    def verify(self, M: bytes) -> Any | None:
        return self.HAMK if self.M == M else None

    def get_session_key(self) -> Any | None:
        return self.K
