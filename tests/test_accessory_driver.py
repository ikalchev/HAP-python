"""Tests for pyhap.accessory_driver."""

import asyncio
from functools import partial
import inspect
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import Any, NoReturn
from unittest.mock import ANY, AsyncMock, MagicMock, patch
from uuid import uuid1

from cryptography.hazmat.primitives import serialization
import pytest
from zeroconf import InterfaceChoice

from pyhap import accessory_driver, util
from pyhap.accessory import STANDALONE_AID, Accessory, Bridge
from pyhap.accessory_driver import (
    MAX_FAILED_PAIRING_ATTEMPTS,
    MAX_PREPARED_WRITE_TTL_SECONDS,
    MAX_PREPARED_WRITES_PER_CLIENT,
    PAIRING_LOCKOUT_SECONDS,
    AccessoryDriver,
)
from pyhap.characteristic import (
    HAP_FORMAT_INT,
    HAP_PERMISSION_READ,
    PROP_FORMAT,
    PROP_PERMISSIONS,
    Characteristic,
)
from pyhap.connection import HAPConnectionHandle
from pyhap.const import (
    HAP_PERMISSION_NOTIFY,
    HAP_PERMISSION_WRITE,
    HAP_PERMISSIONS,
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
    HAP_SERVER_STATUS,
)
from pyhap.errors import HapStatusError
from pyhap.hap_crypto import hap_hkdf
from pyhap.hap_protocol import HAPServerProtocol
from pyhap.mdns import AccessoryMDNSServiceInfo
from pyhap.service import Service
from pyhap.state import State
from tests.conftest import run_scheduled_jobs

CHAR_PROPS = {
    PROP_FORMAT: HAP_FORMAT_INT,
    PROP_PERMISSIONS: [HAP_PERMISSION_READ, HAP_PERMISSION_WRITE],
}


class AsyncIntervalAccessory(Accessory):
    """An accessory increments a counter at interval."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._counter = 0

    @Accessory.run_at_interval(0.001)  # Run this method every 0.001 seconds
    async def run(self) -> None:
        self._counter += 1

    @property
    def counter(self) -> int:
        return self._counter


class SyncIntervalAccessory(Accessory):
    """An accessory increments a counter at interval."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._counter = 0

    @Accessory.run_at_interval(0.001)  # Run this method every 0.001 seconds
    def run(self) -> None:
        self._counter += 1

    @property
    def counter(self) -> int:
        return self._counter


class UnavailableAccessory(Accessory):
    """An accessory that is not available."""

    @property
    def available(self) -> bool:
        return False


@pytest.mark.parametrize("bridged", [False, True], ids=["standalone", "bridged"])
@pytest.mark.parametrize("available", [False, True], ids=["unavailable", "available"])
async def test_get_characteristics_honors_availability(
    driver: AccessoryDriver, bridged: bool, available: bool
) -> None:
    """Respect accessory availability for standalone and bridged reads."""
    accessory_type = Accessory if available else UnavailableAccessory
    acc = accessory_type(driver, "Test Accessory", aid=2 if bridged else STANDALONE_AID)
    service = Service(uuid1(), "Test Service")
    char = Characteristic("Value", uuid1(), CHAR_PROPS)
    getter = MagicMock(return_value=42)
    char.getter_callback = getter
    service.add_characteristic(char)
    acc.add_service(service)
    if bridged:
        bridge = Bridge(driver, "Test Bridge")
        bridge.add_accessory(acc)
        driver.add_accessory(bridge)
    else:
        driver.add_accessory(acc)
    iid = acc.iid_manager.get_iid(char)

    result = await driver._get_characteristics_for_controller(
        [f"{acc.aid}.{iid}"], ("1.2.3.4", 5), ASYNC_TIMEOUT
    )

    expected = {
        HAP_REPR_AID: acc.aid,
        HAP_REPR_IID: iid,
        HAP_REPR_STATUS: HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE,
    }
    if available:
        expected[HAP_REPR_STATUS] = HAP_SERVER_STATUS.SUCCESS
        expected[HAP_REPR_VALUE] = 42
        getter.assert_called_once_with()
    else:
        getter.assert_not_called()
    assert result == {HAP_REPR_CHARS: [expected]}

    if not available:
        with patch.object(UnavailableAccessory, "available", True):
            expected[HAP_REPR_STATUS] = HAP_SERVER_STATUS.SUCCESS
            expected[HAP_REPR_VALUE] = 42
            assert await driver._get_characteristics_for_controller(
                [f"{acc.aid}.{iid}"], ("1.2.3.4", 5), ASYNC_TIMEOUT
            ) == {HAP_REPR_CHARS: [expected]}
        getter.assert_called_once_with()


@pytest.mark.parametrize("bridged", [False, True], ids=["standalone", "bridged"])
@pytest.mark.parametrize("available", [False, True], ids=["unavailable", "available"])
async def test_set_characteristics_honors_availability(
    driver: AccessoryDriver, bridged: bool, available: bool
) -> None:
    """Refuse writes to an unavailable standalone or bridged accessory."""
    accessory_type = Accessory if available else UnavailableAccessory
    acc = accessory_type(driver, "Test Accessory", aid=2 if bridged else STANDALONE_AID)
    service = Service(uuid1(), "Test Service")
    char = Characteristic("Value", uuid1(), CHAR_PROPS)
    setter = MagicMock()
    char.setter_callback = setter
    service.add_characteristic(char)
    acc.add_service(service)
    if bridged:
        bridge = Bridge(driver, "Test Bridge")
        bridge.add_accessory(acc)
        driver.add_accessory(bridge)
    else:
        driver.add_accessory(acc)
    iid = acc.iid_manager.get_iid(char)
    query = {
        HAP_REPR_CHARS: [{HAP_REPR_AID: acc.aid, HAP_REPR_IID: iid, HAP_REPR_VALUE: 7}]
    }

    result = await driver.async_set_characteristics(query, ("1.2.3.4", 5))

    if available:
        assert result is None
        setter.assert_called_once_with(7)
        assert char.value == 7
    else:
        assert result == {
            HAP_REPR_CHARS: [
                {
                    HAP_REPR_AID: acc.aid,
                    HAP_REPR_IID: iid,
                    HAP_REPR_STATUS: HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE,
                }
            ]
        }
        setter.assert_not_called()
        assert char.value != 7


def _add_bridged_or_standalone(
    driver: AccessoryDriver, permissions: list[str], bridged: bool
) -> tuple[Accessory, Characteristic, MagicMock]:
    """Add an accessory with one int characteristic that has a getter."""
    acc = Accessory(driver, "Test Accessory", aid=2 if bridged else STANDALONE_AID)
    service = Service(uuid1(), "Test Service")
    char = Characteristic(
        "Value",
        uuid1(),
        {PROP_FORMAT: HAP_FORMAT_INT, PROP_PERMISSIONS: permissions},
    )
    getter = MagicMock(return_value=42)
    char.getter_callback = getter
    service.add_characteristic(char)
    acc.add_service(service)
    if bridged:
        bridge = Bridge(driver, "Test Bridge")
        bridge.add_accessory(acc)
        driver.add_accessory(bridge)
    else:
        driver.add_accessory(acc)
    return acc, char, getter


READ_PERMISSION_CASES = [
    pytest.param(
        ["pr"],
        {HAP_REPR_STATUS: HAP_SERVER_STATUS.SUCCESS, HAP_REPR_VALUE: 42},
        1,
        id="read",
    ),
    pytest.param(
        ["pr", "pw", "ev"],
        {HAP_REPR_STATUS: HAP_SERVER_STATUS.SUCCESS, HAP_REPR_VALUE: 42},
        1,
        id="read-write-notify",
    ),
    pytest.param(
        ["pw"],
        {HAP_REPR_STATUS: HAP_SERVER_STATUS.WRITE_ONLY_CHARACTERISTIC},
        0,
        id="write-only",
    ),
    pytest.param(
        ["pw", "ev"],
        {HAP_REPR_STATUS: HAP_SERVER_STATUS.WRITE_ONLY_CHARACTERISTIC},
        0,
        id="write-notify",
    ),
    pytest.param(
        ["pw", "tw"],
        {HAP_REPR_STATUS: HAP_SERVER_STATUS.WRITE_ONLY_CHARACTERISTIC},
        0,
        id="timed-write-only",
    ),
]


@pytest.mark.parametrize("bridged", [False, True], ids=["standalone", "bridged"])
@pytest.mark.parametrize(("permissions", "expected", "reads"), READ_PERMISSION_CASES)
async def test_get_characteristics_requires_read_permission(
    driver: AccessoryDriver,
    bridged: bool,
    permissions: list[str],
    expected: dict[str, Any],
    reads: int,
) -> None:
    """A read of a characteristic without paired read returns no value."""
    acc, char, getter = _add_bridged_or_standalone(driver, permissions, bridged)
    iid = acc.iid_manager.get_iid(char)

    result = await driver._get_characteristics_for_controller(
        [f"{acc.aid}.{iid}"], ("1.2.3.4", 5), ASYNC_TIMEOUT
    )

    assert result == {
        HAP_REPR_CHARS: [{HAP_REPR_AID: acc.aid, HAP_REPR_IID: iid, **expected}]
    }
    assert getter.call_count == reads


def _raise_out_of_resource() -> NoReturn:
    raise HapStatusError(HAP_SERVER_STATUS.OUT_OF_RESOURCE)


async def test_get_characteristics_hap_status_answers_request(
    driver: AccessoryDriver,
) -> None:
    """A getter's HapStatusError answers with its status, not -70402."""
    acc, char, _ = _add_bridged_or_standalone(driver, ["pr", "ev"], False)
    char.getter_callback = _raise_out_of_resource

    iid = acc.iid_manager.get_iid(char)
    result = await driver._get_characteristics_for_controller(
        [f"{acc.aid}.{iid}"], ("1.2.3.4", 5), ASYNC_TIMEOUT
    )

    assert result == {
        HAP_REPR_CHARS: [
            {
                HAP_REPR_AID: acc.aid,
                HAP_REPR_IID: iid,
                HAP_REPR_STATUS: HAP_SERVER_STATUS.OUT_OF_RESOURCE,
            }
        ]
    }


async def test_get_accessories_isolates_a_failing_getter(
    driver: AccessoryDriver,
) -> None:
    """A failing getter omits its value, and does not fail the whole list."""
    acc = Accessory(driver, "Test Accessory")
    service = Service(uuid1(), "Test Service")
    good = Characteristic("Good", uuid1(), CHAR_PROPS)
    good.getter_callback = lambda: 1
    bad = Characteristic("Bad", uuid1(), CHAR_PROPS)
    bad.getter_callback = _raise_out_of_resource
    service.add_characteristic(good, bad)
    acc.add_service(service)
    driver.add_accessory(acc)

    (acc_rep,) = (
        await driver._get_accessories_for_controller(("1.2.3.4", 5), ASYNC_TIMEOUT)
    )[HAP_REPR_ACCS]
    reps = {
        rep[HAP_REPR_IID]: rep for rep in acc_rep[HAP_REPR_SERVICES][-1][HAP_REPR_CHARS]
    }
    good_rep = reps[acc.iid_manager.get_iid(good)]
    bad_rep = reps[acc.iid_manager.get_iid(bad)]

    assert good_rep[HAP_REPR_VALUE] == 1
    assert HAP_REPR_VALUE not in bad_rep


@pytest.mark.parametrize(
    ("permissions", "values", "reads"),
    [
        (["pr"], {HAP_REPR_VALUE}, 1),
        (["pr", "pw", "ev"], {HAP_REPR_VALUE}, 1),
        (["pw"], set(), 0),
        (["pw", "ev"], set(), 0),
        (["pw", "tw"], set(), 0),
    ],
)
async def test_get_accessories_value_requires_read_permission(
    driver: AccessoryDriver, permissions: list[str], values: set[str], reads: int
) -> None:
    """The accessory database only includes values the controller may read."""
    driver.loop = asyncio.get_running_loop()
    acc, char, getter = _add_bridged_or_standalone(driver, permissions, False)

    (acc_rep,) = driver.get_accessories()[HAP_REPR_ACCS]
    (char_rep,) = acc_rep[HAP_REPR_SERVICES][-1][HAP_REPR_CHARS]
    # A direct call answers at once and runs the reads as a job.
    await run_scheduled_jobs()

    assert char_rep[HAP_REPR_IID] == acc.iid_manager.get_iid(char)
    assert char_rep.keys() & {HAP_REPR_VALUE} == values
    assert getter.call_count == reads


@pytest.mark.parametrize("bridged", [False, True], ids=["standalone", "bridged"])
@pytest.mark.parametrize(
    "permissions", [["pr", "ev"], ["pr", "pw", "ev"], ["pw", "ev"]]
)
def test_subscribe_with_notify_permission(
    driver: AccessoryDriver, bridged: bool, permissions: list[str]
) -> None:
    """Characteristics with the notify permission can be (un)subscribed."""
    acc, char, _ = _add_bridged_or_standalone(driver, permissions, bridged)
    iid = acc.iid_manager.get_iid(char)
    client = ("1.2.3.4", 5)

    subscribe = {HAP_REPR_AID: acc.aid, HAP_REPR_IID: iid, HAP_PERMISSION_NOTIFY: True}
    assert driver.set_characteristics({HAP_REPR_CHARS: [subscribe]}, client) is None
    assert driver.topics == {f"{acc.aid}.{iid}": {driver._connection_of(client)}}

    unsubscribe = {**subscribe, HAP_PERMISSION_NOTIFY: False}
    assert driver.set_characteristics({HAP_REPR_CHARS: [unsubscribe]}, client) is None
    assert driver.topics == {}


@pytest.mark.parametrize("bridged", [False, True], ids=["standalone", "bridged"])
@pytest.mark.parametrize("ev", [True, False], ids=["subscribe", "unsubscribe"])
@pytest.mark.parametrize("permissions", [["pr"], ["pr", "pw"], ["pw"], ["pw", "tw"]])
def test_subscribe_without_notify_permission(
    driver: AccessoryDriver, bridged: bool, ev: bool, permissions: list[str]
) -> None:
    """(Un)subscribing a characteristic without notify answers -70406."""
    acc, char, _ = _add_bridged_or_standalone(driver, permissions, bridged)
    iid = acc.iid_manager.get_iid(char)
    client = ("1.2.3.4", 5)

    result = driver.set_characteristics(
        {
            HAP_REPR_CHARS: [
                {HAP_REPR_AID: acc.aid, HAP_REPR_IID: iid, HAP_PERMISSION_NOTIFY: ev}
            ]
        },
        client,
    )

    assert result == {
        HAP_REPR_CHARS: [
            {
                HAP_REPR_AID: acc.aid,
                HAP_REPR_IID: iid,
                HAP_REPR_STATUS: HAP_SERVER_STATUS.NOTIFICATION_NOT_SUPPORTED,
            }
        ]
    }
    assert driver.topics == {}


def test_refused_subscription_lists_the_others(driver: AccessoryDriver) -> None:
    """A 207 for a refused subscription also lists the accepted ones."""
    acc = Accessory(driver, "Test Accessory", aid=STANDALONE_AID)
    service = Service(uuid1(), "Test Service")
    notifiable = Characteristic(
        "Notifiable",
        uuid1(),
        {PROP_FORMAT: HAP_FORMAT_INT, PROP_PERMISSIONS: ["pr", "ev"]},
    )
    silent = Characteristic(
        "Silent", uuid1(), {PROP_FORMAT: HAP_FORMAT_INT, PROP_PERMISSIONS: ["pr"]}
    )
    service.add_characteristic(notifiable)
    service.add_characteristic(silent)
    acc.add_service(service)
    driver.add_accessory(acc)
    ok_iid = acc.iid_manager.get_iid(notifiable)
    refused_iid = acc.iid_manager.get_iid(silent)
    client = ("1.2.3.4", 5)

    result = driver.set_characteristics(
        {
            HAP_REPR_CHARS: [
                {
                    HAP_REPR_AID: acc.aid,
                    HAP_REPR_IID: ok_iid,
                    HAP_PERMISSION_NOTIFY: True,
                },
                {
                    HAP_REPR_AID: acc.aid,
                    HAP_REPR_IID: refused_iid,
                    HAP_PERMISSION_NOTIFY: True,
                },
            ]
        },
        client,
    )

    assert result == {
        HAP_REPR_CHARS: [
            {
                HAP_REPR_AID: acc.aid,
                HAP_REPR_IID: refused_iid,
                HAP_REPR_STATUS: HAP_SERVER_STATUS.NOTIFICATION_NOT_SUPPORTED,
            },
            {
                HAP_REPR_AID: acc.aid,
                HAP_REPR_IID: ok_iid,
                HAP_REPR_STATUS: HAP_SERVER_STATUS.SUCCESS,
            },
        ]
    }
    assert driver.topics == {f"{acc.aid}.{ok_iid}": {driver._connection_of(client)}}


