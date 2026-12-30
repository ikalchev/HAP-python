"""Tests for the HAPServerHandler."""

import asyncio
import json
from typing import Any, NoReturn
from unittest.mock import patch
from urllib.parse import urlparse
from uuid import UUID, uuid1

from chacha20poly1305_reuseable import ChaCha20Poly1305Reusable as ChaCha20Poly1305
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, x25519
import h11
import pytest

from pyhap import hap_handler, tlv
from pyhap.accessory import Accessory, Bridge
from pyhap.accessory_driver import (
    MAX_FAILED_PAIRING_ATTEMPTS,
    AccessoryDriver,
)
from pyhap.characteristic import (
    HAP_FORMAT_INT,
    PROP_FORMAT,
    PROP_PERMISSIONS,
    Characteristic,
    CharacteristicError,
)
from pyhap.const import HAP_PERMISSIONS, HAP_SERVER_STATUS
from pyhap.context import CharReadContext
from pyhap.delegates import CharacteristicDelegate
from pyhap.hap_crypto import hap_hkdf
from pyhap.hsrp import Server
from pyhap.service import Service

from .srp_controller import (
    CONVENTIONS,
    CTX,
    LEADING_ZERO,
    PASSWORD,
    REJECTED,
    SALT,
    USERNAME,
    prove,
)

CLIENT_UUID = UUID("7d0d1ee9-46fe-4a56-a115-69df3f6860c1")
CLIENT_UUID_BYTES = str(CLIENT_UUID).upper().encode("utf-8")
CLIENT2_UUID = UUID("7d0d1ee9-46fe-4a56-a115-69df3f6860c2")
CLIENT2_UUID_BYTES = str(CLIENT2_UUID).upper().encode("utf-8")

PUBLIC_KEY = (
    b"\x99\x98d%\x8c\xf6h\x06\xfa\x85\x9f\x90\x82\xf2\xe8\x18\x9f\xf8\xc75\x1f>~"
    b"\xc32\xc1OC\x13\xbfH\xad"
)
PUBLIC_KEY2 = (
    b"\x99\x98d%\x8c\xf6h\x06\xfa\x85\x9f\x90\x82\xf2\xe8\x18\x9f\xf8\xc75\x1f>~"
    b"\xc32\xc1OC\x13\xbfH\xac"
)


def test_response() -> None:
    """Test object creation of HAPResponse."""
    response = hap_handler.HAPResponse()
    assert response.status_code == 500
    assert "500" in str(response)


async def test_list_pairings_unencrypted(driver: AccessoryDriver) -> None:
    """Verify an unencrypted list pairings request fails."""
    driver.add_accessory(Accessory(driver, "TestAcc"))

    handler = hap_handler.HAPServerHandler(driver, "peername")
    handler.is_encrypted = False
    handler.client_uuid = CLIENT_UUID
    driver.pair(CLIENT_UUID_BYTES, PUBLIC_KEY, HAP_PERMISSIONS.ADMIN)
    assert CLIENT_UUID in driver.state.paired_clients

    response = hap_handler.HAPResponse()
    handler.response = response
    handler.request_body = tlv.encode(
        hap_handler.HAP_TLV_TAGS.REQUEST_TYPE, hap_handler.HAP_TLV_STATES.M5
    )
    handler.handle_pairings()

    tlv_objects = tlv.decode(response.body)

    assert tlv_objects == {
        hap_handler.HAP_TLV_TAGS.SEQUENCE_NUM: hap_handler.HAP_TLV_STATES.M2,
        hap_handler.HAP_TLV_TAGS.ERROR_CODE: hap_handler.HAP_TLV_ERRORS.AUTHENTICATION,
    }


async def test_list_pairings(driver: AccessoryDriver) -> None:
    """Verify an encrypted list pairings request."""
    driver.add_accessory(Accessory(driver, "TestAcc"))

    handler = hap_handler.HAPServerHandler(driver, "peername")
    handler.is_encrypted = True
    handler.client_uuid = CLIENT_UUID
    driver.pair(CLIENT_UUID_BYTES, PUBLIC_KEY, HAP_PERMISSIONS.ADMIN)
    assert CLIENT_UUID in driver.state.paired_clients

    response = hap_handler.HAPResponse()
    handler.response = response
    handler.request_body = tlv.encode(
        hap_handler.HAP_TLV_TAGS.REQUEST_TYPE, hap_handler.HAP_TLV_STATES.M5
    )
    handler.handle_pairings()

    tlv_objects = tlv.decode(response.body)

    assert tlv_objects == {
        hap_handler.HAP_TLV_TAGS.SEQUENCE_NUM: hap_handler.HAP_TLV_STATES.M2,
        hap_handler.HAP_TLV_TAGS.USERNAME: str(CLIENT_UUID).encode("utf8").upper(),
        hap_handler.HAP_TLV_TAGS.PUBLIC_KEY: PUBLIC_KEY,
        hap_handler.HAP_TLV_TAGS.PERMISSIONS: hap_handler.HAP_PERMISSIONS.ADMIN,
    }


async def test_list_pairings_multiple(driver: AccessoryDriver) -> None:
    """Verify an encrypted list pairings request."""
    driver.add_accessory(Accessory(driver, "TestAcc"))

    handler = hap_handler.HAPServerHandler(driver, "peername")
    handler.is_encrypted = True
    handler.client_uuid = CLIENT_UUID
    driver.pair(CLIENT_UUID_BYTES, PUBLIC_KEY, HAP_PERMISSIONS.ADMIN)
    assert CLIENT_UUID in driver.state.paired_clients
    driver.pair(CLIENT2_UUID_BYTES, PUBLIC_KEY2, HAP_PERMISSIONS.USER)

    assert driver.state.paired is True

    response = hap_handler.HAPResponse()
    handler.response = response
    handler.request_body = tlv.encode(
        hap_handler.HAP_TLV_TAGS.REQUEST_TYPE, hap_handler.HAP_TLV_STATES.M5
    )
    handler.handle_pairings()

    tlv_objects = tlv.decode(response.body)

    assert tlv_objects == {
        hap_handler.HAP_TLV_TAGS.SEQUENCE_NUM: hap_handler.HAP_TLV_STATES.M2,
        hap_handler.HAP_TLV_TAGS.USERNAME: str(CLIENT_UUID).encode("utf8").upper()
        + str(CLIENT2_UUID).encode("utf8").upper(),
        hap_handler.HAP_TLV_TAGS.PUBLIC_KEY: PUBLIC_KEY + PUBLIC_KEY2,
        hap_handler.HAP_TLV_TAGS.PERMISSIONS: hap_handler.HAP_PERMISSIONS.ADMIN
        + hap_handler.HAP_PERMISSIONS.USER,
        hap_handler.HAP_TLV_TAGS.SEPARATOR: b"",
    }


async def test_add_pairing_admin(driver: AccessoryDriver) -> None:
    """Verify an encrypted add pairing request."""
    driver.add_accessory(Accessory(driver, "TestAcc"))

    handler = hap_handler.HAPServerHandler(driver, "peername")
    handler.is_encrypted = True
    handler.client_uuid = CLIENT_UUID
    assert driver.state.paired is False
    driver.pair(CLIENT_UUID_BYTES, PUBLIC_KEY, HAP_PERMISSIONS.ADMIN)

    response = hap_handler.HAPResponse()
    handler.response = response
    handler.request_body = tlv.encode(
        hap_handler.HAP_TLV_TAGS.REQUEST_TYPE,
        hap_handler.HAP_TLV_STATES.M3,
        hap_handler.HAP_TLV_TAGS.USERNAME,
        CLIENT2_UUID_BYTES,
        hap_handler.HAP_TLV_TAGS.PUBLIC_KEY,
        PUBLIC_KEY,
        hap_handler.HAP_TLV_TAGS.PERMISSIONS,
        hap_handler.HAP_PERMISSIONS.ADMIN,
    )
    handler.handle_pairings()
    assert tlv.decode(response.body) == {
        hap_handler.HAP_TLV_TAGS.SEQUENCE_NUM: hap_handler.HAP_TLV_STATES.M2
    }
    assert driver.state.paired is True
    assert CLIENT2_UUID in driver.state.paired_clients
    assert driver.state.is_admin(CLIENT2_UUID)


