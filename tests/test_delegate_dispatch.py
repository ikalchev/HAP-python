"""Tests for the delegate dispatch of the driver."""

import asyncio
from collections.abc import Mapping
import inspect
import math
import time
from typing import Any
from unittest.mock import MagicMock, patch
from uuid import UUID, uuid1, uuid4

import pytest

from pyhap import accessory_driver as accessory_driver_module
from pyhap.accessory import STANDALONE_AID, Accessory, Bridge
from pyhap.accessory_driver import AccessoryDriver, _start_delegate_call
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
    HAP_PERMISSION_WRITE_RESPONSE,
    HAP_REPR_ACCS,
    HAP_REPR_AID,
    HAP_REPR_CHARS,
    HAP_REPR_IID,
    HAP_REPR_SERVICES,
    HAP_REPR_STATUS,
    HAP_REPR_VALUE,
    HAP_REPR_WRITE_RESPONSE,
    HAP_SERVER_STATUS,
)
from pyhap.context import CharReadContext, CharWriteContext, ServiceWriteContext
from pyhap.delegates import CharacteristicDelegate, ServiceDelegate
from pyhap.errors import HapStatusError
from pyhap.service import Service
from tests.conftest import connection_of

WRITER = ("1.2.3.4", 5)
OTHER_CONTROLLER = ("5.6.7.8", 9)
ASYNC_TIMEOUT = 1.0
CHAR_PROPS = {
    PROP_FORMAT: HAP_FORMAT_INT,
    PROP_PERMISSIONS: [
        HAP_PERMISSION_READ,
        HAP_PERMISSION_WRITE,
        HAP_PERMISSION_NOTIFY,
    ],
}
NO_VALUE = object()


def _add_service_with_chars(
    driver: AccessoryDriver, count: int = 1, permissions: list[str] | None = None
) -> tuple[Accessory, Service, list[Characteristic]]:
    """Add an accessory with one service of ``count`` int characteristics."""
    acc = Accessory(driver, "Test Accessory", aid=STANDALONE_AID)
    service = Service(uuid1(), "Test Service")
    chars = []
    for index in range(count):
        char = Characteristic(
            f"Value{index}",
            uuid1(),
            {
                PROP_FORMAT: HAP_FORMAT_INT,
                PROP_PERMISSIONS: list(permissions or CHAR_PROPS[PROP_PERMISSIONS]),
            },
        )
        service.add_characteristic(char)
        chars.append(char)
    acc.add_service(service)
    driver.add_accessory(acc)
    return acc, service, chars


async def _run_scheduled_jobs(rounds: int = 8) -> None:
    """Let jobs scheduled by the driver and their tasks run."""
    for _ in range(rounds):
        await asyncio.sleep(0)


async def _write_chars(
    driver: AccessoryDriver,
    acc: Accessory,
    char_values: list[tuple[Characteristic, Any]],
    client: Any = WRITER,
    timeout: float = ASYNC_TIMEOUT,
    client_uuid: UUID | None = None,
    connection: HAPConnectionHandle | None = None,
    write_response: bool = False,
    ev: bool | None = None,
) -> dict[str, Any] | None:
    """Write ``char_values`` like a controller and wait for the dispatch."""
    queries = []
    for char, value in char_values:
        entry: dict[str, Any] = {
            HAP_REPR_AID: acc.aid,
            HAP_REPR_IID: acc.iid_manager.get_iid(char),
        }
        if value is not NO_VALUE:
            entry[HAP_REPR_VALUE] = value
        if write_response:
            entry[HAP_REPR_WRITE_RESPONSE] = True
        if ev is not None:
            entry[HAP_PERMISSION_NOTIFY] = ev
        queries.append(entry)
    result = driver._set_characteristics_for_controller(
        {HAP_REPR_CHARS: queries},
        client,
        timeout,
        client_uuid=client_uuid,
        connection=connection,
    )
    if inspect.isawaitable(result):
        result = await result
    return result


def _status_of(
    result: dict[str, Any] | None, acc: Accessory, char: Characteristic
) -> int:
    """The status one characteristic was answered with."""
    assert result is not None
    aid = acc.aid
    assert aid is not None
    iid = acc.iid_manager.get_iid(char)
    for entry in result[HAP_REPR_CHARS]:
        if entry[HAP_REPR_AID] == aid and entry[HAP_REPR_IID] == iid:
            status: int = entry[HAP_REPR_STATUS]
            return status
    raise AssertionError(f"No result for {char}")


async def _read_chars(
    driver: AccessoryDriver,
    acc: Accessory,
    chars: list[Characteristic],
    client: Any = WRITER,
    timeout: float = ASYNC_TIMEOUT,
    client_uuid: UUID | None = None,
    connection: HAPConnectionHandle | None = None,
) -> dict[str, Any]:
    """Read ``chars`` like a controller and wait for the dispatch."""
    result = driver._get_characteristics_for_controller(
        [f"{acc.aid}.{acc.iid_manager.get_iid(char)}" for char in chars],
        client,
        timeout,
        client_uuid=client_uuid,
        connection=connection,
    )
    if inspect.isawaitable(result):
        result = await result
    return result


def _read_of(
    result: dict[str, Any], acc: Accessory, char: Characteristic
) -> dict[str, Any]:
    """The rep one characteristic was answered with."""
    aid = acc.aid
    assert aid is not None
    iid = acc.iid_manager.get_iid(char)
    for entry in result[HAP_REPR_CHARS]:
        if entry[HAP_REPR_AID] == aid and entry[HAP_REPR_IID] == iid:
            return entry
    raise AssertionError(f"No result for {char}")


def _accessories_rep_of(
    response: dict[str, Any], acc: Accessory, char: Characteristic
) -> dict[str, Any]:
    """The accessories rep of one characteristic."""
    aid = acc.aid
    assert aid is not None
    iid = acc.iid_manager.get_iid(char)
    for acc_rep in response[HAP_REPR_ACCS]:
        if acc_rep[HAP_REPR_AID] != aid:
            continue
        for service_rep in acc_rep[HAP_REPR_SERVICES]:
            for rep in service_rep[HAP_REPR_CHARS]:
                if rep[HAP_REPR_IID] == iid:
                    return rep
    raise AssertionError(f"No rep for {char}")


class _CharDelegate(CharacteristicDelegate):
    """A characteristic delegate that records its calls."""

    def __init__(
        self, answer: Any = None, release: asyncio.Event | None = None
    ) -> None:
        self.calls: list[tuple[Any, CharWriteContext]] = []
        self.answer = answer
        self.release = release

    async def on_set(self, value: Any, context: CharWriteContext) -> Any:
        self.calls.append((value, context))
        if isinstance(self.answer, Exception):
            raise self.answer
        if self.release is not None:
            await self.release.wait()
        return self.answer


class _GetDelegate(CharacteristicDelegate):
    """A characteristic delegate that records its reads."""

    def __init__(
        self, answer: Any = None, release: asyncio.Event | None = None
    ) -> None:
        self.calls: list[CharReadContext] = []
        self.answer = answer
        self.release = release

    async def on_get(self, context: CharReadContext) -> Any:
        self.calls.append(context)
        if isinstance(self.answer, Exception):
            raise self.answer
        if self.release is not None:
            await self.release.wait()
        return self.answer


