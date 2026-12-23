"""What a home hub provisions for the clip upload (internal)."""

from __future__ import annotations

import base64
from dataclasses import dataclass, replace
import datetime as dt
import logging
from typing import Any
import urllib.parse

from cryptography import x509
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.x509.oid import NameOID

from pyhap.util import to_base64_str

from . import tlv

logger = logging.getLogger(__name__)

# The names of the values, also in the stored state.
CLIENT_KEY = "client_key"
CERTIFICATE = "certificate"
CAMERA_KEY = "camera_key"
PUBLISHING_POINT = "publishing_point"

# Needs Update is raised this long before the client certificate runs out,
# like HAP-NodeJS does. A hub's certificate is valid for about 60 days.
_RENEWAL_WINDOW = dt.timedelta(days=7)


@dataclass(frozen=True, repr=False)
class UploadCredentials:
    """What a clip upload needs, as the hub provisioned it.

    ``client_key``, ``certificate`` and ``authority`` (DER) are the client
    side of the mutual TLS connection to ``publishing_point``, whose
    certificate must chain to one of ``server_authorities`` (DER). The clip
    is sealed under ``camera_key``, named by ``key_number``. All of it but
    the key number is secret and stays out of the ``repr``.
    """

    client_key: ec.EllipticCurvePrivateKey
    certificate: bytes
    authority: bytes | None
    camera_key: bytes
    key_number: int
    publishing_point: str
    server_authorities: tuple[bytes, ...]

    def __repr__(self) -> str:
        host = urllib.parse.urlsplit(self.publishing_point).hostname
        return f"UploadCredentials(key_number={self.key_number}, host={host!r})"


class Credentials:
    """The client key of a camera and what its hub wrote.

    The hub writes a client certificate on that key, the Camera Key and the
    publishing point. A value is checked as it comes in, the same way from
    the hub and from the stored state. It is kept as it was written: a hub
    reads back what it wrote. Error messages never have a value.
    """

    def __init__(self) -> None:
        self.client_key: ec.EllipticCurvePrivateKey | None = None
        # The publishing point refused the certificate.
        self.refused = False
        self._written: dict[str, bytes] = {}
        self._certificate: tuple[bytes, bytes | None] | None = None
        self._expires: dt.datetime | None = None
        self._camera_key: tuple[bytes, int] | None = None
        self._publishing_point: tuple[str, tuple[bytes, ...]] | None = None

    # --- Values --------------------------------------------------------------

    def written(self, name: str) -> str:
        """A value as the hub wrote it, empty without one."""
        return to_base64_str(self._written.get(name, b""))

    def write(self, name: str, data: bytes) -> bool:
        """Take a value. An empty one clears it.

        :return: Whether it is another one than before. A hub writes what
            the camera holds again and again.
        :raises ValueError: The value cannot be used, the one held stays.
        """
        if data == self._written.get(name, b""):
            return False
        if name == CERTIFICATE:
            self._certificate, self._expires = (
                self._check_certificate(data) if data else (None, None)
            )
        elif name == CAMERA_KEY:
            self._camera_key = tlv.decode_camera_key(data) if data else None
        else:
            self._publishing_point = _check_publishing_point(data) if data else None
        self._written[name] = data
        if name != CAMERA_KEY:
            self.refused = False
        return True

    def answer_request(self, nonce: bytes, common_name: str) -> bytes:
        """Answer a certificate request, on a new client key for the first one.

        The key is kept once it has answered: a failure leaves none behind.
        """
        key = self.client_key or ec.generate_private_key(ec.SECP256R1())
        answer = tlv.encode_csr_response(
            _certificate_request(key, common_name), _sign_nonce(key, nonce)
        )
        self.client_key = key
        return answer

    @property
    def key_number(self) -> int | None:
        """The number of the Camera Key."""
        return None if self._camera_key is None else self._camera_key[1]

    # --- Use -----------------------------------------------------------------

    @property
    def for_upload(self) -> UploadCredentials | None:
        """The credentials of the next clip, None until the set is complete."""
        if (
            self.client_key is None
            or self._certificate is None
            or self._camera_key is None
            or self._publishing_point is None
        ):
            return None
        return UploadCredentials(
            self.client_key,
            *self._certificate,
            *self._camera_key,
            *self._publishing_point,
        )

    @property
    def renewal_due(self) -> float:
        """Seconds until the camera asks for new credentials, 0 if it does."""
        if self.refused or self._expires is None or self.for_upload is None:
            return 0.0
        due = self._expires - _RENEWAL_WINDOW - dt.datetime.now(dt.UTC)
        return max(due.total_seconds(), 0.0)

    def refuse(self, used: UploadCredentials) -> bool:
        """Note that the publishing point refused ``used``.

        Ask for new ones until a hub writes another certificate or
        publishing point, or until the camera restarts. Until then clips are
        still tried under the credentials held.

        :return: Whether that is news. It is not once the hub has replaced
            ``used``. A new Camera Key alone does not replace them.
        """
        held = self.for_upload
        if (
            self.refused
            or held is None
            or used
            != replace(held, camera_key=used.camera_key, key_number=used.key_number)
        ):
            return False
        self.refused = True
        return True

    # --- Stored state --------------------------------------------------------

    def store(self) -> dict[str, str]:
        """The values for the stored state, without the ones not held."""
        stored = {
            name: to_base64_str(data) for name, data in self._written.items() if data
        }
        if self.client_key is not None:
            stored[CLIENT_KEY] = self.client_key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ).decode()
        return stored

    @classmethod
    def load(cls, stored: dict[str, Any], aid: int | None) -> Credentials:
        """Take what of the stored state of ``aid`` can be used.

        A damaged state file must not fail the accessory. What does not load
        is asked for again with Needs Update.
        """
        held = cls()
        # The certificate is checked against the client key.
        for name in (CLIENT_KEY, CERTIFICATE, CAMERA_KEY, PUBLISHING_POINT):
            if not (value := stored.get(name)):
                continue
            try:
                if name == CLIENT_KEY:
                    held.client_key = _load_key(value)
                else:
                    held.write(name, base64.b64decode(value, validate=True))
            except Exception:  # noqa: BLE001
                logger.warning(
                    "Ignoring the stored %s of aid %s", name.replace("_", " "), aid
                )
        return held

    def _check_certificate(
        self, data: bytes
    ) -> tuple[tuple[bytes, bytes | None], dt.datetime]:
        """Decode a certificate on the client key, return also when it runs out."""
        certificate, authority = tlv.decode_certificate(data)
        if self.client_key is None:
            raise ValueError("no certificate request was answered")
        try:
            leaf = x509.load_der_x509_certificate(certificate)
            ours = _public_bytes(leaf) == _public_bytes(self.client_key)
        except Exception:  # noqa: BLE001
            raise ValueError("the certificate does not decode") from None
        if not ours:
            raise ValueError("the certificate is not on the camera's key")
        if authority is not None:
            issuer = _load_authority(authority)
            try:
                issuer.public_key()
            except (ValueError, UnsupportedAlgorithm):
                # OpenSSL would most likely not load it for a connection.
                raise ValueError("the authority has a key of an unknown type") from None
            try:
                leaf.verify_directly_issued_by(issuer)
            except (ValueError, TypeError, InvalidSignature, UnsupportedAlgorithm):
                # Kept: the service decides whether it takes the chain.
                logger.warning(
                    "The client certificate is not issued by the authority it came with"
                )
        return (certificate, authority), _not_valid_after(leaf)