async def test_add_pairing_user(driver: AccessoryDriver) -> None:
    """Verify an encrypted add pairing request."""
    driver.add_accessory(Accessory(driver, "TestAcc"))

    handler = hap_handler.HAPServerHandler(driver, "peername")
    handler.is_encrypted = True
    handler.client_uuid = CLIENT_UUID
    assert driver.state.paired is False
    driver.pair(CLIENT_UUID_BYTES, PUBLIC_KEY, HAP_PERMISSIONS.ADMIN)

    response = hap_handler.HAPResponse()
    handler.response = response
    handler.request_body = tlv.encode(
        hap_handler.HAP_TLV_TAGS.REQUEST_TYPE,
        hap_handler.HAP_TLV_STATES.M3,
        hap_handler.HAP_TLV_TAGS.USERNAME,
        CLIENT2_UUID_BYTES,
        hap_handler.HAP_TLV_TAGS.PUBLIC_KEY,
        PUBLIC_KEY,
        hap_handler.HAP_TLV_TAGS.PERMISSIONS,
        hap_handler.HAP_PERMISSIONS.USER,
    )
    handler.handle_pairings()
    assert tlv.decode(response.body) == {
        hap_handler.HAP_TLV_TAGS.SEQUENCE_NUM: hap_handler.HAP_TLV_STATES.M2
    }
    assert driver.state.paired is True
    assert CLIENT2_UUID in driver.state.paired_clients
    assert not driver.state.is_admin(CLIENT2_UUID)

    # Verify upgrade to admin
    response = hap_handler.HAPResponse()
    handler.response = response
    handler.request_body = tlv.encode(
        hap_handler.HAP_TLV_TAGS.REQUEST_TYPE,
        hap_handler.HAP_TLV_STATES.M3,
        hap_handler.HAP_TLV_TAGS.USERNAME,
        CLIENT2_UUID_BYTES,
        hap_handler.HAP_TLV_TAGS.PUBLIC_KEY,
        PUBLIC_KEY,
        hap_handler.HAP_TLV_TAGS.PERMISSIONS,
        hap_handler.HAP_PERMISSIONS.ADMIN,
    )
    handler.handle_pairings()
    assert tlv.decode(response.body) == {
        hap_handler.HAP_TLV_TAGS.SEQUENCE_NUM: hap_handler.HAP_TLV_STATES.M2
    }
    assert driver.state.paired is True
    assert CLIENT2_UUID in driver.state.paired_clients
    assert driver.state.is_admin(CLIENT2_UUID)

    # Verify downgrade to normal user
    response = hap_handler.HAPResponse()
    handler.response = response
    handler.request_body = tlv.encode(
        hap_handler.HAP_TLV_TAGS.REQUEST_TYPE,
        hap_handler.HAP_TLV_STATES.M3,
        hap_handler.HAP_TLV_TAGS.USERNAME,
        CLIENT2_UUID_BYTES,
        hap_handler.HAP_TLV_TAGS.PUBLIC_KEY,
        PUBLIC_KEY,
        hap_handler.HAP_TLV_TAGS.PERMISSIONS,
        hap_handler.HAP_PERMISSIONS.USER,
    )
    handler.handle_pairings()
    assert tlv.decode(response.body) == {
        hap_handler.HAP_TLV_TAGS.SEQUENCE_NUM: hap_handler.HAP_TLV_STATES.M2
    }
    assert driver.state.paired is True
    assert CLIENT2_UUID in driver.state.paired_clients
    assert not driver.state.is_admin(CLIENT2_UUID)


async def test_remove_pairing(driver: AccessoryDriver) -> None:
    """Verify an encrypted remove pairing request."""
    driver.add_accessory(Accessory(driver, "TestAcc"))

    handler = hap_handler.HAPServerHandler(driver, "peername")
    handler.is_encrypted = True
    handler.client_uuid = CLIENT_UUID

    driver.pair(CLIENT_UUID_BYTES, PUBLIC_KEY, HAP_PERMISSIONS.ADMIN)
    driver.pair(CLIENT2_UUID_BYTES, PUBLIC_KEY, HAP_PERMISSIONS.USER)

    assert driver.state.paired is True
    assert CLIENT_UUID in driver.state.paired_clients

    for _ in range(2):
        response = hap_handler.HAPResponse()
        handler.response = response
        handler.request_body = tlv.encode(
            hap_handler.HAP_TLV_TAGS.REQUEST_TYPE,
            hap_handler.HAP_TLV_STATES.M4,
            hap_handler.HAP_TLV_TAGS.USERNAME,
            CLIENT2_UUID_BYTES,
            hap_handler.HAP_TLV_TAGS.PUBLIC_KEY,
            PUBLIC_KEY,
        )
        handler.handle_pairings()
        assert tlv.decode(response.body) == {
            hap_handler.HAP_TLV_TAGS.SEQUENCE_NUM: hap_handler.HAP_TLV_STATES.M2
        }
        assert CLIENT2_UUID not in driver.state.paired_clients
        assert driver.state.paired is True

    # Now remove the last admin
    response = hap_handler.HAPResponse()
    handler.response = response
    handler.request_body = tlv.encode(
        hap_handler.HAP_TLV_TAGS.REQUEST_TYPE,
        hap_handler.HAP_TLV_STATES.M4,
        hap_handler.HAP_TLV_TAGS.USERNAME,
        CLIENT_UUID_BYTES,
        hap_handler.HAP_TLV_TAGS.PUBLIC_KEY,
        PUBLIC_KEY,
    )
    handler.handle_pairings()
    assert tlv.decode(response.body) == {
        hap_handler.HAP_TLV_TAGS.SEQUENCE_NUM: hap_handler.HAP_TLV_STATES.M2
    }
    assert CLIENT_UUID not in driver.state.paired_clients
    assert driver.state.paired is False


async def test_non_admin_pairings_request(driver: AccessoryDriver) -> None:
    """Verify only admins can access pairings."""
    driver.add_accessory(Accessory(driver, "TestAcc"))

    handler = hap_handler.HAPServerHandler(driver, "peername")
    handler.is_encrypted = True
    handler.client_uuid = CLIENT_UUID

    driver.pair(CLIENT_UUID_BYTES, PUBLIC_KEY, HAP_PERMISSIONS.USER)
    assert CLIENT_UUID in driver.state.paired_clients

    response = hap_handler.HAPResponse()
    handler.response = response
    handler.request_body = tlv.encode(
        hap_handler.HAP_TLV_TAGS.REQUEST_TYPE, hap_handler.HAP_TLV_STATES.M5
    )

    handler.handle_pairings()
    assert tlv.decode(response.body) == {
        hap_handler.HAP_TLV_TAGS.SEQUENCE_NUM: hap_handler.HAP_TLV_STATES.M2,
        hap_handler.HAP_TLV_TAGS.ERROR_CODE: hap_handler.HAP_TLV_ERRORS.AUTHENTICATION,
    }


async def test_invalid_pairings_request(driver: AccessoryDriver) -> None:
    """Verify an encrypted invalid pairings request."""
    driver.add_accessory(Accessory(driver, "TestAcc"))

    handler = hap_handler.HAPServerHandler(driver, "peername")
    handler.is_encrypted = True
    handler.client_uuid = CLIENT_UUID

    driver.pair(CLIENT_UUID_BYTES, PUBLIC_KEY, HAP_PERMISSIONS.ADMIN)
    assert CLIENT_UUID in driver.state.paired_clients

    response = hap_handler.HAPResponse()
    handler.response = response
    handler.request_body = tlv.encode(
        hap_handler.HAP_TLV_TAGS.REQUEST_TYPE, hap_handler.HAP_TLV_STATES.M6
    )

    with pytest.raises(ValueError):
        handler.handle_pairings()