class _SubDelegate(CharacteristicDelegate):
    """A delegate that records its (un)subscription calls."""

    def __init__(self, answer: Any = None) -> None:
        self.subscribes: list[CharReadContext] = []
        self.unsubscribes: list[CharReadContext] = []
        self.answer = answer

    async def on_subscribe(self, context: CharReadContext) -> None:
        self.subscribes.append(context)
        if isinstance(self.answer, Exception):
            raise self.answer

    async def on_unsubscribe(self, context: CharReadContext) -> None:
        self.unsubscribes.append(context)
        if isinstance(self.answer, Exception):
            raise self.answer


class _GateDelegate(ServiceDelegate):
    """A service gate that records its calls."""

    def __init__(
        self, answer: Any = None, release: asyncio.Event | None = None
    ) -> None:
        self.calls: list[tuple[Mapping[Characteristic, Any], ServiceWriteContext]] = []
        self.answer = answer
        self.release = release

    async def on_set(
        self, values: Mapping[Characteristic, Any], context: ServiceWriteContext
    ) -> None:
        self.calls.append((values, context))
        if isinstance(self.answer, Exception):
            raise self.answer
        if self.release is not None:
            await self.release.wait()


class _OrderedChar(_CharDelegate):
    """A char delegate that notes when it ran."""

    def __init__(self, order: list[str], name: str) -> None:
        super().__init__()
        self.order = order
        self.name = name

    async def on_set(self, value: Any, context: CharWriteContext) -> Any:
        self.order.append(self.name)
        return await super().on_set(value, context)


async def test_on_set_receives_value_and_context(driver: AccessoryDriver) -> None:
    """A controller's write runs the char's on_set with a full context."""
    acc, _, (char,) = _add_service_with_chars(driver)
    handle = HAPConnectionHandle(WRITER, 1)
    delegate = _CharDelegate()
    char.delegate = delegate

    with patch.object(Characteristic, "notify") as notify:
        result = await _write_chars(driver, acc, [(char, 7)], connection=handle)

    ((value, context),) = delegate.calls
    assert value == 7
    assert context.characteristic is char
    assert context.client_addr == WRITER
    assert context.client_uuid is None
    assert context.connection is handle
    assert context.is_admin is False
    assert context.deadline > 0
    assert char.value == 7
    notify.assert_called_once_with(handle)
    # Every write succeeded without a value to answer: no response body.
    assert result is None


async def test_on_set_write_response(driver: AccessoryDriver) -> None:
    """An on_set's return value is the write response of a wr char."""
    acc, _, (char,) = _add_service_with_chars(
        driver,
        permissions=[
            HAP_PERMISSION_READ,
            HAP_PERMISSION_WRITE,
            HAP_PERMISSION_WRITE_RESPONSE,
        ],
    )
    char.delegate = _CharDelegate(answer=7)

    result = await _write_chars(driver, acc, [(char, 5)], write_response=True)
    assert result is not None
    (entry,) = result[HAP_REPR_CHARS]
    assert entry[HAP_REPR_VALUE] == 7


async def test_on_set_read_back_answer(driver: AccessoryDriver) -> None:
    """What on_set answers to a read back char is read back by the writer."""
    acc, _, (char,) = _add_service_with_chars(
        driver,
        permissions=[HAP_PERMISSION_READ, HAP_PERMISSION_WRITE, HAP_PERMISSION_NOTIFY],
    )
    char.read_back_response = True
    char.delegate = _CharDelegate(answer=7)
    char_id = f"{STANDALONE_AID}.{acc.iid_manager.get_iid(char)}"

    with patch.object(Characteristic, "notify") as notify:
        result = await _write_chars(driver, acc, [(char, 5)])

    assert result is None
    (writer_rep,) = driver.get_characteristics([char_id], WRITER)[HAP_REPR_CHARS]
    (other_rep,) = driver.get_characteristics([char_id], OTHER_CONTROLLER)[
        HAP_REPR_CHARS
    ]
    assert writer_rep[HAP_REPR_VALUE] == 7
    assert other_rep[HAP_REPR_VALUE] == 0
    assert char.value == 0
    # The read back answer replaced the value; nothing to tell subscribers.
    notify.assert_not_called()


async def test_on_set_hap_status_refused(driver: AccessoryDriver) -> None:
    """A refused write answers its status, restores and notifies nobody."""
    acc, _, (char,) = _add_service_with_chars(driver)
    char.delegate = _CharDelegate(
        answer=HapStatusError(HAP_SERVER_STATUS.RESOURCE_BUSY)
    )

    with patch.object(Characteristic, "notify") as notify:
        result = await _write_chars(driver, acc, [(char, 7)])

    assert _status_of(result, acc, char) == HAP_SERVER_STATUS.RESOURCE_BUSY
    assert char.value == 0
    notify.assert_not_called()


async def test_on_set_failure_answers_70402(driver: AccessoryDriver) -> None:
    """Any other exception of on_set answers -70402, restores, notifies nobody."""
    acc, _, (char,) = _add_service_with_chars(driver)
    char.delegate = _CharDelegate(answer=RuntimeError("no"))

    with patch.object(Characteristic, "notify") as notify:
        result = await _write_chars(driver, acc, [(char, 7)])

    assert (
        _status_of(result, acc, char) == HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE
    )
    assert char.value == 0
    notify.assert_not_called()


async def test_on_set_raising_at_call_time_answers_70402(
    driver: AccessoryDriver,
) -> None:
    """A sync on_set that raises when called fails its write, not the request."""

    class _SyncRaise(CharacteristicDelegate):
        def on_set(self, value: Any, context: CharWriteContext) -> Any:
            raise RuntimeError("no")

    acc, _, (char,) = _add_service_with_chars(driver)
    char.delegate = _SyncRaise()

    with patch.object(Characteristic, "notify") as notify:
        result = await _write_chars(driver, acc, [(char, 7)])

    assert (
        _status_of(result, acc, char) == HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE
    )
    assert char.value == 0
    notify.assert_not_called()


async def test_on_set_timeout_answers_70408(driver: AccessoryDriver) -> None:
    """An on_set that misses the deadline answers -70408 and restores."""
    acc, _, (char,) = _add_service_with_chars(driver)
    char.delegate = _CharDelegate(release=asyncio.Event())

    with patch.object(Characteristic, "notify") as notify:
        result = await _write_chars(driver, acc, [(char, 7)], timeout=0.01)

    assert _status_of(result, acc, char) == HAP_SERVER_STATUS.OPERATION_TIMED_OUT
    assert char.value == 0
    notify.assert_not_called()


async def test_invalid_value_answers_70402_without_on_set(
    driver: AccessoryDriver,
) -> None:
    """A value that does not fit the char answers -70402 and runs no on_set."""
    acc, _, (char,) = _add_service_with_chars(driver)
    delegate = _CharDelegate()
    char.delegate = delegate

    result = await _write_chars(driver, acc, [(char, "not an int")])

    assert (
        _status_of(result, acc, char) == HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE
    )
    assert delegate.calls == []
    assert char.value == 0


