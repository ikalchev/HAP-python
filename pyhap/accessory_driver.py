"""AccessoryDriver - glues together the HAP Server, accessories and mDNS advertising.

Sending updates to clients

The process of sending value changes to clients happens in two parts - on one hand,
the value change is indicated by a Characteristic and, on the other, that change is
sent to a client. To begin, typically, something in the Accessory's run method will do
set_value(foo, notify=True) on one of its contained Characteristic. This in turn will
create a HAP representation of the change and publish it to the Accessory. This will
then add some more information and eventually the value change will reach the
AccessoryDriver (all this happens through the publish() interface). The AccessoryDriver
will then check if there is a client that subscribed for events from this exact
Characteristic from this exact Accessory (remember, it could be a Bridge with more
than one Accessory in it). If so, a task is created to send the event to the
subscribers. This terminates the call chain and concludes the publishing process
from the Characteristic, the Characteristic does not block waiting for the actual
send to happen.
"""

import asyncio
import base64
from collections import defaultdict
from collections.abc import Awaitable, Callable, Coroutine
from concurrent.futures import ThreadPoolExecutor
import hashlib
import inspect
import ipaddress
import logging
import math
import os
import re
import sys
import tempfile
import threading
import time
from typing import Any, NamedTuple, TypeGuard
from uuid import UUID

from zeroconf import ServiceInfo
from zeroconf.asyncio import AsyncZeroconf

from pyhap import util
from pyhap.accessory import Accessory, Bridge, get_topic
from pyhap.characteristic import (
    ADMIN_ONLY_WRITE,
    PROP_ADMIN_ONLY_ACCESS,
    PROP_PERMISSIONS,
    Characteristic,
    CharacteristicError,
    CharacteristicWrite,
    HAPValue,
)
from pyhap.connection import HAPConnectionHandle
from pyhap.const import (
    HAP_PERMISSION_NOTIFY,
    HAP_PERMISSION_READ,
    HAP_PERMISSION_TIMED_WRITE,
    HAP_PERMISSION_WRITE,
    HAP_PERMISSION_WRITE_RESPONSE,
    HAP_PROTOCOL_SHORT_VERSION,
    HAP_REPR_ACCS,
    HAP_REPR_AID,
    HAP_REPR_CHARS,
    HAP_REPR_IID,
    HAP_REPR_PID,
    HAP_REPR_SERVICES,
    HAP_REPR_STATUS,
    HAP_REPR_TTL,
    HAP_REPR_VALUE,
    HAP_REPR_WRITE_RESPONSE,
    STANDALONE_AID,
)
from pyhap.context import (
    CharReadContext,
    CharWriteContext,
    Context,
    ServiceWriteContext,
)
from pyhap.delegates import CharacteristicDelegate
from pyhap.encoder import AccessoryEncoder
from pyhap.hap_server import HAPServer
from pyhap.hsrp import Server as SrpServer
from pyhap.loader import Loader
from pyhap.params import get_srp_context
from pyhap.service import Service
from pyhap.state import State

from .const import HAP_SERVER_STATUS
from .errors import HapStatusError
from .util import callback

logger = logging.getLogger(__name__)

SERVICE_CALLBACK = "callback"
SERVICE_CHARS = "chars"
SERVICE_IIDS = "iids"
HAP_SERVICE_TYPE = "_hap._tcp.local."
VALID_MDNS_REGEX = re.compile(r"[^A-Za-z0-9\-]+")
LEADING_TRAILING_SPACE_DASH = re.compile(r"^[ -]+|[ -]+$")
DASH_REGEX = re.compile(r"[-]+")
KEYS_TO_EXCLUDE = {HAP_REPR_IID, HAP_REPR_AID}

# Consecutive failed pair-setup proofs (each is a setup-code guess) before
# pair-setup is locked out, and for how long.
MAX_FAILED_PAIRING_ATTEMPTS = 5
PAIRING_LOCKOUT_SECONDS = 60

# Prepared writes are short-lived (HomeKit uses ~10 second TTLs); cap both
# the TTL and the number of pending writes per client so a paired peer cannot
# grow ``prepared_writes`` without bound.
MAX_PREPARED_WRITES_PER_CLIENT = 16
MAX_PREPARED_WRITE_TTL_SECONDS = 30.0


def _is_hap_int(value: Any) -> TypeGuard[int]:
    """Whether ``value`` is a JSON integer, not a bool."""
    return isinstance(value, int) and not isinstance(value, bool)


def _stored_value(char: Characteristic, value: HAPValue) -> HAPValue:
    """Return the value ``client_update_value`` stores for ``value``."""
    try:
        stored: HAPValue = char.to_valid_value(value)
    except ValueError:
        return value
    return stored


def _wrap_char_setter(
    char: Any, value: Any, connection: HAPConnectionHandle, notify: bool = True
) -> tuple[int, Any]:
    """Process an characteristic setter callback trapping and logging all exceptions."""
    try:
        # The driver finishes the update of a coroutine setter once it is done.
        response = char.client_update_value(
            value, connection, notify=notify, defer_notify=True
        )
    except HapStatusError as e:
        # The setter answers the controller with its own HAP status.
        logger.debug(
            "%s: Characteristic %s answered status %s for value %s",
            connection.client_addr,
            char.display_name,
            e.status,
            value,
        )
        return e.status, None
    except Exception:
        logger.exception(
            "%s: Error while setting characteristic %s to %s",
            connection.client_addr,
            char.display_name,
            value,
        )
        return HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE, None
    return HAP_SERVER_STATUS.SUCCESS, response


def _close_unsupported_coroutine(result: Any, name: str) -> None:
    """Close a coroutine an accessory or service setter returned.

    Only characteristic setters may be coroutine functions.
    """
    if inspect.iscoroutine(result):
        result.close()
        logger.warning(
            "%s: only characteristic setters may be coroutine functions", name
        )


def _wrap_acc_setter(acc: Any, updates_by_service: Any, client_addr: Any) -> Any:
    """Process an accessory setter callback trapping and logging all exceptions."""
    try:
        _close_unsupported_coroutine(
            acc.setter_callback(updates_by_service), acc.display_name
        )
    except HapStatusError as e:
        # The callback answers the controller with its own HAP status,
        # applied to every characteristic of the accessory in the request.
        logger.debug(
            "%s: The %s accessory answered status %s for %s",
            client_addr,
            acc.display_name,
            e.status,
            updates_by_service,
        )
        return e.status
    except Exception:
        logger.exception(
            "%s: Error while setting characteristics to %s for the %s accessory",
            updates_by_service,
            client_addr,
            acc,
        )
        return HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE
    return HAP_SERVER_STATUS.SUCCESS


def _wrap_service_setter(service: Any, chars: Any, client_addr: Any) -> Any:
    """Process a service setter callback trapping and logging all exceptions."""
    # Ideally this would pass the chars as is without converting
    # them to the display_name, but that would break existing
    # consumers of the data.
    service_chars = {char.display_name: value for char, value in chars.items()}
    try:
        _close_unsupported_coroutine(
            service.setter_callback(service_chars), service.display_name
        )
    except HapStatusError as e:
        # The callback answers the controller with its own HAP status,
        # applied to every characteristic of the service in the request.
        logger.debug(
            "%s: The %s service answered status %s for %s",
            client_addr,
            service.display_name,
            e.status,
            service_chars,
        )
        return e.status
    except Exception:
        logger.exception(
            "%s: Error while setting characteristics to %s for the %s service",
            service_chars,
            client_addr,
            service.display_name,
        )
        return HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE
    return HAP_SERVER_STATUS.SUCCESS


class _PendingWrite(NamedTuple):
    """A characteristic write whose setter returned a coroutine."""

    result: dict[str, Any]  # The result entry to complete.
    coro: Coroutine[Any, Any, Any]
    write_response: bool  # Whether the controller asked for a write response.
    char: Characteristic
    previous_value: Any  # The value before the write, to tell if it changed.
    notify: bool  # Whether subscribers learn the value once the setter is done.


class _DelegateRead(NamedTuple):
    """A delegate-backed read of one characteristic.

    ``rep`` is the HAP entry the read answers; the caller's ``answer``
    callback fills it with the value or the failure status.
    """

    rep: dict[str, Any]
    char: Characteristic
    delegate: CharacteristicDelegate


def _ignore_read_answer(read: _DelegateRead, value: Any, status: int | None) -> None:
    """Drop the rep answer of a background read of a direct call.

    A direct call answers the stored values at once; the background job
    only refreshes them, so its per-read answer has nothing left to fill.
    """


class _DelegateWrite(NamedTuple):
    """A characteristic write the delegate stage applies.

    ``delegate`` is the characteristic's delegate, or ``None`` for a
    legacy callback characteristic of a gated service, which the stage
    applies after the gate like the legacy path applies it.
    """

    char: Characteristic
    value: Any  # The validated value ``on_set`` receives, the raw one otherwise.
    previous_value: Any
    result: dict[str, Any]  # The result entry to complete.
    write_response: bool
    private_write: bool
    service: Service
    delegate: CharacteristicDelegate | None


class _DelegateWork:
    """The writes of a request that its delegate stage gates and applies.

    A service with a delegate is gated as a whole: every value the
    request writes to it goes to its gate first, and the writes of the
    service - delegate or legacy callback - are applied only after the
    gate accepted.
    """

    __slots__ = ("gates", "is_admin", "writes")

    def __init__(self, is_admin: bool) -> None:
        self.gates: dict[Service, dict[Characteristic, Any]] = {}
        self.writes: list[_DelegateWrite] = []
        self.is_admin = is_admin

    def __bool__(self) -> bool:
        """Whether the request has anything for the delegate stage."""
        return bool(self.gates or self.writes)


def _settle_private_write(
    char: Characteristic, previous_value: Any, request_value: Any, response: Any
) -> Any:
    """Settle a write that only its connection may read back.

    The written value of such a write is a request, e.g. a Setup
    Endpoints offer. What the callback answered is the state; whatever
    it leaves in the value is an answer for the writer only. Neither
    the former value of a refused write nor the request the callback
    left alone is an answer. Returns the answer, if there is one.
    """
    if char.read_back_response:
        if response is None and char.value not in (
            previous_value,
            _stored_value(char, request_value),
        ):
            response = char.value
        char.value = previous_value
    elif char.value == _stored_value(char, request_value):
        char.value = previous_value
    return response


def _retrieve_late_result(task: asyncio.Future[Any]) -> None:
    """Retrieve the outcome of a setter that ran on after it was cancelled."""
    if not task.cancelled() and (err := task.exception()) is not None:
        logger.debug("Setter failed after it was cancelled", exc_info=err)


def _set_characteristics_response(
    results: dict[int, dict[int, dict[str, Any]]],
) -> dict[str, Any] | None:
    """Build the write response, or None if every write succeeded without a value."""
    characteristics = []
    nonempty_results_exist = False
    for aid, iid_results in results.items():
        for iid, result in iid_results.items():
            result[HAP_REPR_AID] = aid
            result[HAP_REPR_IID] = iid
            characteristics.append(result)
            if (
                result[HAP_REPR_STATUS] != HAP_SERVER_STATUS.SUCCESS
                or HAP_REPR_VALUE in result
            ):
                nonempty_results_exist = True

    return {HAP_REPR_CHARS: characteristics} if nonempty_results_exist else None


