"""Module for `State` class."""

from collections.abc import Callable
from typing import Any
from uuid import UUID

from cryptography.hazmat.primitives.asymmetric import ed25519

from pyhap import util
from pyhap.const import (
    CLIENT_PROP_PERMS,
    DEFAULT_CONFIG_VERSION,
    DEFAULT_PORT,
    MAX_CONFIG_VERSION,
)

ADMIN_BIT = 0x01


class State:
    """Class to store all (semi-)static information.

    That includes all needed for setup of driver and pairing.
    """

    addreses: list[str]

    def __init__(
        self,
        *,
        address: str | list[str] | None = None,
        mac: str | None = None,
        pincode: bytes | None = None,
        port: int | None = None,
    ) -> None:
        """Initialize a new object. Create key pair.

        Must be called with keyword arguments.
        """
        if address:
            if isinstance(address, str):
                self.addresses = [address]
            else:
                self.addresses = address
        else:
            self.addresses = [util.get_local_address()]
        self.mac: str = mac or util.generate_mac()
        self.pincode = pincode or util.generate_pincode()
        self.port = port or DEFAULT_PORT
        self.setup_id = util.generate_setup_id()

        self.config_version = DEFAULT_CONFIG_VERSION
        self.paired_clients: dict[UUID, bytes] = {}
        self.client_properties = {}

        self.private_key = ed25519.Ed25519PrivateKey.generate()
        self.public_key = self.private_key.public_key()
        self.uuid_to_bytes: dict[UUID, bytes] = {}
        self.accessories_hash = None
        self.accessory_states: dict[int, dict[str, Any]] = {}
        # Called once the last pairing is gone. The driver resets its
        # accessories with it, whoever removed the pairing.
        self.on_unpaired: Callable[[], None] | None = None

    @property
    def address(self) -> str:
        """Return the first address for backwards compat."""
        return self.addresses[0]

    # ### Pairing ###
    @property
    def paired(self) -> bool:
        """Return if main accessory is currently paired."""
        return len(self.paired_clients) > 0

    def is_admin(self, client_uuid: UUID | None) -> bool:
        """Check if a paired client is an admin."""
        if client_uuid not in self.client_properties:
            return False
        return bool(self.client_properties[client_uuid][CLIENT_PROP_PERMS] & ADMIN_BIT)

    def add_paired_client(
        self, client_username_bytes: bytes, client_public: bytes, perms: bytes
    ) -> None:
        """Add a given client to dictionary of paired clients.

        :param client_username_bytes: The client's user id bytes.
        :type client_username_bytes: bytes

        :param client_public: The client's public key
            (not the session public key).
        :type client_public: bytes
        """
        client_username_str = client_username_bytes.decode("utf-8")
        client_uuid = UUID(client_username_str)
        self.uuid_to_bytes[client_uuid] = client_username_bytes
        self.paired_clients[client_uuid] = client_public
        self.client_properties[client_uuid] = {CLIENT_PROP_PERMS: ord(perms)}

    def remove_paired_client(self, client_uuid: UUID) -> None:
        """Remove a given client from dictionary of paired clients.

        With the last admin all pairings go, and ``on_unpaired`` is called.

        :param client_uuid: The client's UUID.
        :type client_uuid: uuid.UUID
        """
        self.paired_clients.pop(client_uuid)
        self.client_properties.pop(client_uuid)
        self.uuid_to_bytes.pop(client_uuid, None)

        # All pairings must be removed when the last admin is removed
        if not any(self.is_admin(client_uuid) for client_uuid in self.paired_clients):
            self.paired_clients.clear()
            self.client_properties.clear()
            # A new home must not inherit the previous home's settings.
            self.accessory_states.clear()
            if self.on_unpaired is not None:
                self.on_unpaired()

    def set_accessories_hash(self, accessories_hash: Any) -> bool:
        """Set the accessories hash and increment the config version if needed."""
        if self.accessories_hash == accessories_hash:
            return False
        self.accessories_hash = accessories_hash
        self.increment_config_version()
        return True

    def increment_config_version(self) -> None:
        """Increment the config version."""
        self.config_version += 1
        if self.config_version > MAX_CONFIG_VERSION:
            self.config_version = 1