async def test_null_write_answers_invalid_and_runs_no_on_set(
    driver: AccessoryDriver,
) -> None:
    """A null write answers invalid and runs no on_set, like the legacy path."""
    acc, _, (char,) = _add_service_with_chars(driver)
    delegate = _CharDelegate()
    char.delegate = delegate

    result = await _write_chars(driver, acc, [(char, None)])

    assert _status_of(result, acc, char) == HAP_SERVER_STATUS.INVALID_VALUE_IN_REQUEST
    assert delegate.calls == []
    assert char.value == 0


async def test_gate_veto_restores_and_skips_on_set(driver: AccessoryDriver) -> None:
    """A gate's refusal restores every write of its service, notifies nobody."""
    acc, service, (char_a, char_b) = _add_service_with_chars(driver, count=2)
    gate = _GateDelegate(answer=HapStatusError(HAP_SERVER_STATUS.RESOURCE_BUSY))
    service.delegate = gate
    delegates = [_CharDelegate(), _CharDelegate()]
    char_a.delegate = delegates[0]
    char_b.delegate = delegates[1]

    with patch.object(Characteristic, "notify") as notify:
        result = await _write_chars(driver, acc, [(char_a, 1), (char_b, 2)])

    ((values, context),) = gate.calls
    assert values == {char_a: 1, char_b: 2}
    assert context.service is service
    assert context.is_admin is False
    assert context.client_addr == WRITER
    assert _status_of(result, acc, char_a) == HAP_SERVER_STATUS.RESOURCE_BUSY
    assert _status_of(result, acc, char_b) == HAP_SERVER_STATUS.RESOURCE_BUSY
    assert char_a.value == 0
    assert char_b.value == 0
    assert delegates[0].calls == []
    assert delegates[1].calls == []
    notify.assert_not_called()


async def test_gate_timeout_answers_70408(driver: AccessoryDriver) -> None:
    """A gate that misses the deadline refuses its writes with -70408."""
    acc, service, (char,) = _add_service_with_chars(driver)
    service.delegate = _GateDelegate(release=asyncio.Event())
    delegate = _CharDelegate()
    char.delegate = delegate

    result = await _write_chars(driver, acc, [(char, 7)], timeout=0.01)

    assert _status_of(result, acc, char) == HAP_SERVER_STATUS.OPERATION_TIMED_OUT
    assert delegate.calls == []
    assert char.value == 0


async def test_gate_failure_answers_70402(driver: AccessoryDriver) -> None:
    """Any other gate exception refuses its writes with -70402."""
    acc, service, (char,) = _add_service_with_chars(driver)
    service.delegate = _GateDelegate(answer=RuntimeError("no"))
    delegate = _CharDelegate()
    char.delegate = delegate

    result = await _write_chars(driver, acc, [(char, 7)])

    assert (
        _status_of(result, acc, char) == HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE
    )
    assert delegate.calls == []
    assert char.value == 0


async def test_gate_raising_at_call_time_refuses_70402(
    driver: AccessoryDriver,
) -> None:
    """A sync gate on_set raising at call time refuses the writes, not the request."""

    class _SyncRaiseGate(ServiceDelegate):
        def on_set(self, values: Any, context: Any) -> Any:
            raise RuntimeError("no")

    acc, service, (char,) = _add_service_with_chars(driver)
    service.delegate = _SyncRaiseGate()
    delegate = _CharDelegate()
    char.delegate = delegate

    with patch.object(Characteristic, "notify") as notify:
        result = await _write_chars(driver, acc, [(char, 7)])

    assert (
        _status_of(result, acc, char) == HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE
    )
    assert delegate.calls == []
    assert char.value == 0
    notify.assert_not_called()


async def test_gate_passes_then_writes_apply(driver: AccessoryDriver) -> None:
    """An accepting gate lets the writes of its service apply and notify."""
    acc, service, (char,) = _add_service_with_chars(driver)
    order: list[str] = []

    class _OrderedGate(_GateDelegate):
        async def on_set(
            self, values: Mapping[Characteristic, Any], context: ServiceWriteContext
        ) -> None:
            order.append("gate")
            await super().on_set(values, context)

    service.delegate = _OrderedGate()
    char.delegate = _OrderedChar(order, "on_set")

    with patch.object(Characteristic, "notify") as notify:
        result = await _write_chars(driver, acc, [(char, 7)])

    assert result is None
    assert order == ["gate", "on_set"]
    assert char.value == 7
    notify.assert_called_once_with(driver._connection_of(WRITER))


async def test_gate_covers_legacy_chars_of_its_service(driver: AccessoryDriver) -> None:
    """A gated service's legacy callback chars are applied after the gate."""
    acc, service, (delegate_char, legacy_char) = _add_service_with_chars(
        driver, count=2
    )
    order: list[str] = []

    class _OrderedGate(_GateDelegate):
        async def on_set(
            self, values: Mapping[Characteristic, Any], context: ServiceWriteContext
        ) -> None:
            order.append("gate")
            await super().on_set(values, context)

    setter = MagicMock(side_effect=lambda value: order.append("setter"))
    legacy_char.setter_callback = setter
    gate = _OrderedGate()
    service.delegate = gate
    delegate_char.delegate = _OrderedChar(order, "on_set")

    result = await _write_chars(driver, acc, [(delegate_char, 1), (legacy_char, 2)])

    assert result is None
    ((values, _),) = gate.calls
    assert values == {delegate_char: 1, legacy_char: 2}
    assert order[0] == "gate"
    assert "gate" not in order[1:]
    setter.assert_called_once_with(2)
    assert delegate_char.value == 1
    assert legacy_char.value == 2


async def test_gate_veto_skips_legacy_setter(driver: AccessoryDriver) -> None:
    """A gate's refusal never applies the legacy chars of its service."""
    acc, service, (_, legacy_char) = _add_service_with_chars(driver, count=2)
    setter = MagicMock()
    legacy_char.setter_callback = setter
    service.delegate = _GateDelegate(
        answer=HapStatusError(HAP_SERVER_STATUS.RESOURCE_BUSY)
    )

    result = await _write_chars(driver, acc, [(legacy_char, 7)])

    assert _status_of(result, acc, legacy_char) == HAP_SERVER_STATUS.RESOURCE_BUSY
    setter.assert_not_called()
    assert legacy_char.value == 0


async def test_gate_veto_only_its_service(driver: AccessoryDriver) -> None:
    """A gate's refusal does not touch the writes of other services."""
    acc, gated_service, (gated_char,) = _add_service_with_chars(driver)
    plain_service = Service(uuid1(), "Plain Service")
    plain_char = Characteristic("PlainValue", uuid1(), CHAR_PROPS)
    plain_service.add_characteristic(plain_char)
    acc.add_service(plain_service)
    setter = MagicMock()
    plain_char.setter_callback = setter
    gated_service.delegate = _GateDelegate(
        answer=HapStatusError(HAP_SERVER_STATUS.RESOURCE_BUSY)
    )

    with patch.object(Characteristic, "notify") as notify:
        result = await _write_chars(driver, acc, [(gated_char, 1), (plain_char, 2)])

    assert _status_of(result, acc, gated_char) == HAP_SERVER_STATUS.RESOURCE_BUSY
    assert _status_of(result, acc, plain_char) == HAP_SERVER_STATUS.SUCCESS
    setter.assert_called_once_with(2)
    assert plain_char.value == 2
    assert gated_char.value == 0
    notify.assert_called_once_with(driver._connection_of(WRITER))