@pytest.mark.parametrize("ev", [True, False], ids=["subscribe", "unsubscribe"])
def test_write_with_subscribe_without_notify_permission(
    driver: AccessoryDriver, ev: bool
) -> None:
    """A write combined with a refused subscription is not applied."""
    acc, char, _ = _add_bridged_or_standalone(driver, ["pr", "pw"], False)
    iid = acc.iid_manager.get_iid(char)
    setter = MagicMock()
    char.setter_callback = setter

    result = driver.set_characteristics(
        {
            HAP_REPR_CHARS: [
                {
                    HAP_REPR_AID: acc.aid,
                    HAP_REPR_IID: iid,
                    HAP_PERMISSION_NOTIFY: ev,
                    HAP_REPR_VALUE: 5,
                }
            ]
        },
        ("1.2.3.4", 5),
    )

    assert result == {
        HAP_REPR_CHARS: [
            {
                HAP_REPR_AID: acc.aid,
                HAP_REPR_IID: iid,
                HAP_REPR_STATUS: HAP_SERVER_STATUS.NOTIFICATION_NOT_SUPPORTED,
            }
        ]
    }
    setter.assert_not_called()
    assert driver.topics == {}


async def _write_value(
    driver: AccessoryDriver, acc: Accessory, char: Characteristic, **query: Any
) -> tuple[dict[str, Any] | None, MagicMock, MagicMock]:
    """Write 5 to ``char``, waiting for the setters, and return their mocks."""
    setter = MagicMock()
    char.setter_callback = setter
    service_setter = MagicMock()
    assert char.service is not None
    char.service.setter_callback = service_setter
    iid = acc.iid_manager.get_iid(char)
    result = await driver._set_characteristics_for_controller(
        {
            HAP_REPR_CHARS: [
                {HAP_REPR_AID: acc.aid, HAP_REPR_IID: iid, HAP_REPR_VALUE: 5, **query}
            ]
        },
        ("1.2.3.4", 5),
        ASYNC_TIMEOUT,
    )
    return result, setter, service_setter


@pytest.mark.parametrize("bridged", [False, True], ids=["standalone", "bridged"])
@pytest.mark.parametrize("permissions", [["pr"], ["pr", "ev"]])
async def test_write_without_write_permission(
    driver: AccessoryDriver, bridged: bool, permissions: list[str]
) -> None:
    """A write to a characteristic without paired write is refused."""
    acc, char, _ = _add_bridged_or_standalone(driver, permissions, bridged)

    result, setter, service_setter = await _write_value(driver, acc, char)

    assert result == {
        HAP_REPR_CHARS: [
            {
                HAP_REPR_AID: acc.aid,
                HAP_REPR_IID: acc.iid_manager.get_iid(char),
                HAP_REPR_STATUS: HAP_SERVER_STATUS.READ_ONLY_CHARACTERISTIC,
            }
        ]
    }
    setter.assert_not_called()
    service_setter.assert_not_called()
    assert char.value == 0


@pytest.mark.parametrize("bridged", [False, True], ids=["standalone", "bridged"])
@pytest.mark.parametrize("permissions", [["pw"], ["pr", "pw"], ["pr", "pw", "ev"]])
async def test_write_with_write_permission(
    driver: AccessoryDriver, bridged: bool, permissions: list[str]
) -> None:
    """A write to a characteristic with paired write is applied."""
    acc, char, _ = _add_bridged_or_standalone(driver, permissions, bridged)

    result, setter, service_setter = await _write_value(driver, acc, char)

    assert result is None
    setter.assert_called_once_with(5)
    service_setter.assert_called_once_with({char.display_name: 5})
    assert char.value == 5


async def test_write_configured_name(driver: AccessoryDriver) -> None:
    """A controller's write to the configured name of an input is applied."""
    driver.loop = asyncio.get_running_loop()
    acc = Accessory(driver, "Television")
    char = acc.add_preload_service("InputSource").get_characteristic("ConfiguredName")
    driver.add_accessory(acc)

    result = driver.set_characteristics(
        {
            HAP_REPR_CHARS: [
                {
                    HAP_REPR_AID: acc.aid,
                    HAP_REPR_IID: acc.iid_manager.get_iid(char),
                    HAP_REPR_VALUE: "HDMI 2",
                }
            ]
        },
        ("1.2.3.4", 5),
    )
    await run_scheduled_jobs()

    assert result is None
    assert char.value == "HDMI 2"


async def test_write_with_subscribe_without_write_permission(
    driver: AccessoryDriver,
) -> None:
    """A subscription is applied even when the write in the same entry is not."""
    acc, char, _ = _add_bridged_or_standalone(driver, ["pr", "ev"], False)
    client = ("1.2.3.4", 5)
    iid = acc.iid_manager.get_iid(char)

    result, setter, _ = await _write_value(
        driver, acc, char, **{HAP_PERMISSION_NOTIFY: True}
    )

    assert result == {
        HAP_REPR_CHARS: [
            {
                HAP_REPR_AID: acc.aid,
                HAP_REPR_IID: iid,
                HAP_REPR_STATUS: HAP_SERVER_STATUS.READ_ONLY_CHARACTERISTIC,
            }
        ]
    }
    setter.assert_not_called()
    assert driver.topics == {f"{acc.aid}.{iid}": {driver._connection_of(client)}}


async def test_refused_write_does_not_block_others(driver: AccessoryDriver) -> None:
    """A refused write leaves the other characteristics of the request alone."""
    acc = Accessory(driver, "Test Accessory", aid=STANDALONE_AID)
    service = Service(uuid1(), "Test Service")
    read_only = Characteristic(
        "ReadOnly", uuid1(), {PROP_FORMAT: HAP_FORMAT_INT, PROP_PERMISSIONS: ["pr"]}
    )
    writable = Characteristic("Writable", uuid1(), CHAR_PROPS)
    service.add_characteristic(read_only, writable)
    acc.add_service(service)
    driver.add_accessory(acc)
    setter = MagicMock()
    writable.setter_callback = setter
    read_only_iid = acc.iid_manager.get_iid(read_only)
    writable_iid = acc.iid_manager.get_iid(writable)

    result = await driver._set_characteristics_for_controller(
        {
            HAP_REPR_CHARS: [
                {HAP_REPR_AID: acc.aid, HAP_REPR_IID: read_only_iid, HAP_REPR_VALUE: 5},
                {HAP_REPR_AID: acc.aid, HAP_REPR_IID: writable_iid, HAP_REPR_VALUE: 5},
            ]
        },
        ("1.2.3.4", 5),
        ASYNC_TIMEOUT,
    )

    assert result == {
        HAP_REPR_CHARS: [
            {
                HAP_REPR_AID: acc.aid,
                HAP_REPR_IID: read_only_iid,
                HAP_REPR_STATUS: HAP_SERVER_STATUS.READ_ONLY_CHARACTERISTIC,
            },
            {
                HAP_REPR_AID: acc.aid,
                HAP_REPR_IID: writable_iid,
                HAP_REPR_STATUS: HAP_SERVER_STATUS.SUCCESS,
            },
        ]
    }
    setter.assert_called_once_with(5)
    assert read_only.value == 0
    assert writable.value == 5


def test_auto_add_aid_mac(driver: AccessoryDriver) -> None:
    acc = Accessory(driver, "Test Accessory")
    driver.add_accessory(acc)
    assert acc.aid == STANDALONE_AID
    assert driver.state.mac is not None


def test_not_standalone_aid(driver: AccessoryDriver) -> None:
    acc = Accessory(driver, "Test Accessory", aid=STANDALONE_AID + 1)
    with pytest.raises(ValueError):
        driver.add_accessory(acc)


def test_persist_load(async_zeroconf: Any) -> None:
    with tempfile.NamedTemporaryFile(mode="r+") as file:
        with patch("pyhap.accessory_driver.HAPServer"):
            driver = AccessoryDriver(port=51234, persist_file=file.name)
            driver.persist()
            pk = driver.state.public_key
            # Re-start driver with a "new" accessory. State gets loaded into
            # the new accessory.
            driver = AccessoryDriver(port=51234, persist_file=file.name)
            driver.load()
    assert driver.state.public_key.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    ) == pk.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )


def test_persist_cannot_write(async_zeroconf: Any) -> None:
    with tempfile.NamedTemporaryFile(mode="r+") as file:
        with patch("pyhap.accessory_driver.HAPServer"):
            driver = AccessoryDriver(port=51234, persist_file=file.name)
            driver.persist_file = "/file/that/will/not/exist"
            with pytest.raises(OSError):
                driver.persist()


def test_older_write_does_not_replace_a_newer_one(
    async_zeroconf: Any, tmp_path: Path
) -> None:
    """Verify a write that is overtaken cannot bring back a removed pairing."""
    with patch("pyhap.accessory_driver.HAPServer"):
        driver = AccessoryDriver(port=51234, persist_file=str(tmp_path / "state"))
    client = uuid1()
    driver.state.add_paired_client(str(client).encode(), b"key", b"\x01")
    encoder_persist = driver.encoder.persist
    written, overtaken = threading.Event(), threading.Event()

    def persist(file: Any, state: State) -> None:
        encoder_persist(file, state)
        if not written.is_set():
            written.set()
            overtaken.wait(0.2)

    with patch.object(driver.encoder, "persist", side_effect=persist):
        first = threading.Thread(target=driver.persist)
        first.start()
        assert written.wait(5)
        driver.state.remove_paired_client(client)
        driver.persist()
        overtaken.set()
        first.join(5)
    driver.load()
    assert not driver.state.paired


@pytest.mark.parametrize("own", [None, "state", "hook", "wrapped hook"])
async def test_unpair_resets_the_accessory(
    async_zeroconf: Any, own: str | None
) -> None:
    """Verify it does once, also with a state or a hook of the application."""
    with (
        patch("pyhap.accessory_driver.HAPServer"),
        patch("pyhap.accessory_driver.AccessoryDriver.persist"),
    ):
        driver = AccessoryDriver(loop=asyncio.get_running_loop())
        acc = Accessory(driver, "Test Accessory")
        driver.add_accessory(acc)
        hook = driver.state.on_unpaired
        assert hook is not None
        if own == "state":
            driver.state = State(address="127.0.0.1", mac=driver.state.mac)
        elif own == "hook":
            driver.state.on_unpaired = lambda: None
        elif own == "wrapped hook":
            driver.state.on_unpaired = lambda: hook()  # noqa: PLW0108
        for _ in range(2):
            client = uuid1()
            driver.state.add_paired_client(str(client).encode(), b"key", b"\x01")
            with patch.object(acc, "reset_accessory_state") as reset:
                driver.unpair(client)
            reset.assert_called_once_with()


def test_external_zeroconf() -> None:
    zeroconf = MagicMock()
    with (
        patch("pyhap.accessory_driver.HAPServer"),
        patch("pyhap.accessory_driver.AccessoryDriver.persist"),
    ):
        driver = AccessoryDriver(port=51234, async_zeroconf_instance=zeroconf)
    assert driver.advertiser == zeroconf


def test_advertised_address() -> None:
    zeroconf = MagicMock()
    with (
        patch("pyhap.accessory_driver.HAPServer"),
        patch("pyhap.accessory_driver.AccessoryDriver.persist"),
    ):
        driver = AccessoryDriver(
            port=51234,
            async_zeroconf_instance=zeroconf,
            advertised_address=["1.2.3.4", "::1"],
        )
    assert driver.advertiser == zeroconf
    assert driver.state.addresses == ["1.2.3.4", "::1"]


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"address": "1.2.3.4"}, "1.2.3.4"),
        (
            {"address": "1.2.3.4", "listen_address": ["0.0.0.0", "::"]},
            ["0.0.0.0", "::"],
        ),
    ],
)
def test_listen_address(kwargs: dict[str, Any], expected: Any) -> None:
    with (
        patch("pyhap.accessory_driver.HAPServer") as server,
        patch("pyhap.accessory_driver.AccessoryDriver.persist"),
    ):
        driver = AccessoryDriver(
            port=51234, async_zeroconf_instance=MagicMock(), **kwargs
        )
    assert driver.listen_address() == expected
    assert server.call_args.args[0] == (expected, 51234)


WRITER = ("1.2.3.4", 5)
OTHER_CONTROLLER = ("5.6.7.8", 9)


def _query(acc: Accessory, char: Characteristic, **query: Any) -> dict[str, Any]:
    """Return a write of 0 to ``char`` with extra query fields."""
    return {
        HAP_REPR_CHARS: [
            {
                HAP_REPR_AID: acc.aid,
                HAP_REPR_IID: acc.iid_manager.get_iid(char),
                HAP_REPR_VALUE: 0,
                **query,
            }
        ]
    }


async def _write(
    driver: AccessoryDriver, acc: Accessory, char: Characteristic, **query: Any
) -> Any:
    """Write 0 to ``char`` from a mock client, waiting for the setters."""
    return await driver._set_characteristics_for_controller(
        {
            HAP_REPR_CHARS: [
                {
                    HAP_REPR_AID: acc.aid,
                    HAP_REPR_IID: acc.iid_manager.get_iid(char),
                    HAP_REPR_VALUE: 0,
                    **query,
                }
            ]
        },
        WRITER,
        ASYNC_TIMEOUT,
    )


@pytest.mark.parametrize("bridged", [False, True], ids=["standalone", "bridged"])
@pytest.mark.parametrize(
    ("permissions", "stored"),
    [
        # A readable char keeps its default value, see the read tests below.
        pytest.param(["pr", "pw", "wr"], 0, id="readable"),
        pytest.param(["pw", "wr"], 1, id="write-only"),
    ],
)
@pytest.mark.parametrize(("returned", "sent"), [(1, 1), (1.7, 1)])
async def test_write_response_returned_when_requested(
    driver: AccessoryDriver,
    bridged: bool,
    permissions: list[str],
    stored: int,
    returned: Any,
    sent: int,
) -> None:
    """A write response carries the setter's value as the char stores it."""
    acc, char, _ = _add_bridged_or_standalone(driver, permissions, bridged)
    service_setter = MagicMock()
    assert char.service is not None
    char.service.setter_callback = service_setter
    setter = MagicMock(return_value=returned)
    char.setter_callback = setter

    response = await _write(driver, acc, char, **{HAP_REPR_WRITE_RESPONSE: True})

    assert response == {
        HAP_REPR_CHARS: [
            {
                HAP_REPR_AID: acc.aid,
                HAP_REPR_IID: acc.iid_manager.get_iid(char),
                HAP_REPR_STATUS: HAP_SERVER_STATUS.SUCCESS,
                HAP_REPR_VALUE: sent,
            }
        ]
    }
    setter.assert_called_once_with(0)
    service_setter.assert_called_once_with({"Value": 0})
    assert char.value == stored


@pytest.mark.parametrize(
    ("permissions", "query"),
    [
        pytest.param(["pr", "pw", "wr"], {}, id="not-requested"),
        pytest.param(
            ["pr", "pw", "wr"], {HAP_REPR_WRITE_RESPONSE: False}, id="declined"
        ),
        pytest.param(
            ["pr", "pw"], {HAP_REPR_WRITE_RESPONSE: True}, id="no-wr-permission"
        ),
        pytest.param(["pw"], {HAP_REPR_WRITE_RESPONSE: True}, id="write-only"),
    ],
)
async def test_write_response_not_returned(
    driver: AccessoryDriver, permissions: list[str], query: dict[str, Any]
) -> None:
    """Without a request or the wr permission the write has no response body."""
    acc, char, _ = _add_bridged_or_standalone(driver, permissions, False)
    setter = MagicMock(return_value=1)
    char.setter_callback = setter

    assert await _write(driver, acc, char, **query) is None
    setter.assert_called_once_with(0)
    assert char.value == 0