async def test_pair_verify_one(driver: AccessoryDriver) -> None:
    """Verify an unencrypted pair verify one."""
    driver.add_accessory(Accessory(driver, "TestAcc"))

    handler = hap_handler.HAPServerHandler(driver, "peername")
    handler.is_encrypted = False
    driver.pair(CLIENT_UUID_BYTES, PUBLIC_KEY, HAP_PERMISSIONS.ADMIN)
    assert CLIENT_UUID in driver.state.paired_clients

    response = hap_handler.HAPResponse()
    handler.response = response
    handler.request_body = tlv.encode(
        hap_handler.HAP_TLV_TAGS.SEQUENCE_NUM,
        hap_handler.HAP_TLV_STATES.M1,
        hap_handler.HAP_TLV_TAGS.PUBLIC_KEY,
        PUBLIC_KEY,
    )
    handler.handle_pair_verify()

    tlv_objects = tlv.decode(response.body)

    assert (
        tlv_objects[hap_handler.HAP_TLV_TAGS.SEQUENCE_NUM]
        == hap_handler.HAP_TLV_STATES.M2
    )


def test_pair_verify_one_not_paired(driver: AccessoryDriver) -> None:
    """Verify an unencrypted pair verify one."""
    driver.add_accessory(Accessory(driver, "TestAcc"))

    handler = hap_handler.HAPServerHandler(driver, "peername")
    handler.is_encrypted = False

    response = hap_handler.HAPResponse()
    handler.response = response
    handler.request_body = tlv.encode(
        hap_handler.HAP_TLV_TAGS.SEQUENCE_NUM,
        hap_handler.HAP_TLV_STATES.M1,
        hap_handler.HAP_TLV_TAGS.PUBLIC_KEY,
        PUBLIC_KEY,
    )
    handler.handle_pair_verify()

    tlv_objects = tlv.decode(response.body)

    assert tlv_objects == {
        hap_handler.HAP_TLV_TAGS.SEQUENCE_NUM: hap_handler.HAP_TLV_STATES.M2,
        hap_handler.HAP_TLV_TAGS.ERROR_CODE: hap_handler.HAP_TLV_ERRORS.AUTHENTICATION,
    }


async def test_pair_verify_two_invalid_state(driver: AccessoryDriver) -> None:
    """Verify an unencrypted pair verify two."""
    driver.add_accessory(Accessory(driver, "TestAcc"))

    handler = hap_handler.HAPServerHandler(driver, "peername")
    handler.is_encrypted = False
    driver.pair(CLIENT_UUID_BYTES, PUBLIC_KEY, HAP_PERMISSIONS.ADMIN)
    assert CLIENT_UUID in driver.state.paired_clients

    response = hap_handler.HAPResponse()
    handler.response = response
    handler.request_body = tlv.encode(
        hap_handler.HAP_TLV_TAGS.SEQUENCE_NUM,
        hap_handler.HAP_TLV_STATES.M1,
        hap_handler.HAP_TLV_TAGS.PUBLIC_KEY,
        PUBLIC_KEY,
    )
    handler.handle_pair_verify()

    tlv_objects = tlv.decode(response.body)

    assert (
        tlv_objects[hap_handler.HAP_TLV_TAGS.SEQUENCE_NUM]
        == hap_handler.HAP_TLV_STATES.M2
    )

    response = hap_handler.HAPResponse()
    handler.response = response
    handler.request_body = tlv.encode(
        hap_handler.HAP_TLV_TAGS.SEQUENCE_NUM,
        hap_handler.HAP_TLV_STATES.M3,
        hap_handler.HAP_TLV_TAGS.ENCRYPTED_DATA,
        b"invalid",
    )
    handler.handle_pair_verify()

    tlv_objects = tlv.decode(response.body)

    assert tlv_objects == {
        hap_handler.HAP_TLV_TAGS.SEQUENCE_NUM: hap_handler.HAP_TLV_STATES.M4,
        hap_handler.HAP_TLV_TAGS.ERROR_CODE: hap_handler.HAP_TLV_ERRORS.AUTHENTICATION,
    }


async def test_pair_verify_two_missing_signature(driver: AccessoryDriver) -> None:
    """Verify a pair verify two with a missing signature."""
    driver.add_accessory(Accessory(driver, "TestAcc"))

    handler = hap_handler.HAPServerHandler(driver, "peername")
    handler.is_encrypted = False
    driver.pair(CLIENT_UUID_BYTES, PUBLIC_KEY, HAP_PERMISSIONS.ADMIN)
    assert CLIENT_UUID in driver.state.paired_clients

    response = hap_handler.HAPResponse()
    handler.response = response
    handler.request_body = tlv.encode(
        hap_handler.HAP_TLV_TAGS.SEQUENCE_NUM,
        hap_handler.HAP_TLV_STATES.M1,
        hap_handler.HAP_TLV_TAGS.PUBLIC_KEY,
        PUBLIC_KEY,
    )
    handler.handle_pair_verify()

    tlv_objects = tlv.decode(response.body)

    assert (
        tlv_objects[hap_handler.HAP_TLV_TAGS.SEQUENCE_NUM]
        == hap_handler.HAP_TLV_STATES.M2
    )

    unencrypted_data = tlv.encode(
        hap_handler.HAP_TLV_TAGS.USERNAME,
        CLIENT_UUID_BYTES,
    )
    assert handler.enc_context is not None
    cipher = ChaCha20Poly1305(handler.enc_context["pre_session_key"])
    encrypted_data = cipher.encrypt(
        hap_handler.HAPServerHandler.PVERIFY_2_NONCE, bytes(unencrypted_data), b""
    )

    response = hap_handler.HAPResponse()
    handler.response = response
    handler.request_body = tlv.encode(
        hap_handler.HAP_TLV_TAGS.SEQUENCE_NUM,
        hap_handler.HAP_TLV_STATES.M3,
        hap_handler.HAP_TLV_TAGS.ENCRYPTED_DATA,
        encrypted_data,
    )
    handler.handle_pair_verify()

    tlv_objects = tlv.decode(response.body)

    assert tlv_objects == {
        hap_handler.HAP_TLV_TAGS.SEQUENCE_NUM: hap_handler.HAP_TLV_STATES.M4,
        hap_handler.HAP_TLV_TAGS.ERROR_CODE: hap_handler.HAP_TLV_ERRORS.AUTHENTICATION,
    }


async def test_pair_verify_two_success_raw_uuid_bytes_missing(
    driver: AccessoryDriver,
) -> None:
    """Verify a pair verify two populated missing raw bytes."""
    driver.add_accessory(Accessory(driver, "TestAcc"))
    client_private_key = ed25519.Ed25519PrivateKey.generate()
    client_public_key = client_private_key.public_key()

    client_public_key_bytes = client_public_key.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )

    handler = hap_handler.HAPServerHandler(driver, "peername")
    handler.is_encrypted = False
    driver.pair(CLIENT_UUID_BYTES, client_public_key_bytes, HAP_PERMISSIONS.ADMIN)

    # We used to not save the raw bytes of the username, so we need to
    # remove the entry to simulate that.
    del driver.state.uuid_to_bytes[CLIENT_UUID]

    assert CLIENT_UUID in driver.state.paired_clients

    response = hap_handler.HAPResponse()
    handler.response = response
    handler.request_body = tlv.encode(
        hap_handler.HAP_TLV_TAGS.SEQUENCE_NUM,
        hap_handler.HAP_TLV_STATES.M1,
        hap_handler.HAP_TLV_TAGS.PUBLIC_KEY,
        client_public_key_bytes,
    )
    handler.handle_pair_verify()

    tlv_objects = tlv.decode(response.body)

    assert (
        tlv_objects[hap_handler.HAP_TLV_TAGS.SEQUENCE_NUM]
        == hap_handler.HAP_TLV_STATES.M2
    )
    raw_accessory_public_key = tlv_objects[hap_handler.HAP_TLV_TAGS.PUBLIC_KEY]

    assert handler.enc_context is not None
    server_public_key: x25519.X25519PublicKey = handler.enc_context["public_key"]
    expected_raw_public_key = server_public_key.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    assert raw_accessory_public_key == expected_raw_public_key

    assert handler.enc_context is not None
    assert client_public_key_bytes == handler.enc_context["client_public"]

    material = client_public_key_bytes + CLIENT_UUID_BYTES + raw_accessory_public_key
    client_proof = client_private_key.sign(material)

    unencrypted_data = tlv.encode(
        hap_handler.HAP_TLV_TAGS.USERNAME,
        CLIENT_UUID_BYTES,
        hap_handler.HAP_TLV_TAGS.PROOF,
        client_proof,
    )
    assert handler.enc_context is not None
    cipher = ChaCha20Poly1305(handler.enc_context["pre_session_key"])
    encrypted_data = cipher.encrypt(
        hap_handler.HAPServerHandler.PVERIFY_2_NONCE, bytes(unencrypted_data), b""
    )

    response = hap_handler.HAPResponse()
    handler.response = response
    handler.request_body = tlv.encode(
        hap_handler.HAP_TLV_TAGS.SEQUENCE_NUM,
        hap_handler.HAP_TLV_STATES.M3,
        hap_handler.HAP_TLV_TAGS.ENCRYPTED_DATA,
        encrypted_data,
    )
    handler.handle_pair_verify()

    tlv_objects = tlv.decode(response.body)

    assert tlv_objects == {
        hap_handler.HAP_TLV_TAGS.SEQUENCE_NUM: hap_handler.HAP_TLV_STATES.M4,
    }
    assert handler.is_encrypted is True
    assert handler.client_uuid == CLIENT_UUID
    # Verify we saved the raw bytes of the username
    assert driver.state.uuid_to_bytes[CLIENT_UUID] == CLIENT_UUID_BYTES