async def test_accessory_setter_sees_delegate_writes(driver: AccessoryDriver) -> None:
    """The legacy accessory setter still learns every written value."""
    acc, service, (char,) = _add_service_with_chars(driver)
    acc_setter = MagicMock()
    acc.setter_callback = acc_setter
    char.delegate = _CharDelegate()

    await _write_chars(driver, acc, [(char, 7)])

    acc_setter.assert_called_once_with({service: {char: 7}})


async def test_on_set_is_admin(driver: AccessoryDriver) -> None:
    """The context says whether the writing controller is an admin."""
    acc, _, (char,) = _add_service_with_chars(driver)
    delegate = _CharDelegate()
    char.delegate = delegate
    admin_uuid = uuid4()
    plain_uuid = uuid4()
    driver.state.add_paired_client(str(admin_uuid).encode(), b"pub", b"\x01")
    driver.state.add_paired_client(str(plain_uuid).encode(), b"pub", b"\x00")

    await _write_chars(driver, acc, [(char, 7)], client_uuid=admin_uuid)
    await _write_chars(driver, acc, [(char, 8)], client_uuid=plain_uuid)

    assert delegate.calls[0][1].is_admin is True
    assert delegate.calls[0][1].client_uuid == admin_uuid
    assert delegate.calls[1][1].is_admin is False


async def test_write_response_dropped_when_closed_before_on_set_done(
    driver: AccessoryDriver,
) -> None:
    """An on_set answering after its connection closed gets no response kept."""
    acc, _, (char,) = _add_service_with_chars(
        driver,
        permissions=[
            HAP_PERMISSION_READ,
            HAP_PERMISSION_WRITE,
            HAP_PERMISSION_WRITE_RESPONSE,
        ],
    )
    release = asyncio.Event()
    char.delegate = _CharDelegate(answer=7, release=release)
    handle = HAPConnectionHandle(WRITER, 1)

    write = asyncio.ensure_future(
        _write_chars(driver, acc, [(char, 5)], connection=handle, write_response=True)
    )
    await asyncio.sleep(0)
    driver.connection_lost(WRITER, connection=handle)
    await asyncio.sleep(0)
    release.set()

    # The response of the closed connection is answered to nobody - its
    # task is cancelled - and its value is not kept for a connection that
    # reuses the address, see ``AccessoryDriver._is_open``.
    await write
    assert driver._write_responses == {}


async def test_on_subscribe_receives_a_full_context(driver: AccessoryDriver) -> None:
    """A controller's subscription runs on_subscribe with a full context."""
    acc, _, (char,) = _add_service_with_chars(driver)
    driver.loop = asyncio.get_running_loop()
    handle = HAPConnectionHandle(WRITER, 1)
    client_uuid = uuid4()
    delegate = _SubDelegate()
    char.delegate = delegate
    char_topic = f"{acc.aid}.{acc.iid_manager.get_iid(char)}"

    result = await _write_chars(
        driver,
        acc,
        [(char, NO_VALUE)],
        ev=True,
        client_uuid=client_uuid,
        connection=handle,
    )
    await _run_scheduled_jobs()

    assert result is None
    (context,) = delegate.subscribes
    assert context.characteristic is char
    assert context.client_addr == WRITER
    assert context.client_uuid == client_uuid
    assert context.connection is handle
    assert context.deadline == math.inf
    assert driver.topics == {char_topic: {handle}}


async def test_on_unsubscribe_receives_the_context(driver: AccessoryDriver) -> None:
    """A controller's unsubscription runs on_unsubscribe."""
    acc, _, (char,) = _add_service_with_chars(driver)
    driver.loop = asyncio.get_running_loop()
    delegate = _SubDelegate()
    char.delegate = delegate

    await _write_chars(driver, acc, [(char, NO_VALUE)], ev=True)
    await _run_scheduled_jobs()
    result = await _write_chars(driver, acc, [(char, NO_VALUE)], ev=False)
    await _run_scheduled_jobs()

    assert result is None
    (context,) = delegate.unsubscribes
    assert context.characteristic is char
    assert context.client_addr == WRITER
    assert driver.topics == {}


async def test_subscription_hooks_run_only_on_the_change(
    driver: AccessoryDriver,
) -> None:
    """Repeated (un)subscriptions of the same controller run no hook."""
    acc, _, (char,) = _add_service_with_chars(driver)
    driver.loop = asyncio.get_running_loop()
    delegate = _SubDelegate()
    char.delegate = delegate

    await _write_chars(driver, acc, [(char, NO_VALUE)], ev=True)
    await _write_chars(driver, acc, [(char, NO_VALUE)], ev=True)
    await _write_chars(driver, acc, [(char, NO_VALUE)], ev=False)
    await _write_chars(driver, acc, [(char, NO_VALUE)], ev=False)
    await _run_scheduled_jobs()

    assert len(delegate.subscribes) == 1
    assert len(delegate.unsubscribes) == 1


async def test_on_subscribe_failure_is_isolated(
    driver: AccessoryDriver, caplog: pytest.LogCaptureFixture
) -> None:
    """A failing on_subscribe is logged and the subscription registers."""
    acc, _, (char,) = _add_service_with_chars(driver)
    driver.loop = asyncio.get_running_loop()
    delegate = _SubDelegate(answer=RuntimeError("no"))
    char.delegate = delegate
    char_topic = f"{acc.aid}.{acc.iid_manager.get_iid(char)}"

    result = await _write_chars(driver, acc, [(char, NO_VALUE)], ev=True)
    await _run_scheduled_jobs()

    assert result is None
    assert driver.topics == {char_topic: {driver._connection_of(WRITER)}}
    assert "failed to run on_subscribe" in caplog.text


async def test_close_runs_on_unsubscribe(driver: AccessoryDriver) -> None:
    """A connection that closes while subscribed runs on_unsubscribe."""
    acc, _, (char,) = _add_service_with_chars(driver)
    driver.loop = asyncio.get_running_loop()
    handle = HAPConnectionHandle(WRITER, 1)
    client_uuid = uuid4()
    delegate = _SubDelegate()
    char.delegate = delegate

    await _write_chars(
        driver,
        acc,
        [(char, NO_VALUE)],
        ev=True,
        client_uuid=client_uuid,
        connection=handle,
    )
    await _run_scheduled_jobs()
    driver.connection_lost(WRITER, connection=handle, client_uuid=client_uuid)
    await _run_scheduled_jobs()

    (context,) = delegate.unsubscribes
    assert context.characteristic is char
    assert context.client_addr == WRITER
    assert context.client_uuid == client_uuid
    assert context.connection is handle
    assert driver.topics == {}


async def test_close_without_connection_info_runs_on_unsubscribe(
    driver: AccessoryDriver,
) -> None:
    """A close without its connection's identity still runs on_unsubscribe."""
    acc, _, (char,) = _add_service_with_chars(driver)
    driver.loop = asyncio.get_running_loop()
    delegate = _SubDelegate()
    char.delegate = delegate

    await _write_chars(driver, acc, [(char, NO_VALUE)], ev=True)
    await _run_scheduled_jobs()
    driver.connection_lost(WRITER)
    await _run_scheduled_jobs()

    (context,) = delegate.unsubscribes
    assert context.client_uuid is None
    # Without the closed connection's handle the hook still learns the
    # address, on a handle of its own.
    assert context.connection.client_addr == WRITER
    assert driver.topics == {}