@pytest.mark.parametrize(
    ("permissions", "stored"),
    [
        pytest.param(["pr", "pw", "wr"], 0, id="readable"),
        pytest.param(["pw", "wr"], 5, id="write-only"),
    ],
)
async def test_invalid_write_response_is_sent_but_not_kept(
    driver: AccessoryDriver, permissions: list[str], stored: int
) -> None:
    """A response the char can't hold is still sent, but not kept as its value."""
    acc, char, _ = _add_bridged_or_standalone(driver, permissions, False)
    char.setter_callback = MagicMock(return_value="not a number")

    response = await _write(
        driver, acc, char, **{HAP_REPR_VALUE: 5, HAP_REPR_WRITE_RESPONSE: True}
    )

    assert response is not None
    assert response[HAP_REPR_CHARS][0][HAP_REPR_VALUE] == "not a number"
    assert char.value == stored


async def test_write_response_value_of_write_only_char_not_readable(
    driver: AccessoryDriver,
) -> None:
    """Neither the written nor the response value of a wr char without pr leaks."""
    acc, char, _ = _add_bridged_or_standalone(driver, ["pw", "wr"], False)
    char.setter_callback = MagicMock(return_value=1)
    iid = acc.iid_manager.get_iid(char)

    await _write(driver, acc, char, **{HAP_REPR_WRITE_RESPONSE: True})

    assert driver.get_characteristics([f"{acc.aid}.{iid}"]) == {
        HAP_REPR_CHARS: [
            {
                HAP_REPR_AID: acc.aid,
                HAP_REPR_IID: iid,
                HAP_REPR_STATUS: HAP_SERVER_STATUS.WRITE_ONLY_CHARACTERISTIC,
            }
        ]
    }
    (acc_rep,) = driver.get_accessories()[HAP_REPR_ACCS]
    assert HAP_REPR_VALUE not in acc_rep[HAP_REPR_SERVICES][-1][HAP_REPR_CHARS][0]


ASYNC_TIMEOUT = 1.0


async def _controller_write(
    driver: AccessoryDriver,
    acc: Accessory,
    char: Characteristic,
    *,
    # ``Any`` so the ``**query`` dicts of ``HAP_REPR_*`` keys type-check,
    # ty cannot narrow their ``str`` keys away from this parameter.
    connection: Any = None,
    **query: Any,
) -> dict[str, Any] | None:
    """Write 0 to ``char`` like a controller and wait for the async setters."""
    result = driver._set_characteristics_for_controller(
        {
            HAP_REPR_CHARS: [
                {
                    HAP_REPR_AID: acc.aid,
                    HAP_REPR_IID: acc.iid_manager.get_iid(char),
                    HAP_REPR_VALUE: 0,
                    **query,
                }
            ]
        },
        WRITER,
        ASYNC_TIMEOUT,
        connection=connection,
    )
    assert inspect.isawaitable(result)
    return await result


def _live_connection(driver: AccessoryDriver) -> HAPConnectionHandle:
    """A handle like a live connection's, registered like its protocol.

    A controller's write carries the handle of its connection; "closing"
    one is the handle leaving ``http_server.connections``, as its
    protocol's ``close()`` does.
    """
    connection = HAPConnectionHandle(WRITER, driver._next_connection_generation())
    driver.http_server.connections[connection] = MagicMock()
    return connection


def _close_connection(driver: AccessoryDriver, connection: HAPConnectionHandle) -> None:
    """Close the connection of ``connection`` like its protocol does."""
    del driver.http_server.connections[connection]
    driver.connection_lost(WRITER, connection=connection)


async def _async_return_one(value: int) -> int:
    await asyncio.sleep(0)
    return 1


async def _async_return_none(value: int) -> None:
    await asyncio.sleep(0)


async def _async_raise(value: int) -> NoReturn:
    await asyncio.sleep(0)
    raise ValueError("setter failed")


@pytest.mark.parametrize("bridged", [False, True], ids=["standalone", "bridged"])
@pytest.mark.parametrize(
    ("setter", "permissions", "expected", "stored"),
    [
        pytest.param(
            _async_return_one,
            ["pr", "pw", "wr"],
            {HAP_REPR_STATUS: HAP_SERVER_STATUS.SUCCESS, HAP_REPR_VALUE: 1},
            0,
            id="write-response",
        ),
        pytest.param(
            _async_raise,
            ["pr", "pw", "wr"],
            {HAP_REPR_STATUS: HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE},
            0,
            id="error",
        ),
    ],
)
async def test_async_setter_result(
    driver: AccessoryDriver,
    bridged: bool,
    setter: Any,
    permissions: list[str],
    expected: dict[str, Any],
    stored: int,
) -> None:
    """The result of an async setter is awaited before the write is answered."""
    acc, char, _ = _add_bridged_or_standalone(driver, permissions, bridged)
    char.setter_callback = setter

    result = await _controller_write(
        driver, acc, char, **{HAP_REPR_WRITE_RESPONSE: True}
    )

    assert result == {
        HAP_REPR_CHARS: [
            {
                HAP_REPR_AID: acc.aid,
                HAP_REPR_IID: acc.iid_manager.get_iid(char),
                **expected,
            }
        ]
    }
    assert char.value == stored


def _raise_resource_busy(value: Any) -> None:
    raise HapStatusError(HAP_SERVER_STATUS.RESOURCE_BUSY)


async def _async_raise_out_of_resource(value: int) -> NoReturn:
    await asyncio.sleep(0)
    raise HapStatusError(HAP_SERVER_STATUS.OUT_OF_RESOURCE)


@pytest.mark.parametrize("bridged", [False, True], ids=["standalone", "bridged"])
async def test_sync_setter_hap_status_answers_request(
    driver: AccessoryDriver, bridged: bool
) -> None:
    """A sync setter's HapStatusError answers with its status, not -70402."""
    acc, char, _ = _add_bridged_or_standalone(driver, ["pr", "pw"], bridged)
    char.setter_callback = _raise_resource_busy

    result = await driver._set_characteristics_for_controller(
        {
            HAP_REPR_CHARS: [
                {
                    HAP_REPR_AID: acc.aid,
                    HAP_REPR_IID: acc.iid_manager.get_iid(char),
                    HAP_REPR_VALUE: 5,
                }
            ]
        },
        "mock_addr",  # ty: ignore[invalid-argument-type]
        ASYNC_TIMEOUT,
    )

    assert result == {
        HAP_REPR_CHARS: [
            {
                HAP_REPR_AID: acc.aid,
                HAP_REPR_IID: acc.iid_manager.get_iid(char),
                HAP_REPR_STATUS: HAP_SERVER_STATUS.RESOURCE_BUSY,
            }
        ]
    }


@pytest.mark.parametrize("bridged", [False, True], ids=["standalone", "bridged"])
async def test_async_setter_hap_status_answers_request(
    driver: AccessoryDriver, bridged: bool
) -> None:
    """A coroutine setter's HapStatusError answers with its status."""
    acc, char, _ = _add_bridged_or_standalone(driver, ["pr", "pw", "wr"], bridged)
    char.setter_callback = _async_raise_out_of_resource

    result = await _controller_write(
        driver, acc, char, **{HAP_REPR_WRITE_RESPONSE: True}
    )

    assert result == {
        HAP_REPR_CHARS: [
            {
                HAP_REPR_AID: acc.aid,
                HAP_REPR_IID: acc.iid_manager.get_iid(char),
                HAP_REPR_STATUS: HAP_SERVER_STATUS.OUT_OF_RESOURCE,
            }
        ]
    }


async def test_service_setter_hap_status_answers_all_its_chars(
    driver: AccessoryDriver,
) -> None:
    """A service setter's HapStatusError answers its chars, not the others."""
    acc = Accessory(driver, "TestAcc")
    refused = Service(uuid1(), "Refused")
    char_refused = Characteristic("RefusedValue", uuid1(), CHAR_PROPS)
    refused.add_characteristic(char_refused)
    other = Service(uuid1(), "Other")
    char_other = Characteristic("OtherValue", uuid1(), CHAR_PROPS)
    other.add_characteristic(char_other)
    acc.add_service(refused, other)
    driver.add_accessory(acc)
    refused.setter_callback = _raise_resource_busy

    response = await driver._set_characteristics_for_controller(
        {
            HAP_REPR_CHARS: [
                {
                    HAP_REPR_AID: acc.aid,
                    HAP_REPR_IID: acc.iid_manager.get_iid(char_refused),
                    HAP_REPR_VALUE: 3,
                },
                {
                    HAP_REPR_AID: acc.aid,
                    HAP_REPR_IID: acc.iid_manager.get_iid(char_other),
                    HAP_REPR_VALUE: 4,
                },
            ]
        },
        "mock_addr",  # ty: ignore[invalid-argument-type]
        ASYNC_TIMEOUT,
    )

    assert response == {
        HAP_REPR_CHARS: [
            {
                HAP_REPR_AID: acc.aid,
                HAP_REPR_IID: acc.iid_manager.get_iid(char_refused),
                HAP_REPR_STATUS: HAP_SERVER_STATUS.RESOURCE_BUSY,
            },
            {
                HAP_REPR_AID: acc.aid,
                HAP_REPR_IID: acc.iid_manager.get_iid(char_other),
                HAP_REPR_STATUS: HAP_SERVER_STATUS.SUCCESS,
            },
        ]
    }


async def test_accessory_setter_hap_status_answers_all_its_chars(
    driver: AccessoryDriver,
) -> None:
    """An accessory setter's HapStatusError answers its chars, not the others."""
    bridge = Bridge(driver, "mybridge")
    acc = Accessory(driver, "TestAcc", aid=2)
    acc2 = Accessory(driver, "TestAcc2", aid=3)
    service = Service(uuid1(), "Service")
    char_on = Characteristic("On", uuid1(), CHAR_PROPS)
    service.add_characteristic(char_on)
    acc.add_service(service)
    service2 = Service(uuid1(), "Service")
    char_on2 = Characteristic("On", uuid1(), CHAR_PROPS)
    service2.add_characteristic(char_on2)
    acc2.add_service(service2)
    bridge.add_accessory(acc)
    bridge.add_accessory(acc2)
    driver.add_accessory(bridge)
    acc.setter_callback = _raise_resource_busy

    response = await driver._set_characteristics_for_controller(
        {
            HAP_REPR_CHARS: [
                {
                    HAP_REPR_AID: acc.aid,
                    HAP_REPR_IID: acc.iid_manager.get_iid(char_on),
                    HAP_REPR_VALUE: True,
                },
                {
                    HAP_REPR_AID: acc2.aid,
                    HAP_REPR_IID: acc2.iid_manager.get_iid(char_on2),
                    HAP_REPR_VALUE: True,
                },
            ]
        },
        "mock_addr",  # ty: ignore[invalid-argument-type]
        ASYNC_TIMEOUT,
    )

    assert response == {
        HAP_REPR_CHARS: [
            {
                HAP_REPR_AID: acc.aid,
                HAP_REPR_IID: acc.iid_manager.get_iid(char_on),
                HAP_REPR_STATUS: HAP_SERVER_STATUS.RESOURCE_BUSY,
            },
            {
                HAP_REPR_AID: acc2.aid,
                HAP_REPR_IID: acc2.iid_manager.get_iid(char_on2),
                HAP_REPR_STATUS: HAP_SERVER_STATUS.SUCCESS,
            },
        ]
    }


@pytest.mark.parametrize(
    ("reader", "expected"),
    [
        pytest.param(WRITER, 1, id="writer"),
        pytest.param(OTHER_CONTROLLER, 0, id="other-controller"),
    ],
)
async def test_async_write_response_readable_only_by_writer(
    driver: AccessoryDriver, reader: tuple[str, int], expected: int
) -> None:
    """Only the controller that wrote reads an async setter's response back."""
    acc, char, _ = _add_bridged_or_standalone(driver, ["pr", "pw", "wr"], False)
    char.getter_callback = None
    char.setter_callback = _async_return_one

    await _controller_write(
        driver, acc, char, **{HAP_REPR_VALUE: 5, HAP_REPR_WRITE_RESPONSE: True}
    )

    char_id = f"{acc.aid}.{acc.iid_manager.get_iid(char)}"
    assert _read(driver, char_id, reader) == expected


async def test_async_write_response_dropped_when_closed_while_queued(
    driver: AccessoryDriver,
) -> None:
    """A response that completes as the connection closes is not kept."""
    # This covers a completion that is already queued when the connection
    # closes. The cancel in ``HAPServerProtocol.close()`` covers the rest.
    driver.loop = asyncio.get_running_loop()
    acc, char, _ = _add_write_response_char(driver, False)
    connection = _live_connection(driver)
    release = asyncio.Event()

    async def _setter(value: int) -> int:
        await release.wait()
        return 7

    char.setter_callback = _setter
    write = asyncio.ensure_future(
        _controller_write(
            driver,
            acc,
            char,
            connection=connection,
            **{HAP_REPR_VALUE: 5, HAP_REPR_WRITE_RESPONSE: True},
        )
    )
    await asyncio.sleep(0)
    release.set()
    # Two loop steps: the setter is done and the write's completion is queued.
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    _close_connection(driver, connection)
    await write
    await asyncio.sleep(0)

    assert driver._write_responses == {}


async def test_async_write_response_dropped_when_closed_before_setter_done(
    driver: AccessoryDriver,
) -> None:
    """A response of a setter finishing after the connection closed is dropped.

    The store keeps a read back response only of a still-open connection, see
    ``AccessoryDriver._is_open``, so an answer that arrives after its
    connection closed is dropped - it could never be read by the closed
    connection, and not by one that reuses its address either.
    """
    acc, char, char_id = _add_write_response_char(driver, False)
    connection = _live_connection(driver)
    release = asyncio.Event()

    async def _setter(value: int) -> int:
        await release.wait()
        return 7

    char.setter_callback = _setter
    write = asyncio.ensure_future(
        _controller_write(
            driver,
            acc,
            char,
            connection=connection,
            **{HAP_REPR_VALUE: 5, HAP_REPR_WRITE_RESPONSE: True},
        )
    )
    await asyncio.sleep(0)

    _close_connection(driver, connection)
    release.set()
    # The response of the closed connection is answered to nobody - its
    # task is cancelled - what matters is that its value is not kept for a
    # connection that reuses the address.
    await write

    assert driver._write_responses == {}
    # A connection that reuses the address reads the shared value.
    assert _read(driver, char_id, WRITER) == 0


async def test_async_read_back_dropped_when_closed_before_setter_done(
    driver: AccessoryDriver,
) -> None:
    """A Setup Endpoints style answer of a setter finishing late is dropped."""
    acc, char = _add_read_back_char(driver)
    connection = _live_connection(driver)
    release = asyncio.Event()

    async def _setter(value: int) -> int:
        await release.wait()
        return 7

    char.setter_callback = _setter
    write = asyncio.ensure_future(
        _controller_write(
            driver, acc, char, connection=connection, **{HAP_REPR_VALUE: 5}
        )
    )
    await asyncio.sleep(0)

    _close_connection(driver, connection)
    release.set()
    assert await write is None

    assert driver._write_responses == {}
    char_id = f"{acc.aid}.{acc.iid_manager.get_iid(char)}"
    assert _read(driver, char_id, WRITER) == 0


async def test_async_write_response_request_not_shared(
    driver: AccessoryDriver,
) -> None:
    """Other controllers don't read the written request while the setter runs."""
    acc, char, _ = _add_bridged_or_standalone(driver, ["pr", "pw", "wr"], False)
    char.getter_callback = None
    release = asyncio.Event()

    async def _setter(value: int) -> int:
        await release.wait()
        return 1

    char.setter_callback = _setter
    write = asyncio.ensure_future(
        _controller_write(
            driver, acc, char, **{HAP_REPR_VALUE: 5, HAP_REPR_WRITE_RESPONSE: True}
        )
    )
    await asyncio.sleep(0)

    char_id = f"{acc.aid}.{acc.iid_manager.get_iid(char)}"
    assert _read(driver, char_id, OTHER_CONTROLLER) == 0
    release.set()
    await write
    assert _read(driver, char_id, OTHER_CONTROLLER) == 0