async def test_pair_verify_two_success(driver: AccessoryDriver) -> None:
    """Verify a pair verify two."""
    driver.add_accessory(Accessory(driver, "TestAcc"))
    client_private_key = ed25519.Ed25519PrivateKey.generate()
    client_public_key = client_private_key.public_key()

    client_public_key_bytes = client_public_key.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )

    handler = hap_handler.HAPServerHandler(driver, "peername")
    handler.is_encrypted = False
    driver.pair(CLIENT_UUID_BYTES, client_public_key_bytes, HAP_PERMISSIONS.ADMIN)

    assert CLIENT_UUID in driver.state.paired_clients

    response = hap_handler.HAPResponse()
    handler.response = response
    handler.request_body = tlv.encode(
        hap_handler.HAP_TLV_TAGS.SEQUENCE_NUM,
        hap_handler.HAP_TLV_STATES.M1,
        hap_handler.HAP_TLV_TAGS.PUBLIC_KEY,
        client_public_key_bytes,
    )
    handler.handle_pair_verify()

    tlv_objects = tlv.decode(response.body)

    assert (
        tlv_objects[hap_handler.HAP_TLV_TAGS.SEQUENCE_NUM]
        == hap_handler.HAP_TLV_STATES.M2
    )
    raw_accessory_public_key = tlv_objects[hap_handler.HAP_TLV_TAGS.PUBLIC_KEY]

    assert handler.enc_context is not None
    server_public_key: x25519.X25519PublicKey = handler.enc_context["public_key"]
    expected_raw_public_key = server_public_key.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    assert raw_accessory_public_key == expected_raw_public_key

    assert handler.enc_context is not None
    assert client_public_key_bytes == handler.enc_context["client_public"]

    material = client_public_key_bytes + CLIENT_UUID_BYTES + raw_accessory_public_key
    client_proof = client_private_key.sign(material)

    unencrypted_data = tlv.encode(
        hap_handler.HAP_TLV_TAGS.USERNAME,
        CLIENT_UUID_BYTES,
        hap_handler.HAP_TLV_TAGS.PROOF,
        client_proof,
    )
    assert handler.enc_context is not None
    cipher = ChaCha20Poly1305(handler.enc_context["pre_session_key"])
    encrypted_data = cipher.encrypt(
        hap_handler.HAPServerHandler.PVERIFY_2_NONCE, bytes(unencrypted_data), b""
    )

    response = hap_handler.HAPResponse()
    handler.response = response
    handler.request_body = tlv.encode(
        hap_handler.HAP_TLV_TAGS.SEQUENCE_NUM,
        hap_handler.HAP_TLV_STATES.M3,
        hap_handler.HAP_TLV_TAGS.ENCRYPTED_DATA,
        encrypted_data,
    )
    handler.handle_pair_verify()

    tlv_objects = tlv.decode(response.body)

    assert tlv_objects == {
        hap_handler.HAP_TLV_TAGS.SEQUENCE_NUM: hap_handler.HAP_TLV_STATES.M4,
    }
    assert handler.is_encrypted is True
    assert handler.client_uuid == CLIENT_UUID
    assert driver.state.uuid_to_bytes[CLIENT_UUID] == CLIENT_UUID_BYTES


async def test_invalid_pairing_request(driver: AccessoryDriver) -> None:
    """Verify an unencrypted pair verify with an invalid sequence fails."""
    driver.add_accessory(Accessory(driver, "TestAcc"))

    handler = hap_handler.HAPServerHandler(driver, "peername")
    handler.is_encrypted = False
    driver.pair(CLIENT_UUID_BYTES, PUBLIC_KEY, HAP_PERMISSIONS.ADMIN)
    assert CLIENT_UUID in driver.state.paired_clients

    response = hap_handler.HAPResponse()
    handler.response = response
    handler.request_body = tlv.encode(
        hap_handler.HAP_TLV_TAGS.SEQUENCE_NUM,
        hap_handler.HAP_TLV_STATES.M6,
        hap_handler.HAP_TLV_TAGS.PUBLIC_KEY,
        PUBLIC_KEY,
    )
    with pytest.raises(ValueError):
        handler.handle_pair_verify()


def test_handle_set_handle_set_characteristics_unencrypted(
    driver: AccessoryDriver,
) -> None:
    """Verify an unencrypted set_characteristics."""
    acc = Accessory(driver, "TestAcc", aid=1)
    assert acc.aid == 1
    service = acc.driver.loader.get_service("GarageDoorOpener")
    acc.add_service(service)
    driver.add_accessory(acc)

    handler = hap_handler.HAPServerHandler(driver, "peername")
    handler.is_encrypted = False

    response = hap_handler.HAPResponse()
    handler.response = response
    handler.request_body = b'{"characteristics":[{"aid":1,"iid":10,"ev":true}]}'
    handler.handle_set_characteristics()

    assert response.status_code == 401


async def test_handle_set_handle_set_characteristics_encrypted(
    driver: AccessoryDriver,
) -> None:
    """Verify an encrypted set_characteristics."""
    acc = Accessory(driver, "TestAcc", aid=1)
    assert acc.aid == 1
    service = acc.driver.loader.get_service("GarageDoorOpener")
    acc.add_service(service)
    driver.add_accessory(acc)

    handler = hap_handler.HAPServerHandler(driver, "peername")
    handler.is_encrypted = True

    response = hap_handler.HAPResponse()
    handler.response = response
    handler.request_body = b'{"characteristics":[{"aid":1,"iid":10,"ev":true}]}'
    handler.handle_set_characteristics()
    assert response.task is not None
    await response.task

    assert response.status_code == 204
    assert response.body == b""


async def test_handle_set_handle_set_characteristics_encrypted_pid_missing_prepare(
    driver: AccessoryDriver,
) -> None:
    """Verify an encrypted set_characteristics with a missing prepare."""
    acc = Accessory(driver, "TestAcc", aid=1)
    assert acc.aid == 1
    service = acc.driver.loader.get_service("GarageDoorOpener")
    acc.add_service(service)
    driver.add_accessory(acc)

    handler = hap_handler.HAPServerHandler(driver, "peername")
    handler.is_encrypted = True

    response = hap_handler.HAPResponse()
    handler.response = response
    handler.request_body = (
        b'{"pid":123,"characteristics":[{"aid":1,"iid":11,"ev":true}]}'
    )
    handler.handle_set_characteristics()
    assert response.task is not None
    await response.task

    assert response.status_code == 207
    assert b"-70410" in response.body