async def test_direct_set_characteristics_schedules_delegates(
    driver: AccessoryDriver,
) -> None:
    """A direct call stores the values and runs the dispatch as a job."""
    driver.loop = asyncio.get_running_loop()
    acc, _, (char,) = _add_service_with_chars(driver)
    delegate = _CharDelegate()
    char.delegate = delegate
    notified = asyncio.Event()

    def _record(*_: Any) -> None:
        notified.set()

    query = {
        HAP_REPR_CHARS: [
            {
                HAP_REPR_AID: acc.aid,
                HAP_REPR_IID: acc.iid_manager.get_iid(char),
                HAP_REPR_VALUE: 7,
            }
        ]
    }

    with patch.object(Characteristic, "notify", side_effect=_record) as notify:
        result = driver.set_characteristics(query, WRITER)

        # The optimistic answer of a direct call, like a coroutine setter's.
        assert result is None
        assert char.value == 7
        assert delegate.calls == []

        await asyncio.wait_for(notified.wait(), ASYNC_TIMEOUT)

        ((value, context),) = delegate.calls
        assert value == 7
        assert context.client_addr == WRITER
        assert context.connection is driver._connection_of(WRITER)
        assert context.deadline == math.inf
        notify.assert_called_once_with(driver._connection_of(WRITER))


async def test_on_get_receives_a_full_context(driver: AccessoryDriver) -> None:
    """A controller read runs on_get and answers its value."""
    acc, _, (char,) = _add_service_with_chars(driver)
    client_uuid = uuid4()
    connection = connection_of(WRITER)
    delegate = _GetDelegate(answer=11)
    char.delegate = delegate
    before = time.monotonic()

    result = await _read_chars(
        driver, acc, [char], client_uuid=client_uuid, connection=connection
    )

    rep = _read_of(result, acc, char)
    assert rep[HAP_REPR_VALUE] == 11
    assert rep[HAP_REPR_STATUS] == HAP_SERVER_STATUS.SUCCESS
    # The answer is stored on the characteristic, like a getter's.
    assert char.value == 11
    (context,) = delegate.calls
    assert context.characteristic is char
    assert context.client_addr == WRITER
    assert context.client_uuid == client_uuid
    assert context.connection is connection
    assert before <= context.deadline <= time.monotonic() + ASYNC_TIMEOUT


async def test_on_get_timeout_answers_70408(driver: AccessoryDriver) -> None:
    """An on_get that misses the deadline answers -70408, keeping the value."""
    acc, _, (char,) = _add_service_with_chars(driver)
    char.set_value(3)
    char.delegate = _GetDelegate(release=asyncio.Event())

    result = await _read_chars(driver, acc, [char], timeout=0.01)

    rep = _read_of(result, acc, char)
    assert rep[HAP_REPR_STATUS] == HAP_SERVER_STATUS.OPERATION_TIMED_OUT
    assert HAP_REPR_VALUE not in rep
    assert char.value == 3


async def test_on_get_hap_status_answers(driver: AccessoryDriver) -> None:
    """A curated HapStatusError of on_get answers its status."""
    acc, _, (char,) = _add_service_with_chars(driver)
    char.delegate = _GetDelegate(answer=HapStatusError(HAP_SERVER_STATUS.RESOURCE_BUSY))

    result = await _read_chars(driver, acc, [char])

    rep = _read_of(result, acc, char)
    assert rep[HAP_REPR_STATUS] == HAP_SERVER_STATUS.RESOURCE_BUSY
    assert HAP_REPR_VALUE not in rep


async def test_on_get_failure_answers_70402(driver: AccessoryDriver) -> None:
    """Any other exception of on_get answers -70402."""
    acc, _, (char,) = _add_service_with_chars(driver)
    char.delegate = _GetDelegate(answer=RuntimeError("no"))

    result = await _read_chars(driver, acc, [char])

    rep = _read_of(result, acc, char)
    assert rep[HAP_REPR_STATUS] == HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE
    assert HAP_REPR_VALUE not in rep


async def test_on_get_not_a_coroutine_function(driver: AccessoryDriver) -> None:
    """An on_get that is not a coroutine function answers -70402."""

    class _SyncGet(CharacteristicDelegate):
        def on_get(self, context: CharReadContext) -> Any:
            return 1

    acc, _, (char,) = _add_service_with_chars(driver)
    char.delegate = _SyncGet()

    result = await _read_chars(driver, acc, [char])

    rep = _read_of(result, acc, char)
    assert rep[HAP_REPR_STATUS] == HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE


async def test_on_get_raising_at_call_time_answers_70402(
    driver: AccessoryDriver,
) -> None:
    """A sync on_get that raises when called fails its read, not the request."""

    class _SyncRaiseGet(CharacteristicDelegate):
        def on_get(self, context: CharReadContext) -> Any:
            raise RuntimeError("no")

    acc, _, (char,) = _add_service_with_chars(driver)
    char.delegate = _SyncRaiseGet()

    result = await _read_chars(driver, acc, [char])

    rep = _read_of(result, acc, char)
    assert rep[HAP_REPR_STATUS] == HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE
    assert HAP_REPR_VALUE not in rep


async def test_on_get_null_answer(driver: AccessoryDriver) -> None:
    """An on_get returning None answers the null value."""
    acc, _, (char,) = _add_service_with_chars(driver)
    char.delegate = _GetDelegate(answer=None)

    result = await _read_chars(driver, acc, [char])

    rep = _read_of(result, acc, char)
    assert rep[HAP_REPR_STATUS] == HAP_SERVER_STATUS.SUCCESS
    assert rep[HAP_REPR_VALUE] is None
    assert char.value is None


async def test_on_get_answer_is_validated(driver: AccessoryDriver) -> None:
    """An answer is coerced to the format; one that does not fit answers -70402."""
    acc, _, (coerced, broken) = _add_service_with_chars(driver, count=2)
    coerced.delegate = _GetDelegate(answer=5.7)
    broken.delegate = _GetDelegate(answer="not an int")

    result = await _read_chars(driver, acc, [coerced, broken])

    coerced_rep = _read_of(result, acc, coerced)
    assert coerced_rep[HAP_REPR_VALUE] == 5
    assert coerced_rep[HAP_REPR_STATUS] == HAP_SERVER_STATUS.SUCCESS
    broken_rep = _read_of(result, acc, broken)
    assert (
        broken_rep[HAP_REPR_STATUS] == HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE
    )
    assert HAP_REPR_VALUE not in broken_rep


async def test_read_mixes_legacy_getter_and_delegate(driver: AccessoryDriver) -> None:
    """A request reads its legacy chars inline, its delegate chars awaited."""
    acc, _, (legacy, delegated) = _add_service_with_chars(driver, count=2)
    legacy.getter_callback = lambda: 7  # noqa: E731
    delegated.delegate = _GetDelegate(answer=11)

    result = await _read_chars(driver, acc, [legacy, delegated])

    legacy_rep = _read_of(result, acc, legacy)
    assert legacy_rep[HAP_REPR_VALUE] == 7
    assert legacy_rep[HAP_REPR_STATUS] == HAP_SERVER_STATUS.SUCCESS
    delegated_rep = _read_of(result, acc, delegated)
    assert delegated_rep[HAP_REPR_VALUE] == 11
    assert delegated_rep[HAP_REPR_STATUS] == HAP_SERVER_STATUS.SUCCESS