def _check_publishing_point(data: bytes) -> tuple[str, tuple[bytes, ...]]:
    """Decode a publishing point and make sure its authorities decode."""
    url, authorities = tlv.decode_publishing_point(data)
    for authority in authorities:
        _load_authority(authority)
    return url, authorities


def _load_authority(data: bytes) -> x509.Certificate:
    try:
        return x509.load_der_x509_certificate(data)
    except Exception:  # noqa: BLE001
        raise ValueError("an authority does not decode") from None


def _load_key(pem: str) -> ec.EllipticCurvePrivateKey:
    key = serialization.load_pem_private_key(pem.encode(), password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey):
        raise TypeError("Not an EC key")
    return key


def _certificate_request(key: ec.EllipticCurvePrivateKey, common_name: str) -> bytes:
    """A PKCS #10 certificate request in DER: one common name, ECDSA SHA-256.

    A hub does not check what the common name says.
    """
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    request = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(subject)
        .sign(key, hashes.SHA256())
    )
    return request.public_bytes(serialization.Encoding.DER)


def _sign_nonce(key: ec.EllipticCurvePrivateKey, nonce: bytes) -> bytes:
    """Sign the hub's nonce: ECDSA SHA-256 as the raw ``r`` and ``s``, 64 bytes.

    A hub does not take a DER encoded signature.
    """
    r, s = decode_dss_signature(key.sign(nonce, ec.ECDSA(hashes.SHA256())))
    return r.to_bytes(32, "big") + s.to_bytes(32, "big")


def _not_valid_after(certificate: x509.Certificate) -> dt.datetime:
    try:
        return certificate.not_valid_after_utc
    except AttributeError:
        # cryptography before 42 has the naive UTC value only.
        return certificate.not_valid_after.replace(tzinfo=dt.UTC)


def _public_bytes(owner: x509.Certificate | ec.EllipticCurvePrivateKey) -> bytes:
    return owner.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
