"""Tests for what a camera holds of a hub's provisioning, without the camera."""

from __future__ import annotations

from collections.abc import Callable
import datetime as dt
import os
from typing import Any
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519
import pytest

from pyhap import hksv3
from pyhap.media._clip_upload import credentials as creds
from pyhap.media._clip_upload.credentials import (
    CAMERA_KEY,
    CERTIFICATE,
    CLIENT_KEY,
    PUBLISHING_POINT,
    Credentials,
    UploadCredentials,
)
from pyhap.util import to_base64_str

from .hub import TOKEN, URL, Hub, item
from .pki import Authority, der

NONCE = bytes(range(32))
VALUES = (CERTIFICATE, CAMERA_KEY, PUBLISHING_POINT)
DAY = 86400.0


@pytest.fixture(name="held")
def held_fixture(hub: Hub) -> Credentials:
    return hub.credentials()


def pem_of(key: Any) -> str:
    pem: bytes = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    return pem.decode()


# --- Values ------------------------------------------------------------------


def test_certificate_request(hub: Hub) -> None:
    held = Credentials()
    public_key = hub.check_request(NONCE, held.answer_request(NONCE, "Cam"))
    assert public_key.curve.name == "secp256r1"
    assert held.client_key is not None
    assert held.client_key.public_key() == public_key
    # The next request is on the same key.
    again = hub.check_request(NONCE, held.answer_request(NONCE, "Cam"))
    assert again == public_key


def test_failed_certificate_request_leaves_no_key() -> None:
    held = Credentials()
    with (
        patch.object(creds, "_certificate_request", side_effect=ValueError("no")),
        pytest.raises(ValueError, match="no"),
    ):
        held.answer_request(NONCE, "Cam")
    assert held.client_key is None


def test_provisioning(hub: Hub) -> None:
    """Verify a camera uploads once it holds all a hub writes."""
    held = Credentials()
    public_key = hub.check_request(NONCE, held.answer_request(NONCE, "Cam"))
    certificate = hub.certificate_value(public_key)
    for name, value in (
        (CERTIFICATE, certificate),
        (CAMERA_KEY, hub.key_value()),
        (PUBLISHING_POINT, hub.publishing_point_value()),
    ):
        assert (held.for_upload, held.renewal_due) == (None, 0)
        assert held.write(name, value)
        # A hub writes what the camera holds again and again.
        assert not held.write(name, value)
        assert held.written(name) == to_base64_str(value)
    assert held.client_key is not None
    assert held.for_upload == UploadCredentials(
        held.client_key,
        dict(hksv3.decode_items(certificate))[1],
        hub.authority,
        hub.camera_key,
        hub.key_number,
        URL,
        (hub.authority, hub.authority),
    )
    assert repr(held.for_upload) == (
        f"UploadCredentials(key_number={hub.key_number}, host='ingest.example')"
    )


@pytest.mark.parametrize("name", VALUES)
def test_cleared_value(held: Credentials, name: str) -> None:
    assert held.write(name, b"")
    assert not held.write(name, b"")
    assert (held.for_upload, held.renewal_due) == (None, 0)
    assert held.written(name) == ""
    assert (held.key_number is None) == (name == CAMERA_KEY)
    # The client key stays for the next request.
    assert set(held.store()) == {CLIENT_KEY, *VALUES} - {name}


def test_nothing_to_clear() -> None:
    held = Credentials()
    assert not any(held.write(name, b"") for name in VALUES)
    assert held.store() == {}