async def test_write_response_wins_over_on_get(driver: AccessoryDriver) -> None:
    """The connection that wrote reads its write response back, not on_get."""
    acc, _, (char,) = _add_service_with_chars(
        driver,
        permissions=[
            HAP_PERMISSION_READ,
            HAP_PERMISSION_WRITE,
            HAP_PERMISSION_WRITE_RESPONSE,
        ],
    )
    char.read_back_response = True
    char.delegate = _CharDelegate(answer=7)
    await _write_chars(driver, acc, [(char, 5)], write_response=True)
    char.delegate = _GetDelegate(answer=11)

    writer_result = await _read_chars(driver, acc, [char], client=WRITER)
    other_result = await _read_chars(driver, acc, [char], client=OTHER_CONTROLLER)

    assert _read_of(writer_result, acc, char)[HAP_REPR_VALUE] == 7
    assert _read_of(other_result, acc, char)[HAP_REPR_VALUE] == 11


async def test_direct_get_characteristics_answers_stored_and_schedules(
    driver: AccessoryDriver,
) -> None:
    """A direct read answers the stored value and runs the reads as a job."""
    driver.loop = asyncio.get_running_loop()
    acc, _, (char,) = _add_service_with_chars(driver)
    char.set_value(3)
    delegate = _GetDelegate(answer=11)
    char.delegate = delegate
    char_id = f"{acc.aid}.{acc.iid_manager.get_iid(char)}"

    result = driver.get_characteristics([char_id])

    (rep,) = result[HAP_REPR_CHARS]
    # The optimistic answer of a direct call, like a coroutine setter's.
    assert rep[HAP_REPR_VALUE] == 3
    assert rep[HAP_REPR_STATUS] == HAP_SERVER_STATUS.SUCCESS
    assert delegate.calls == []

    await _run_scheduled_jobs()

    assert char.value == 11
    (context,) = delegate.calls
    assert context.characteristic is char
    assert context.client_addr is None
    assert context.connection.client_addr is None
    assert context.deadline == math.inf


async def test_on_get_answers_an_accessories_request(driver: AccessoryDriver) -> None:
    """An accessories request reads delegate-backed chars through on_get."""
    acc, _, (char,) = _add_service_with_chars(driver)
    delegate = _GetDelegate(answer=11)
    char.delegate = delegate

    result = driver._get_accessories_for_controller(WRITER, ASYNC_TIMEOUT)
    assert inspect.isawaitable(result)
    response = await result

    rep = _accessories_rep_of(response, acc, char)
    assert rep[HAP_REPR_VALUE] == 11
    assert char.value == 11
    assert len(delegate.calls) == 1


async def test_accessories_request_failure_lists_no_value(
    driver: AccessoryDriver,
) -> None:
    """A failing read of an accessories request lists the char without a value."""
    acc, _, (char,) = _add_service_with_chars(driver)
    char.set_value(3)
    char.delegate = _GetDelegate(answer=RuntimeError("no"))

    result = driver._get_accessories_for_controller(WRITER, ASYNC_TIMEOUT)
    assert inspect.isawaitable(result)
    response = await result

    rep = _accessories_rep_of(response, acc, char)
    assert HAP_REPR_VALUE not in rep
    assert char.value == 3


async def test_accessories_request_reads_bridged_accessories(
    driver: AccessoryDriver,
) -> None:
    """A bridged accessories request reads the bridged delegate chars too."""
    bridge = Bridge(driver, "Test Bridge")
    acc = Accessory(driver, "Bridged")
    service = Service(uuid1(), "Test Service")
    char = Characteristic("Value", uuid1(), CHAR_PROPS)
    service.add_characteristic(char)
    acc.add_service(service)
    bridge.add_accessory(acc)
    driver.add_accessory(bridge)
    char.delegate = _GetDelegate(answer=11)

    result = driver._get_accessories_for_controller(WRITER, ASYNC_TIMEOUT)
    assert inspect.isawaitable(result)
    response = await result

    rep = _accessories_rep_of(response, acc, char)
    assert rep[HAP_REPR_VALUE] == 11


async def test_direct_get_accessories_answers_stored_and_schedules(
    driver: AccessoryDriver,
) -> None:
    """A direct accessories request answers stored values, then refreshes."""
    driver.loop = asyncio.get_running_loop()
    acc, _, (char,) = _add_service_with_chars(driver)
    char.set_value(3)
    delegate = _GetDelegate(answer=11)
    char.delegate = delegate

    response = driver.get_accessories()

    rep = _accessories_rep_of(response, acc, char)
    assert rep[HAP_REPR_VALUE] == 3
    assert delegate.calls == []

    await _run_scheduled_jobs()

    assert char.value == 11


class _WaitThenFail(CharacteristicDelegate):
    """An on_set that waits for its release, then fails."""

    def __init__(self) -> None:
        self.release = asyncio.Event()
        self.calls: list[Any] = []

    async def on_set(self, value: Any, context: CharWriteContext) -> Any:
        self.calls.append(value)
        await self.release.wait()
        raise RuntimeError("no")


async def _wait_for_calls(calls: list[Any], rounds: int = 100) -> None:
    """Let a scheduled request start its delegate calls."""
    for _ in range(rounds):
        if calls:
            return
        await asyncio.sleep(0)


async def test_read_does_not_revert_a_newer_value(driver: AccessoryDriver) -> None:
    """A read that finishes after a newer set keeps the newer value."""
    acc, _, (char,) = _add_service_with_chars(driver)
    char.set_value(3)
    release = asyncio.Event()
    delegate = _GetDelegate(answer=3, release=release)
    char.delegate = delegate
    char_id = f"{acc.aid}.{acc.iid_manager.get_iid(char)}"

    read = asyncio.ensure_future(
        driver._get_characteristics_for_controller([char_id], WRITER, ASYNC_TIMEOUT)
    )
    await _wait_for_calls(delegate.calls)
    char.set_value(9)  # a newer value lands while the read waits
    release.set()
    result = await read

    # The controller still gets the value the read answered...
    assert _read_of(result, acc, char)[HAP_REPR_VALUE] == 3
    # ...but the stale read does not revert the newer value.
    assert char.value == 9


async def test_refused_write_does_not_clobber_a_newer_value(
    driver: AccessoryDriver,
) -> None:
    """A refused write restores only while its own value is still stored."""
    acc, _, (char,) = _add_service_with_chars(driver)
    char.set_value(5)
    delegate = _WaitThenFail()
    char.delegate = delegate
    query = {
        HAP_REPR_CHARS: [
            {
                HAP_REPR_AID: acc.aid,
                HAP_REPR_IID: acc.iid_manager.get_iid(char),
                HAP_REPR_VALUE: 7,
            }
        ]
    }

    write = asyncio.ensure_future(
        driver._set_characteristics_for_controller(query, WRITER, ASYNC_TIMEOUT)
    )
    await _wait_for_calls(delegate.calls)
    char.set_value(9)  # a newer value lands while on_set waits
    delegate.release.set()
    result = await write

    assert (
        _status_of(result, acc, char) == HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE
    )
    # Not reverted to the refused write's previous value.
    assert char.value == 9


