# Server Side SRP implementation

from hmac import compare_digest
import os
from typing import Any, cast

from .util import long_to_bytes


def bytes_to_long(s: bytes) -> int:
    # Bytes should be interpreted from left to right, hence the byteorder
    return int.from_bytes(s, byteorder="big")


def _random_secret(length: int) -> int:
    """Return a random secret of length bytes, as an integer."""
    return bytes_to_long(os.urandom(length))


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

    The proof encodings of some other controllers are accepted too (see
    ``verify()``). After ``verify()`` returns HAMK, ``Kb`` holds the session
    key bytes of the matched transcript; for the ADK transcript, the full
    64-byte digest, which can start with a zero byte. Callers derive the
    pair-setup keys from ``Kb``.

    ``set_A()`` sets only the public proofs ``M`` and ``HAMK`` - both cross
    the wire in clear during pairing. The session key ``K`` and ``Kb`` are
    held only after ``verify()`` accepts a proof, and a refused proof clears
    them, so no pair-setup step can use a key whose proof was not verified
    (GHSA-pf94-f6m7-88cc).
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
        self.b = b or _random_secret(ctx["secret_len"])
        self.B = self._derive_B()
        # aiohomekit 4.0.1 hashes B into u as received, not padded, so draw a
        # random B without a leading zero byte (1 draw in 256 is redone).
        while not b and self.B.bit_length() <= self.N_len - 8:
            self.b = _random_secret(ctx["secret_len"])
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
        self._transcripts: list[tuple[bytes, bytes, bytes]] = []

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
        # A new A starts without a session key, whatever the outcome below:
        # the key is held only after verify() accepts a proof.
        self.K = None
        self.Kb = None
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
        K = self._digest(self.Sb)
        # The (M, K, HAMK) transcripts whose proof M is accepted, ADK first:
        # when several transcripts share M, the ADK's K and HAMK win. They
        # differ only in leading zero bytes of A, B, S and K, which controllers
        # encode differently; all prove the same password, so accepting several
        # adds no password guesses. B never starts with a zero byte when b is
        # drawn here, so its stripped and padded forms are equal.
        self._transcripts = [
            # Apple's HomeKit ADK: K is the full digest of S without leading
            # zero bytes; M hashes A and B without leading zero bytes, and
            # HAMK hashes A padded to the group length.
            self._transcript(bytes_A.lstrip(b"\x00"), self.Bb, K, self._padN(bytes_A)),
            # Earlier HAP-python and homekit_python: A as received, K without
            # leading zero bytes.
            self._transcript(bytes_A, self.Bb, K.lstrip(b"\x00"), bytes_A),
        ]
        if len(bytes_A) == self.N_len // 8:
            # aiohomekit 4.0.1 and fast-srp-hap send A padded: A as received,
            # K = H(S padded to the group length).
            K_padded_S = self._digest(self._padN(self.Sb))
            self._transcripts.append(
                self._transcript(bytes_A, self.Bb, K_padded_S, bytes_A)
            )
        # Only the public proofs are set here; the session key stays unset
        # until verify() accepts a proof (see the class docstring).
        self.M, _, self.HAMK = self._transcripts[0]

    def _transcript(
        self, A_in_M: bytes, B_in_M: bytes, K: bytes, A_in_HAMK: bytes
    ) -> tuple[bytes, bytes, bytes]:
        M = self._get_M(A_in_M, B_in_M, K)
        return M, K, self._digest(A_in_HAMK + M + K)

    def _use(self, transcript: tuple[bytes, bytes, bytes]) -> None:
        self.M, self.Kb, self.HAMK = transcript
        self.K = bytes_to_long(self.Kb)

    def get_challenge(self) -> tuple[bytes, Any]:
        return (self.s, self.B)

    def verify(self, M: bytes) -> Any | None:
        """Return HAMK if M is a valid proof, else None.

        M is compared with the proof of every transcript. If it matches one
        other than Apple's HomeKit ADK one, M, K, Kb and HAMK switch to that
        transcript's values. When no proof matches, the session key K and Kb
        are cleared: a refused proof leaves no key material behind.
        """
        match = None
        for transcript in self._transcripts:
            # Compare with every transcript, whichever matches.
            if compare_digest(M, transcript[0]) and match is None:
                match = transcript
        if match is None:
            self.K = None
            self.Kb = None
            return None
        self._use(match)
        return self.HAMK