async def test_handle_set_handle_set_characteristics_encrypted_with_prepare(
    driver: AccessoryDriver,
) -> None:
    """Verify an encrypted set_characteristics with a prepare."""
    acc = Accessory(driver, "TestAcc", aid=1)
    assert acc.aid == 1
    service = acc.driver.loader.get_service("GarageDoorOpener")
    acc.add_service(service)
    driver.add_accessory(acc)

    handler = hap_handler.HAPServerHandler(driver, "peername")
    handler.is_encrypted = True

    response = hap_handler.HAPResponse()
    handler.response = response
    handler.request_body = b'{"pid":123,"ttl":5000}'
    handler.handle_prepare()

    assert response.status_code == 200
    assert response.body == b'{"status":0}'

    response = hap_handler.HAPResponse()
    handler.response = response
    handler.request_body = (
        b'{"pid":123,"characteristics":[{"aid":1,"iid":11,"ev":true}]}'
    )
    handler.handle_set_characteristics()
    assert response.task is not None
    await response.task

    assert response.status_code == 204
    assert response.body == b""


async def test_handle_set_handle_set_characteristics_encrypted_with_multiple_prepare(
    driver: AccessoryDriver,
) -> None:
    """Verify an encrypted set_characteristics with multiple prepares."""
    acc = Accessory(driver, "TestAcc", aid=1)
    assert acc.aid == 1
    service = acc.driver.loader.get_service("GarageDoorOpener")
    acc.add_service(service)
    driver.add_accessory(acc)

    handler = hap_handler.HAPServerHandler(driver, "peername")
    handler.is_encrypted = True

    response = hap_handler.HAPResponse()
    handler.response = response
    handler.request_body = b'{"pid":123,"ttl":0}'
    handler.handle_prepare()

    # Second prepare should overwrite the first
    response = hap_handler.HAPResponse()
    handler.response = response
    handler.request_body = b'{"pid":123,"ttl":5000}'
    handler.handle_prepare()

    assert response.status_code == 200
    assert response.body == b'{"status":0}'

    response = hap_handler.HAPResponse()
    handler.response = response
    handler.request_body = (
        b'{"pid":123,"characteristics":[{"aid":1,"iid":11,"ev":true}]}'
    )
    handler.handle_set_characteristics()
    assert response.task is not None
    await response.task

    assert response.status_code == 204
    assert response.body == b""


def test_handle_set_handle_encrypted_with_invalid_prepare(
    driver: AccessoryDriver,
) -> None:
    """Verify an encrypted set_characteristics with a prepare missing the ttl."""
    acc = Accessory(driver, "TestAcc", aid=1)
    assert acc.aid == 1
    service = acc.driver.loader.get_service("GarageDoorOpener")
    acc.add_service(service)
    driver.add_accessory(acc)

    handler = hap_handler.HAPServerHandler(driver, "peername")
    handler.is_encrypted = True

    response = hap_handler.HAPResponse()
    handler.response = response
    handler.request_body = b'{"pid":123}'
    handler.handle_prepare()

    assert response.status_code == 200
    assert response.body == b'{"status":-70410}'


async def test_handle_set_handle_set_characteristics_encrypted_with_expired_ttl(
    driver: AccessoryDriver,
) -> None:
    """Verify an encrypted set_characteristics with a prepare expired."""
    acc = Accessory(driver, "TestAcc", aid=1)
    assert acc.aid == 1
    service = acc.driver.loader.get_service("GarageDoorOpener")
    acc.add_service(service)
    driver.add_accessory(acc)

    handler = hap_handler.HAPServerHandler(driver, "peername")
    handler.is_encrypted = True

    response = hap_handler.HAPResponse()
    handler.response = response
    handler.request_body = b'{"pid":123,"ttl":0}'
    handler.handle_prepare()

    assert response.status_code == 200
    assert response.body == b'{"status":0}'

    response = hap_handler.HAPResponse()
    handler.response = response
    handler.request_body = (
        b'{"pid":123,"characteristics":[{"aid":1,"iid":11,"ev":true}]}'
    )
    handler.handle_set_characteristics()
    assert response.task is not None
    await response.task

    assert response.status_code == 207
    assert b"-70410" in response.body


async def test_handle_set_handle_set_characteristics_encrypted_with_wrong_pid(
    driver: AccessoryDriver,
) -> None:
    """Verify an encrypted set_characteristics with wrong pid."""
    acc = Accessory(driver, "TestAcc", aid=1)
    assert acc.aid == 1
    service = acc.driver.loader.get_service("GarageDoorOpener")
    acc.add_service(service)
    driver.add_accessory(acc)

    handler = hap_handler.HAPServerHandler(driver, "peername")
    handler.is_encrypted = True

    response = hap_handler.HAPResponse()
    handler.response = response
    handler.request_body = b'{"pid":123,"ttl":5000}'
    handler.handle_prepare()

    assert response.status_code == 200
    assert response.body == b'{"status":0}'

    response = hap_handler.HAPResponse()
    handler.response = response
    handler.request_body = (
        b'{"pid":456,"characteristics":[{"aid":1,"iid":11,"ev":true}]}'
    )
    handler.handle_set_characteristics()
    assert response.task is not None
    await response.task

    assert response.status_code == 207
    assert b"-70410" in response.body


def test_handle_set_handle_prepare_not_encrypted(driver: AccessoryDriver) -> None:
    """Verify an non-encrypted set_characteristics with a prepare."""
    acc = Accessory(driver, "TestAcc", aid=1)
    assert acc.aid == 1
    service = acc.driver.loader.get_service("GarageDoorOpener")
    acc.add_service(service)
    driver.add_accessory(acc)

    handler = hap_handler.HAPServerHandler(driver, "peername")
    handler.is_encrypted = False

    response = hap_handler.HAPResponse()
    handler.response = response
    handler.request_body = b'{"pid":123,"ttl":5000}'
    handler.handle_prepare()

    assert response.status_code == 401


async def test_handle_set_handle_set_characteristics_encrypted_with_exception(
    driver: AccessoryDriver,
) -> None:
    """Verify an encrypted set_characteristics."""
    acc = Accessory(driver, "TestAcc", aid=1)
    assert acc.aid == 1

    def _mock_failure(*_: Any) -> NoReturn:
        raise ValueError

    service = acc.driver.loader.get_service("GarageDoorOpener")
    service.setter_callback = _mock_failure
    acc.add_service(service)
    driver.add_accessory(acc)

    handler = hap_handler.HAPServerHandler(driver, "peername")
    handler.is_encrypted = True

    response = hap_handler.HAPResponse()
    handler.response = response
    handler.request_body = b'{"characteristics":[{"aid":1,"iid":12,"value":1}]}'
    handler.handle_set_characteristics()
    assert response.task is not None
    await response.task

    assert response.status_code == 207
    assert b"-70402" in response.body


def test_handle_snapshot_encrypted_non_existant_accessory(
    driver: AccessoryDriver,
) -> None:
    """Verify an encrypted snapshot with non-existant accessory."""
    bridge = Bridge(driver, "Test Bridge")
    driver.add_accessory(bridge)

    handler = hap_handler.HAPServerHandler(driver, "peername")
    handler.is_encrypted = True

    response = hap_handler.HAPResponse()
    handler.response = response
    handler.request_body = (
        b'{"image-height":360,"resource-type":"image",'
        b'"image-width":640,"aid":1411620844}'
    )
    with pytest.raises(ValueError):
        handler.handle_resource()


async def test_attempt_to_pair_when_already_paired(driver: AccessoryDriver) -> None:
    """Verify we respond with unavailable if already paired."""
    driver.add_accessory(Accessory(driver, "TestAcc"))

    handler = hap_handler.HAPServerHandler(driver, "peername")
    handler.is_encrypted = False
    driver.pair(CLIENT_UUID_BYTES, PUBLIC_KEY, HAP_PERMISSIONS.ADMIN)

    response = hap_handler.HAPResponse()
    handler.response = response
    handler.request_body = tlv.encode(
        hap_handler.HAP_TLV_TAGS.SEQUENCE_NUM,
        hap_handler.HAP_TLV_STATES.M1,
    )
    handler.handle_pairing()

    tlv_objects = tlv.decode(response.body)

    assert tlv_objects == {
        hap_handler.HAP_TLV_TAGS.SEQUENCE_NUM: hap_handler.HAP_TLV_STATES.M2,
        hap_handler.HAP_TLV_TAGS.ERROR_CODE: hap_handler.HAP_TLV_ERRORS.UNAVAILABLE,
    }


