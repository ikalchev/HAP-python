"""Certificates, as a home hub and a publishing point have them."""

from __future__ import annotations

import datetime as dt

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


def der(certificate: x509.Certificate) -> bytes:
    """Return the certificate as DER."""
    return certificate.public_bytes(serialization.Encoding.DER)


def _name(common_name: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


class Authority:
    """A certificate authority, self-signed without an ``issuer``."""

    def __init__(self, common_name: str, issuer: Authority | None = None) -> None:
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.name = _name(common_name)
        signer = issuer or self
        self.certificate = (
            signer._builder(self.key.public_key(), self.name, days=3650)
            .add_extension(
                x509.BasicConstraints(ca=True, path_length=None), critical=True
            )
            .sign(signer.key, hashes.SHA256())
        )
        self.der = der(self.certificate)

    def _builder(
        self, public_key: ec.EllipticCurvePublicKey, subject: x509.Name, days: float
    ) -> x509.CertificateBuilder:
        now = dt.datetime.now(dt.UTC)
        return (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(self.name)
            .public_key(public_key)
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=5))
            .not_valid_after(now + dt.timedelta(days=days))
        )

    def issue(
        self,
        public_key: ec.EllipticCurvePublicKey,
        common_name: str = "Camera",
        *,
        days: float = 60,
        names: tuple[x509.GeneralName, ...] = (),
        signer: ec.EllipticCurvePrivateKey | None = None,
    ) -> x509.Certificate:
        """Return a certificate for a client, with ``names`` for a server."""
        usage = (
            ExtendedKeyUsageOID.SERVER_AUTH
            if names
            else ExtendedKeyUsageOID.CLIENT_AUTH
        )
        builder = (
            self._builder(public_key, _name(common_name), days)
            .add_extension(
                x509.BasicConstraints(ca=False, path_length=None), critical=True
            )
            .add_extension(x509.ExtendedKeyUsage([usage]), critical=False)
        )
        if names:
            builder = builder.add_extension(
                x509.SubjectAlternativeName(names), critical=False
            )
        return builder.sign(signer or self.key, hashes.SHA256())