class AccessoryMDNSServiceInfo(ServiceInfo):
    """A mDNS service info representation of an accessory."""

    def __init__(
        self, accessory: Any, state: State, zeroconf_server: Any = None
    ) -> None:
        self.accessory = accessory
        self.state: State = state

        adv_data = self._get_advert_data()
        valid_name = self._valid_name()
        short_mac = self.state.mac[-8:].replace(":", "")
        # Append part of MAC address to prevent name conflicts
        name = f"{valid_name} {short_mac}.{HAP_SERVICE_TYPE}"
        valid_host_name = self._valid_host_name()
        server = zeroconf_server or f"{valid_host_name}-{short_mac}.local."
        super().__init__(
            HAP_SERVICE_TYPE,
            name=name,
            server=server,
            port=self.state.port,
            weight=0,
            priority=0,
            properties=adv_data,
            parsed_addresses=self.state.addresses,
        )

    def _valid_name(self) -> str:
        return re.sub(
            LEADING_TRAILING_SPACE_DASH,
            "",
            re.sub(VALID_MDNS_REGEX, " ", self.accessory.display_name),
        )

    def _valid_host_name(self) -> str:
        return re.sub(
            DASH_REGEX,
            "-",
            re.sub(VALID_MDNS_REGEX, " ", self.accessory.display_name)
            .strip()
            .replace(" ", "-")
            .strip("-"),
        )

    def _setup_hash(self) -> str:
        setup_hash_material = self.state.setup_id + self.state.mac
        temp_hash = hashlib.sha512()
        temp_hash.update(setup_hash_material.encode())
        return base64.b64encode(temp_hash.digest()[:4]).decode()

    def _get_advert_data(self) -> dict[str, str]:
        """Generate advertisement data from the accessory."""
        return {
            "md": self._valid_name(),
            "pv": HAP_PROTOCOL_SHORT_VERSION,
            "id": self.state.mac,
            # represents the 'configuration version' of an Accessory.
            # Increasing this 'version number' signals iOS devices to
            # re-fetch accessories data.
            "c#": str(self.state.config_version),
            "s#": "1",  # 'accessory state'
            "ff": "0",
            "ci": str(self.accessory.category),
            # 'sf == 1' means "discoverable by HomeKit iOS clients"
            "sf": "0" if self.state.paired else "1",
            "sh": self._setup_hash(),
        }