def test_refused_values(held: Credentials, hub: Hub) -> None:
    """Verify a value that cannot be used leaves the one held."""
    assert held.client_key is not None
    before, stored = held.for_upload, held.store()
    leaf = item(1, hub.issue(held.client_key.public_key()))
    stranger = ec.generate_private_key(ec.SECP256R1()).public_key()
    point = hub.publishing_point_value
    for name, bad in (
        (CERTIFICATE, hub.certificate_value(stranger)),
        (CERTIFICATE, item(1, b"no certificate")),
        (CERTIFICATE, leaf + item(2, b"no authority")),
        (CERTIFICATE, item(2, hub.authority)),
        (CERTIFICATE, b"\x01\x05abc"),
        (CAMERA_KEY, item(1, hub.camera_key)),
        (CAMERA_KEY, item(1, b"short") + item(2, b"\x07")),
        # One more than the clips can name.
        (
            CAMERA_KEY,
            item(1, hub.camera_key) + item(2, (1 << 48).to_bytes(8, "little")),
        ),
        (PUBLISHING_POINT, point(URL.replace("https", "http"))),
        (PUBLISHING_POINT, point(URL.replace("//", "//user:secret@"))),
        (PUBLISHING_POINT, point(URL + "#fragment")),
        (PUBLISHING_POINT, point(URL.replace(".example", ".example:65536"))),
        (PUBLISHING_POINT, item(1, URL.encode()) + item(2, item(1, b"none"))),
        (PUBLISHING_POINT, item(2, item(1, hub.authority))),
    ):
        with pytest.raises(ValueError) as refused:
            held.write(name, bad)
        # It is logged, so it must not say what was written.
        assert TOKEN not in str(refused.value)
        assert "secret" not in str(refused.value)
        assert (held.for_upload, held.store()) == (before, stored)


def test_certificate_before_a_request(hub: Hub) -> None:
    stranger = ec.generate_private_key(ec.SECP256R1()).public_key()
    with pytest.raises(ValueError, match="no certificate request"):
        Credentials().write(CERTIFICATE, hub.certificate_value(stranger))


def test_certificate_without_authority(held: Credentials, hub: Hub) -> None:
    assert held.client_key is not None
    leaf = hub.issue(held.client_key.public_key())
    assert held.write(CERTIFICATE, item(1, leaf))
    assert held.for_upload is not None
    assert (held.for_upload.certificate, held.for_upload.authority) == (leaf, None)


def test_certificate_of_another_authority_is_kept(
    held: Credentials, hub: Hub, caplog: pytest.LogCaptureFixture
) -> None:
    assert held.client_key is not None
    other = ec.generate_private_key(ec.SECP256R1())
    leaf = hub.issue(held.client_key.public_key(), signer=other)
    assert held.write(CERTIFICATE, item(1, leaf) + item(2, hub.authority))
    assert "not issued by the authority" in caplog.text


@pytest.mark.parametrize("issuer", ["hub", "other"])
def test_authority_with_an_unknown_type_of_key(
    held: Credentials, hub: Hub, issuer: str
) -> None:
    """Verify it is refused, whoever issued the certificate."""
    assert held.client_key is not None
    before = held.store()
    ec_key = bytes.fromhex("06072a8648ce3d0201")
    assert ec_key in hub.authority
    authority = hub.authority.replace(ec_key, ec_key[:-1] + b"\x7f")
    leaf = (
        hub.issue(held.client_key.public_key())
        if issuer == "hub"
        else der(Authority("Other Hub").issue(held.client_key.public_key()))
    )
    with pytest.raises(ValueError, match="key of an unknown type"):
        held.write(CERTIFICATE, item(1, leaf) + item(2, authority))
    assert held.store() == before


# --- Renewal -----------------------------------------------------------------


@pytest.mark.parametrize(("days", "due"), [(60, 53), (8, 1), (7.001, 0.001), (6.5, 0)])
def test_renewal_is_due_a_week_ahead(hub: Hub, days: float, due: float) -> None:
    held = hub.credentials(days)
    assert held.renewal_due == pytest.approx(due * DAY, abs=20)
    # The camera uploads until the hub renews them.
    assert held.for_upload is not None