async def test_refused_write_still_restores_when_nothing_newer_landed(
    driver: AccessoryDriver,
) -> None:
    """A refused write with no newer value restores the previous value."""
    acc, _, (char,) = _add_service_with_chars(driver)
    char.set_value(5)
    delegate = _WaitThenFail()
    char.delegate = delegate
    query = {
        HAP_REPR_CHARS: [
            {
                HAP_REPR_AID: acc.aid,
                HAP_REPR_IID: acc.iid_manager.get_iid(char),
                HAP_REPR_VALUE: 7,
            }
        ]
    }

    write = asyncio.ensure_future(
        driver._set_characteristics_for_controller(query, WRITER, ASYNC_TIMEOUT)
    )
    await _wait_for_calls(delegate.calls)
    delegate.release.set()
    result = await write

    assert (
        _status_of(result, acc, char) == HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE
    )
    assert char.value == 5


async def test_start_delegate_call_settles_a_call_that_never_suspends() -> None:
    """A call that completes inline settles without waiting for the loop."""

    async def inline() -> int:
        return 42

    future = _start_delegate_call(inline())
    assert asyncio.isfuture(future)
    if hasattr(asyncio, "eager_task_factory"):
        # Python 3.12+: eager start, no loop round-trip for an inline call.
        assert future.done()
    assert await future == 42


async def test_start_delegate_call_starts_a_suspending_call() -> None:
    """A call that suspends becomes a pending future, like ensure_future."""

    async def waiting() -> int:
        await asyncio.sleep(0.01)
        return 7

    future = _start_delegate_call(waiting())
    assert await future == 7


async def test_start_delegate_call_captures_an_inline_failure() -> None:
    """A call that raises inline fails its future, not the caller."""

    async def boom() -> None:
        raise RuntimeError("no")

    future = _start_delegate_call(boom())
    with pytest.raises(RuntimeError, match="no"):
        await future


async def test_collect_accessory_reads_skips_stored_value_chars(
    driver: AccessoryDriver,
) -> None:
    """Only dynamically read characteristics get a collected read."""
    acc, _, (plain, dynamic, legacy) = _add_service_with_chars(driver, count=3)
    dynamic.delegate = _GetDelegate(answer=11)
    legacy.getter_callback = lambda: 12

    hap_rep = driver._hap_reps()
    reads = driver._collect_accessory_reads(hap_rep)

    assert [read.char for read in reads] == [dynamic, legacy]


async def test_collect_characteristic_reads_skips_stored_value_chars(
    driver: AccessoryDriver,
) -> None:
    """A stored-value char answers from its rep; only dynamic reads collect."""
    acc, _, (plain, dynamic) = _add_service_with_chars(driver, count=2)
    dynamic.delegate = _GetDelegate(answer=11)
    plain_id = f"{acc.aid}.{acc.iid_manager.get_iid(plain)}"
    dynamic_id = f"{acc.aid}.{acc.iid_manager.get_iid(dynamic)}"
    connection = connection_of(WRITER)

    chars, reads = driver._collect_characteristic_reads(
        [plain_id, dynamic_id], connection
    )

    assert [read.char for read in reads] == [dynamic]
    assert len(chars) == 2