@pytest.mark.parametrize(
    ("setter", "permissions", "query"),
    [
        pytest.param(_async_return_one, ["pr", "pw", "wr"], {}, id="not-requested"),
        pytest.param(
            _async_return_one,
            ["pr", "pw"],
            {HAP_REPR_WRITE_RESPONSE: True},
            id="no-wr-permission",
        ),
        pytest.param(
            _async_return_none,
            ["pr", "pw", "wr"],
            {HAP_REPR_WRITE_RESPONSE: True},
            id="no-value",
        ),
    ],
)
async def test_async_setter_without_write_response(
    driver: AccessoryDriver,
    setter: Any,
    permissions: list[str],
    query: dict[str, Any],
) -> None:
    """A successful async setter without a write response leaves no body."""
    acc, char, _ = _add_bridged_or_standalone(driver, permissions, False)
    char.setter_callback = setter

    assert await _controller_write(driver, acc, char, **query) is None
    assert char.value == 0


async def _async_level_setter(values: Any) -> None:
    raise AssertionError("must not run")


@pytest.mark.parametrize(
    "attach",
    [
        pytest.param(
            lambda acc, service: setattr(acc, "setter_callback", _async_level_setter),
            id="accessory",
        ),
        pytest.param(
            lambda acc, service: setattr(
                service, "setter_callback", _async_level_setter
            ),
            id="service",
        ),
    ],
)
async def test_async_accessory_or_service_setter_is_closed(
    driver: AccessoryDriver, attach: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """A coroutine from an accessory or service setter is closed with a warning."""
    acc = Accessory(driver, "Test Accessory")
    service = Service(uuid1(), "Test Service")
    char = Characteristic(
        "Value", uuid1(), {PROP_FORMAT: HAP_FORMAT_INT, PROP_PERMISSIONS: ["pr", "pw"]}
    )
    service.add_characteristic(char)
    acc.add_service(service)
    driver.add_accessory(acc)
    attach(acc, service)

    result = await driver._set_characteristics_for_controller(
        {
            HAP_REPR_CHARS: [
                {
                    HAP_REPR_AID: acc.aid,
                    HAP_REPR_IID: acc.iid_manager.get_iid(char),
                    HAP_REPR_VALUE: 2,
                }
            ]
        },
        ("1.2.3.4", 5),
        ASYNC_TIMEOUT,
    )

    assert result is None
    assert char.value == 2
    assert "only characteristic setters may be coroutine functions" in caplog.text


async def test_async_and_sync_setters_in_one_write(driver: AccessoryDriver) -> None:
    """Sync and async setters of one request share a single response."""
    acc = Accessory(driver, "Test Accessory")
    service = Service(uuid1(), "Test Service")
    async_char = Characteristic(
        "Async",
        uuid1(),
        {PROP_FORMAT: HAP_FORMAT_INT, PROP_PERMISSIONS: ["pr", "pw", "wr"]},
    )
    async_char.setter_callback = _async_return_one
    sync_char = Characteristic(
        "Sync", uuid1(), {PROP_FORMAT: HAP_FORMAT_INT, PROP_PERMISSIONS: ["pr", "pw"]}
    )
    sync_char.setter_callback = MagicMock(side_effect=ValueError)
    service.add_characteristic(async_char, sync_char)
    service_setter = MagicMock()
    service.setter_callback = service_setter
    acc.add_service(service)
    driver.add_accessory(acc)
    async_iid = acc.iid_manager.get_iid(async_char)
    sync_iid = acc.iid_manager.get_iid(sync_char)

    result = driver._set_characteristics_for_controller(
        {
            HAP_REPR_CHARS: [
                {
                    HAP_REPR_AID: acc.aid,
                    HAP_REPR_IID: async_iid,
                    HAP_REPR_VALUE: 3,
                    HAP_REPR_WRITE_RESPONSE: True,
                },
                {HAP_REPR_AID: acc.aid, HAP_REPR_IID: sync_iid, HAP_REPR_VALUE: 4},
            ]
        },
        ("1.2.3.4", 5),
        ASYNC_TIMEOUT,
    )

    assert inspect.isawaitable(result)
    response = await result
    # The service setter ran as the pre-check, before the char setters.
    service_setter.assert_called_once_with({"Async": 3, "Sync": 4})
    assert response == {
        HAP_REPR_CHARS: [
            {
                HAP_REPR_AID: acc.aid,
                HAP_REPR_IID: async_iid,
                HAP_REPR_STATUS: HAP_SERVER_STATUS.SUCCESS,
                HAP_REPR_VALUE: 1,
            },
            {
                HAP_REPR_AID: acc.aid,
                HAP_REPR_IID: sync_iid,
                HAP_REPR_STATUS: HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE,
            },
        ]
    }


class _SlowSetter:
    """An async setter that runs until it is cancelled."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.cancelled = asyncio.Event()

    async def __call__(self, value: int) -> None:
        self.started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            self.cancelled.set()
            raise


class _RecordingSetter:
    """An async setter that records that it ran and answers 1."""

    def __init__(self) -> None:
        self.ran = asyncio.Event()

    async def __call__(self, value: int) -> int:
        self.ran.set()
        return 1


async def test_async_setter_timeout_keeps_other_results(
    driver: AccessoryDriver,
) -> None:
    """Only the setter that runs too long answers -70408, and it is cancelled."""
    acc = Accessory(driver, "Test Accessory")
    service = Service(uuid1(), "Test Service")
    slow = Characteristic(
        "Slow", uuid1(), {PROP_FORMAT: HAP_FORMAT_INT, PROP_PERMISSIONS: ["pw"]}
    )
    slow_setter = _SlowSetter()
    slow.setter_callback = slow_setter
    fast = Characteristic(
        "Fast", uuid1(), {PROP_FORMAT: HAP_FORMAT_INT, PROP_PERMISSIONS: ["pw", "wr"]}
    )
    fast.setter_callback = _async_return_one
    service.add_characteristic(slow, fast)
    acc.add_service(service)
    driver.add_accessory(acc)
    slow_iid = acc.iid_manager.get_iid(slow)
    fast_iid = acc.iid_manager.get_iid(fast)

    result = driver._set_characteristics_for_controller(
        {
            HAP_REPR_CHARS: [
                {HAP_REPR_AID: acc.aid, HAP_REPR_IID: slow_iid, HAP_REPR_VALUE: 1},
                {
                    HAP_REPR_AID: acc.aid,
                    HAP_REPR_IID: fast_iid,
                    HAP_REPR_VALUE: 2,
                    HAP_REPR_WRITE_RESPONSE: True,
                },
            ]
        },
        ("1.2.3.4", 5),
        0.05,
    )

    assert inspect.isawaitable(result)
    assert await result == {
        HAP_REPR_CHARS: [
            {
                HAP_REPR_AID: acc.aid,
                HAP_REPR_IID: slow_iid,
                HAP_REPR_STATUS: HAP_SERVER_STATUS.OPERATION_TIMED_OUT,
            },
            {
                HAP_REPR_AID: acc.aid,
                HAP_REPR_IID: fast_iid,
                HAP_REPR_STATUS: HAP_SERVER_STATUS.SUCCESS,
                HAP_REPR_VALUE: 1,
            },
        ]
    }
    await asyncio.wait_for(slow_setter.cancelled.wait(), ASYNC_TIMEOUT)


async def test_cancelled_write_cancels_async_setters(
    driver: AccessoryDriver,
) -> None:
    """Cancelling the pending write, e.g. on a closed connection, stops setters."""
    acc, char, _ = _add_bridged_or_standalone(driver, ["pw"], False)
    setter = _SlowSetter()
    char.setter_callback = setter
    task = asyncio.ensure_future(_controller_write(driver, acc, char))
    await setter.started.wait()

    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.wait_for(setter.cancelled.wait(), ASYNC_TIMEOUT)


class _CoroutineRecorder:
    """A setter that hands out a coroutine and keeps a reference to it."""

    def __init__(self) -> None:
        self.coro: Any = None

    def __call__(self, value: int) -> Any:
        self.coro = _async_return_none(value)
        return self.coro


async def test_malformed_entry_runs_no_setter(driver: AccessoryDriver) -> None:
    """A write that fails on a later entry runs no setter of the request."""
    acc, char, _ = _add_bridged_or_standalone(driver, ["pw"], False)
    setter = _CoroutineRecorder()
    char.setter_callback = setter

    with pytest.raises(KeyError):
        await driver._set_characteristics_for_controller(
            {
                HAP_REPR_CHARS: [
                    {
                        HAP_REPR_AID: acc.aid,
                        HAP_REPR_IID: acc.iid_manager.get_iid(char),
                        HAP_REPR_VALUE: 0,
                    },
                    {HAP_REPR_AID: acc.aid},
                ]
            },
            ("1.2.3.4", 5),
            ASYNC_TIMEOUT,
        )

    assert setter.coro is None


async def test_public_set_characteristics_schedules_async_setters(
    driver: AccessoryDriver,
) -> None:
    """Called directly, the write is answered at once and the setter runs later."""
    driver.loop = asyncio.get_running_loop()
    acc, char, _ = _add_bridged_or_standalone(driver, ["pw", "wr"], False)
    setter = _RecordingSetter()
    char.setter_callback = setter
    iid = acc.iid_manager.get_iid(char)

    # Answered at once, optimistically: the setter runs in the job.
    assert (
        driver.set_characteristics(
            {
                HAP_REPR_CHARS: [
                    {
                        HAP_REPR_AID: acc.aid,
                        HAP_REPR_IID: iid,
                        HAP_REPR_VALUE: 0,
                        HAP_REPR_WRITE_RESPONSE: True,
                    }
                ]
            },
            WRITER,
        )
        is None
    )
    await asyncio.wait_for(setter.ran.wait(), ASYNC_TIMEOUT)


class _NotifyCheckingSetter:
    """An async setter that records how often subscribers were told when it ran."""

    def __init__(self, notify: MagicMock, fail: bool) -> None:
        self.notify = notify
        self.fail = fail
        self.notified_before: list[int] = []

    async def __call__(self, value: int) -> None:
        await asyncio.sleep(0)
        self.notified_before.append(self.notify.call_count)
        if self.fail:
            raise ValueError("setter failed")


@pytest.mark.parametrize(
    ("fail", "notified"),
    [
        pytest.param(False, True, id="success"),
        pytest.param(True, False, id="error"),
    ],
)
async def test_async_setter_notifies_once_it_succeeded(
    driver: AccessoryDriver, fail: bool, notified: bool
) -> None:
    """Subscribers learn a written value only after the async setter succeeded."""
    acc, char, _ = _add_bridged_or_standalone(driver, ["pr", "pw", "ev"], False)
    char.value = 5

    with patch.object(Characteristic, "notify") as notify:
        setter = _NotifyCheckingSetter(notify, fail)
        char.setter_callback = setter
        await _controller_write(driver, acc, char)

    assert setter.notified_before == [0]
    if notified:
        notify.assert_called_once_with(driver._connection_of(WRITER))
    else:
        notify.assert_not_called()


class _ValueSettingSetter:
    """An async setter that stores a value of its own and answers 1."""

    def __init__(self, char: Characteristic) -> None:
        self.char = char
        self.done = asyncio.Event()

    async def __call__(self, value: int) -> int:
        await asyncio.sleep(0)
        self.char.value = 7
        self.done.set()
        return 1


@pytest.mark.parametrize("own_value", [False, True], ids=["request", "own-value"])
async def test_private_async_write_does_not_notify(
    driver: AccessoryDriver, own_value: bool
) -> None:
    """A write response request through an async setter tells no subscriber."""
    acc, char, _ = _add_bridged_or_standalone(driver, ["pr", "pw", "ev", "wr"], False)
    char.value = 5
    setters = {False: _async_return_one, True: _ValueSettingSetter(char)}
    char.setter_callback = setters[own_value]

    with patch.object(Characteristic, "notify") as notify:
        await _controller_write(driver, acc, char, **{HAP_REPR_WRITE_RESPONSE: True})

    notify.assert_not_called()


def test_direct_client_update_notifies_at_once(driver: AccessoryDriver) -> None:
    """Without defer_notify, client_update_value notifies as before."""
    _, char, _ = _add_bridged_or_standalone(driver, ["pr", "pw", "ev"], False)
    char.value = 5
    char.setter_callback = _async_return_none
    connection = driver._connection_of(WRITER)

    with patch.object(Characteristic, "notify") as notify:
        coro = char.client_update_value(0, connection)

    coro.close()
    notify.assert_called_once_with(connection)


async def test_public_write_notifies_once_the_async_setter_ran(
    driver: AccessoryDriver,
) -> None:
    """Called directly, subscribers also learn the value after the setter ran."""
    driver.loop = asyncio.get_running_loop()
    acc, char, _ = _add_bridged_or_standalone(driver, ["pr", "pw", "ev"], False)
    char.value = 5
    setter = _RecordingSetter()
    char.setter_callback = setter
    notified = asyncio.Event()
    ran_when_notified: list[bool] = []

    def _record(*_: Any) -> None:
        ran_when_notified.append(setter.ran.is_set())
        notified.set()

    with patch.object(Characteristic, "notify", side_effect=_record) as notify:
        assert await _write(driver, acc, char) is None
        await asyncio.wait_for(notified.wait(), ASYNC_TIMEOUT)

    assert ran_when_notified == [True]
    notify.assert_called_once_with(driver._connection_of(WRITER))


async def test_public_write_logs_a_failing_async_setter(
    driver: AccessoryDriver,
) -> None:
    """Called directly, a failing async setter is logged with its name."""
    driver.loop = asyncio.get_running_loop()
    acc, char, _ = _add_bridged_or_standalone(driver, ["pr", "pw", "ev"], False)
    char.value = 5
    logged = asyncio.Event()
    char.setter_callback = _async_raise

    with (
        patch.object(Characteristic, "notify") as notify,
        patch.object(
            accessory_driver.logger,
            "error",
            side_effect=lambda *_args, **_kwargs: logged.set(),
        ) as log_error,
    ):
        assert driver.set_characteristics(_query(acc, char), WRITER) is None
        await asyncio.wait_for(logged.wait(), ASYNC_TIMEOUT)

    log_error.assert_called_once_with(
        "%s: Error while setting characteristic %s",
        WRITER,
        char.display_name,
        exc_info=ANY,
    )
    notify.assert_not_called()


@pytest.mark.parametrize(
    ("fast_setter", "notified"),
    [
        pytest.param(_async_return_none, True, id="success"),
        pytest.param(_async_raise, False, id="error"),
    ],
)
async def test_cancelled_write_notifies_setters_that_finished(
    driver: AccessoryDriver, fast_setter: Any, notified: bool
) -> None:
    """A setter done before the write is cancelled tells subscribers if it worked."""
    acc = Accessory(driver, "Test Accessory")
    service = Service(uuid1(), "Test Service")
    props = {PROP_FORMAT: HAP_FORMAT_INT, PROP_PERMISSIONS: ["pr", "pw", "ev"]}
    fast = Characteristic("Fast", uuid1(), props)
    fast.setter_callback = fast_setter
    slow = Characteristic("Slow", uuid1(), props)
    slow_setter = _SlowSetter()
    slow.setter_callback = slow_setter
    service.add_characteristic(fast, slow)
    acc.add_service(service)
    driver.add_accessory(acc)
    fast.value = slow.value = 5
    fast_iid = acc.iid_manager.get_iid(fast)
    slow_iid = acc.iid_manager.get_iid(slow)
    query = {
        HAP_REPR_CHARS: [
            {HAP_REPR_AID: acc.aid, HAP_REPR_IID: fast_iid, HAP_REPR_VALUE: 0},
            {HAP_REPR_AID: acc.aid, HAP_REPR_IID: slow_iid, HAP_REPR_VALUE: 0},
        ]
    }

    with patch.object(Characteristic, "notify") as notify:
        result = driver._set_characteristics_for_controller(
            query, WRITER, ASYNC_TIMEOUT
        )
        assert inspect.isawaitable(result)
        task = asyncio.ensure_future(result)
        await asyncio.wait_for(slow_setter.started.wait(), ASYNC_TIMEOUT)
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    if notified:
        notify.assert_called_once_with(driver._connection_of(WRITER))
    else:
        notify.assert_not_called()
    assert task.cancelled()


async def test_cancelled_write_logs_a_setter_that_failed_before(
    driver: AccessoryDriver,
) -> None:
    """A setter that failed before the write is cancelled is logged once."""
    acc = Accessory(driver, "Test Accessory")
    service = Service(uuid1(), "Test Service")
    props = {PROP_FORMAT: HAP_FORMAT_INT, PROP_PERMISSIONS: ["pw"]}
    failing = Characteristic("Failing", uuid1(), props)
    failing.setter_callback = _async_raise
    slow = Characteristic("Slow", uuid1(), props)
    slow_setter = _SlowSetter()
    slow.setter_callback = slow_setter
    service.add_characteristic(failing, slow)
    acc.add_service(service)
    driver.add_accessory(acc)
    failing_iid = acc.iid_manager.get_iid(failing)
    slow_iid = acc.iid_manager.get_iid(slow)
    query = {
        HAP_REPR_CHARS: [
            {HAP_REPR_AID: acc.aid, HAP_REPR_IID: failing_iid, HAP_REPR_VALUE: 0},
            {HAP_REPR_AID: acc.aid, HAP_REPR_IID: slow_iid, HAP_REPR_VALUE: 0},
        ]
    }
    result = driver._set_characteristics_for_controller(query, WRITER, ASYNC_TIMEOUT)
    assert inspect.isawaitable(result)
    task = asyncio.ensure_future(result)
    await asyncio.wait_for(slow_setter.started.wait(), ASYNC_TIMEOUT)
    await asyncio.sleep(0)

    with (
        patch.object(accessory_driver.logger, "error") as log_error,
        patch.object(accessory_driver.logger, "debug") as log_debug,
    ):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.wait_for(slow_setter.cancelled.wait(), ASYNC_TIMEOUT)

    log_error.assert_called_once_with(
        "%s: Error while setting characteristic %s",
        WRITER,
        "Failing",
        exc_info=ANY,
    )
    log_debug.assert_not_called()


async def test_public_private_write_with_own_value_does_not_notify(
    driver: AccessoryDriver,
) -> None:
    """Called directly, a write response request tells no subscriber either."""
    driver.loop = asyncio.get_running_loop()
    acc, char, _ = _add_bridged_or_standalone(driver, ["pr", "pw", "ev", "wr"], False)
    char.value = 5
    setter = _ValueSettingSetter(char)
    char.setter_callback = setter

    with patch.object(Characteristic, "notify") as notify:
        await _write(driver, acc, char, **{HAP_REPR_WRITE_RESPONSE: True})
        await asyncio.wait_for(setter.done.wait(), ASYNC_TIMEOUT)
        await asyncio.sleep(0)

    notify.assert_not_called()


class _StubbornSetter:
    """An async setter that ignores its cancellation and fails afterwards."""

    def __init__(self) -> None:
        self.started = asyncio.Event()

    async def __call__(self, value: int) -> None:
        self.started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            await asyncio.sleep(0)
            raise ValueError("failed after the cancellation") from None


async def _write_and_cancel(
    driver: AccessoryDriver, query: dict[str, Any], setter: _StubbornSetter
) -> None:
    """Start a controller write and cancel it once the setter runs."""
    result = driver._set_characteristics_for_controller(query, WRITER, ASYNC_TIMEOUT)
    assert inspect.isawaitable(result)
    task = asyncio.ensure_future(result)
    await asyncio.wait_for(setter.started.wait(), ASYNC_TIMEOUT)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def _write_until_timeout(
    driver: AccessoryDriver, query: dict[str, Any], setter: _StubbornSetter
) -> None:
    """Make a controller write whose setter outlives the timeout."""
    result = driver._set_characteristics_for_controller(query, WRITER, 0.05)
    assert inspect.isawaitable(result)
    await result


@pytest.mark.parametrize(
    "run", [_write_until_timeout, _write_and_cancel], ids=["timeout", "cancelled"]
)
async def test_setter_failing_after_its_cancellation_is_retrieved(
    driver: AccessoryDriver, run: Any
) -> None:
    """A setter that runs on after its cancellation has its error logged."""
    acc, char, _ = _add_bridged_or_standalone(driver, ["pw"], False)
    setter = _StubbornSetter()
    char.setter_callback = setter
    logged = asyncio.Event()
    query = {
        HAP_REPR_CHARS: [
            {
                HAP_REPR_AID: acc.aid,
                HAP_REPR_IID: acc.iid_manager.get_iid(char),
                HAP_REPR_VALUE: 0,
            }
        ]
    }

    with patch.object(
        accessory_driver.logger, "debug", side_effect=lambda *_, **__: logged.set()
    ) as log_debug:
        await run(driver, query, setter)
        await asyncio.wait_for(logged.wait(), ASYNC_TIMEOUT)

    assert log_debug.call_args.args == ("Setter failed after it was cancelled",)


@pytest.mark.parametrize("flag", [True, 1], ids=["true", "one"])
async def test_write_response_flag_is_truthy(
    driver: AccessoryDriver, flag: Any
) -> None:
    """Any truthy "r" asks for a write response, as before."""
    acc, char, _ = _add_bridged_or_standalone(driver, ["pw", "wr"], False)
    char.setter_callback = MagicMock(return_value=1)

    response = await _write(driver, acc, char, **{HAP_REPR_WRITE_RESPONSE: flag})

    assert response[HAP_REPR_CHARS][0][HAP_REPR_VALUE] == 1


async def test_setter_returning_a_task_is_not_awaited(
    driver: AccessoryDriver,
) -> None:
    """A sync setter that starts a task is answered without waiting for it."""
    acc, char, _ = _add_bridged_or_standalone(driver, ["pw"], False)
    task = asyncio.ensure_future(asyncio.sleep(10))
    char.setter_callback = MagicMock(return_value=task)

    result = await driver._set_characteristics_for_controller(
        _query(acc, char),
        ("1.2.3.4", 5),
        ASYNC_TIMEOUT,
    )

    assert result is None
    assert not task.done()
    task.cancel()


def _add_write_response_char(
    driver: AccessoryDriver, bridged: bool
) -> tuple[Accessory, Characteristic, str]:
    """Add a pr, pw and wr char that answers a write with 7."""
    acc, char, _ = _add_bridged_or_standalone(driver, ["pr", "pw", "wr"], bridged)
    char.getter_callback = None
    char.setter_callback = MagicMock(return_value=7)
    return acc, char, f"{acc.aid}.{acc.iid_manager.get_iid(char)}"


def _read(driver: AccessoryDriver, char_id: str, client_addr: Any) -> Any:
    """Return the value ``client_addr`` reads from ``char_id``."""
    (rep,) = driver.get_characteristics([char_id], client_addr)[HAP_REPR_CHARS]
    assert rep[HAP_REPR_STATUS] == HAP_SERVER_STATUS.SUCCESS
    return rep[HAP_REPR_VALUE]


@pytest.mark.parametrize("bridged", [False, True], ids=["standalone", "bridged"])
@pytest.mark.parametrize(
    ("reader", "expected"),
    [
        pytest.param(WRITER, 7, id="writer"),
        pytest.param(OTHER_CONTROLLER, 0, id="other-controller"),
        pytest.param(None, 0, id="no-client"),
    ],
)
async def test_write_response_readable_only_by_writer(
    driver: AccessoryDriver, bridged: bool, reader: Any, expected: int
) -> None:
    """Only the controller that wrote reads its write response back."""
    acc, char, char_id = _add_write_response_char(driver, bridged)

    await _write(
        driver, acc, char, **{HAP_REPR_VALUE: 5, HAP_REPR_WRITE_RESPONSE: True}
    )

    assert _read(driver, char_id, reader) == expected


async def test_write_responses_kept_per_controller(driver: AccessoryDriver) -> None:
    """Each controller reads its own last write response."""
    driver.loop = asyncio.get_running_loop()
    acc, char, char_id = _add_write_response_char(driver, False)
    char.setter_callback = MagicMock(side_effect=[7, 8])
    request = {
        HAP_REPR_CHARS: [
            {
                HAP_REPR_AID: acc.aid,
                HAP_REPR_IID: acc.iid_manager.get_iid(char),
                HAP_REPR_VALUE: 5,
                HAP_REPR_WRITE_RESPONSE: True,
            }
        ]
    }

    driver.set_characteristics(request, WRITER)
    await run_scheduled_jobs()
    driver.set_characteristics(request, OTHER_CONTROLLER)
    await run_scheduled_jobs()

    assert _read(driver, char_id, WRITER) == 7
    assert _read(driver, char_id, OTHER_CONTROLLER) == 8


@pytest.mark.parametrize("bridged", [False, True], ids=["standalone", "bridged"])
async def test_write_response_not_in_accessories(
    driver: AccessoryDriver, bridged: bool
) -> None:
    """The accessory database has the default value, not the write response."""
    acc, char, _ = _add_write_response_char(driver, bridged)

    await _write(
        driver, acc, char, **{HAP_REPR_VALUE: 5, HAP_REPR_WRITE_RESPONSE: True}
    )

    acc_rep = driver.get_accessories()[HAP_REPR_ACCS][-1]
    assert acc_rep[HAP_REPR_SERVICES][-1][HAP_REPR_CHARS][0][HAP_REPR_VALUE] == 0


async def test_write_response_dropped_on_disconnect(driver: AccessoryDriver) -> None:
    """A write response is not read back after the connection closed."""
    driver.loop = asyncio.get_running_loop()
    acc, char, char_id = _add_write_response_char(driver, False)
    await _write(
        driver, acc, char, **{HAP_REPR_VALUE: 5, HAP_REPR_WRITE_RESPONSE: True}
    )

    driver.connection_lost(WRITER)
    assert _read(driver, char_id, WRITER) == 0


async def test_plain_write_replaces_write_response(driver: AccessoryDriver) -> None:
    """A write without ``r`` drops the writer's former response."""
    acc, char, char_id = _add_write_response_char(driver, False)
    await _write(
        driver, acc, char, **{HAP_REPR_VALUE: 5, HAP_REPR_WRITE_RESPONSE: True}
    )

    await _write(driver, acc, char, **{HAP_REPR_VALUE: 9})

    assert _read(driver, char_id, WRITER) == 9
    assert _read(driver, char_id, OTHER_CONTROLLER) == 9


@pytest.mark.parametrize(
    ("setter_kwargs", "writer_reads"),
    [
        pytest.param({"return_value": 7}, 7, id="answered"),
        pytest.param({"side_effect": RuntimeError}, 3, id="raises"),
    ],
)
async def test_write_response_keeps_accessory_value(
    driver: AccessoryDriver, setter_kwargs: dict[str, Any], writer_reads: int
) -> None:
    """Other connections keep reading the value the accessory set."""
    acc, char, char_id = _add_write_response_char(driver, False)
    char.setter_callback = MagicMock(**setter_kwargs)
    char.set_value(3)

    await _write(
        driver, acc, char, **{HAP_REPR_VALUE: 5, HAP_REPR_WRITE_RESPONSE: True}
    )

    assert _read(driver, char_id, WRITER) == writer_reads
    assert _read(driver, char_id, OTHER_CONTROLLER) == 3


async def test_write_response_keeps_value_set_by_setter(
    driver: AccessoryDriver,
) -> None:
    """A value the setter sets on its own characteristic is kept."""
    acc, char, char_id = _add_write_response_char(driver, False)

    def _setter(value: int) -> int:
        char.set_value(42)
        return 7

    char.setter_callback = _setter

    await _write(
        driver, acc, char, **{HAP_REPR_VALUE: 5, HAP_REPR_WRITE_RESPONSE: True}
    )

    assert _read(driver, char_id, WRITER) == 7
    assert _read(driver, char_id, OTHER_CONTROLLER) == 42


@pytest.mark.parametrize(
    ("write_response", "notified"),
    [
        pytest.param(True, [], id="private"),
        pytest.param(False, [5], id="plain"),
    ],
)
async def test_private_write_not_notified(
    driver: AccessoryDriver, write_response: bool, notified: list[int]
) -> None:
    """Subscribers are not told the request of a write with ``r``."""
    acc, char, _ = _add_bridged_or_standalone(driver, ["pr", "pw", "ev", "wr"], False)
    char.getter_callback = None
    char.setter_callback = MagicMock(return_value=7)
    published = []
    with patch.object(
        acc, "publish", side_effect=lambda value, *_: published.append(value)
    ):
        await _write(
            driver,
            acc,
            char,
            **{HAP_REPR_VALUE: 5, HAP_REPR_WRITE_RESPONSE: write_response},
        )

    assert published == notified


@pytest.mark.parametrize("reader", [WRITER, OTHER_CONTROLLER], ids=["writer", "other"])
@pytest.mark.parametrize(
    "make_setter",
    [
        pytest.param(partial(MagicMock, side_effect=RuntimeError), id="raises"),
        pytest.param(partial(MagicMock, return_value=None), id="no-response"),
        pytest.param(lambda: None, id="no-setter"),
    ],
)
async def test_write_response_request_not_shared_without_response(
    driver: AccessoryDriver, reader: Any, make_setter: Any
) -> None:
    """The written request stays private when no response is kept."""
    acc, char, char_id = _add_write_response_char(driver, False)
    char.setter_callback = make_setter()

    await _write(
        driver, acc, char, **{HAP_REPR_VALUE: 5, HAP_REPR_WRITE_RESPONSE: True}
    )

    assert _read(driver, char_id, reader) == 0


@pytest.mark.parametrize(
    "second",
    [
        pytest.param(RuntimeError("boom"), id="raises"),
        pytest.param("not a number", id="invalid"),
        pytest.param(None, id="no-response"),
    ],
)
async def test_stale_write_response_dropped(
    driver: AccessoryDriver, second: Any
) -> None:
    """A later write that keeps no response drops the former one."""
    acc, char, char_id = _add_write_response_char(driver, False)
    char.setter_callback = MagicMock(side_effect=[7, second])
    query = {HAP_REPR_VALUE: 5, HAP_REPR_WRITE_RESPONSE: True}

    await _write(driver, acc, char, **query)
    await _write(driver, acc, char, **query)

    assert _read(driver, char_id, WRITER) == 0


async def test_write_response_without_client_not_kept(
    driver: AccessoryDriver,
) -> None:
    """A direct write without a client is read back without one."""
    driver.loop = asyncio.get_running_loop()
    acc, char, _ = _add_write_response_char(driver, False)
    request = {
        HAP_REPR_CHARS: [
            {
                HAP_REPR_AID: acc.aid,
                HAP_REPR_IID: acc.iid_manager.get_iid(char),
                HAP_REPR_VALUE: 5,
                HAP_REPR_WRITE_RESPONSE: True,
            }
        ]
    }

    no_client: Any = None
    # Answered at once, optimistically: the answer is read back instead.
    assert driver.set_characteristics(request, no_client) is None
    await run_scheduled_jobs()
    # The virtual connection of no client in particular pairs up the
    # direct write and a direct read, like any client address does.
    assert _read(driver, f"{acc.aid}.{acc.iid_manager.get_iid(char)}", None) == 7


@pytest.mark.parametrize("reader", [WRITER, OTHER_CONTROLLER], ids=["writer", "other"])
@pytest.mark.parametrize(
    "query",
    [
        pytest.param({}, id="not-requested"),
        pytest.param({HAP_REPR_WRITE_RESPONSE: False}, id="declined"),
    ],
)
async def test_written_value_readable_without_write_response(
    driver: AccessoryDriver, reader: Any, query: dict[str, Any]
) -> None:
    """Without a write response the written value is read by every controller."""
    acc, char, char_id = _add_write_response_char(driver, False)

    await _write(driver, acc, char, **{HAP_REPR_VALUE: 5, **query})

    assert _read(driver, char_id, reader) == 5


async def test_service_callbacks(driver: AccessoryDriver) -> None:
    bridge = Bridge(driver, "mybridge")
    acc = Accessory(driver, "TestAcc", aid=2)
    acc2 = UnavailableAccessory(driver, "TestAcc2", aid=3)

    service = Service(uuid1(), "Lightbulb")
    char_on = Characteristic("On", uuid1(), CHAR_PROPS)
    char_brightness = Characteristic("Brightness", uuid1(), CHAR_PROPS)

    service.add_characteristic(char_on)
    service.add_characteristic(char_brightness)

    mock_callback = MagicMock()
    service.setter_callback = mock_callback

    acc.add_service(service)
    bridge.add_accessory(acc)

    service2 = Service(uuid1(), "Lightbulb")
    char_on2 = Characteristic("On", uuid1(), CHAR_PROPS)
    char_brightness2 = Characteristic("Brightness", uuid1(), CHAR_PROPS)

    service2.add_characteristic(char_on2)
    service2.add_characteristic(char_brightness2)

    mock_callback2 = MagicMock()
    service2.setter_callback = mock_callback2

    acc2.add_service(service2)
    bridge.add_accessory(acc2)

    char_on_iid = char_on.to_HAP()[HAP_REPR_IID]
    char_brightness_iid = char_brightness.to_HAP()[HAP_REPR_IID]
    char_on2_iid = char_on2.to_HAP()[HAP_REPR_IID]
    char_brightness2_iid = char_brightness2.to_HAP()[HAP_REPR_IID]

    driver.add_accessory(bridge)

    available = patch.object(UnavailableAccessory, "available", True)
    available.start()
    response = await driver._set_characteristics_for_controller(
        {
            HAP_REPR_CHARS: [
                {
                    HAP_REPR_AID: acc.aid,
                    HAP_REPR_IID: char_on_iid,
                    HAP_REPR_VALUE: True,
                },
                {
                    HAP_REPR_AID: acc.aid,
                    HAP_REPR_IID: char_brightness_iid,
                    HAP_REPR_VALUE: 88,
                },
                {
                    HAP_REPR_AID: acc2.aid,
                    HAP_REPR_IID: char_on2_iid,
                    HAP_REPR_VALUE: True,
                },
                {
                    HAP_REPR_AID: acc2.aid,
                    HAP_REPR_IID: char_brightness2_iid,
                    HAP_REPR_VALUE: 12,
                },
            ]
        },
        "mock_addr",  # ty: ignore[invalid-argument-type]
        ASYNC_TIMEOUT,
    )
    available.stop()
    assert response is None

    mock_callback2.assert_called_with({"On": True, "Brightness": 12})
    mock_callback.assert_called_with({"On": True, "Brightness": 88})

    get_chars = await driver._get_characteristics_for_controller(
        [f"{acc.aid}.{char_on_iid}", f"{acc2.aid}.{char_on2_iid}"],
        "mock_addr",  # ty: ignore[invalid-argument-type]
        ASYNC_TIMEOUT,
    )
    assert get_chars == {
        "characteristics": [
            {"aid": acc.aid, "iid": char_on_iid, "status": 0, "value": True},
            {"aid": acc2.aid, "iid": char_on2_iid, "status": -70402},
        ]
    }

    def _fail_func() -> NoReturn:
        raise ValueError

    char_brightness.getter_callback = _fail_func
    get_chars = await driver._get_characteristics_for_controller(
        [
            f"{acc.aid}.{char_on_iid}",
            f"{acc2.aid}.{char_on2_iid}",
            f"{acc2.aid}.{char_brightness_iid}",
            f"{acc.aid}.{char_brightness2_iid}",
        ],
        "mock_addr",  # ty: ignore[invalid-argument-type]
        ASYNC_TIMEOUT,
    )
    assert get_chars == {
        "characteristics": [
            {"aid": acc.aid, "iid": char_on_iid, "status": 0, "value": True},
            {"aid": acc2.aid, "iid": char_on2_iid, "status": -70402},
            {"aid": acc2.aid, "iid": char_brightness2_iid, "status": -70402},
            {"aid": acc.aid, "iid": char_brightness_iid, "status": -70402},
        ]
    }


async def test_service_callbacks_partial_failure(driver: AccessoryDriver) -> None:
    bridge = Bridge(driver, "mybridge")
    acc = Accessory(driver, "TestAcc", aid=2)
    acc2 = Accessory(driver, "TestAcc2", aid=3)

    service = Service(uuid1(), "Lightbulb")
    char_on = Characteristic("On", uuid1(), CHAR_PROPS)
    char_brightness = Characteristic("Brightness", uuid1(), CHAR_PROPS)

    service.add_characteristic(char_on)
    service.add_characteristic(char_brightness)

    def fail_callback(*_: Any) -> NoReturn:
        raise ValueError

    service.setter_callback = fail_callback

    acc.add_service(service)
    bridge.add_accessory(acc)

    service2 = Service(uuid1(), "Lightbulb")
    char_on2 = Characteristic("On", uuid1(), CHAR_PROPS)
    char_brightness2 = Characteristic("Brightness", uuid1(), CHAR_PROPS)

    service2.add_characteristic(char_on2)
    service2.add_characteristic(char_brightness2)

    mock_callback2 = MagicMock()
    service2.setter_callback = mock_callback2

    acc2.add_service(service2)
    bridge.add_accessory(acc2)

    char_on_iid = char_on.to_HAP()[HAP_REPR_IID]
    char_brightness_iid = char_brightness.to_HAP()[HAP_REPR_IID]
    char_on2_iid = char_on2.to_HAP()[HAP_REPR_IID]
    char_brightness2_iid = char_brightness2.to_HAP()[HAP_REPR_IID]

    driver.add_accessory(bridge)

    response = await driver._set_characteristics_for_controller(
        {
            HAP_REPR_CHARS: [
                {
                    HAP_REPR_AID: acc.aid,
                    HAP_REPR_IID: char_on_iid,
                    HAP_REPR_VALUE: True,
                },
                {
                    HAP_REPR_AID: acc.aid,
                    HAP_REPR_IID: char_brightness_iid,
                    HAP_REPR_VALUE: 88,
                },
                {
                    HAP_REPR_AID: acc2.aid,
                    HAP_REPR_IID: char_on2_iid,
                    HAP_REPR_VALUE: True,
                },
                {
                    HAP_REPR_AID: acc2.aid,
                    HAP_REPR_IID: char_brightness2_iid,
                    HAP_REPR_VALUE: 12,
                },
            ]
        },
        "mock_addr",  # ty: ignore[invalid-argument-type]
        ASYNC_TIMEOUT,
    )

    mock_callback2.assert_called_with({"On": True, "Brightness": 12})
    assert response == {
        HAP_REPR_CHARS: [
            {
                HAP_REPR_AID: acc.aid,
                HAP_REPR_IID: char_on_iid,
                HAP_REPR_STATUS: HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE,
            },
            {
                HAP_REPR_AID: acc.aid,
                HAP_REPR_IID: char_brightness_iid,
                HAP_REPR_STATUS: HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE,
            },
            {
                HAP_REPR_AID: acc2.aid,
                HAP_REPR_IID: char_on2_iid,
                HAP_REPR_STATUS: 0,
            },
            {
                HAP_REPR_AID: acc2.aid,
                HAP_REPR_IID: char_brightness2_iid,
                HAP_REPR_STATUS: 0,
            },
        ]
    }


async def test_mixing_service_char_callbacks_partial_failure(
    driver: AccessoryDriver,
) -> None:
    bridge = Bridge(driver, "mybridge")
    acc = Accessory(driver, "TestAcc", aid=2)
    acc2 = Accessory(driver, "TestAcc2", aid=3)

    service = Service(uuid1(), "Lightbulb")
    char_on = Characteristic("On", uuid1(), CHAR_PROPS)
    char_brightness = Characteristic("Brightness", uuid1(), CHAR_PROPS)

    service.add_characteristic(char_on)
    service.add_characteristic(char_brightness)

    def fail_callback(*_: Any) -> NoReturn:
        raise ValueError

    service.setter_callback = fail_callback

    acc.add_service(service)
    bridge.add_accessory(acc)

    service2 = Service(uuid1(), "Lightbulb")
    char_on2 = Characteristic("On", uuid1(), CHAR_PROPS)
    char_brightness2 = Characteristic("Brightness", uuid1(), CHAR_PROPS)

    service2.add_characteristic(char_on2)
    service2.add_characteristic(char_brightness2)

    char_on2.setter_callback = fail_callback

    acc2.add_service(service2)
    bridge.add_accessory(acc2)

    char_on_iid = char_on.to_HAP()[HAP_REPR_IID]
    char_brightness_iid = char_brightness.to_HAP()[HAP_REPR_IID]
    char_on2_iid = char_on2.to_HAP()[HAP_REPR_IID]
    char_brightness2_iid = char_brightness2.to_HAP()[HAP_REPR_IID]

    driver.add_accessory(bridge)

    response = await driver._set_characteristics_for_controller(
        {
            HAP_REPR_CHARS: [
                {
                    HAP_REPR_AID: acc.aid,
                    HAP_REPR_IID: char_on_iid,
                    HAP_REPR_VALUE: True,
                },
                {
                    HAP_REPR_AID: acc.aid,
                    HAP_REPR_IID: char_brightness_iid,
                    HAP_REPR_VALUE: 88,
                },
                {
                    HAP_REPR_AID: acc2.aid,
                    HAP_REPR_IID: char_on2_iid,
                    HAP_REPR_VALUE: True,
                },
                {
                    HAP_REPR_AID: acc2.aid,
                    HAP_REPR_IID: char_brightness2_iid,
                    HAP_REPR_VALUE: 12,
                },
            ]
        },
        "mock_addr",  # ty: ignore[invalid-argument-type]
        ASYNC_TIMEOUT,
    )

    assert response == {
        HAP_REPR_CHARS: [
            {
                HAP_REPR_AID: acc.aid,
                HAP_REPR_IID: char_on_iid,
                HAP_REPR_STATUS: HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE,
            },
            {
                HAP_REPR_AID: acc.aid,
                HAP_REPR_IID: char_brightness_iid,
                HAP_REPR_STATUS: HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE,
            },
            {
                HAP_REPR_AID: acc2.aid,
                HAP_REPR_IID: char_on2_iid,
                HAP_REPR_STATUS: HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE,
            },
            {
                HAP_REPR_AID: acc2.aid,
                HAP_REPR_IID: char_brightness2_iid,
                HAP_REPR_STATUS: 0,
            },
        ]
    }


def test_start_from_sync(async_zeroconf: Any) -> None:
    """Start from sync, on the loop and executor the driver makes itself.

    Not the shared test loop: stopping shuts the executor down, which would
    leave that loop unable to run later tests' executor jobs.
    """
    with (
        patch("pyhap.accessory_driver.HAPServer.async_stop", new_callable=MagicMock),
        patch("pyhap.accessory_driver.HAPServer.async_start", new_callable=AsyncMock),
        patch("pyhap.accessory_driver.AccessoryDriver.persist"),
    ):
        driver = AccessoryDriver()

        class Acc(Accessory):
            @Accessory.run_at_interval(0)
            async def run(self) -> None:
                await driver.async_stop()

            def setup_message(self) -> None:
                pass

        acc = Acc(driver, "TestAcc")
        driver.add_accessory(acc)
        driver.start()

    assert driver.loop.is_closed()


async def test_accessory_level_callbacks(driver: AccessoryDriver) -> None:
    bridge = Bridge(driver, "mybridge")
    acc = Accessory(driver, "TestAcc", aid=2)
    acc2 = Accessory(driver, "TestAcc2", aid=3)

    service = Service(uuid1(), "Lightbulb")
    char_on = Characteristic("On", uuid1(), CHAR_PROPS)
    char_brightness = Characteristic("Brightness", uuid1(), CHAR_PROPS)

    service.add_characteristic(char_on)
    service.add_characteristic(char_brightness)

    switch_service = Service(uuid1(), "Switch")
    char_switch_on = Characteristic("On", uuid1(), CHAR_PROPS)
    switch_service.add_characteristic(char_switch_on)

    mock_callback = MagicMock()
    acc.setter_callback = mock_callback

    acc.add_service(service)
    acc.add_service(switch_service)
    bridge.add_accessory(acc)

    service2 = Service(uuid1(), "Lightbulb")
    char_on2 = Characteristic("On", uuid1(), CHAR_PROPS)
    char_brightness2 = Characteristic("Brightness", uuid1(), CHAR_PROPS)

    service2.add_characteristic(char_on2)
    service2.add_characteristic(char_brightness2)

    mock_callback2 = MagicMock()
    acc2.setter_callback = mock_callback2

    acc2.add_service(service2)
    bridge.add_accessory(acc2)

    char_switch_on_iid = char_switch_on.to_HAP()[HAP_REPR_IID]
    char_on_iid = char_on.to_HAP()[HAP_REPR_IID]
    char_brightness_iid = char_brightness.to_HAP()[HAP_REPR_IID]
    char_on2_iid = char_on2.to_HAP()[HAP_REPR_IID]
    char_brightness2_iid = char_brightness2.to_HAP()[HAP_REPR_IID]

    driver.add_accessory(bridge)

    response = await driver._set_characteristics_for_controller(
        {
            HAP_REPR_CHARS: [
                {
                    HAP_REPR_AID: acc.aid,
                    HAP_REPR_IID: char_on_iid,
                    HAP_REPR_VALUE: True,
                },
                {
                    HAP_REPR_AID: acc.aid,
                    HAP_REPR_IID: char_switch_on_iid,
                    HAP_REPR_VALUE: True,
                },
                {
                    HAP_REPR_AID: acc.aid,
                    HAP_REPR_IID: char_brightness_iid,
                    HAP_REPR_VALUE: 88,
                },
                {
                    HAP_REPR_AID: acc2.aid,
                    HAP_REPR_IID: char_on2_iid,
                    HAP_REPR_VALUE: True,
                },
                {
                    HAP_REPR_AID: acc2.aid,
                    HAP_REPR_IID: char_brightness2_iid,
                    HAP_REPR_VALUE: 12,
                },
            ]
        },
        "mock_addr",  # ty: ignore[invalid-argument-type]
        ASYNC_TIMEOUT,
    )
    assert response is None

    mock_callback.assert_called_with(
        {
            service: {char_on: True, char_brightness: 88},
            switch_service: {char_switch_on: True},
        }
    )
    mock_callback2.assert_called_with(
        {service2: {char_on2: True, char_brightness2: 12}}
    )


async def test_accessory_level_callbacks_with_a_failure(
    driver: AccessoryDriver,
) -> None:
    bridge = Bridge(driver, "mybridge")
    acc = Accessory(driver, "TestAcc", aid=2)
    acc2 = Accessory(driver, "TestAcc2", aid=3)

    service = Service(uuid1(), "Lightbulb")
    char_on = Characteristic("On", uuid1(), CHAR_PROPS)
    char_brightness = Characteristic("Brightness", uuid1(), CHAR_PROPS)

    service.add_characteristic(char_on)
    service.add_characteristic(char_brightness)

    switch_service = Service(uuid1(), "Switch")
    char_switch_on = Characteristic("On", uuid1(), CHAR_PROPS)
    switch_service.add_characteristic(char_switch_on)

    mock_callback = MagicMock()
    acc.setter_callback = mock_callback

    acc.add_service(service)
    acc.add_service(switch_service)
    bridge.add_accessory(acc)

    service2 = Service(uuid1(), "Lightbulb")
    char_on2 = Characteristic("On", uuid1(), CHAR_PROPS)
    char_brightness2 = Characteristic("Brightness", uuid1(), CHAR_PROPS)

    service2.add_characteristic(char_on2)
    service2.add_characteristic(char_brightness2)

    mock_callback2 = MagicMock(side_effect=OSError)
    acc2.setter_callback = mock_callback2

    acc2.add_service(service2)
    bridge.add_accessory(acc2)

    char_switch_on_iid = char_switch_on.to_HAP()[HAP_REPR_IID]
    char_on_iid = char_on.to_HAP()[HAP_REPR_IID]
    char_brightness_iid = char_brightness.to_HAP()[HAP_REPR_IID]
    char_on2_iid = char_on2.to_HAP()[HAP_REPR_IID]
    char_brightness2_iid = char_brightness2.to_HAP()[HAP_REPR_IID]

    driver.add_accessory(bridge)

    response = await driver._set_characteristics_for_controller(
        {
            HAP_REPR_CHARS: [
                {
                    HAP_REPR_AID: acc.aid,
                    HAP_REPR_IID: char_on_iid,
                    HAP_REPR_VALUE: True,
                },
                {
                    HAP_REPR_AID: acc.aid,
                    HAP_REPR_IID: char_switch_on_iid,
                    HAP_REPR_VALUE: True,
                },
                {
                    HAP_REPR_AID: acc.aid,
                    HAP_REPR_IID: char_brightness_iid,
                    HAP_REPR_VALUE: 88,
                },
                {
                    HAP_REPR_AID: acc2.aid,
                    HAP_REPR_IID: char_on2_iid,
                    HAP_REPR_VALUE: True,
                },
                {
                    HAP_REPR_AID: acc2.aid,
                    HAP_REPR_IID: char_brightness2_iid,
                    HAP_REPR_VALUE: 12,
                },
            ]
        },
        "mock_addr",  # ty: ignore[invalid-argument-type]
        ASYNC_TIMEOUT,
    )

    mock_callback.assert_called_with(
        {
            service: {char_on: True, char_brightness: 88},
            switch_service: {char_switch_on: True},
        }
    )
    mock_callback2.assert_called_with(
        {service2: {char_on2: True, char_brightness2: 12}}
    )

    assert response == {
        HAP_REPR_CHARS: [
            {
                HAP_REPR_AID: acc.aid,
                HAP_REPR_IID: char_on_iid,
                HAP_REPR_STATUS: HAP_SERVER_STATUS.SUCCESS,
            },
            {
                HAP_REPR_AID: acc.aid,
                HAP_REPR_IID: char_switch_on_iid,
                HAP_REPR_STATUS: HAP_SERVER_STATUS.SUCCESS,
            },
            {
                HAP_REPR_AID: acc.aid,
                HAP_REPR_IID: char_brightness_iid,
                HAP_REPR_STATUS: HAP_SERVER_STATUS.SUCCESS,
            },
            {
                HAP_REPR_AID: acc2.aid,
                HAP_REPR_IID: char_on2_iid,
                HAP_REPR_STATUS: HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE,
            },
            {
                HAP_REPR_AID: acc2.aid,
                HAP_REPR_IID: char_brightness2_iid,
                HAP_REPR_STATUS: HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE,
            },
        ]
    }


@pytest.mark.timeout(30)
async def test_start_stop_sync_acc(async_zeroconf: Any) -> None:
    with (
        patch("pyhap.accessory_driver.HAPServer.async_stop", new_callable=MagicMock),
        patch("pyhap.accessory_driver.HAPServer.async_start", new_callable=AsyncMock),
        patch("pyhap.accessory_driver.AccessoryDriver.persist"),
        patch("pyhap.accessory_driver.AccessoryDriver.load"),
    ):
        driver = AccessoryDriver(loop=asyncio.get_event_loop())
        run_event = asyncio.Event()

        class Acc(Accessory):
            @Accessory.run_at_interval(0)
            def run(self) -> None:
                run_event.set()

            def setup_message(self) -> None:
                pass

        acc = Acc(driver, "TestAcc")
        driver.add_accessory(acc)
        driver.start_service()
        await run_event.wait()
        assert driver.state.config_version == 2
        assert not driver.loop.is_closed()
        await driver.async_stop()
        assert not driver.loop.is_closed()


@pytest.mark.timeout(30)
async def test_start_stop_async_acc(async_zeroconf: Any) -> None:
    """Verify run_at_interval closes the driver."""
    with (
        patch("pyhap.accessory_driver.HAPServer.async_stop", new_callable=MagicMock),
        patch("pyhap.accessory_driver.HAPServer.async_start", new_callable=AsyncMock),
        patch("pyhap.accessory_driver.AccessoryDriver.persist"),
        patch("pyhap.accessory_driver.AccessoryDriver.load"),
    ):
        driver = AccessoryDriver(
            loop=asyncio.get_event_loop(), interface_choice=InterfaceChoice.Default
        )
        run_event = asyncio.Event()

        class Acc(Accessory):
            @Accessory.run_at_interval(0)
            async def run(self) -> None:
                run_event.set()

            def setup_message(self) -> None:
                pass

        acc = Acc(driver, "TestAcc")
        driver.add_accessory(acc)
        driver.start_service()
        await asyncio.sleep(0)
        await run_event.wait()
        assert driver.state.config_version == 2
        assert not driver.loop.is_closed()
        await driver.async_stop()
        assert not driver.loop.is_closed()

        run_event.clear()
        driver.start_service()
        await asyncio.sleep(0)
        await run_event.wait()
        assert driver.state.config_version == 2
        await driver.async_stop()
        assert not driver.loop.is_closed()
        acc.add_preload_service("GarageDoorOpener")

        # Adding a new service should increment the config version
        run_event.clear()
        driver.start_service()
        await asyncio.sleep(0)
        await run_event.wait()
        assert driver.state.config_version == 3
        await driver.async_stop()
        assert not driver.loop.is_closed()

        # But only once
        run_event.clear()
        driver.start_service()
        await asyncio.sleep(0)
        await run_event.wait()
        assert driver.state.config_version == 3
        await driver.async_stop()
        assert not driver.loop.is_closed()


async def test_start_from_async_stop_from_executor(async_zeroconf: Any) -> None:
    with (
        patch("pyhap.accessory_driver.HAPServer.async_stop", new_callable=MagicMock),
        patch("pyhap.accessory_driver.HAPServer.async_start", new_callable=AsyncMock),
        patch("pyhap.accessory_driver.AccessoryDriver.persist"),
        patch("pyhap.accessory_driver.AccessoryDriver.load"),
    ):
        driver = AccessoryDriver(loop=asyncio.get_event_loop())
        run_event = asyncio.Event()

        class Acc(Accessory):
            @Accessory.run_at_interval(0)
            def run(self) -> None:
                run_event.set()

            def setup_message(self) -> None:
                pass

        acc = Acc(driver, "TestAcc")
        driver.add_accessory(acc)
        driver.start_service()
        await run_event.wait()
        assert not driver.loop.is_closed()
        await driver.loop.run_in_executor(None, driver.stop)
        assert driver.aio_stop_event is not None
        await driver.aio_stop_event.wait()


def test_start_without_accessory(driver: AccessoryDriver) -> None:
    """Verify we throw ValueError if there is no accessory."""
    with pytest.raises(ValueError):
        driver.start_service()


def test_send_events(driver: AccessoryDriver) -> None:
    """Test we can send events."""
    driver.aio_stop_event = MagicMock(is_set=MagicMock(return_value=False))

    class LoopMock:
        runcount = 0

        def is_closed(self) -> bool:
            self.runcount += 1
            if self.runcount > 1:
                return True
            return False

    class HapServerMock:
        pushed_events = set()

        def push_event(
            self, bytedata: bytes, client_addr: Any, immediate: bool
        ) -> bool:
            self.pushed_events.add((bytedata, client_addr))
            if client_addr == "client2":
                return False
            return True

        def get_pushed_events(self) -> set[Any]:
            return self.pushed_events

    # Inject a fake server to capture pushed events; it is
    # intentionally not a HAPServer subclass.
    driver.http_server = HapServerMock()  # ty: ignore[invalid-assignment]
    driver.loop = LoopMock()
    driver.topics = {  # ty: ignore[invalid-assignment]
        "mocktopic": {"client1", "client2", "client3"}
    }
    driver.async_send_event("mocktopic", "bytedata", "client1", True)  # ty: ignore[invalid-argument-type]

    # Only client2 and client3 get the event when client1 sent it
    # Read back through the injected fake above, not the typed attribute.
    pushed = driver.http_server.get_pushed_events()  # ty: ignore[missing-attribute]
    assert pushed == {
        ("bytedata", "client2"),
        ("bytedata", "client3"),
    }


def test_async_subscribe_client_topic(driver: AccessoryDriver) -> None:
    """Test subscribe and unsubscribe."""
    connection = driver._connection_of(("1.2.3.4", 5))
    topic = "any"
    assert driver.topics == {}
    driver.async_subscribe_client_topic(connection, topic, True)
    assert driver.topics == {topic: {connection}}
    driver.async_subscribe_client_topic(connection, topic, False)
    assert driver.topics == {}
    driver.async_subscribe_client_topic(connection, "invalid", False)
    assert driver.topics == {}


def test_mdns_service_info(driver: AccessoryDriver) -> None:
    """Test accessory mdns advert."""
    acc = Accessory(driver, "[@@@Test@@@] Accessory")
    driver.add_accessory(acc)
    addr = "172.0.0.1"
    mac = "00:00:00:00:00:00"
    pin = b"123-45-678"
    port = 11111
    state = State(address=addr, mac=mac, pincode=pin, port=port)
    state.setup_id = "abc"
    mdns_info = AccessoryMDNSServiceInfo(acc, state)
    assert mdns_info.type == "_hap._tcp.local."
    assert mdns_info.name == "Test Accessory 000000._hap._tcp.local."
    assert mdns_info.server == "Test-Accessory-000000.local."
    assert mdns_info.port == port
    assert mdns_info.addresses == [b"\xac\x00\x00\x01"]
    assert mdns_info.decoded_properties == {
        "md": "Test Accessory",
        "pv": "1.1",
        "id": "00:00:00:00:00:00",
        "c#": "1",
        "s#": "1",
        "ff": "0",
        "ci": "1",
        "sf": "1",
        "sh": "+KjpzQ==",
    }


def test_mdns_service_info_with_specified_server(driver: AccessoryDriver) -> None:
    """Test accessory mdns advert when the server is specified."""
    acc = Accessory(driver, "Test Accessory")
    driver.add_accessory(acc)
    addr = "172.0.0.1"
    mac = "00:00:00:00:00:00"
    pin = b"123-45-678"
    port = 11111
    state = State(address=addr, mac=mac, pincode=pin, port=port)
    state.setup_id = "abc"
    mdns_info = AccessoryMDNSServiceInfo(acc, state, "hap1.local.")
    assert mdns_info.type == "_hap._tcp.local."
    assert mdns_info.name == "Test Accessory 000000._hap._tcp.local."
    assert mdns_info.server == "hap1.local."
    assert mdns_info.port == port
    assert mdns_info.addresses == [b"\xac\x00\x00\x01"]
    assert mdns_info.decoded_properties == {
        "md": "Test Accessory",
        "pv": "1.1",
        "id": "00:00:00:00:00:00",
        "c#": "1",
        "s#": "1",
        "ff": "0",
        "ci": "1",
        "sf": "1",
        "sh": "+KjpzQ==",
    }


@pytest.mark.parametrize(
    "accessory_name, mdns_name, mdns_server",
    [
        (
            "--h a p p y--",
            "h a p p y AbcDEF._hap._tcp.local.",
            "h-a-p-p-y-AbcDEF.local.",
        ),
        (
            "--H A P P Y--",
            "H A P P Y AbcDEF._hap._tcp.local.",
            "H-A-P-P-Y-AbcDEF.local.",
        ),
        (
            "- - H---A---P---P---Y - -",
            "H---A---P---P---Y AbcDEF._hap._tcp.local.",
            "H-A-P-P-Y-AbcDEF.local.",
        ),
    ],
)
def test_mdns_name_sanity(
    driver: AccessoryDriver,
    accessory_name: str,
    mdns_name: str,
    mdns_server: str,
) -> None:
    """Test mdns name sanity."""
    acc = Accessory(driver, accessory_name)
    driver.add_accessory(acc)
    addr = "172.0.0.1"
    mac = "00:00:00:Ab:cD:EF"
    pin = b"123-45-678"
    port = 11111
    state = State(address=addr, mac=mac, pincode=pin, port=port)
    state.setup_id = "abc"
    mdns_info = AccessoryMDNSServiceInfo(acc, state)
    assert mdns_info.type == "_hap._tcp.local."
    assert mdns_info.name == mdns_name
    assert mdns_info.server == mdns_server


async def test_stop_with_finished_write_still_tracked(
    async_zeroconf: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stop returns when a write is done but its done callback has not run."""
    with (
        patch("pyhap.accessory_driver.HAPServer.async_stop", new_callable=MagicMock),
        patch("pyhap.accessory_driver.HAPServer.async_start", new_callable=AsyncMock),
        patch("pyhap.accessory_driver.AccessoryDriver.persist"),
    ):
        driver = AccessoryDriver(loop=asyncio.get_running_loop())
        driver.add_accessory(Accessory(driver, "TestAcc"))
        await driver.async_start()

        write: Any = driver.loop.create_future()
        write.add_done_callback(driver._persist_tasks.discard)

        async def finish_write(target: Any, *args: Any) -> None:
            driver._persist_tasks.add(write)
            write.set_result(None)

        # Awaited without a task, so async_stop goes on before the callback runs.
        monkeypatch.setattr(driver, "async_add_job", finish_write)

        real_gather = asyncio.gather
        calls = 0

        def gather(*args: Any, **kwargs: Any) -> Any:
            nonlocal calls
            calls += 1
            # A stop that never yields cannot be timed out from the loop.
            assert calls < 10, "async_stop blocks the event loop"
            return real_gather(*args, **kwargs)

        monkeypatch.setattr(asyncio, "gather", gather)
        await driver.async_stop()

    assert not driver._persist_tasks


async def test_start_service_and_update_config(async_zeroconf: Any) -> None:
    """Test starting service and updating the config."""
    with (
        patch("pyhap.accessory_driver.HAPServer.async_stop", new_callable=MagicMock),
        patch("pyhap.accessory_driver.HAPServer.async_start", new_callable=AsyncMock),
        patch("pyhap.accessory_driver.AccessoryDriver.persist"),
        patch("pyhap.accessory_driver.AccessoryDriver.load"),
    ):
        driver = AccessoryDriver(loop=asyncio.get_event_loop())
        acc = Accessory(driver, "TestAcc")
        driver.add_accessory(acc)
        await driver.async_start()

        assert driver.state.config_version == 2
        driver.config_changed()
        assert driver.state.config_version == 3
        driver.state.config_version = 65535
        driver.config_changed()
        assert driver.state.config_version == 1
        for _ in range(3):
            await asyncio.sleep(0)
        await driver.async_stop()
        await asyncio.sleep(0)
        assert not driver.loop.is_closed()
        assert driver.aio_stop_event.is_set()


async def test_start_without_advertising() -> None:
    """Test starting and stopping with mDNS advertising disabled.

    No zeroconf instance should be created and none of the
    advertisement methods should be called.
    """
    with (
        patch("pyhap.accessory_driver.HAPServer.async_stop", new_callable=MagicMock),
        patch("pyhap.accessory_driver.HAPServer.async_start", new_callable=AsyncMock),
        patch("pyhap.accessory_driver.AccessoryDriver.persist"),
        patch("pyhap.accessory_driver.AccessoryDriver.load"),
        patch("pyhap.accessory_driver.AsyncZeroconf") as mock_async_zeroconf,
    ):
        driver = AccessoryDriver(loop=asyncio.get_event_loop(), advertise=False)
        acc = Accessory(driver, "TestAcc")
        driver.add_accessory(acc)
        await driver.async_start()

        assert driver.advertiser is None
        assert driver.mdns_service_info is None
        assert not mock_async_zeroconf.called

        # Pairing changes must not crash when advertising is disabled.
        driver.async_update_advertisement()

        for _ in range(3):
            await asyncio.sleep(0)
        await driver.async_stop()
        await asyncio.sleep(0)
        assert not driver.loop.is_closed()
        assert driver.aio_stop_event is not None
        assert driver.aio_stop_event.is_set()


def test_call_add_job_with_none(driver: AccessoryDriver) -> None:
    """Test calling add job with none."""
    with pytest.raises(ValueError):
        driver.add_job(None)


async def test_call_async_add_job_with_coroutine(driver: AccessoryDriver) -> None:
    """Test calling async_add_job with a coroutine."""
    with (
        patch("pyhap.accessory_driver.HAPServer"),
        patch("pyhap.accessory_driver.AccessoryDriver.persist"),
        patch("pyhap.accessory_driver.AccessoryDriver.load"),
    ):
        driver = AccessoryDriver(loop=asyncio.get_event_loop())
        called = False

        async def coro_test() -> None:
            nonlocal called
            called = True

        await driver.async_add_job(coro_test)
        assert called is True

        called = False
        await driver.async_add_job(coro_test())
        assert called is True


async def test_call_async_add_job_with_callback(
    driver: AccessoryDriver, async_zeroconf: Any
) -> None:
    """Test calling async_add_job with a coroutine."""
    with (
        patch("pyhap.accessory_driver.HAPServer"),
        patch("pyhap.accessory_driver.AccessoryDriver.persist"),
        patch("pyhap.accessory_driver.AccessoryDriver.load"),
    ):
        driver = AccessoryDriver(loop=asyncio.get_event_loop())
        called = False

        @util.callback
        def callback_test() -> None:
            nonlocal called
            called = True

        driver.async_add_job(callback_test)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert called is True


async def test_bridge_with_multiple_async_run_at_interval_accessories(
    async_zeroconf: Any,
) -> None:
    with (
        patch("pyhap.accessory_driver.HAPServer.async_stop", new_callable=MagicMock),
        patch("pyhap.accessory_driver.HAPServer.async_start", new_callable=AsyncMock),
        patch("pyhap.accessory_driver.AccessoryDriver.persist"),
        patch("pyhap.accessory_driver.AccessoryDriver.load"),
    ):
        driver = AccessoryDriver(loop=asyncio.get_event_loop())
        bridge = Bridge(driver, "mybridge")
        acc = AsyncIntervalAccessory(driver, "TestAcc", aid=2)
        acc2 = AsyncIntervalAccessory(driver, "TestAcc2", aid=3)
        acc3 = AsyncIntervalAccessory(driver, "TestAcc3", aid=4)
        bridge.add_accessory(acc)
        bridge.add_accessory(acc2)
        bridge.add_accessory(acc3)
        driver.add_accessory(bridge)
        driver.start_service()
        await asyncio.sleep(0.5)
        assert not driver.loop.is_closed()
        await driver.async_stop()

    assert acc.counter > 2
    assert acc2.counter > 2
    assert acc3.counter > 2


async def test_bridge_with_multiple_sync_run_at_interval_accessories(
    async_zeroconf: Any,
) -> None:
    with (
        patch("pyhap.accessory_driver.HAPServer.async_stop", new_callable=MagicMock),
        patch("pyhap.accessory_driver.HAPServer.async_start", new_callable=AsyncMock),
        patch("pyhap.accessory_driver.AccessoryDriver.persist"),
        patch("pyhap.accessory_driver.AccessoryDriver.load"),
    ):
        driver = AccessoryDriver(loop=asyncio.get_event_loop())
        bridge = Bridge(driver, "mybridge")
        acc = SyncIntervalAccessory(driver, "TestAcc", aid=2)
        acc2 = SyncIntervalAccessory(driver, "TestAcc2", aid=3)
        acc3 = SyncIntervalAccessory(driver, "TestAcc3", aid=4)
        bridge.add_accessory(acc)
        bridge.add_accessory(acc2)
        bridge.add_accessory(acc3)
        driver.add_accessory(bridge)
        driver.start_service()
        await asyncio.sleep(0.5)
        assert not driver.loop.is_closed()
        await driver.async_stop()

    assert acc.counter > 2
    assert acc2.counter > 2
    assert acc3.counter > 2


def test_hash_ignores_values(driver: AccessoryDriver) -> None:
    """The hash should change when the config changes but not for a value change."""
    bridge = Bridge(driver, "mybridge")
    acc = Accessory(driver, "TestAcc", aid=2)
    acc2 = UnavailableAccessory(driver, "TestAcc2", aid=3)

    service = Service(uuid1(), "Lightbulb")
    char_on = Characteristic("On", uuid1(), CHAR_PROPS)
    char_brightness = Characteristic("Brightness", uuid1(), CHAR_PROPS)

    service.add_characteristic(char_on)
    service.add_characteristic(char_brightness)

    switch_service = Service(uuid1(), "Switch")
    char_switch_on = Characteristic("On", uuid1(), CHAR_PROPS)
    switch_service.add_characteristic(char_switch_on)

    mock_callback = MagicMock()
    acc.setter_callback = mock_callback

    acc.add_service(service)
    acc.add_service(switch_service)
    bridge.add_accessory(acc)

    service2 = Service(uuid1(), "Lightbulb")
    char_on2 = Characteristic("On", uuid1(), CHAR_PROPS)
    char_brightness2 = Characteristic("Brightness", uuid1(), CHAR_PROPS)

    service2.add_characteristic(char_on2)
    service2.add_characteristic(char_brightness2)

    mock_callback2 = MagicMock(side_effect=OSError)
    acc2.setter_callback = mock_callback2

    bridge.add_accessory(acc2)

    driver.add_accessory(bridge)

    original_hash = driver.accessories_hash

    char_on.set_value(False)
    char_on2.set_value(False)
    char_brightness.set_value(88)
    char_switch_on.set_value(True)

    assert driver.accessories_hash == original_hash

    acc2.add_service(service2)
    new_hash = driver.accessories_hash
    assert new_hash != original_hash

    char_brightness2.set_value(43)

    assert driver.accessories_hash == new_hash


def test_hash_ignores_accessory_order(driver: AccessoryDriver) -> None:
    """The hash should not change when the accessories are added in another order."""

    def hash_of(order: tuple[int, ...]) -> str:
        bridge = Bridge(driver, "mybridge")
        accessories = {
            2: Accessory(driver, "TestAcc", aid=2),
            3: Accessory(driver, "TestAcc2", aid=3),
            4: Accessory(driver, "TestAcc3", aid=4),
        }
        for aid in order:
            bridge.add_accessory(accessories[aid])
        driver.accessory = bridge
        return driver.accessories_hash

    assert hash_of((2, 3, 4)) == hash_of((4, 2, 3)) == hash_of((3, 4, 2))


def _hap_connection(
    driver: AccessoryDriver, client: Any, shared_key: bytes | None = None
) -> HAPServerProtocol:
    """Register a HAP connection from ``client``, encrypted with ``shared_key``."""
    transport = MagicMock()
    transport.get_extra_info.return_value = client
    connection = HAPServerProtocol(MagicMock(), driver.http_server.connections, driver)
    connection.connection_made(transport)
    # As set by pair-verify.
    connection._shared_key = shared_key
    return connection


@pytest.mark.parametrize(
    "client", [("10.0.0.9", 5000), ("fe80::1", 5000, 0, 2)], ids=["ipv4", "ipv6"]
)
def test_derive_session_key(driver: AccessoryDriver, client: Any) -> None:
    """Test keys are derived only from the session key of an encrypted connection."""
    driver.add_accessory(Accessory(driver, "TestAcc"))
    salt, info = b"salt", b"info"
    unknown = HAPConnectionHandle(client, 4096)
    assert driver.derive_session_key(unknown, salt, info) is None

    connection = _hap_connection(driver, client)
    handle = connection.connection_handle
    assert handle is not None
    assert driver.derive_session_key(handle, salt, info) is None

    shared_key = os.urandom(32)
    connection._shared_key = shared_key
    key = driver.derive_session_key(handle, salt, info)
    assert key == hap_hkdf(shared_key, salt, info)
    assert key != shared_key
    # A connection that reuses the address of another never matches it.
    reused = HAPConnectionHandle(client, 8192)
    assert driver.derive_session_key(reused, salt, info) is None

    connection.close()
    assert driver.derive_session_key(handle, salt, info) is None


def test_derive_session_key_without_client_addr(driver: AccessoryDriver) -> None:
    """Test a write without a sender address never matches a connection."""
    driver.add_accessory(Accessory(driver, "TestAcc"))
    _hap_connection(driver, None, os.urandom(32))
    assert driver.derive_session_key(None, b"salt", b"info") is None
    assert (
        driver.derive_session_key(driver._connection_of(None), b"salt", b"info") is None
    )


def test_pairing_rate_limit_lockout_and_reset(driver: AccessoryDriver) -> None:
    """Verify the pair-setup lockout engages, expires and resets on success."""
    with patch("pyhap.accessory_driver.time.monotonic", return_value=100.0) as mock_now:
        assert not driver.pairing_locked_out

        # One below the threshold: no lockout yet.
        for _ in range(MAX_FAILED_PAIRING_ATTEMPTS - 1):
            driver.register_failed_pairing_attempt()
        assert not driver.pairing_locked_out

        # The threshold failure engages the lockout.
        driver.register_failed_pairing_attempt()
        assert driver.pairing_locked_out

        # The lockout expires after the cooldown.
        mock_now.return_value = 100.0 + PAIRING_LOCKOUT_SECONDS
        assert not driver.pairing_locked_out

        # A successful pairing resets the counter mid-streak.
        for _ in range(MAX_FAILED_PAIRING_ATTEMPTS - 1):
            driver.register_failed_pairing_attempt()
        driver.pair(str(uuid1()).encode(), b"public-key", HAP_PERMISSIONS.ADMIN)
        assert driver._failed_pairing_attempts == 0
        assert driver._pairing_lockout_until == 0.0
        driver.register_failed_pairing_attempt()
        assert not driver.pairing_locked_out


def test_prepare_bounds_prepared_writes(driver: AccessoryDriver) -> None:
    """Verify the TTL is capped and pending writes per client are bounded."""
    client_addr = ("1.2.3.4", 5)
    connection = driver._connection_of(client_addr)

    # An absurd TTL is clamped to the maximum.
    driver.prepare({HAP_REPR_TTL: 10_000_000_000, HAP_REPR_PID: 1}, client_addr)
    assert (
        driver.prepared_writes[connection][1] - time.monotonic()
        <= MAX_PREPARED_WRITE_TTL_SECONDS
    )

    # Registering more unique pids than the cap evicts the soonest-to-expire
    # entry instead of growing the dict without bound.
    for pid in range(MAX_PREPARED_WRITES_PER_CLIENT + 5):
        driver.prepare({HAP_REPR_TTL: 10_000, HAP_REPR_PID: pid}, client_addr)

    pending = driver.prepared_writes[connection]
    assert len(pending) == MAX_PREPARED_WRITES_PER_CLIENT
    # The earliest-registered pids were evicted, the latest kept.
    assert 0 not in pending
    assert MAX_PREPARED_WRITES_PER_CLIENT + 4 in pending


def _add_read_back_char(driver: AccessoryDriver) -> tuple[Accessory, Characteristic]:
    """Add a pr and pw char that answers a write with 7 to read back."""
    acc, char, _ = _add_bridged_or_standalone(driver, ["pr", "pw"], False)
    char.getter_callback = None
    char.setter_callback = MagicMock(return_value=7)
    char.read_back_response = True
    return acc, char


@pytest.mark.parametrize(
    ("reader", "expected"),
    [
        pytest.param(WRITER, 7, id="writer"),
        pytest.param(OTHER_CONTROLLER, 0, id="other-controller"),
    ],
)
async def test_read_back_response_only_for_writer(
    driver: AccessoryDriver, reader: Any, expected: int
) -> None:
    """Only the writing controller reads back what the setter answered."""
    acc, char = _add_read_back_char(driver)

    assert await _write(driver, acc, char, **{HAP_REPR_VALUE: 5}) is None

    assert _read(driver, f"{acc.aid}.{acc.iid_manager.get_iid(char)}", reader) == (
        expected
    )
    acc_rep = driver.get_accessories()[HAP_REPR_ACCS][-1]
    assert acc_rep[HAP_REPR_SERVICES][-1][HAP_REPR_CHARS][0][HAP_REPR_VALUE] == 0


async def test_read_back_prefers_the_returned_answer(driver: AccessoryDriver) -> None:
    """The answer a setter returns wins over a value it sets itself."""
    acc, char = _add_read_back_char(driver)

    def _setter(value: int) -> int:
        char.set_value(42)
        return 7

    char.setter_callback = _setter

    assert await _write(driver, acc, char, **{HAP_REPR_VALUE: 5}) is None

    char_id = f"{acc.aid}.{acc.iid_manager.get_iid(char)}"
    assert _read(driver, char_id, WRITER) == 7
    assert _read(driver, char_id, OTHER_CONTROLLER) == 0


@pytest.mark.parametrize(
    ("reader", "expected"),
    [
        pytest.param(WRITER, 42, id="writer"),
        pytest.param(OTHER_CONTROLLER, 0, id="other-controller"),
    ],
)
async def test_read_back_value_set_by_setter_only_for_writer(
    driver: AccessoryDriver, reader: Any, expected: int
) -> None:
    """A value the setter sets itself on a read back char stays with the writer."""
    acc, char = _add_read_back_char(driver)

    def _setter(value: int) -> None:
        char.set_value(42)

    char.setter_callback = _setter

    assert await _write(driver, acc, char, **{HAP_REPR_VALUE: 5}) is None

    assert _read(driver, f"{acc.aid}.{acc.iid_manager.get_iid(char)}", reader) == (
        expected
    )
    acc_rep = driver.get_accessories()[HAP_REPR_ACCS][-1]
    assert acc_rep[HAP_REPR_SERVICES][-1][HAP_REPR_CHARS][0][HAP_REPR_VALUE] == 0


async def test_async_read_back_response(driver: AccessoryDriver) -> None:
    """A coroutine setter's answer is read back, not sent as a write response."""
    acc, char = _add_read_back_char(driver)
    char.setter_callback = _async_return_one

    assert await _controller_write(driver, acc, char, **{HAP_REPR_VALUE: 5}) is None

    char_id = f"{acc.aid}.{acc.iid_manager.get_iid(char)}"
    assert _read(driver, char_id, WRITER) == 1
    assert _read(driver, char_id, OTHER_CONTROLLER) == 0


@pytest.mark.parametrize(
    ("value", "setter"),
    [
        pytest.param("notanint", MagicMock(return_value=None), id="invalid-value"),
        pytest.param(5, MagicMock(return_value=None), id="setter-does-nothing"),
    ],
)
async def test_read_back_without_answer_keeps_nothing_for_writer(
    driver: AccessoryDriver, value: Any, setter: MagicMock
) -> None:
    """Neither the former value nor the request is kept as the writer's answer."""
    acc, char = _add_read_back_char(driver)
    char.setter_callback = setter

    await _write(driver, acc, char, **{HAP_REPR_VALUE: value})
    char.set_value(3)

    assert _read(driver, f"{acc.aid}.{acc.iid_manager.get_iid(char)}", WRITER) == 3


CLIENT = ("1.2.3.4", 5)


async def test_connection_lost_without_accessory(driver: AccessoryDriver) -> None:
    """Test a closed connection before an accessory was added is cleaned up."""
    driver.loop = asyncio.get_running_loop()
    assert driver.accessory is None
    connection = driver._connection_of(CLIENT)
    driver.prepared_writes[connection] = {1: 0.0}
    driver._write_responses[connection] = {}

    driver.connection_lost(CLIENT)
    await asyncio.sleep(0)

    assert connection not in driver.prepared_writes
    assert connection not in driver._write_responses


def test_connection_lost_tells_the_accessory(driver: AccessoryDriver) -> None:
    """Test the accessory hears about a closed connection."""
    acc = Accessory(driver, "TestAcc")
    driver.add_accessory(acc)
    with patch.object(acc, "client_disconnected") as disconnected:
        driver.connection_lost(CLIENT)
    disconnected.assert_called_once_with(CLIENT)


def test_connection_lost_logs_accessory_errors(
    driver: AccessoryDriver, caplog: pytest.LogCaptureFixture
) -> None:
    """Test a failing accessory does not break the connection cleanup."""
    acc = Accessory(driver, "TestAcc")
    driver.add_accessory(acc)
    connection = driver._connection_of(CLIENT)
    driver.prepared_writes[connection] = {}
    with patch.object(acc, "client_disconnected", side_effect=RuntimeError):
        driver.connection_lost(CLIENT)
    assert connection not in driver.prepared_writes
    assert "TestAcc failed to handle a closed connection" in caplog.text


def test_bridge_tells_each_accessory(
    driver: AccessoryDriver, caplog: pytest.LogCaptureFixture
) -> None:
    """Test a bridge passes a closed connection on, despite failing accessories."""
    bridge = Bridge(driver, "TestBridge")
    first = Accessory(driver, "First")
    second = Accessory(driver, "Second")
    bridge.add_accessory(first)
    bridge.add_accessory(second)
    driver.add_accessory(bridge)
    with (
        patch.object(first, "client_disconnected", side_effect=RuntimeError),
        patch.object(second, "client_disconnected") as disconnected,
    ):
        driver.connection_lost(CLIENT)
    disconnected.assert_called_once_with(CLIENT)
    assert "First failed to handle a closed connection" in caplog.text