@pytest.mark.parametrize("renewed", [CERTIFICATE, PUBLISHING_POINT])
def test_refused_credentials(held: Credentials, hub: Hub, renewed: str) -> None:
    """Verify new ones are due after a 401, until a hub has written them."""
    used = held.for_upload
    assert used is not None
    assert held.client_key is not None
    assert held.refuse(used)
    assert not held.refuse(used)
    assert held.renewal_due == 0
    # Not certain, so the next clip is tried all the same.
    assert held.for_upload == used
    # What a hub writes again is not new, and a Camera Key does not help.
    assert not held.write(PUBLISHING_POINT, hub.publishing_point_value())
    hub.key_number += 1
    assert held.write(CAMERA_KEY, hub.key_value())
    assert held.renewal_due == 0
    if renewed == CERTIFICATE:
        value = hub.certificate_value(held.client_key.public_key())
    else:
        value = hub.publishing_point_value(URL + "new/")
    assert held.write(renewed, value)
    assert held.renewal_due > 0
    # The answer to a clip that began before does not count anymore.
    assert not held.refuse(used)
    assert held.renewal_due > 0


def test_refusal_counts_with_another_camera_key(held: Credentials, hub: Hub) -> None:
    """Verify a 401 counts if only the Camera Key changed during the clip."""
    used = held.for_upload
    assert used is not None
    hub.camera_key, hub.key_number = os.urandom(32), hub.key_number + 1
    assert held.write(CAMERA_KEY, hub.key_value())
    assert held.for_upload != used
    assert held.refuse(used)


def test_certificate_end_of_an_older_cryptography() -> None:
    naive = dt.datetime(2027, 1, 2, 3, 4, 5)  # noqa: DTZ001

    class Certificate:
        not_valid_after = naive

    certificate: Any = Certificate()
    assert creds._not_valid_after(certificate) == naive.replace(tzinfo=dt.UTC)


# --- Stored state ------------------------------------------------------------


def test_stored_credentials(held: Credentials) -> None:
    stored = held.store()
    loaded = Credentials.load(stored, 1)
    assert loaded.store() == stored
    before, after = held.for_upload, loaded.for_upload
    assert before is not None
    assert after is not None
    assert after.client_key.private_numbers() == before.client_key.private_numbers()
    assert (after.certificate, after.authority) == (
        before.certificate,
        before.authority,
    )
    assert (after.camera_key, after.key_number) == (
        before.camera_key,
        before.key_number,
    )
    assert after.publishing_point == before.publishing_point
    assert after.server_authorities == before.server_authorities
    assert loaded.renewal_due == pytest.approx(held.renewal_due, abs=20)


@pytest.mark.parametrize(
    ("name", "damaged", "lost"),
    [
        # A certificate is of no use without its key.
        (CLIENT_KEY, "no key", {CLIENT_KEY, CERTIFICATE}),
        (CLIENT_KEY, 7, {CLIENT_KEY, CERTIFICATE}),
        (CLIENT_KEY, ed25519.Ed25519PrivateKey.generate, {CLIENT_KEY, CERTIFICATE}),
        (CLIENT_KEY, lambda: ec.generate_private_key(ec.SECP256R1()), {CERTIFICATE}),
        (CERTIFICATE, "AQFj", {CERTIFICATE}),
        (CERTIFICATE, 7, {CERTIFICATE}),
        (CAMERA_KEY, "AQFj", {CAMERA_KEY}),
        (PUBLISHING_POINT, "%%%", {PUBLISHING_POINT}),
        (PUBLISHING_POINT, 7, {PUBLISHING_POINT}),
    ],
)
def test_damaged_state(
    held: Credentials,
    caplog: pytest.LogCaptureFixture,
    name: str,
    damaged: str | int | Callable[[], Any],
    lost: set[str],
) -> None:
    """Verify what does not load is left out and asked for again."""
    value = pem_of(damaged()) if callable(damaged) else damaged
    loaded = Credentials.load({**held.store(), name: value}, 1)
    assert set(loaded.store()) == {CLIENT_KEY, *VALUES} - lost
    assert (loaded.for_upload, loaded.renewal_due) == (None, 0)
    logged = {name for name in lost if name.replace("_", " ") in caplog.text}
    assert logged == lost
    assert caplog.text.count("of aid 1") == len(lost)
    assert str(value) not in "".join(caplog.messages)