async def test_handle_get_characteristics_encrypted(driver: AccessoryDriver) -> None:
    """Verify an encrypted get_characteristics."""
    acc = Accessory(driver, "TestAcc", aid=1)
    assert acc.aid == 1
    service = acc.driver.loader.get_service("GarageDoorOpener")
    acc.add_service(service)
    driver.add_accessory(acc)

    handler = hap_handler.HAPServerHandler(driver, "peername")
    handler.is_encrypted = True

    response = hap_handler.HAPResponse()
    handler.response = response
    handler.path = "/characteristics?id=1.11"
    handler.parsed_url = urlparse(handler.path)

    handler.handle_get_characteristics()
    assert response.task is not None
    await response.task

    assert response.status_code == 200
    decoded_response = json.loads(response.body.decode())
    assert "characteristics" in decoded_response
    assert "status" not in decoded_response["characteristics"][0]
    assert b'"value":0' in response.body

    with patch.object(acc.iid_manager, "get_obj", side_effect=CharacteristicError):
        response = hap_handler.HAPResponse()
        handler.response = response
        handler.path = "/characteristics?id=1.10"
        handler.handle_get_characteristics()
    assert response.task is not None
    await response.task

    assert response.status_code == 207
    decoded_response = json.loads(response.body.decode())
    assert "characteristics" in decoded_response
    assert "status" in decoded_response["characteristics"][0]
    assert decoded_response["characteristics"][0]["status"] == -70402


@pytest.mark.parametrize(
    ("reader", "expected"),
    [
        pytest.param(("1.2.3.4", 5), b'"value":7', id="writer"),
        pytest.param(("5.6.7.8", 9), b'"value":0', id="other-controller"),
    ],
)
async def test_handle_get_characteristics_write_response_per_client(
    driver: AccessoryDriver, reader: tuple[str, int], expected: bytes
) -> None:
    """Only the client that wrote reads the write response back."""
    acc = Accessory(driver, "TestAcc", aid=1)
    service = Service(uuid1(), "Test Service")
    char = Characteristic(
        "Value",
        uuid1(),
        {PROP_FORMAT: HAP_FORMAT_INT, PROP_PERMISSIONS: ["pr", "pw", "wr"]},
    )
    char.setter_callback = lambda _value: 7
    service.add_characteristic(char)
    acc.add_service(service)
    driver.add_accessory(acc)
    iid = acc.iid_manager.get_iid(char)

    writer = hap_handler.HAPServerHandler(driver, ("1.2.3.4", 5))
    writer.is_encrypted = True
    writer.response = hap_handler.HAPResponse()
    writer.request_body = (
        b'{"characteristics":[{"aid":1,"iid":%d,"value":5,"r":true}]}' % iid
    )
    writer.handle_set_characteristics()
    assert writer.response.task is not None
    await writer.response.task
    assert b'"value":7' in writer.response.body

    handler = hap_handler.HAPServerHandler(driver, reader)
    handler.is_encrypted = True
    response = hap_handler.HAPResponse()
    handler.response = response
    handler.path = f"/characteristics?id=1.{iid}"
    handler.parsed_url = urlparse(handler.path)
    handler.handle_get_characteristics()
    assert response.task is not None
    await response.task

    assert response.status_code == 200
    assert expected in response.body


def test_handle_resource_unencrypted_rejected(driver: AccessoryDriver) -> None:
    """Verify an unencrypted POST /resource is rejected with 401.

    /resource returns camera snapshots, so it must require a secured
    (pair-verified) session like every other data handler.
    """
    driver.add_accessory(Accessory(driver, "TestAcc"))

    handler = hap_handler.HAPServerHandler(driver, "peername")
    handler.is_encrypted = False
    request = h11.Request(method="POST", target="/resource", headers=[(b"host", b"t")])
    response = handler.dispatch(request, b'{"aid": 1}')

    assert response.status_code == 401
    assert json.loads(response.body)["status"] == (
        HAP_SERVER_STATUS.INSUFFICIENT_PRIVILEGES
    )


async def test_handle_resource_encrypted_allows_snapshot(
    driver: AccessoryDriver,
) -> None:
    """Verify an encrypted POST /resource still reaches the snapshot."""

    class SnapshotAccessory(Accessory):
        async def async_get_snapshot(self, _data: Any) -> bytes:
            return b"jpeg-data"

    driver.add_accessory(SnapshotAccessory(driver, "TestAcc"))

    handler = hap_handler.HAPServerHandler(driver, "peername")
    handler.is_encrypted = True
    request = h11.Request(method="POST", target="/resource", headers=[(b"host", b"t")])
    response = handler.dispatch(request, b'{"aid": 1}')

    assert response.status_code == 200
    assert response.task is not None
    assert await response.task == b"jpeg-data"


@pytest.mark.parametrize("case", LEADING_ZERO)
@pytest.mark.parametrize("name", CONVENTIONS)
def test_pair_setup_leading_zero_byte(
    driver: AccessoryDriver, name: str, case: str
) -> None:
    """Verify pair-setup M1-M6 when an SRP value starts with a zero byte.

    The controller derives HAMK and every HKDF key from its own session key,
    so any disagreement on M, HAMK or K fails here. A rejected pairing
    (REJECTED) gets an authentication error.
    """
    tags, states = hap_handler.HAP_TLV_TAGS, hap_handler.HAP_TLV_STATES
    handler = hap_handler.HAPServerHandler(driver, "peername")
    request = h11.Request(method="POST", target="/pair-setup", headers=[("host", "t")])
    a, b = LEADING_ZERO[case]

    server = Server(CTX, USERNAME, PASSWORD, s=SALT, b=b)
    with patch("pyhap.accessory_driver.SrpServer", return_value=server):
        m1 = tlv.encode(tags.SEQUENCE_NUM, states.M1, tags.REQUEST_TYPE, b"\x00")
        m2 = tlv.decode(handler.dispatch(request, m1).body)
    # b is given, so the accessory keeps a B with a leading zero and sends it short.
    assert (len(m2[tags.PUBLIC_KEY]) < 384) == ("B" in case)
    proof = prove(CONVENTIONS[name], a, m2[tags.SALT], m2[tags.PUBLIC_KEY])

    m3 = tlv.encode(
        tags.SEQUENCE_NUM,
        states.M3,
        tags.PUBLIC_KEY,
        proof.A,
        tags.PASSWORD_PROOF,
        proof.M,
    )
    m4 = tlv.decode(handler.dispatch(request, m3).body)
    if (name, case) in REJECTED:
        assert m4 == {
            tags.SEQUENCE_NUM: states.M4,
            tags.ERROR_CODE: hap_handler.HAP_TLV_ERRORS.AUTHENTICATION,
        }
        return
    assert m4 == {tags.SEQUENCE_NUM: states.M4, tags.PASSWORD_PROOF: proof.HAMK}

    encryption_key = hap_hkdf(proof.K, handler.PAIRING_3_SALT, handler.PAIRING_3_INFO)
    controller_key = hap_hkdf(proof.K, handler.PAIRING_4_SALT, handler.PAIRING_4_INFO)
    accessory_key = hap_hkdf(proof.K, handler.PAIRING_5_SALT, handler.PAIRING_5_INFO)
    cipher = ChaCha20Poly1305(encryption_key)
    private_key = ed25519.Ed25519PrivateKey.generate()
    public_key = private_key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    signature = private_key.sign(controller_key + CLIENT_UUID_BYTES + public_key)
    sub_tlv = tlv.encode(
        tags.USERNAME,
        CLIENT_UUID_BYTES,
        tags.PUBLIC_KEY,
        public_key,
        tags.PROOF,
        signature,
    )
    encrypted = cipher.encrypt(b"\x00\x00\x00\x00PS-Msg05", sub_tlv, b"")
    m5 = tlv.encode(tags.SEQUENCE_NUM, states.M5, tags.ENCRYPTED_DATA, encrypted)
    with patch.object(driver, "async_persist"):
        response = handler.dispatch(request, m5)
    assert response.pairing_changed

    m6 = tlv.decode(response.body)
    assert m6[tags.SEQUENCE_NUM] == states.M6
    reply = tlv.decode(
        cipher.decrypt(b"\x00\x00\x00\x00PS-Msg06", m6[tags.ENCRYPTED_DATA], b"")
    )
    ed25519.Ed25519PublicKey.from_public_bytes(reply[tags.PUBLIC_KEY]).verify(
        reply[tags.PROOF], accessory_key + reply[tags.USERNAME] + reply[tags.PUBLIC_KEY]
    )