class AccessoryDriver:
    """An AccessoryDriver mediates between incoming requests from the HAPServer and
    the Accessory.

    The driver starts and stops the HAPServer, the mDNS advertisements and responds
    to events from the HAPServer.
    """

    def __init__(
        self,
        *,
        address: Any = None,
        port: int = 51234,
        persist_file: str = "accessory.state",
        pincode: Any = None,
        encoder: Any = None,
        loader: Any = None,
        loop: Any = None,
        mac: Any = None,
        listen_address: Any = None,
        advertised_address: Any = None,
        interface_choice: Any = None,
        async_zeroconf_instance: Any = None,
        zeroconf_server: Any = None,
        advertise: bool = True,
        enforce_timed_writes: bool = False,
    ) -> None:
        """Initialize a new AccessoryDriver object.

        :param pincode: The pincode that HAP clients must prove they know in order
            to pair with this `Accessory`. Defaults to None, in which case a random
            pincode is generated. The pincode has the format "xxx-xx-xxx", where x is
            a digit.
        :type pincode: bytes

        :param port: The local port on which the accessory will be accessible.
            In other words, this is the port of the HAPServer.
        :type port: int

        :param address: The local address on which the accessory will be accessible.
            In other words, this is the address of the HAPServer. If not given, the
            driver will try to select an address.
        :type address: str

        :param persist_file: The file name in which the state of the accessory
            will be persisted. This uses `expandvars`, so may contain `~` to
            refer to the user's home directory.
        :type persist_file: str

        :param encoder: The encoder to use when persisting/loading the Accessory state.
        :type encoder: AccessoryEncoder

        :param mac: The MAC address which will be used to identify the accessory.
            If not given, the driver will try to select a MAC address.
        :type mac: str

        :param listen_address: The local address on the HAPServer will listen.
            If not given, the value of the address parameter will be used.
        :type listen_address: str

        :param advertised_address: The addresses of the HAPServer announced via mDNS.
            This can be used to announce an external address from behind a NAT.
            If not given, the value of the address parameter will be used.
        :type advertised_address: str | list[str]

        :param interface_choice: The zeroconf interfaces to listen on.
        :type InterfacesType: [InterfaceChoice.Default, InterfaceChoice.All]

        :param async_zeroconf_instance: An AsyncZeroconf instance. When running multiple
            accessories or bridges a single zeroconf instance can be shared to avoid
            the overhead of processing the same data multiple times.

        :param zeroconf_server: The server name that will be used for the zeroconf
            ServiceInfo.
        :type zeroconf_server: str

        :param advertise: Whether to advertise the accessory via mDNS when
            the driver starts. Pass False to run the HAP server without
            mDNS advertising, e.g. for tests or benchmarks.
        :type advertise: bool

        :param enforce_timed_writes: Whether to reject a plain write to a
            characteristic with the timed write ("tw") permission with -70410,
            as the HAP specification requires. Off by default, because Home
            hubs write some tw characteristics, e.g. HomeKit Camera Active,
            without a timed write.
        :type enforce_timed_writes: bool
        """
        if loop is None:
            if sys.platform == "win32":
                loop = asyncio.ProactorEventLoop()
            else:
                loop = asyncio.new_event_loop()

            self.executor = ThreadPoolExecutor(
                max_workers=None, thread_name_prefix="SyncWorker"
            )
            loop.set_default_executor(self.executor)
            self.tid = threading.current_thread()
        else:
            self.tid = threading.main_thread()
            self.executor = None

        self.loop = loop

        self.accessory: Accessory | None = None
        self.advertise = advertise
        self.advertiser: AsyncZeroconf | None = async_zeroconf_instance
        self.zeroconf_server = zeroconf_server
        self.interface_choice = interface_choice

        self.persist_file = os.path.expanduser(persist_file)
        self.encoder = encoder or AccessoryEncoder()
        # Topics ("aid.iid") with the connections subscribed to them, see
        # HAPConnectionHandle.
        self.topics: dict[str, set[HAPConnectionHandle]] = {}
        self.loader = loader or Loader()
        self.aio_stop_event: asyncio.Event | None = None
        self.stop_event = threading.Event()

        self.safe_mode = False
        self.enforce_timed_writes = enforce_timed_writes

        self.mdns_service_info: ServiceInfo | None = None
        self._srp_verifier: SrpServer | None = None

        # Pair-setup rate limiting: each M1 regenerates a 3072-bit SRP
        # verifier and each failed proof is a pincode guess, so excess
        # failures lock pair-setup out for a while (see
        # ``register_failed_pairing_attempt``).
        self._failed_pairing_attempts = 0
        self._pairing_lockout_until = 0.0

        address = address or util.get_local_address()
        advertised_address = advertised_address or address
        self.state = State(
            address=advertised_address, mac=mac, pincode=pincode, port=port
        )

        self._listen_address: str | list[str] = listen_address or address
        network_tuple = (self._listen_address, self.state.port)
        self.http_server = HAPServer(network_tuple, self)
        # Timed writes pending their request, per connection.
        self.prepared_writes: dict[HAPConnectionHandle, dict[int, float]] = {}
        # Write responses of readable characteristics, per connection.
        self._write_responses: dict[
            HAPConnectionHandle, dict[Characteristic, HAPValue]
        ] = {}
        # The virtual handles of direct calls, see ``_connection_of``.
        self._direct_connections: dict[tuple[str, int] | None, HAPConnectionHandle] = {}
        # The identity of the next connection, see HAPConnectionHandle.
        self._connection_generation = 0

    def listen_address(self) -> str | list[str]:
        """Return the address, or list of addresses, the HAP server listens on."""
        return self._listen_address

    def start(self) -> None:
        """Start the event loop and call `start_service`.

        Pyhap will be stopped gracefully on a KeyBoardInterrupt.
        """
        try:
            logger.info("Starting the event loop")
            if (
                threading.current_thread() is threading.main_thread()
                and os.name != "nt"
                # The child watcher API was removed in Python 3.14; there the
                # default event loop reaps subprocesses without one.
                and hasattr(asyncio, "SafeChildWatcher")
            ):
                logger.debug("Setting child watcher")
                watcher = asyncio.SafeChildWatcher()
                watcher.attach_loop(self.loop)
                # Deprecated in 3.12, removed in 3.14; the hasattr guard
                # above keeps this branch unreachable on 3.14+.
                asyncio.set_child_watcher(watcher)  # ty: ignore[deprecated]
            else:
                logger.debug(
                    "Not setting a child watcher. Set one if "
                    "subprocesses will be started outside the main thread."
                )
            self.add_job(self.async_start())
            self.loop.run_forever()
        except KeyboardInterrupt:
            logger.debug("Got a KeyboardInterrupt, stopping driver")
            self.loop.call_soon_threadsafe(self.loop.create_task, self.async_stop())
            self.loop.run_forever()
        finally:
            self._cancel_pending_tasks()
            self.loop.close()
            logger.info("Closed the event loop")

    def _cancel_pending_tasks(self) -> None:
        """Cancel tasks still pending on the loop before it is closed.

        Without this, a task that is still running when the loop stops (e.g.
        a ``run_at_interval`` wrapper awaiting its ``run`` task) is destroyed
        pending at loop close, which asyncio logs as "Task was destroyed but
        it is pending!".
        """
        pending = [task for task in asyncio.all_tasks(self.loop) if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            self.loop.run_until_complete(
                asyncio.gather(*pending, return_exceptions=True)
            )

    def start_service(self) -> None:
        """Start the service."""
        self._validate_start()
        self.add_job(self.async_start)

    def _validate_start(self) -> None:
        """Validate we can start."""
        if self.accessory is None:
            raise ValueError(
                "You must assign an accessory to the driver, before you can start it."
            )

    async def async_start(self) -> None:
        """Starts the accessory.

        - Call the accessory's run method.
        - Start handling accessory events.
        - Start the HAP server.
        - Publish a mDNS advertisement.
        - Print the setup QR code if the accessory is not paired.

        All of the above are started in separate threads. Accessory thread is set as
        daemon.
        """
        self._validate_start()
        assert self.accessory is not None  # noqa: S101
        self.aio_stop_event = asyncio.Event()

        logger.info(
            "Starting accessory %s on addresses %s, port %s.",
            self.accessory.display_name,
            self.state.addresses,
            self.state.port,
        )

        # Start listening for requests
        logger.debug("Starting server.")
        await self.http_server.async_start(self.loop)

        # Update the hash of the accessories
        # in case the config version needs to be
        # incremented to tell iOS to drop the cache
        # for /accessories
        if self.state.set_accessories_hash(self.accessories_hash):
            self.async_persist()

        if self.advertise:
            # Advertise the accessory as a mDNS service.
            logger.debug("Starting mDNS.")
            self.mdns_service_info = AccessoryMDNSServiceInfo(
                self.accessory, self.state, self.zeroconf_server
            )

            if not self.advertiser:
                zc_args = {}
                if self.interface_choice is not None:
                    zc_args["interfaces"] = self.interface_choice
                self.advertiser = AsyncZeroconf(**zc_args)
            await (
                await self.advertiser.async_register_service(
                    self.mdns_service_info, cooperating_responders=True
                )
            )

        # Print accessory setup message
        if not self.state.paired:
            self.accessory.setup_message()

        # Start the accessory so it can do stuff.
        logger.debug("Starting accessory %s", self.accessory.display_name)
        self.add_job(self.accessory.run)
        logger.debug(
            "AccessoryDriver for %s started successfully", self.accessory.display_name
        )

    def stop(self) -> None:
        """Method to stop pyhap."""
        self.add_job(self.async_stop)

    async def async_stop(self) -> None:
        """Stops the AccessoryDriver and shutdown all remaining tasks."""
        self.stop_event.set()
        accessory = self.accessory
        assert accessory is not None  # noqa: S101
        assert self.aio_stop_event is not None  # noqa: S101
        logger.debug("Stopping HAP server and event sending")
        if self.advertise:
            assert self.advertiser is not None  # noqa: S101
            assert self.mdns_service_info is not None  # noqa: S101
            logger.debug("Stopping mDNS advertising for %s", accessory.display_name)
            await (
                await self.advertiser.async_unregister_service(self.mdns_service_info)
            )
            await self.advertiser.async_close()

        self.aio_stop_event.set()

        self.http_server.async_stop()

        logger.info(
            "Stopping accessory %s on address %s, port %s.",
            accessory.display_name,
            self.state.addresses,
            self.state.port,
        )

        await self.async_add_job(accessory.stop)

        logger.debug(
            "AccessoryDriver for %s stopped successfully", accessory.display_name
        )

        # Executor=None means a loop wasn't passed in
        if self.executor is not None:
            logger.debug("Shutdown executors")
            self.executor.shutdown()
            self.loop.stop()

        logger.debug("Stop completed")

    def add_job(self, target: Any, *args: Any) -> None:
        """Add job to executor pool."""
        if target is None:
            raise ValueError("Don't call add_job with None.")
        self.loop.call_soon_threadsafe(self.async_add_job, target, *args)

    @util.callback
    def async_add_job(self, target: Any, *args: Any) -> Any:
        """Add job from within the event loop."""
        task = None

        if asyncio.iscoroutine(target):
            task = self.loop.create_task(target)
        elif util.is_callback(target):
            self.loop.call_soon(target, *args)
        elif util.iscoro(target):
            task = self.loop.create_task(target(*args))
        else:
            task = self.loop.run_in_executor(None, target, *args)

        return task

    def add_accessory(self, accessory: Accessory) -> None:
        """Add top level accessory to driver."""
        self.accessory = accessory
        if accessory.aid is None:
            accessory.aid = STANDALONE_AID
        elif accessory.aid != STANDALONE_AID:
            raise ValueError("Top-level accessory must have the AID == 1.")
        if os.path.exists(self.persist_file):
            logger.info("Loading Accessory state from `%s`", self.persist_file)
            self.load()
            # Accessories built before load() have not seen their stored state.
            accessory.restore_accessory_state()
        else:
            logger.info("Storing Accessory state in `%s`", self.persist_file)
            self.persist()

    @util.callback
    def async_subscribe_client_topic(
        self, client: HAPConnectionHandle, topic: str, subscribe: bool = True
    ) -> None:
        """(Un)Subscribe the given client from the given topic.

        This method must be run in the event loop.

        :param client: The connection that should be subscribed, see
            :class:`~pyhap.connection.HAPConnectionHandle`.
        :type client: HAPConnectionHandle

        :param topic: The topic to which to subscribe.
        :type topic: str

        :param subscribe: Whether to subscribe or unsubscribe the client. Both
            subscribing an already subscribed client and unsubscribing a client
            that is not subscribed do nothing.
        :type subscribe: bool
        """
        if subscribe:
            subscribed_clients = self.topics.get(topic)
            if subscribed_clients is None:
                subscribed_clients = set()
                self.topics[topic] = subscribed_clients
            subscribed_clients.add(client)
            return

        if topic not in self.topics:
            return
        subscribed_clients = self.topics[topic]
        subscribed_clients.discard(client)
        if not subscribed_clients:
            del self.topics[topic]

    def client_connected(self, client_addr: tuple[str, int] | None) -> None:
        """Tell the accessory that a controller's connection was accepted.

        Schedules the accessory's
        :meth:`~pyhap.accessory.Accessory.client_connected` as an isolated
        job: the connection never waits for it and its exception is logged,
        not raised. Called by the HAP server in the event loop.
        """
        accessory = self.accessory
        if accessory is None:
            return
        self.add_job(
            self._run_isolated_hook,
            accessory.client_connected,
            (client_addr,),
            "client_connected",
            client_addr,
        )

    def client_verified(
        self, client_addr: tuple[str, int] | None, client_uuid: UUID
    ) -> None:
        """Tell the accessory that a controller finished pair verify on a connection.

        Schedules the accessory's
        :meth:`~pyhap.accessory.Accessory.client_verified` as an isolated
        job: the pair verify response never waits for it and its exception
        is logged, not raised. Called by the HAP server in the event loop.
        """
        accessory = self.accessory
        if accessory is None:
            return
        self.add_job(
            self._run_isolated_hook,
            accessory.client_verified,
            (client_addr, client_uuid),
            "client_verified",
            client_addr,
        )

    async def _run_isolated_hook(
        self,
        hook: Callable[..., Awaitable[None]],
        hook_args: tuple[Any, ...],
        name: str,
        client_addr: tuple[str, int] | None,
    ) -> None:
        """Await a lifecycle or subscription hook, logging its failure.

        The hook is called here, not by the scheduling caller, so it only
        runs once its job does. It runs isolated from what caused it: an
        accessory's exception never reaches the connection or the request,
        it is only logged.
        """
        try:
            await hook(*hook_args)
        except Exception:
            accessory = self.accessory
            logger.exception(
                "%s failed to run %s for %s",
                accessory.display_name if accessory else "the accessory",
                name,
                client_addr,
            )

    def connection_lost(
        self,
        client: Any,
        connection: HAPConnectionHandle | None = None,
        client_uuid: UUID | None = None,
    ) -> None:
        """Called when a connection is lost to a client.

        This method must be run in the event loop.

        :param client: A client (address, port) tuple that should be unsubscribed.
        :type client: tuple <str, int>

        :param connection: The identity of the closed connection. Its
            per-connection state is dropped; without it, the virtual handle
            of ``client`` that a direct call uses is dropped instead, see
            :meth:`_connection_of`.
        :type connection: HAPConnectionHandle or None

        :param client_uuid: The paired controller of the closed connection,
            or None when it never finished pair verify or the caller does
            not know it.
        :type client_uuid: uuid.UUID or None
        """
        connection = connection or self._connection_of(client)
        client_topics = []
        for topic, subscribed_clients in self.topics.items():
            if connection in subscribed_clients:
                # Make a copy to avoid changing
                # self.topics during iteration
                client_topics.append(topic)

        accessory = self.accessory
        for topic in client_topics:
            self.async_subscribe_client_topic(connection, topic, subscribe=False)
            if accessory is not None:
                self._dispatch_close_unsubscribe(
                    topic, accessory, client, client_uuid, connection
                )
        self.prepared_writes.pop(connection, None)
        self._write_responses.pop(connection, None)
        if accessory is None:
            return
        try:
            accessory.client_disconnected(client)
        except Exception:
            logger.exception(
                "%s failed to handle a closed connection", accessory.display_name
            )

    def _dispatch_close_unsubscribe(
        self,
        topic: str,
        accessory: Accessory,
        client_addr: Any,
        client_uuid: UUID | None,
        connection: HAPConnectionHandle,
    ) -> None:
        """Run ``on_unsubscribe`` of a topic a closed connection was subscribed to."""
        aid, iid = (int(i) for i in topic.split("."))
        char = accessory.get_characteristic(aid, iid)
        if char is not None and char.delegate is not None:
            self._dispatch_subscription(
                char.delegate, char, False, client_addr, client_uuid, connection
            )

    def publish(
        self,
        data: dict[str, Any],
        connection: HAPConnectionHandle | None = None,
        immediate: bool = False,
    ) -> None:
        """Publishes an event to the client.

        The publishing occurs only if the current client is subscribed to the topic for
        the aid and iid contained in the data. The connection ``connection`` is not
        sent its own write back.

        :param data: The data to publish. It must at least contain the keys "aid" and
            "iid".
        :type data: dict
        """
        topic = get_topic(data[HAP_REPR_AID], data[HAP_REPR_IID])
        if topic not in self.topics:
            return

        if threading.current_thread() == self.tid:
            self.async_send_event(topic, data, connection, immediate)
            return

        self.loop.call_soon_threadsafe(
            self.async_send_event, topic, data, connection, immediate
        )

    def async_send_event(
        self,
        topic: str,
        data: dict[str, Any],
        sender: HAPConnectionHandle | None,
        immediate: bool,
    ) -> None:
        """Send an event to a client.

        Must be called in the event loop
        """
        assert self.aio_stop_event is not None  # noqa: S101
        if self.aio_stop_event.is_set():
            return

        subscribed_clients = self.topics.get(topic, [])
        logger.debug(
            "Send event: topic(%s), data(%s), sender(%s)",
            topic,
            data,
            sender,
        )
        unsubs = []
        for connection in subscribed_clients:
            if sender is not None and sender == connection:
                logger.debug(
                    "Skip sending event to client since "
                    "its the client that made the characteristic change: %s",
                    connection,
                )
                continue
            logger.debug(
                "Sending event to client: %s, immediate: %s", connection, immediate
            )
            pushed = self.http_server.push_event(data, connection, immediate)
            if not pushed:
                logger.debug(
                    "Could not send event to %s, probably stale socket.", connection
                )
                unsubs.append(connection)
                # Maybe consider removing the client_addr from every topic?

        for connection in unsubs:
            self.async_subscribe_client_topic(connection, topic, False)

    def config_changed(self) -> None:
        """Notify the driver that the accessory's configuration has changed.

        Persists the accessory, so that the new configuration is available on
        restart. Also, updates the mDNS advertisement, so that iOS clients know
        they need to fetch new data.
        """
        self.state.increment_config_version()
        self.persist()
        self.update_advertisement()

    def update_advertisement(self) -> None:
        """Updates the mDNS service info for the accessory."""
        self.loop.call_soon_threadsafe(self.async_update_advertisement)

    @callback
    def async_update_advertisement(self) -> None:
        """Updates the mDNS service info for the accessory from the event loop."""
        logger.debug("Updating mDNS advertisement")
        if not self.advertise:
            logger.debug("Not updating mDNS advertisement: advertising is disabled")
            return
        assert self.advertiser is not None  # noqa: S101
        self.mdns_service_info = AccessoryMDNSServiceInfo(
            self.accessory, self.state, self.zeroconf_server
        )
        util.async_create_background_task(
            self._async_update_service(self.advertiser, self.mdns_service_info)
        )

    async def _async_update_service(
        self, advertiser: AsyncZeroconf, info: ServiceInfo
    ) -> None:
        """Update the mDNS service and wait for the broadcast to finish."""
        await (await advertiser.async_update_service(info))

    def accessory_state(self, aid: int) -> dict[str, Any]:
        """Return the persisted state dict of accessory ``aid``.

        Accessories keep settings here that must survive a restart. Save
        changes with :meth:`async_persist`.
        """
        return self.state.accessory_states.setdefault(aid, {})

    @callback
    def async_persist(self) -> None:
        """Saves the state of the accessory.

        Must be run in the event loop.
        """
        logger.debug("Scheduling write of accessory state to disk")
        util.async_create_background_task(self.loop.run_in_executor(None, self.persist))

    def persist(self) -> None:
        """Saves the state of the accessory.

        Must run in executor.
        """
        logger.debug("Writing of accessory state to disk")
        tmp_filename = None
        try:
            temp_dir = os.path.dirname(self.persist_file)
            logger.debug("Creating temp persist file in '%s'", temp_dir)
            with tempfile.NamedTemporaryFile(
                mode="w", dir=temp_dir, delete=False
            ) as file_handle:
                tmp_filename = file_handle.name
                logger.debug(
                    "Created temp persist file '%s' named '%s'",
                    file_handle,
                    tmp_filename,
                )
                self.encoder.persist(file_handle, self.state)
            if (
                os.name == "nt"
            ):  # Or `[WinError 5] Access Denied` will be raised on Windows
                os.chmod(tmp_filename, 0o644)
                if os.path.exists(self.persist_file):
                    os.chmod(self.persist_file, 0o644)
            os.replace(tmp_filename, self.persist_file)
        except Exception:
            logger.exception("Failed to persist accessory state")
            raise
        finally:
            if tmp_filename and os.path.exists(tmp_filename):
                os.remove(tmp_filename)

    def load(self) -> None:
        """Load the persist file.

        Must run in executor.
        """
        with open(self.persist_file, encoding="utf8") as file_handle:
            self.encoder.load_into(file_handle, self.state)

    @callback
    def pair(
        self,
        client_username_bytes: bytes,
        client_public: bytes,
        client_permissions: bytes,
    ) -> bool:
        """Called when a client has paired with the accessory.

        Persist the new accessory state.

        :param client_username_bytes: The client username bytes.
        :type client_username_bytes: bytes

        :param client_public: The client's public key.
        :type client_public: bytes

        :param client_permissions: The client's permissions.
        :type client_permissions: bytes (int)

        :return: Whether the pairing is successful.
        :rtype: bool
        """
        logger.info(
            "Paired with %s with permissions %s.",
            client_username_bytes,
            client_permissions,
        )
        # A successful pairing clears the rate limiter.
        self._failed_pairing_attempts = 0
        self._pairing_lockout_until = 0.0
        self.state.add_paired_client(
            client_username_bytes, client_public, client_permissions
        )
        self.async_persist()
        return True

    @callback
    def register_failed_pairing_attempt(self) -> None:
        """Register a failed pair-setup attempt.

        Each failed SRP proof is effectively a setup-code guess and each pair
        setup also regenerates a 3072-bit SRP verifier, so after too many
        consecutive failures pair-setup is locked out for a cooldown period.

        This method must be run in the event loop.
        """
        self._failed_pairing_attempts += 1
        if self._failed_pairing_attempts >= MAX_FAILED_PAIRING_ATTEMPTS:
            self._pairing_lockout_until = time.monotonic() + PAIRING_LOCKOUT_SECONDS
            self._failed_pairing_attempts = 0
            logger.warning(
                "Pair-setup locked out for %s seconds after %s failed attempts",
                PAIRING_LOCKOUT_SECONDS,
                MAX_FAILED_PAIRING_ATTEMPTS,
            )

    @property
    def pairing_locked_out(self) -> bool:
        """Whether pair-setup is currently locked out due to failed attempts."""
        return time.monotonic() < self._pairing_lockout_until

    @callback
    def unpair(self, client_uuid: Any) -> None:
        """Removes the paired client from the accessory.

        Persist the new accessory state.

        :param client_uuid: The client uuid.
        :type client_uuid: uuid.UUID
        """
        logger.info("Unpairing client %s.", client_uuid)
        self.state.remove_paired_client(client_uuid)
        if not self.state.paired and self.accessory is not None:
            try:
                self.accessory.reset_accessory_state()
            except Exception:
                # The removed pairing must be saved regardless.
                logger.warning("Failed to reset the accessory state", exc_info=True)
            self.accessory.setup_message()
        self.async_persist()

    def finish_pair(self) -> None:
        """Finishing pairing or unpairing.

        Updates the accessory and updates the mDNS service.

        The mDNS announcement must not be updated until AFTER
        the final pairing response is sent or homekit will
        see that the accessory is already paired and assume
        it should stop pairing.
        """
        # Safe mode added to avoid error during pairing, see
        # https://github.com/home-assistant/home-assistant/issues/14567
        #
        # This may no longer be needed now that we defer
        # updating the advertisement until after the final
        # pairing response is sent.
        #
        if not self.safe_mode:
            self.update_advertisement()

    @property
    def srp_verifier(self) -> SrpServer:
        """Return the SRP verifier (created by setup_srp_verifier)."""
        assert self._srp_verifier is not None  # noqa: S101
        return self._srp_verifier

    def setup_srp_verifier(self) -> None:
        """Create an SRP verifier for the accessory's info."""
        # TODO: Move the below hard-coded values somewhere nice.
        ctx = get_srp_context(3072, hashlib.sha512, 16)
        verifier = SrpServer(ctx, b"Pair-Setup", self.state.pincode)
        self._srp_verifier = verifier

    @property
    def accessories_hash(self) -> str:
        """Hash the get_accessories response to track configuration changes."""
        # We pass include_value=False to avoid including the value
        # of the characteristics in the hash. This is because the
        # value of the characteristics is not used by iOS to determine
        # if the accessory configuration has changed. It only uses the
        # characteristics metadata. If we included the value in the hash
        # then iOS would think the accessory configuration has changed
        # every time a characteristic value changed.
        return hashlib.sha512(
            util.to_sorted_hap_json(self.get_accessories(include_value=False))
        ).hexdigest()

    def get_accessories(self, include_value: bool = True) -> dict[str, Any]:
        """Returns the accessory in HAP format.

        :return: An example HAP representation is:

        .. code-block:: python

           {
              "accessories": [
                 "aid": 1,
                 "services": [
                    "iid": 1,
                    "type": ...,
                    "characteristics": [{
                       "iid": 2,
                       "type": ...,
                       "description": "CurrentTemperature",
                       ...
                    }]
                 ]
              ]
           }

        :rtype: dict

        A direct call answers the stored values of delegate-backed
        characteristics and runs their reads as a job without a deadline,
        like a direct write runs its setters; a controller's request
        awaits them through their ``on_get`` instead.
        """
        assert self.accessory is not None  # noqa: S101
        hap_rep = self.accessory.to_HAP(include_value=include_value)
        if not isinstance(hap_rep, list):
            hap_rep = [
                hap_rep,
            ]
        if include_value:
            # A direct call answers the stored values of delegate-backed
            # characteristics and runs their reads as a job, like a direct
            # write runs its setters; a controller's request awaits them
            # instead, see ``_get_accessories_for_controller``.
            reads = self._collect_accessory_reads(hap_rep)
            if reads:
                self.add_job(
                    self._read_delegate_values,
                    reads,
                    self._request_context(None, None, self._connection_of(None), None),
                    _ignore_read_answer,
                )
        logger.debug("Get accessories response: %s", hap_rep)
        return {HAP_REPR_ACCS: hap_rep}

    def _get_accessories_for_controller(
        self,
        client_addr: tuple[str, int],
        timeout: float,
        *,
        client_uuid: UUID | None = None,
        connection: HAPConnectionHandle | None = None,
    ) -> dict[str, Any] | Awaitable[dict[str, Any]]:
        """Answer a controller's accessories request, awaiting delegate reads.

        Returns an awaitable of the response when a readable characteristic
        is delegate-backed: its ``on_get`` runs under the deadline like a
        write's callbacks, and a read that fails or misses it answers its
        characteristic without a value, like a failing getter does.
        """
        assert self.accessory is not None  # noqa: S101
        connection = connection or self._connection_of(client_addr)
        hap_rep = self.accessory.to_HAP()
        if not isinstance(hap_rep, list):
            hap_rep = [
                hap_rep,
            ]
        reads = self._collect_accessory_reads(hap_rep)
        if reads:
            return self._read_accessories_response(
                hap_rep,
                reads,
                self._request_context(client_addr, client_uuid, connection, timeout),
            )
        return {HAP_REPR_ACCS: hap_rep}

    async def _read_accessories_response(
        self,
        hap_rep: list[dict[str, Any]],
        reads: list[_DelegateRead],
        context: Context,
    ) -> dict[str, Any]:
        """Answer the delegate reads of an accessories request."""
        await self._read_delegate_values(reads, context, self._answer_accessory_read)
        return {HAP_REPR_ACCS: hap_rep}

    def _collect_accessory_reads(
        self, hap_rep: list[dict[str, Any]]
    ) -> list[_DelegateRead]:
        """Pair the delegate-backed readable characteristics with their reps."""
        accessory = self.accessory
        reads: list[_DelegateRead] = []
        if accessory is None:
            return reads
        reps_by_iid: dict[tuple[Any, Any], dict[str, Any]] = {}
        for acc_rep in hap_rep:
            for service_rep in acc_rep.get(HAP_REPR_SERVICES, ()):
                for rep in service_rep.get(HAP_REPR_CHARS, ()):
                    reps_by_iid[(acc_rep[HAP_REPR_AID], rep[HAP_REPR_IID])] = rep
        accessories: list[Accessory] = (
            [accessory, *accessory.accessories.values()]
            if isinstance(accessory, Bridge)
            else [accessory]
        )
        for acc in accessories:
            for service in acc.services:
                for char in service.characteristics:
                    if char.delegate is None:
                        continue
                    if HAP_PERMISSION_READ not in char.properties[PROP_PERMISSIONS]:
                        continue
                    # An unpublished accessory has no (AID, IID) pair in the
                    # response, so it has no rep to answer either.
                    rep = reps_by_iid.get((acc.aid, acc.iid_manager.get_iid(char)))
                    if rep is not None:
                        reads.append(_DelegateRead(rep, char, char.delegate))
        return reads

    def get_characteristics(
        self, char_ids: Any, client_addr: tuple[str, int] | None = None
    ) -> dict[str, Any]:
        """Returns values for the required characteristics.

        :param char_ids: A list of characteristic "paths", e.g. "1.2" is aid 1, iid 2.
        :type char_ids: list<str>

        :param client_addr: The client that reads. It reads back its own write
            responses.
        :type client_addr: tuple <str, int>

        :return: Status success for each required characteristic. For example:

        .. code-block:: python

           {
              "characteristics: [{
                 "aid": 1,
                 "iid": 2,
                 "status" 0
              }]
           }

        :rtype: dict

        A characteristic with a delegate answers its stored value here:
        ``on_get`` is async, so a direct call answers at once and runs the
        reads as a job without a deadline, like a direct write runs its
        setters. A controller's read goes through
        ``_get_characteristics_for_controller`` instead and awaits them.
        """
        connection = self._connection_of(client_addr)
        chars, reads = self._collect_characteristic_reads(char_ids, connection)
        if reads:
            self.add_job(
                self._read_delegate_values,
                reads,
                self._request_context(client_addr, None, connection, None),
                _ignore_read_answer,
            )
        logger.debug("Get chars response: %s", chars)
        return {HAP_REPR_CHARS: chars}

    def _get_characteristics_for_controller(
        self,
        char_ids: Any,
        client_addr: tuple[str, int],
        timeout: float,
        *,
        client_uuid: UUID | None = None,
        connection: HAPConnectionHandle | None = None,
    ) -> dict[str, Any] | Awaitable[dict[str, Any]]:
        """Read characteristics for a controller, awaiting the delegate reads.

        Returns an awaitable of the response when a read characteristic is
        delegate-backed: its ``on_get`` runs under the deadline and a read
        not done by it answers ``-70408``. Cancelling the awaitable, e.g.
        because the connection closed, cancels the reads. Reads of legacy
        characteristics run inline as before; a mixed request answers its
        legacy parts in the same pass and its delegate parts once they
        are done.
        """
        connection = connection or self._connection_of(client_addr)
        chars, reads = self._collect_characteristic_reads(char_ids, connection)
        if reads:
            return self._read_characteristics_response(
                chars,
                reads,
                self._request_context(client_addr, client_uuid, connection, timeout),
            )
        return {HAP_REPR_CHARS: chars}

    async def _read_characteristics_response(
        self,
        chars: list[dict[str, Any]],
        reads: list[_DelegateRead],
        context: Context,
    ) -> dict[str, Any]:
        """Answer the delegate reads of a characteristics request."""
        await self._read_delegate_values(reads, context, self._answer_char_read)
        return {HAP_REPR_CHARS: chars}

    def _collect_characteristic_reads(
        self, char_ids: Any, connection: HAPConnectionHandle
    ) -> tuple[list[dict[str, Any]], list[_DelegateRead]]:
        """Answer a read per requested characteristic, collecting delegate reads.

        Legacy getters run inline, exactly as before. A characteristic with
        a delegate answers its stored value optimistically and its read is
        collected for the caller to run: a controller's request awaits it
        through ``on_get``, a direct call runs it as a background job.
        """
        assert self.accessory is not None  # noqa: S101
        write_responses = self._write_responses.get(connection, {})
        chars = []
        reads: list[_DelegateRead] = []
        for aid_iid in char_ids:
            aid, iid = (int(i) for i in aid_iid.split("."))
            rep = {
                HAP_REPR_AID: aid,
                HAP_REPR_IID: iid,
                HAP_REPR_STATUS: HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE,
            }

            try:
                if aid == STANDALONE_AID:
                    char = self.accessory.iid_manager.get_obj(iid)
                    available = self.accessory.available
                else:
                    # Accessory IIDs other than the standalone one only exist
                    # on bridged accessories; anything else is unknown and
                    # keeps the per-characteristic failure status.
                    bridge = self.accessory
                    if isinstance(bridge, Bridge):
                        acc = bridge.accessories.get(aid)
                        if acc is None:
                            continue
                        char = acc.iid_manager.get_obj(iid)
                        available = acc.available
                    else:
                        char = None
                        available = False

                # A characteristic IID may resolve to a Service or be unknown;
                # only a Characteristic can report a value, and only when it
                # has the paired read permission.
                if isinstance(char, Characteristic):
                    if HAP_PERMISSION_READ not in char.properties[PROP_PERMISSIONS]:
                        rep[HAP_REPR_STATUS] = (
                            HAP_SERVER_STATUS.WRITE_ONLY_CHARACTERISTIC
                        )
                    elif available:
                        if char in write_responses:
                            # The connection that wrote reads its write
                            # response back; it wins over any read callback.
                            rep[HAP_REPR_VALUE] = write_responses[char]
                            rep[HAP_REPR_STATUS] = HAP_SERVER_STATUS.SUCCESS
                        elif char.delegate is not None:
                            # Optimistic, the caller runs the read.
                            rep[HAP_REPR_VALUE] = char.value
                            rep[HAP_REPR_STATUS] = HAP_SERVER_STATUS.SUCCESS
                            reads.append(_DelegateRead(rep, char, char.delegate))
                        else:
                            rep[HAP_REPR_VALUE] = char.get_value()
                            rep[HAP_REPR_STATUS] = HAP_SERVER_STATUS.SUCCESS
            except HapStatusError as e:
                # The getter answers the controller with its own HAP status.
                logger.debug(
                    "%s: Characteristic %s answered status %s",
                    self.accessory.display_name,
                    (aid, iid),
                    e.status,
                )
                rep[HAP_REPR_STATUS] = e.status
            except CharacteristicError:
                logger.error(
                    "%s: Error getting value for characteristic %s.",
                    self.accessory.display_name,
                    (aid, iid),
                )
            except Exception:
                logger.exception(
                    "%s: Unexpected error getting value for characteristic %s.",
                    self.accessory.display_name,
                    (aid, iid),
                )

            chars.append(rep)
        return chars, reads

    def derive_session_key(
        self, connection: HAPConnectionHandle | None, salt: bytes, info: bytes
    ) -> bytes | None:
        """Derive a key from the pair-verify session key of ``connection``.

        For transports set up from the HAP session, e.g. HomeKit Data Stream.
        Never returns the session key itself, see
        :meth:`HAPServerProtocol.derive_key`. Returns ``None`` when the
        connection is unknown or not encrypted.
        """
        if connection is None:
            return None
        protocol = self.http_server.connections.get(connection)
        if protocol is None:
            return None
        return protocol.derive_key(salt, info)

    def _local_address(
        self, connection: HAPConnectionHandle | None, ipv6: bool
    ) -> str | None:
        """The accessory's address on a controller's connection.

        Returns None without such a connection or if its address is not of
        the asked IP version. An IPv4 address mapped into IPv6 counts as
        IPv4, a scope ID is dropped.
        """
        protocol = self.http_server.connections.get(connection) if connection else None
        transport = protocol.transport if protocol else None
        sockname = transport.get_extra_info("sockname") if transport else None
        if not sockname:
            return None
        try:
            address = ipaddress.ip_address(str(sockname[0]).split("%", 1)[0])
        except ValueError:
            return None
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
            address = address.ipv4_mapped
        return str(address) if address.version == (6 if ipv6 else 4) else None

    def set_characteristics(
        self,
        chars_query: dict[str, Any],
        client_addr: tuple[str, int],
        *,
        client_uuid: UUID | None = None,
        connection: HAPConnectionHandle | None = None,
    ) -> dict[str, Any] | None:
        """Called from ``HAPServerHandler`` when iOS configures the characteristics.

        Returns ``None`` when every write succeeded without a write response,
        otherwise the per-characteristic results.

        A characteristic setter may be a coroutine function. Writes from a
        controller wait for it before they are answered. Called directly, this
        method only schedules the coroutine and does not wait for it. Either
        way subscribers learn the value once the coroutine succeeded, and it
        should use its argument, not the characteristic's value, which a write
        response request has already put back. Accessory and service setters
        must not be coroutine functions. A coroutine they return is closed
        with a warning.

        :param chars_query: A configuration query. For example:

        .. code-block:: python

           {
              "characteristics": [{
                 "aid": 1,
                 "iid": 2,
                 "value": False, # Value to set
                 "ev": True # (Un)subscribe for events from this characteristics.
                 "r": True # Request write response
              }]
           }

        :type chars_query: dict

        :param client_uuid: The paired controller that sent the request. Writes
            to characteristics restricted to admins are refused with -70401
            unless it is an admin.
        :type client_uuid: uuid.UUID or None

        :param connection: The connection the write came over, see
            :class:`~pyhap.connection.HAPConnectionHandle`. ``None`` for a
            call without one: it acts as the virtual connection of
            ``client_addr``, see :meth:`_connection_of`.
        """
        connection = connection or self._connection_of(client_addr)
        results, pending, work = self._apply_characteristic_writes(
            chars_query, client_addr, client_uuid, connection
        )
        for write in pending:
            self.add_job(self._finish_pending_write(write, connection))
        if work:
            self.add_job(
                self._dispatch_delegates(
                    work,
                    self._request_context(client_addr, client_uuid, connection, None),
                )
            )
        return _set_characteristics_response(results)

    async def _finish_pending_write(
        self, write: _PendingWrite, connection: HAPConnectionHandle
    ) -> None:
        """Run a coroutine setter of a direct call, then tell subscribers."""
        try:
            await write.coro
        except Exception:
            logger.exception(
                "%s: Error while setting characteristic %s",
                connection.client_addr,
                write.char.display_name,
            )
            return
        write.char.client_update_finished(
            write.previous_value, connection, notify=write.notify
        )

    def _set_characteristics_for_controller(
        self,
        chars_query: dict[str, Any],
        client_addr: tuple[str, int],
        timeout: float,
        *,
        client_uuid: UUID | None = None,
        connection: HAPConnectionHandle | None = None,
    ) -> dict[str, Any] | None | Awaitable[dict[str, Any] | None]:
        """Apply a controller's write, waiting for coroutine setters.

        Returns an awaitable of the response if a characteristic setter is a
        coroutine function. Accessory and service setters run before those
        coroutines start. A setter still running after ``timeout`` seconds is
        cancelled and its characteristic answers -70408. Cancelling the
        awaitable, e.g. because the connection closed, cancels the setters.
        A setter that answers its write response only after the connection
        closed does not get it kept: the store drops it, see
        :meth:`_store_write_response`.
        """
        connection = connection or self._connection_of(client_addr)
        results, pending, work = self._apply_characteristic_writes(
            chars_query, client_addr, client_uuid, connection
        )
        if work:
            return self._set_characteristics_with_delegates(
                results,
                pending,
                work,
                self._request_context(client_addr, client_uuid, connection, timeout),
            )
        if pending:
            return self._finish_set_characteristics(
                results, pending, connection, timeout
            )
        return _set_characteristics_response(results)

    def _apply_characteristic_writes(
        self,
        chars_query: dict[str, Any],
        client_addr: tuple[str, int],
        client_uuid: UUID | None,
        connection: HAPConnectionHandle,
    ) -> tuple[
        dict[int, dict[int, dict[str, Any]]], list[_PendingWrite], _DelegateWork
    ]:
        """Run the setters of a write and collect the per-characteristic results."""
        pending: list[_PendingWrite] = []
        work = _DelegateWork(self.state.is_admin(client_uuid))
        try:
            results, pending = self._run_characteristic_writes(
                chars_query, client_addr, client_uuid, connection, pending, work
            )
        except BaseException:
            # A malformed later entry must not leave a setter coroutine
            # un-awaited.
            for write in pending:
                write.coro.close()
            raise
        return results, pending, work

    def _run_characteristic_writes(
        self,
        chars_query: dict[str, Any],
        client_addr: tuple[str, int],
        client_uuid: UUID | None,
        connection: HAPConnectionHandle,
        pending: list[_PendingWrite],
        delegate_work: _DelegateWork,
    ) -> tuple[dict[int, dict[int, dict[str, Any]]], list[_PendingWrite]]:
        queries: list[CharacteristicWrite] = chars_query[HAP_REPR_CHARS]

        timed_write = HAP_REPR_PID in chars_query
        if timed_write and not self._take_prepared_write(
            chars_query[HAP_REPR_PID], connection
        ):
            # The spec requires a timed write that was never prepared, was
            # already used or has expired to be ignored as a whole.
            ignored: dict[int, dict[int, dict[str, Any]]] = defaultdict(dict)
            for query in queries:
                ignored[query[HAP_REPR_AID]][query[HAP_REPR_IID]] = {
                    HAP_REPR_STATUS: HAP_SERVER_STATUS.INVALID_VALUE_IN_REQUEST
                }
            return ignored, []

        not_notifiable = self._notify(queries, client_addr, client_uuid, connection)

        updates_by_accessories_services: dict[
            Accessory, dict[Service, dict[Characteristic, Any]]
        ] = defaultdict(lambda: defaultdict(dict))
        results: dict[int, dict[int, dict[str, Any]]] = defaultdict(
            lambda: defaultdict(dict)
        )
        char_to_iid: dict[Characteristic, int] = {}

        primary_accessory = self.accessory
        assert primary_accessory is not None  # noqa: S101
        primary_aid = primary_accessory.aid

        for aid, iid in not_notifiable:
            results[aid][iid] = {
                HAP_REPR_STATUS: HAP_SERVER_STATUS.NOTIFICATION_NOT_SUPPORTED
            }

        is_admin = delegate_work.is_admin
        for query in queries:
            aid = query[HAP_REPR_AID]
            iid = query[HAP_REPR_IID]
            if (aid, iid) in not_notifiable:
                continue
            if HAP_REPR_VALUE not in query:
                # Listed with status 0 if the response has other results.
                results[aid][iid] = {HAP_REPR_STATUS: HAP_SERVER_STATUS.SUCCESS}
                continue
            value = query.get(HAP_REPR_VALUE)

            if aid == primary_aid:
                acc = primary_accessory
            else:
                # Accessory IIDs other than the primary one only exist on
                # bridged accessories.
                bridge = self.accessory
                if not isinstance(bridge, Bridge):
                    continue
                acc = bridge.accessories.get(aid)
            if acc is None:
                continue
            char = acc.get_characteristic(aid, iid)
            if char is None:
                continue

            # Privileges are checked before the permissions, so a controller
            # that may not write the characteristic learns nothing else.
            # Also for an explicit null, so no setter sees the characteristic.
            if not is_admin and ADMIN_ONLY_WRITE in char.properties.get(
                PROP_ADMIN_ONLY_ACCESS, ()
            ):
                results[aid][iid] = {
                    HAP_REPR_STATUS: HAP_SERVER_STATUS.INSUFFICIENT_PRIVILEGES
                }
                continue

            if (
                value is not None
                and HAP_PERMISSION_WRITE not in char.properties[PROP_PERMISSIONS]
            ):
                results[aid][iid] = {
                    HAP_REPR_STATUS: HAP_SERVER_STATUS.READ_ONLY_CHARACTERISTIC
                }
                continue

            if (
                value is not None
                and not timed_write
                and HAP_PERMISSION_TIMED_WRITE in char.properties[PROP_PERMISSIONS]
            ):
                if self.enforce_timed_writes:
                    results[aid][iid] = {
                        HAP_REPR_STATUS: HAP_SERVER_STATUS.INVALID_VALUE_IN_REQUEST
                    }
                    continue
                logger.debug(
                    "%s: %s requires a timed write but was written without one",
                    client_addr,
                    char.display_name,
                )

            # Only characteristics with the write response permission answer
            # a write with a value, and only when the controller asks for it.
            write_response = (
                bool(query.get(HAP_REPR_WRITE_RESPONSE))
                and HAP_PERMISSION_WRITE_RESPONSE in char.properties[PROP_PERMISSIONS]
            )
            # A new write replaces a former response of this connection. The
            # request of a readable write response or read back characteristic
            # is not shared, whatever the setter does, also not with ev
            # subscribers.
            if value is not None:
                self._write_responses.get(connection, {}).pop(char, None)
            private_write = (
                (write_response or char.read_back_response)
                and value is not None
                and HAP_PERMISSION_READ in char.properties[PROP_PERMISSIONS]
            )
            previous_value = char.value
            service = char.service
            assert service is not None  # noqa: S101

            if char.delegate is not None or service.delegate is not None:
                # The write goes to the delegate stage: gated by its
                # service's delegate, applied by its own on_set, or both.
                # A legacy callback char of a gated service is applied
                # there too, after the gate, so the gate sees every value
                # of the request and can refuse them all.
                result = self._collect_delegate_write(
                    delegate_work,
                    client_addr,
                    char,
                    service,
                    value,
                    previous_value,
                    write_response,
                    private_write,
                )
                results[aid][iid] = result
                char_to_iid[char] = iid
                updates_by_accessories_services[acc][service][char] = value
                continue

            set_result = HAP_SERVER_STATUS.INVALID_VALUE_IN_REQUEST
            set_result_value = None

            if value is not None:
                set_result, set_result_value = _wrap_char_setter(
                    char, value, connection, notify=not private_write
                )
            # A write with ``r`` to a readable characteristic is a request,
            # e.g. a Setup Endpoints offer with the writer's SRTP keys. Only
            # the writer reads the answer back, see _store_write_response.
            # client_update_value stored the request as the value, so put
            # back the former one unless the setter set a value of its own,
            # see _settle_private_write.
            if private_write:
                set_result_value = _settle_private_write(
                    char, previous_value, value, set_result_value
                )

            result: dict[str, Any] = {HAP_REPR_STATUS: set_result}
            if inspect.iscoroutine(set_result_value):
                pending.append(
                    _PendingWrite(
                        result,
                        set_result_value,
                        write_response,
                        char,
                        previous_value,
                        not private_write,
                    )
                )
            elif set_result_value is not None:
                self._keep_response(
                    result, char, set_result_value, write_response, connection
                )

            results[aid][iid] = result
            char_to_iid[char] = iid
            updates_by_accessories_services[acc][service][char] = value

        # Proccess accessory and service level setter callbacks
        for acc, updates_by_service in updates_by_accessories_services.items():
            aid = acc.aid
            assert aid is not None  # noqa: S101
            aid_results = results[aid]

            # Accessory level setter callbacks
            acc_set_result = None
            if acc.setter_callback:
                acc_set_result = _wrap_acc_setter(acc, updates_by_service, client_addr)

            # Service level setter callbacks
            for service, chars in updates_by_service.items():
                char_set_result = None
                if service.setter_callback:
                    char_set_result = _wrap_service_setter(service, chars, client_addr)
                set_result = char_set_result or acc_set_result

                if not set_result:
                    continue

                for char in chars:
                    aid_results[char_to_iid[char]][HAP_REPR_STATUS] = set_result

        return results, pending

    async def _finish_set_characteristics(
        self,
        results: dict[int, dict[int, dict[str, Any]]],
        pending: list[_PendingWrite],
        connection: HAPConnectionHandle,
        timeout: float,
    ) -> dict[str, Any] | None:
        """Wait for the coroutine setters, then build the response."""
        deadline = time.monotonic() + timeout
        return await self._wait_pending(results, pending, connection, deadline)

    async def _wait_pending(
        self,
        results: dict[int, dict[int, dict[str, Any]]],
        pending: list[_PendingWrite],
        connection: HAPConnectionHandle,
        deadline: float,
    ) -> dict[str, Any] | None:
        """Wait for the coroutine setters, then build the response."""
        if not pending:
            return _set_characteristics_response(results)
        tasks = {asyncio.ensure_future(write.coro): write for write in pending}
        try:
            done, not_done = await asyncio.wait(
                tasks, timeout=self._remaining(deadline)
            )
        except asyncio.CancelledError:
            for task, write in tasks.items():
                if task.done():
                    self._finish_done_write(task, write, connection)
                    continue
                task.cancel()
                task.add_done_callback(_retrieve_late_result)
            raise
        for task in not_done:
            task.cancel()
            task.add_done_callback(_retrieve_late_result)
            write = tasks[task]
            logger.warning(
                "%s: Timed out setting characteristic %s",
                connection.client_addr,
                write.char.display_name,
            )
            write.result[HAP_REPR_STATUS] = HAP_SERVER_STATUS.OPERATION_TIMED_OUT
        for task in done:
            write = tasks[task]
            try:
                outcome = task.result()
            except HapStatusError as e:
                # The setter answers the controller with its own HAP status.
                logger.debug(
                    "%s: Characteristic %s answered status %s",
                    connection.client_addr,
                    write.char.display_name,
                    e.status,
                )
                write.result[HAP_REPR_STATUS] = e.status
                continue
            except (Exception, asyncio.CancelledError):
                logger.exception(
                    "%s: Error while setting characteristic %s",
                    connection.client_addr,
                    write.char.display_name,
                )
                write.result[HAP_REPR_STATUS] = (
                    HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE
                )
                continue
            write.char.client_update_finished(
                write.previous_value, connection, notify=write.notify
            )
            if outcome is not None:
                # A response of a connection that closed meanwhile is
                # dropped by the store, so it cannot wait for one that
                # reuses the address: the response of a request is
                # answered once, to the writing connection.
                self._keep_response(
                    write.result,
                    write.char,
                    outcome,
                    write.write_response,
                    connection,
                )
        return _set_characteristics_response(results)

    async def _set_characteristics_with_delegates(
        self,
        results: dict[int, dict[int, dict[str, Any]]],
        pending: list[_PendingWrite],
        work: _DelegateWork,
        context: Context,
    ) -> dict[str, Any] | None:
        """Gate and apply the delegate writes, then wait for the rest."""
        await self._dispatch_delegates(work, context)
        return await self._wait_pending(
            results, pending, context.connection, context.deadline
        )

    def _next_connection_generation(self) -> int:
        """The identity number of the next connection, see HAPConnectionHandle."""
        self._connection_generation += 1
        return self._connection_generation

    def _connection_of(
        self, client_addr: tuple[str, int] | None
    ) -> HAPConnectionHandle:
        """The handle a direct call without a connection acts as.

        One per client address, memoized: the state of separate direct
        calls with the same address must pair up - a prepared timed write
        with the request that consumes it, a stored write response with the
        read that reads it back. A controller's requests carry the handle of
        their connection instead, minted when it was made.
        """
        connection = self._direct_connections.get(client_addr)
        if connection is None:
            connection = self._direct_connections[client_addr] = HAPConnectionHandle(
                client_addr, self._next_connection_generation()
            )
        return connection

    def _is_open(self, connection: HAPConnectionHandle) -> bool:
        """Whether ``connection`` is a connection the server may still answer.

        The virtual handle of a direct call (see :meth:`_connection_of`)
        has no connection and is always open. A handle of a closed
        connection is not: its protocol is gone from the server's
        connections, so a late answer of it is dropped instead of kept,
        see :meth:`_store_write_response`.
        """
        return (
            connection in self._direct_connections.values()
            or connection in self.http_server.connections
        )

    def _request_context(
        self,
        client_addr: tuple[str, int] | None,
        client_uuid: UUID | None,
        connection: HAPConnectionHandle,
        timeout: float | None,
    ) -> Context:
        """The context of a request: what its delegate calls share.

        A direct call has no controller waiting on a timeout, so a
        ``timeout`` of ``None`` means no deadline. ``connection`` is the
        handle of the request's connection - a controller's the one of its
        connection, a direct call the virtual handle of its address, see
        :meth:`_connection_of`.
        """
        deadline = float("inf") if timeout is None else time.monotonic() + timeout
        return Context(
            client_addr=client_addr,
            client_uuid=client_uuid,
            connection=connection,
            deadline=deadline,
        )

    @staticmethod
    def _remaining(deadline: float) -> float | None:
        """Seconds left of the deadline, ``None`` without one."""
        if math.isinf(deadline):
            return None
        return max(0.0, deadline - time.monotonic())

    async def _read_delegate_values(
        self,
        reads: list[_DelegateRead],
        context: Context,
        answer: Callable[[_DelegateRead, Any, int | None], None],
    ) -> None:
        """Run the delegate reads of a request concurrently, answering each.

        Every read runs under the context's deadline; one that is not done
        by it is cancelled and answers ``-70408``. Its answer is validated
        and stored like a legacy getter's, then handed to ``answer`` with
        the rep it fills - a failure arrives with its status instead of
        a value.
        """
        tasks: dict[asyncio.Future[Any], _DelegateRead] = {}
        for read in reads:
            char_context = CharReadContext(
                client_addr=context.client_addr,
                client_uuid=context.client_uuid,
                connection=context.connection,
                deadline=context.deadline,
                characteristic=read.char,
            )
            try:
                tasks[asyncio.ensure_future(read.delegate.on_get(char_context))] = read
            except TypeError:
                logger.exception(
                    "%s: on_get of %s is not a coroutine function",
                    context.client_addr,
                    read.char.display_name,
                )
                self._finish_read(
                    read,
                    answer,
                    HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE,
                )
        if not tasks:
            return
        try:
            done, not_done = await asyncio.wait(
                tasks, timeout=self._remaining(context.deadline)
            )
        except asyncio.CancelledError:
            for task in tasks:
                task.cancel()
                task.add_done_callback(_retrieve_late_result)
            raise
        for task in not_done:
            task.cancel()
            task.add_done_callback(_retrieve_late_result)
            read = tasks[task]
            logger.warning(
                "%s: Timed out getting characteristic %s",
                context.client_addr,
                read.char.display_name,
            )
            self._finish_read(read, answer, HAP_SERVER_STATUS.OPERATION_TIMED_OUT)
        for task in done:
            read = tasks[task]
            try:
                value = task.result()
            except HapStatusError as e:
                # The read answers the controller with its own HAP status.
                logger.debug(
                    "%s: Characteristic %s answered status %s",
                    context.client_addr,
                    read.char.display_name,
                    e.status,
                )
                self._finish_read(read, answer, e.status)
            except Exception:
                logger.exception(
                    "%s: Error getting value for characteristic %s",
                    context.client_addr,
                    read.char.display_name,
                )
                self._finish_read(
                    read, answer, HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE
                )
            else:
                self._finish_read(read, answer, None, value)

    @staticmethod
    def _finish_read(
        read: _DelegateRead,
        answer: Callable[[_DelegateRead, Any, int | None], None],
        status: int | None,
        value: Any = None,
    ) -> None:
        """Validate and store a delegate's read answer, then shape its rep.

        Like a legacy getter's answer, the value is stored on the
        characteristic - subscribers are not told, a read is not a change.
        An answer that does not fit the characteristic's format fails with
        ``-70402``, like a getter's would.
        """
        if status is None:
            try:
                if read.char._always_null or value is None:
                    value = None
                else:
                    value = read.char.to_valid_value(value)
                read.char.value = value
            except Exception:
                logger.exception(
                    "Error while storing the value read of characteristic %s",
                    read.char.display_name,
                )
                value = None
                status = HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE
        answer(read, value, status)

    @staticmethod
    def _answer_char_read(read: _DelegateRead, value: Any, status: int | None) -> None:
        """Answer a characteristics read: the value or the failure status."""
        if status is None:
            read.rep[HAP_REPR_STATUS] = HAP_SERVER_STATUS.SUCCESS
            read.rep[HAP_REPR_VALUE] = value
        else:
            read.rep.pop(HAP_REPR_VALUE, None)
            read.rep[HAP_REPR_STATUS] = status

    @staticmethod
    def _answer_accessory_read(
        read: _DelegateRead, value: Any, status: int | None
    ) -> None:
        """Answer an accessories read, which carries no per-char status.

        A failure lists the characteristic without a value, like a failing
        getter does.
        """
        if status is None:
            read.rep[HAP_REPR_VALUE] = value
        else:
            read.rep.pop(HAP_REPR_VALUE, None)

    async def _dispatch_delegates(
        self,
        work: _DelegateWork,
        context: Context,
    ) -> None:
        """Gate the writes of services with a delegate, then apply the rest.

        The gates run first, concurrently, each with every written value
        of its service: a curated :class:`~pyhap.errors.HapStatusError`
        refuses the writes of its service - values are restored,
        subscribers are told nothing - and so does a timeout or any other
        gate failure, with its status. The surviving writes run
        concurrently, each under the context's deadline; one that fails
        or misses it restores the previous value and notifies nobody.
        """
        if work.gates:
            await self._run_gates(work, context)
        if work.writes:
            await self._run_char_writes(work, context)

    async def _run_gates(self, work: _DelegateWork, context: Context) -> None:
        """Run the gates of the request's services, refusing what they refuse."""
        client_addr = context.client_addr
        tasks: dict[asyncio.Future[Any], Service] = {}
        for service, values in work.gates.items():
            delegate = service.delegate
            assert delegate is not None  # noqa: S101
            gate_context = ServiceWriteContext(
                client_addr=context.client_addr,
                client_uuid=context.client_uuid,
                connection=context.connection,
                deadline=context.deadline,
                service=service,
                is_admin=work.is_admin,
            )
            try:
                tasks[asyncio.ensure_future(delegate.on_set(values, gate_context))] = (
                    service
                )
            except TypeError:
                logger.exception(
                    "%s: on_set of the %s service is not a coroutine function",
                    client_addr,
                    service.display_name,
                )
                self._veto_writes(
                    work, service, HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE
                )
        if not tasks:
            return
        try:
            done, not_done = await asyncio.wait(
                tasks, timeout=self._remaining(context.deadline)
            )
        except asyncio.CancelledError:
            for task in tasks:
                task.cancel()
                task.add_done_callback(_retrieve_late_result)
            raise
        for task in not_done:
            task.cancel()
            task.add_done_callback(_retrieve_late_result)
            service = tasks[task]
            logger.warning(
                "%s: Timed out gating the writes of the %s service",
                client_addr,
                service.display_name,
            )
            self._veto_writes(work, service, HAP_SERVER_STATUS.OPERATION_TIMED_OUT)
        for task in done:
            service = tasks[task]
            try:
                task.result()
            except HapStatusError as e:
                # The gate answers the controller with its own HAP status.
                logger.debug(
                    "%s: The %s service refused its writes with status %s",
                    client_addr,
                    service.display_name,
                    e.status,
                )
                self._veto_writes(work, service, e.status)
            except Exception:
                logger.exception(
                    "%s: Error gating the writes of the %s service",
                    client_addr,
                    service.display_name,
                )
                self._veto_writes(
                    work, service, HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE
                )

    async def _run_char_writes(
        self,
        work: _DelegateWork,
        context: Context,
    ) -> None:
        """Apply the writes the gates left standing, in request order."""
        client_addr = context.client_addr
        tasks: dict[asyncio.Future[Any], _DelegateWrite] = {}
        for write in work.writes:
            if write.value is None:
                # A null write applies nothing and runs no callback, like
                # in the legacy path.
                continue
            if write.delegate is None:
                coro: Any = self._apply_legacy_in_stage(write, context)
            else:
                char_context = CharWriteContext(
                    client_addr=context.client_addr,
                    client_uuid=context.client_uuid,
                    connection=context.connection,
                    deadline=context.deadline,
                    characteristic=write.char,
                    is_admin=work.is_admin,
                )
                coro = write.delegate.on_set(write.value, char_context)
            try:
                tasks[asyncio.ensure_future(coro)] = write
            except TypeError:
                logger.exception(
                    "%s: on_set of %s is not a coroutine function",
                    client_addr,
                    write.char.display_name,
                )
                write.result[HAP_REPR_STATUS] = (
                    HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE
                )
                self._restore_write_value(write)
        if not tasks:
            return
        try:
            done, not_done = await asyncio.wait(
                tasks, timeout=self._remaining(context.deadline)
            )
        except asyncio.CancelledError:
            for task, write in tasks.items():
                if task.done():
                    self._finish_task_write(task, write, context)
                    continue
                task.cancel()
                task.add_done_callback(_retrieve_late_result)
            raise
        for task in not_done:
            task.cancel()
            task.add_done_callback(_retrieve_late_result)
            write = tasks[task]
            logger.warning(
                "%s: Timed out setting characteristic %s",
                client_addr,
                write.char.display_name,
            )
            write.result[HAP_REPR_STATUS] = HAP_SERVER_STATUS.OPERATION_TIMED_OUT
            self._restore_write_value(write)
        for task in done:
            self._finish_task_write(task, tasks[task], context)

    async def _apply_legacy_in_stage(
        self, write: _DelegateWrite, context: Context
    ) -> Any:
        """Apply a legacy callback write of a gated service, after its gate.

        Mirrors the legacy path: the value is stored and the callback run
        inline, a coroutine it returns is awaited, and subscribers are
        told once it is done.
        """
        response = write.char.client_update_value(
            write.value,
            context.connection,
            notify=not write.private_write,
            defer_notify=True,
        )
        if inspect.iscoroutine(response):
            outcome = await response
            write.char.client_update_finished(
                write.previous_value,
                context.connection,
                notify=not write.private_write,
            )
            return outcome
        return response

    def _finish_task_write(
        self,
        task: asyncio.Future[Any],
        write: _DelegateWrite,
        context: Context,
    ) -> None:
        """Settle one applied write: status, response, subscribers."""
        client_addr = context.client_addr
        try:
            outcome = task.result()
        except HapStatusError as e:
            # The delegate answers the controller with its own HAP status.
            logger.debug(
                "%s: Characteristic %s answered status %s",
                client_addr,
                write.char.display_name,
                e.status,
            )
            write.result[HAP_REPR_STATUS] = e.status
            self._restore_write_value(write)
            return
        except (Exception, asyncio.CancelledError):
            logger.exception(
                "%s: Error while setting characteristic %s",
                client_addr,
                write.char.display_name,
            )
            write.result[HAP_REPR_STATUS] = (
                HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE
            )
            self._restore_write_value(write)
            return
        # Complete the applied write: read back bookkeeping, response, notify.
        response = outcome
        if write.private_write:
            response = _settle_private_write(
                write.char, write.previous_value, write.value, response
            )
        if response is not None:
            # A response of a connection that closed meanwhile is dropped by
            # the store: the response of a request is answered once, to the
            # writing connection.
            self._keep_response(
                write.result,
                write.char,
                response,
                write.write_response,
                context.connection,
            )
        if write.delegate is not None:
            write.char.client_update_finished(
                write.previous_value, context.connection, notify=not write.private_write
            )

    @staticmethod
    def _restore_write_value(write: _DelegateWrite) -> None:
        """Put back what a refused write of a delegate changed."""
        if write.delegate is not None and write.char.value != write.previous_value:
            write.char.value = write.previous_value

    def _veto_writes(self, work: _DelegateWork, service: Service, status: int) -> None:
        """Refuse every write of ``service``: restore, tell nobody, answer status."""
        kept: list[_DelegateWrite] = []
        for write in work.writes:
            if write.service is not service:
                kept.append(write)
                continue
            write.result[HAP_REPR_STATUS] = status
            self._restore_write_value(write)
        work.writes = kept

    def _collect_delegate_write(
        self,
        work: _DelegateWork,
        client_addr: tuple[str, int],
        char: Characteristic,
        service: Service,
        value: Any,
        previous_value: Any,
        write_response: bool,
        private_write: bool,
    ) -> dict[str, Any]:
        """Collect a write for the delegate stage, return its result entry.

        A service with a delegate is gated as a whole, so the value goes
        to its gate whatever the characteristic itself uses. A char with
        a delegate stores the value now and its ``on_set`` applies it
        once the gates accepted; a legacy callback char of a gated
        service is applied after them, like the value writes of the
        legacy path.
        """
        if service.delegate is not None:
            work.gates.setdefault(service, {})[char] = value
        delegate = char.delegate
        result: dict[str, Any] = {HAP_REPR_STATUS: HAP_SERVER_STATUS.SUCCESS}
        if delegate is not None and value is not None:
            try:
                previous_value = char._store_client_value(value)
            except Exception:
                logger.exception(
                    "%s: Error while setting characteristic %s to %s",
                    client_addr,
                    char.display_name,
                    value,
                )
                result[HAP_REPR_STATUS] = (
                    HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE
                )
                return result
            value = char.value
        work.writes.append(
            _DelegateWrite(
                char,
                value,
                previous_value,
                result,
                write_response,
                private_write,
                service,
                delegate,
            )
        )
        return result

    @staticmethod
    def _finish_done_write(
        task: asyncio.Future[Any], write: _PendingWrite, connection: HAPConnectionHandle
    ) -> None:
        """Tell subscribers about a setter done before the write was cancelled."""
        if task.cancelled():
            return
        if (err := task.exception()) is not None:
            logger.error(
                "%s: Error while setting characteristic %s",
                connection.client_addr,
                write.char.display_name,
                exc_info=err,
            )
            return
        write.char.client_update_finished(
            write.previous_value, connection, notify=write.notify
        )

    def _keep_response(
        self,
        result: dict[str, Any],
        char: Characteristic,
        response: HAPValue,
        write_response: bool,
        connection: HAPConnectionHandle | None,
    ) -> None:
        """Keep what a setter returned as a write response or read back value."""
        if write_response:
            result[HAP_REPR_VALUE] = self._store_write_response(
                char, response, connection
            )
        elif (
            char.read_back_response
            and HAP_PERMISSION_READ in char.properties[PROP_PERMISSIONS]
        ):
            self._store_write_response(char, response, connection)

    def _take_prepared_write(self, pid: Any, connection: HAPConnectionHandle) -> bool:
        """Consume the prepared write ``pid`` and return whether it is still valid."""
        if not _is_hap_int(pid):
            # Controller input. A list or dict is not even hashable.
            return False
        expires_at = self.prepared_writes.get(connection, {}).pop(pid, None)
        return expires_at is not None and time.monotonic() <= expires_at

    def _store_write_response(
        self,
        char: Characteristic,
        response: HAPValue,
        connection: HAPConnectionHandle | None,
    ) -> HAPValue:
        """Keep the write response and return what to send.

        The written value of a write response characteristic, such as an SDP
        offer, is a request. What the accessory answered is its state. If the
        characteristic is readable, only the connection that wrote reads the
        response back, until it closes, and it wins over the getter and a later
        ``set_value``. A setter that answers after the connection closed does
        not get its response kept - the store drops it, see ``_is_open`` -
        whatever it returns. Other connections read the characteristic's own
        value, which the write leaves as it was. A write without ``r`` stays
        readable for everyone and notifies ``ev`` subscribers as any write
        does, unless the characteristic has ``read_back_response``, which
        keeps the response the same way without a write response.
        """
        readable = HAP_PERMISSION_READ in char.properties[PROP_PERMISSIONS]
        try:
            valid: HAPValue = char.to_valid_value(response)
        except ValueError:
            logger.debug(
                "%s: not keeping the write response, it is invalid: %s",
                char.display_name,
                response,
            )
            return response
        if readable:
            if connection is not None and self._is_open(connection):
                self._write_responses.setdefault(connection, {})[char] = valid
        else:
            char.value = valid
        return valid

    def prepare(
        self,
        prepare_query: dict[str, Any],
        client_addr: tuple[str, int],
        *,
        connection: HAPConnectionHandle | None = None,
    ) -> dict[str, int]:
        """Called from ``HAPServerHandler`` when iOS wants to prepare a write.

        :param prepare_query: A prepare query. For example:

        .. code-block:: python

           {
              "ttl": 10000, # in milliseconds
              "pid": 12345678,
           }

        :type prepare_query: dict

        :param client_addr: The client that prepares the write.
        :type client_addr: tuple <str, int>

        :param connection: The connection the prepare came over, see
            :class:`~pyhap.connection.HAPConnectionHandle`. ``None`` for a
            call without one: it acts as the virtual connection of
            ``client_addr``, see :meth:`_connection_of`.
        :type connection: HAPConnectionHandle or None
        """
        connection = connection or self._connection_of(client_addr)
        if not isinstance(prepare_query, dict):
            return {HAP_REPR_STATUS: HAP_SERVER_STATUS.INVALID_VALUE_IN_REQUEST}
        ttl = prepare_query.get(HAP_REPR_TTL)
        pid = prepare_query.get(HAP_REPR_PID)
        if not (_is_hap_int(ttl) and _is_hap_int(pid)):
            return {HAP_REPR_STATUS: HAP_SERVER_STATUS.INVALID_VALUE_IN_REQUEST}
        try:
            now = time.monotonic()
            pending = self.prepared_writes.setdefault(connection, {})
            # Prune expired entries and cap the number of pending writes so a
            # paired client cannot grow prepared_writes without bound by
            # registering endless unique pids with arbitrary TTLs.
            for stale_pid in [
                prepared_pid
                for prepared_pid, expires_at in pending.items()
                if expires_at < now
            ]:
                del pending[stale_pid]
            if len(pending) >= MAX_PREPARED_WRITES_PER_CLIENT:
                del pending[min(pending, key=pending.__getitem__)]
            pending[pid] = now + min(ttl / 1000, MAX_PREPARED_WRITE_TTL_SECONDS)
        except OverflowError:
            return {HAP_REPR_STATUS: HAP_SERVER_STATUS.INVALID_VALUE_IN_REQUEST}

        return {HAP_REPR_STATUS: HAP_SERVER_STATUS.SUCCESS}

    def signal_handler(self, _signal: Any, _frame: Any) -> None:
        """Stops the AccessoryDriver for a given signal.

        An AccessoryDriver can be registered as a signal handler with this method. For
        example, you can register it for a KeyboardInterrupt as follows:
        >>> import signal
        >>> signal.signal(signal.SIGINT, anAccDriver.signal_handler)

        Now, when the user hits Ctrl+C, the driver will stop its accessory, the
        HAP server and everything else that needs stopping and will exit gracefully.
        """
        try:
            self.stop()
        except Exception as e:
            logger.error("Could not stop AccessoryDriver because of error: %s", e)
            raise

    def _notify(
        self,
        queries: list[CharacteristicWrite],
        client_addr: tuple[str, int],
        client_uuid: UUID | None,
        connection: HAPConnectionHandle,
    ) -> set[tuple[int, int]]:
        """Notify the driver that the client has subscribed or unsubscribed.

        Characteristics without the notify permission are left alone; their
        ``(aid, iid)`` pairs are returned so the request can report
        -70406 for them. A characteristic with a delegate also gets its
        ``on_subscribe`` / ``on_unsubscribe`` hook, on the transition: a
        request that subscribes an already subscribed controller, or
        unsubscribes one that is not, runs no hook.
        """
        assert self.accessory is not None  # noqa: S101
        not_notifiable: set[tuple[int, int]] = set()
        for query in queries:
            if HAP_PERMISSION_NOTIFY not in query:
                continue
            aid = query[HAP_REPR_AID]
            iid = query[HAP_REPR_IID]
            ev = query[HAP_PERMISSION_NOTIFY]

            char = self.accessory.get_characteristic(aid, iid)
            if (
                char is not None
                and HAP_PERMISSION_NOTIFY not in char.properties[PROP_PERMISSIONS]
            ):
                not_notifiable.add((aid, iid))
                continue

            char_topic = get_topic(aid, iid)
            was_subscribed = connection in self.topics.get(char_topic, ())
            action = "Subscribed" if ev else "Unsubscribed"
            logger.debug("%s client %s to topic %s", action, client_addr, char_topic)
            self.async_subscribe_client_topic(connection, char_topic, ev)
            if char is not None and char.delegate is not None and ev != was_subscribed:
                self._dispatch_subscription(
                    char.delegate, char, ev, client_addr, client_uuid, connection
                )
        return not_notifiable

    def _dispatch_subscription(
        self,
        delegate: CharacteristicDelegate,
        characteristic: Characteristic,
        subscribe: bool,
        client_addr: tuple[str, int] | None,
        client_uuid: UUID | None,
        connection: HAPConnectionHandle,
    ) -> None:
        """Run a delegate's ``on_subscribe`` or ``on_unsubscribe``, isolated.

        The hook runs as a job without a deadline: the request, or the
        connection close, that caused it never waits for it. Its exception
        is logged, and the subscription itself has already registered by
        the time the hook runs.
        """
        context = CharReadContext(
            client_addr=client_addr,
            client_uuid=client_uuid,
            connection=connection,
            deadline=float("inf"),
            characteristic=characteristic,
        )
        if subscribe:
            self.add_job(
                self._run_isolated_hook,
                delegate.on_subscribe,
                (context,),
                "on_subscribe",
                client_addr,
            )
        else:
            self.add_job(
                self._run_isolated_hook,
                delegate.on_unsubscribe,
                (context,),
                "on_unsubscribe",
                client_addr,
            )