async def test_accessories_request_of_stored_chars_starts_no_calls(
    driver: AccessoryDriver, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tree of stored-value chars is answered without any delegate call."""
    acc, _, chars = _add_service_with_chars(driver, count=3)
    for index, char in enumerate(chars):
        char.set_value(index)
    spy = MagicMock(wraps=_start_delegate_call)
    monkeypatch.setattr(accessory_driver_module, "_start_delegate_call", spy)

    result = driver._get_accessories_for_controller(WRITER, ASYNC_TIMEOUT)
    response = await result

    spy.assert_not_called()
    for index, char in enumerate(chars):
        rep = _accessories_rep_of(response, acc, char)
        assert rep[HAP_REPR_VALUE] == index


async def test_accessories_request_starts_one_call_per_dynamic_char(
    driver: AccessoryDriver, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A delegate-backed char still gets its read, next to stored-value ones."""
    acc, _, (plain, dynamic) = _add_service_with_chars(driver, count=2)
    plain.set_value(3)
    dynamic.delegate = _GetDelegate(answer=11)
    spy = MagicMock(wraps=_start_delegate_call)
    monkeypatch.setattr(accessory_driver_module, "_start_delegate_call", spy)

    result = driver._get_accessories_for_controller(WRITER, ASYNC_TIMEOUT)
    response = await result

    assert spy.call_count == 1
    assert _accessories_rep_of(response, acc, plain)[HAP_REPR_VALUE] == 3
    assert _accessories_rep_of(response, acc, dynamic)[HAP_REPR_VALUE] == 11
    assert dynamic.value == 11


async def test_direct_get_characteristics_of_stored_chars_schedules_no_job(
    driver: AccessoryDriver,
) -> None:
    """A direct read of stored-value chars answers at once, with no job."""
    driver.loop = asyncio.get_running_loop()
    acc, _, (char,) = _add_service_with_chars(driver)
    char.set_value(3)
    char_id = f"{acc.aid}.{acc.iid_manager.get_iid(char)}"

    with patch.object(driver, "add_job") as add_job:
        result = driver.get_characteristics([char_id])

    add_job.assert_not_called()
    (rep,) = result[HAP_REPR_CHARS]
    assert rep[HAP_REPR_VALUE] == 3
    assert rep[HAP_REPR_STATUS] == HAP_SERVER_STATUS.SUCCESS


async def test_async_set_characteristics_awaits_the_dispatch(
    driver: AccessoryDriver,
) -> None:
    """An awaited direct write runs the delegates before it answers."""
    driver.loop = asyncio.get_running_loop()
    acc, _, (char,) = _add_service_with_chars(driver)
    delegate = _CharDelegate(answer=1)
    char.delegate = delegate
    query = {
        HAP_REPR_CHARS: [
            {
                HAP_REPR_AID: acc.aid,
                HAP_REPR_IID: acc.iid_manager.get_iid(char),
                HAP_REPR_VALUE: 7,
            }
        ]
    }

    with (
        patch.object(Characteristic, "notify") as notify,
        patch.object(driver, "add_job") as add_job,
    ):
        result = await driver.async_set_characteristics(query, WRITER)

    # The delegate ran in the call, not as a job; no write response was asked.
    add_job.assert_not_called()
    ((value, context),) = delegate.calls
    assert value == 7
    assert context.client_addr == WRITER
    assert context.deadline == math.inf
    assert char.value == 7
    notify.assert_called_once_with(driver._connection_of(WRITER))
    assert result is None


async def test_async_set_characteristics_answers_a_write_response(
    driver: AccessoryDriver,
) -> None:
    """An awaited direct write of a wr char answers the on_set return value."""
    driver.loop = asyncio.get_running_loop()
    acc, _, (char,) = _add_service_with_chars(
        driver,
        permissions=[
            HAP_PERMISSION_READ,
            HAP_PERMISSION_WRITE,
            HAP_PERMISSION_WRITE_RESPONSE,
        ],
    )
    char.delegate = _CharDelegate(answer=1)
    query = {
        HAP_REPR_CHARS: [
            {
                HAP_REPR_AID: acc.aid,
                HAP_REPR_IID: acc.iid_manager.get_iid(char),
                HAP_REPR_VALUE: 7,
                HAP_REPR_WRITE_RESPONSE: True,
            }
        ]
    }

    result = await driver.async_set_characteristics(query, WRITER)

    assert result is not None
    (entry,) = result[HAP_REPR_CHARS]
    assert entry[HAP_REPR_STATUS] == HAP_SERVER_STATUS.SUCCESS
    assert entry[HAP_REPR_VALUE] == 1


async def test_async_set_characteristics_answers_a_refusal(
    driver: AccessoryDriver,
) -> None:
    """An awaited direct write answers a refused write's status and restores."""
    driver.loop = asyncio.get_running_loop()
    acc, _, (char,) = _add_service_with_chars(driver)
    char.set_value(5)
    delegate = _CharDelegate(answer=HapStatusError(HAP_SERVER_STATUS.RESOURCE_BUSY))
    char.delegate = delegate
    query = {
        HAP_REPR_CHARS: [
            {
                HAP_REPR_AID: acc.aid,
                HAP_REPR_IID: acc.iid_manager.get_iid(char),
                HAP_REPR_VALUE: 7,
            }
        ]
    }

    with patch.object(Characteristic, "notify") as notify:
        result = await driver.async_set_characteristics(query, WRITER)

    # The direct caller sees the refusal the optimistic call would not.
    assert _status_of(result, acc, char) == HAP_SERVER_STATUS.RESOURCE_BUSY
    assert char.value == 5
    notify.assert_not_called()


async def test_async_get_characteristics_answers_fresh_values(
    driver: AccessoryDriver,
) -> None:
    """An awaited direct read answers the on_get values, not the stored ones."""
    driver.loop = asyncio.get_running_loop()
    acc, _, (char,) = _add_service_with_chars(driver)
    char.set_value(3)
    delegate = _GetDelegate(answer=11)
    char.delegate = delegate
    char_id = f"{acc.aid}.{acc.iid_manager.get_iid(char)}"

    with patch.object(driver, "add_job") as add_job:
        result = await driver.async_get_characteristics([char_id], WRITER)

    add_job.assert_not_called()
    (rep,) = result[HAP_REPR_CHARS]
    assert rep[HAP_REPR_VALUE] == 11
    assert rep[HAP_REPR_STATUS] == HAP_SERVER_STATUS.SUCCESS
    assert char.value == 11
    assert len(delegate.calls) == 1


async def test_async_get_characteristics_answers_a_failing_read(
    driver: AccessoryDriver,
) -> None:
    """An awaited direct read answers a read's status instead of its value."""
    driver.loop = asyncio.get_running_loop()
    acc, _, (char,) = _add_service_with_chars(driver)
    char.set_value(3)
    char.delegate = _GetDelegate(answer=HapStatusError(HAP_SERVER_STATUS.RESOURCE_BUSY))
    char_id = f"{acc.aid}.{acc.iid_manager.get_iid(char)}"

    result = await driver.async_get_characteristics([char_id], WRITER)

    (rep,) = result[HAP_REPR_CHARS]
    assert HAP_REPR_VALUE not in rep
    assert rep[HAP_REPR_STATUS] == HAP_SERVER_STATUS.RESOURCE_BUSY
    assert char.value == 3


async def test_async_get_accessories_answers_fresh_values(
    driver: AccessoryDriver,
) -> None:
    """An awaited direct accessories call answers the on_get values."""
    driver.loop = asyncio.get_running_loop()
    acc, _, (char,) = _add_service_with_chars(driver)
    char.set_value(3)
    delegate = _GetDelegate(answer=11)
    char.delegate = delegate

    with patch.object(driver, "add_job") as add_job:
        response = await driver.async_get_accessories()

    add_job.assert_not_called()
    rep = _accessories_rep_of(response, acc, char)
    assert rep[HAP_REPR_VALUE] == 11
    assert char.value == 11
    assert len(delegate.calls) == 1


async def test_write_with_inline_calls_skips_the_wait(
    driver: AccessoryDriver, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write whose delegate calls all settle inline never waits on the loop."""
    acc, _, (char,) = _add_service_with_chars(driver)
    char.delegate = _CharDelegate(answer=1)
    query = {
        HAP_REPR_CHARS: [
            {
                HAP_REPR_AID: acc.aid,
                HAP_REPR_IID: acc.iid_manager.get_iid(char),
                HAP_REPR_VALUE: 7,
            }
        ]
    }
    spy = MagicMock(wraps=asyncio.wait)
    monkeypatch.setattr(asyncio, "wait", spy)

    result = await driver._set_characteristics_for_controller(
        query, WRITER, ASYNC_TIMEOUT
    )

    if hasattr(asyncio, "eager_task_factory"):
        # 3.12+: the inline call settled eagerly, no wait. 3.11: every call
        # is a scheduled task, so the wait happens.
        spy.assert_not_called()
    else:
        spy.assert_called()
    assert result is None  # a write without a write response answers nothing
    assert char.value == 7


async def test_write_with_a_suspending_call_still_waits(
    driver: AccessoryDriver, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A delegate call that suspends is still waited for, like before."""
    acc, _, (char,) = _add_service_with_chars(driver)
    release = asyncio.Event()
    delegate = _CharDelegate(answer=1, release=release)
    char.delegate = delegate
    query = {
        HAP_REPR_CHARS: [
            {
                HAP_REPR_AID: acc.aid,
                HAP_REPR_IID: acc.iid_manager.get_iid(char),
                HAP_REPR_VALUE: 7,
            }
        ]
    }
    spy = MagicMock(wraps=asyncio.wait)
    monkeypatch.setattr(asyncio, "wait", spy)

    write = asyncio.ensure_future(
        driver._set_characteristics_for_controller(query, WRITER, ASYNC_TIMEOUT)
    )
    for _ in range(100):
        if delegate.calls:
            break
        await asyncio.sleep(0)
    release.set()
    result = await write

    spy.assert_called()
    assert result is None
    assert char.value == 7


async def test_read_with_an_inline_call_skips_the_wait(
    driver: AccessoryDriver, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read whose delegate settles inline never waits on the loop."""
    acc, _, (char,) = _add_service_with_chars(driver)
    char.set_value(3)
    char.delegate = _GetDelegate(answer=11)
    char_id = f"{acc.aid}.{acc.iid_manager.get_iid(char)}"
    spy = MagicMock(wraps=asyncio.wait)
    monkeypatch.setattr(asyncio, "wait", spy)

    result = await driver._get_characteristics_for_controller(
        [char_id], WRITER, ASYNC_TIMEOUT
    )

    if hasattr(asyncio, "eager_task_factory"):
        spy.assert_not_called()
    else:
        spy.assert_called()  # 3.11: the read is a scheduled task, waited for
    assert _read_of(result, acc, char)[HAP_REPR_VALUE] == 11
    assert char.value == 11