def test_pairing_two_rejects_zero_a(driver: AccessoryDriver) -> None:
    """Verify a pair-setup M3 with A % N == 0 gets an authentication error.

    A zero (or N-multiple) A makes the SRP session key public, so the client
    could otherwise forge the proof and pair without the setup code.
    """
    driver.add_accessory(Accessory(driver, "TestAcc"))

    handler = hap_handler.HAPServerHandler(driver, "peername")
    handler.is_encrypted = False
    response = hap_handler.HAPResponse()
    handler.response = response
    handler.request_body = tlv.encode(
        hap_handler.HAP_TLV_TAGS.SEQUENCE_NUM,
        hap_handler.HAP_TLV_STATES.M3,
        hap_handler.HAP_TLV_TAGS.PUBLIC_KEY,
        b"\x00",
        hap_handler.HAP_TLV_TAGS.PASSWORD_PROOF,
        b"\x00" * 64,
    )
    driver.setup_srp_verifier()
    handler.handle_pairing()

    tlv_objects = tlv.decode(response.body)

    assert tlv_objects == {
        hap_handler.HAP_TLV_TAGS.SEQUENCE_NUM: hap_handler.HAP_TLV_STATES.M4,
        hap_handler.HAP_TLV_TAGS.ERROR_CODE: hap_handler.HAP_TLV_ERRORS.AUTHENTICATION,
    }


def test_pairing_lockout_after_failed_attempts(driver: AccessoryDriver) -> None:
    """Verify pair-setup locks out after too many failed SRP proofs.

    Each failed proof is a setup-code guess, so excess failures must be
    answered with BUSY instead of letting the peer keep guessing.
    """
    driver.add_accessory(Accessory(driver, "TestAcc"))
    driver.setup_srp_verifier()

    handler = hap_handler.HAPServerHandler(driver, "peername")
    handler.is_encrypted = False

    for _ in range(MAX_FAILED_PAIRING_ATTEMPTS):
        response = hap_handler.HAPResponse()
        handler.response = response
        handler.request_body = tlv.encode(
            hap_handler.HAP_TLV_TAGS.SEQUENCE_NUM,
            hap_handler.HAP_TLV_STATES.M3,
            hap_handler.HAP_TLV_TAGS.PUBLIC_KEY,
            b"\x01",
            hap_handler.HAP_TLV_TAGS.PASSWORD_PROOF,
            b"\x00" * 64,
        )
        handler.handle_pairing()

        tlv_objects = tlv.decode(response.body)
        assert tlv_objects == {
            hap_handler.HAP_TLV_TAGS.SEQUENCE_NUM: hap_handler.HAP_TLV_STATES.M4,
            hap_handler.HAP_TLV_TAGS.ERROR_CODE: (
                hap_handler.HAP_TLV_ERRORS.AUTHENTICATION
            ),
        }

    assert driver.pairing_locked_out

    # Further pair-setup attempts - even a fresh M1 - are answered with BUSY.
    response = hap_handler.HAPResponse()
    handler.response = response
    handler.request_body = tlv.encode(
        hap_handler.HAP_TLV_TAGS.SEQUENCE_NUM,
        hap_handler.HAP_TLV_STATES.M1,
    )
    handler.handle_pairing()

    tlv_objects = tlv.decode(response.body)
    assert tlv_objects == {
        hap_handler.HAP_TLV_TAGS.SEQUENCE_NUM: hap_handler.HAP_TLV_STATES.M2,
        hap_handler.HAP_TLV_TAGS.ERROR_CODE: hap_handler.HAP_TLV_ERRORS.BUSY,
    }


def test_pair_setup_m5_after_refused_proof(driver: AccessoryDriver) -> None:
    """Verify an M5 cannot use a session key whose M3 proof was refused.

    GHSA-pf94-f6m7-88cc: the SRP server kept the session key after a refused
    proof, and the M5 step - which only checks the key - then completed
    pairing and served as an oracle for guessing the setup code, uncounted
    by the pair-setup lockout. No key is held without an accepted proof, so
    the M5 is refused like any wrong key, even one built from the right code.
    """
    tags, states = hap_handler.HAP_TLV_TAGS, hap_handler.HAP_TLV_STATES
    handler = hap_handler.HAPServerHandler(driver, "peername")
    request = h11.Request(method="POST", target="/pair-setup", headers=[("host", "t")])
    a, b = LEADING_ZERO["A"]

    server = Server(CTX, USERNAME, PASSWORD, s=SALT, b=b)
    with patch("pyhap.accessory_driver.SrpServer", return_value=server):
        m1 = tlv.encode(tags.SEQUENCE_NUM, states.M1, tags.REQUEST_TYPE, b"\x00")
        m2 = tlv.decode(handler.dispatch(request, m1).body)
    proof = prove(CONVENTIONS["ADK"], a, m2[tags.SALT], m2[tags.PUBLIC_KEY])

    # An M3 with a wrong proof is refused and counted, and keeps no key.
    m3 = tlv.encode(
        tags.SEQUENCE_NUM,
        states.M3,
        tags.PUBLIC_KEY,
        proof.A,
        tags.PASSWORD_PROOF,
        bytes(64),
    )
    assert tlv.decode(handler.dispatch(request, m3).body) == {
        tags.SEQUENCE_NUM: states.M4,
        tags.ERROR_CODE: hap_handler.HAP_TLV_ERRORS.AUTHENTICATION,
    }
    assert driver._failed_pairing_attempts == 1
    assert server.Kb is None

    def m5_blob(key: bytes) -> bytes:
        """An M5 request whose encrypted data is built from a session key."""
        encryption_key = hap_hkdf(key, handler.PAIRING_3_SALT, handler.PAIRING_3_INFO)
        controller_key = hap_hkdf(key, handler.PAIRING_4_SALT, handler.PAIRING_4_INFO)
        private_key = ed25519.Ed25519PrivateKey.generate()
        public_key = private_key.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )
        signature = private_key.sign(controller_key + CLIENT_UUID_BYTES + public_key)
        sub_tlv = tlv.encode(
            tags.USERNAME,
            CLIENT_UUID_BYTES,
            tags.PUBLIC_KEY,
            public_key,
            tags.PROOF,
            signature,
        )
        encrypted = ChaCha20Poly1305(encryption_key).encrypt(
            b"\x00\x00\x00\x00PS-Msg05", sub_tlv, b""
        )
        return tlv.encode(tags.SEQUENCE_NUM, states.M5, tags.ENCRYPTED_DATA, encrypted)

    refused = {
        tags.SEQUENCE_NUM: states.M6,
        tags.ERROR_CODE: hap_handler.HAP_TLV_ERRORS.AUTHENTICATION,
    }
    # An M5 built from a wrong key and one built from the right key get the
    # same refusal, so the response reveals nothing about any guess. Before
    # the fix the right key completed the pairing after the refused M3.
    for key in (bytes(64), proof.K):
        response = handler.dispatch(request, m5_blob(key))
        assert tlv.decode(response.body) == refused
        assert not response.pairing_changed
        assert not driver.state.paired
        assert driver._failed_pairing_attempts == 1
        assert not driver.pairing_locked_out


def test_invalid_pairing_two(driver: AccessoryDriver) -> None:
    """Verify we respond with error with invalid request."""
    driver.add_accessory(Accessory(driver, "TestAcc"))

    handler = hap_handler.HAPServerHandler(driver, "peername")
    handler.is_encrypted = False
    response = hap_handler.HAPResponse()
    handler.response = response
    handler.request_body = tlv.encode(
        hap_handler.HAP_TLV_TAGS.SEQUENCE_NUM,
        hap_handler.HAP_TLV_STATES.M3,
        hap_handler.HAP_TLV_TAGS.ENCRYPTED_DATA,
        b"",
        hap_handler.HAP_TLV_TAGS.PUBLIC_KEY,
        b"",
        hap_handler.HAP_TLV_TAGS.PASSWORD_PROOF,
        b"",
    )
    handler.accessory_handler.setup_srp_verifier()
    handler.handle_pairing()

    tlv_objects = tlv.decode(response.body)

    assert tlv_objects == {
        hap_handler.HAP_TLV_TAGS.SEQUENCE_NUM: hap_handler.HAP_TLV_STATES.M4,
        hap_handler.HAP_TLV_TAGS.ERROR_CODE: hap_handler.HAP_TLV_ERRORS.AUTHENTICATION,
    }


def test_invalid_pairing_three(driver: AccessoryDriver) -> None:
    """Verify we respond with error with invalid request."""
    driver.add_accessory(Accessory(driver, "TestAcc"))

    handler = hap_handler.HAPServerHandler(driver, "peername")
    handler.is_encrypted = False
    response = hap_handler.HAPResponse()
    handler.response = response
    handler.request_body = tlv.encode(
        hap_handler.HAP_TLV_TAGS.SEQUENCE_NUM,
        hap_handler.HAP_TLV_STATES.M5,
        hap_handler.HAP_TLV_TAGS.ENCRYPTED_DATA,
        b"",
    )
    handler.accessory_handler.setup_srp_verifier()
    # A valid (non-zero mod N) A is needed to reach the M5 decrypt step.
    handler.accessory_handler.srp_verifier.set_A(b"\x01")
    handler.handle_pairing()

    tlv_objects = tlv.decode(response.body)

    assert tlv_objects == {
        hap_handler.HAP_TLV_TAGS.SEQUENCE_NUM: hap_handler.HAP_TLV_STATES.M6,
        hap_handler.HAP_TLV_TAGS.ERROR_CODE: hap_handler.HAP_TLV_ERRORS.AUTHENTICATION,
    }


def _dispatch_write_to_async_setter(
    driver: AccessoryDriver, setter: Any, body: bytes
) -> hap_handler.HAPResponse:
    """Dispatch a characteristics write to a wr characteristic with ``setter``."""
    acc = Accessory(driver, "TestAcc")
    service = Service(uuid1(), "Test Service")
    char = Characteristic(
        "Value", uuid1(), {"Format": "int", "Permissions": ["pr", "pw", "wr"]}
    )
    char.setter_callback = setter
    service.add_characteristic(char)
    acc.add_service(service)
    driver.add_accessory(acc)
    assert acc.iid_manager.get_iid(char) == 9

    handler = hap_handler.HAPServerHandler(driver, "peername")
    handler.is_encrypted = True
    request = h11.Request(
        method="PUT", target="/characteristics", headers=[(b"host", b"t")]
    )
    return handler.dispatch(request, body)


async def _async_return_one(_value: int) -> int:
    await asyncio.sleep(0)
    return 1


async def _async_sleep(_value: int) -> None:
    await asyncio.sleep(10)


@pytest.mark.parametrize(
    ("body", "status_code", "headers", "response_body"),
    [
        pytest.param(
            b'{"characteristics":[{"aid":1,"iid":9,"value":0,"r":true}]}',
            207,
            [("Content-Type", "application/hap+json")],
            b'{"characteristics":[{"status":0,"value":1,"aid":1,"iid":9}]}',
            id="write-response",
        ),
        pytest.param(
            b'{"characteristics":[{"aid":1,"iid":9,"value":0}]}',
            204,
            [],
            b"",
            id="no-write-response",
        ),
    ],
)
async def test_handle_set_characteristics_async_setter(
    driver: AccessoryDriver,
    body: bytes,
    status_code: int,
    headers: list[tuple[str, str]],
    response_body: bytes,
) -> None:
    """A write to an async setter is answered once the setter is done."""
    response = _dispatch_write_to_async_setter(driver, _async_return_one, body)

    assert response.task is not None
    assert await response.task == response_body
    assert response.status_code == status_code
    assert response.headers == headers


async def test_handle_set_characteristics_async_setter_timeout(
    driver: AccessoryDriver,
) -> None:
    """An async setter that does not finish in time answers -70408 for its char."""
    with patch.object(hap_handler, "RESPONSE_TIMEOUT", 0.01):
        response = _dispatch_write_to_async_setter(
            driver, _async_sleep, b'{"characteristics":[{"aid":1,"iid":9,"value":0}]}'
        )
        assert response.task is not None
        assert await response.task == (
            b'{"characteristics":[{"status":-70408,"aid":1,"iid":9}]}'
        )
    assert response.status_code == 207


class _GetOneDelegate(CharacteristicDelegate):
    """Answers reads with 1."""

    async def on_get(self, context: CharReadContext) -> int:
        return 1


class _SlowGetDelegate(CharacteristicDelegate):
    """Never answers a read in time."""

    async def on_get(self, context: CharReadContext) -> None:
        await asyncio.sleep(10)


def _dispatch_read_to_delegate(
    driver: AccessoryDriver, delegate: CharacteristicDelegate, target: str
) -> hap_handler.HAPResponse:
    """Dispatch a GET to a readable characteristic with ``delegate``."""
    acc = Accessory(driver, "TestAcc")
    service = Service(uuid1(), "Test Service")
    char = Characteristic(
        "Value", uuid1(), {"Format": "int", "Permissions": ["pr", "pw"]}
    )
    char.delegate = delegate
    service.add_characteristic(char)
    acc.add_service(service)
    driver.add_accessory(acc)
    assert acc.iid_manager.get_iid(char) == 9

    handler = hap_handler.HAPServerHandler(driver, "peername")
    handler.is_encrypted = True
    request = h11.Request(method="GET", target=target, headers=[(b"host", b"t")])
    return handler.dispatch(request, None)


async def test_handle_get_characteristics_waits_for_delegate(
    driver: AccessoryDriver,
) -> None:
    """A read of a delegate char is answered once on_get is done."""
    response = _dispatch_read_to_delegate(
        driver, _GetOneDelegate(), "/characteristics?id=1.9"
    )

    assert response.task is not None
    assert await response.task == b'{"characteristics":[{"aid":1,"iid":9,"value":1}]}'
    assert response.status_code == 200
    assert response.headers == [("Content-Type", "application/hap+json")]


async def test_handle_get_characteristics_delegate_timeout(
    driver: AccessoryDriver,
) -> None:
    """A slow on_get answers -70408 for its characteristic."""
    with patch.object(hap_handler, "RESPONSE_TIMEOUT", 0.01):
        response = _dispatch_read_to_delegate(
            driver, _SlowGetDelegate(), "/characteristics?id=1.9"
        )
        assert response.task is not None
        assert await response.task == (
            b'{"characteristics":[{"aid":1,"iid":9,"status":-70408}]}'
        )
    assert response.status_code == 207


async def test_handle_accessories_waits_for_delegate(driver: AccessoryDriver) -> None:
    """An accessories request is answered once its delegate reads are done."""
    response = _dispatch_read_to_delegate(driver, _GetOneDelegate(), "/accessories")

    assert response.task is not None
    body = json.loads(await response.task)
    (rep,) = [
        rep
        for acc_rep in body["accessories"]
        for service_rep in acc_rep["services"]
        for rep in service_rep["characteristics"]
        if rep["iid"] == 9
    ]
    assert rep["value"] == 1
    assert response.status_code == 200
