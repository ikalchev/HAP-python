"""Tests for pyhap.adaptive_lighting."""

import asyncio
import base64
from collections.abc import Mapping
import importlib.util
import json
import math
import pathlib
import struct
from typing import Any
from unittest.mock import patch
from uuid import uuid4
import warnings

import pytest

from pyhap import adaptive_lighting, tlv
from pyhap.accessory import Accessory
from pyhap.adaptive_lighting import (
    TAG_CFG_CURVE,
    TAG_CFG_IID,
    TAG_CFG_PARAMETERS,
    TAG_CFG_UNKNOWN_3,
    TAG_CFG_UPDATE_INTERVAL,
    TAG_CHARACTERISTIC_IID,
    TAG_CURVE_ENTRY,
    TAG_ENTRY_ADJUSTMENT_FACTOR,
    TAG_ENTRY_DURATION,
    TAG_ENTRY_TRANSITION_OFFSET,
    TAG_ENTRY_VALUE,
    TAG_PARAM_START_TIME,
    TAG_PARAM_TRANSITION_ID,
    TAG_READ_CURRENT_TRANSITION,
    TAG_RESPONSE_STATUS,
    TAG_STATUS_IID,
    TAG_STATUS_TIME_SINCE_START,
    TAG_UPDATE_TRANSITION,
    ActiveTransition,
    AdaptiveLightingController,
    decode_variable_uint,
    encode_tlv,
    encode_tlv_list,
    encode_variable_uint,
    first_tlv_value,
    interpolate,
    interpolate_point,
    parse_transition_control,
    parse_transition_update,
    supported_transition_configuration,
)
from pyhap.characteristic import Characteristic, _LegacyCallbackDelegateWrapper
from pyhap.const import HAP_REPR_IID, HAP_REPR_VALUE, RESPONSE_TIMEOUT
from pyhap.context import (
    CharReadContext,
    CharWriteContext,
    Context,
    ServiceWriteContext,
)
from pyhap.delegates import CharacteristicDelegate, ServiceDelegate
from pyhap.loader import get_loader
from pyhap.service import Service, _LegacySetterDelegateWrapper
from tests.conftest import client_write, connection_of

# A real schedule written by the Home app to a colour temperature light. The
# curve covers 24 hours in 42 points and asks for an update every 60 seconds.
TRANSITION_CONTROL_WRITE = (
    "Av8B/wEBDQImARDE8z2pY8lMD4uJbDajPu+eAgiCLNrVvAAAAAMI7Ig7PwjVT4kDAQEF/wEP"
    "AQQXbEG/AgQcx/1DAwEAAAABEgEEMzMzvwIEAID9QwMEwLAHAAAAARIBBGzBFr8CBMdx+0MD"
    "BEB3GwAAAAESAQT1SR+/AgRyHP1DAwRAdxsAAAABGAEEbMEWvwIEx/H5QwMEQHcbAAQEgMuk"
    "AAAAARIBBLZgC78CBOS49UMDBEB3GwAAAAESAQTv7u6+AgRVVe9DAwRAdxsAAAABEgEEchzH"
    "vgIEx3HoQwMEQHcbAAAAARIBBJqZmb4CBACA4UMDBEB3GwAAAAESAQQC/83MAf9MvgIEAADa"
    "QwMEQHcbAAAAARIBBM3MzL0CBAAA00MDBEB3GwAAAAESAQSJiAi9AgQF/6sqzEMDBEB3GwAA"
    "AAESAQRhCza9AgTkOMZDAwRAdxsAAAABEgEE9UkfvgIEHMfAQwMEQHcbAAAAARIBBGELtr4C"
    "BBzHu0MDBEB3GwAAAAESAQTkOA6/AgQcR7dDAwRAdxsAAAABEgEE6ZM+vwIE5LizQwMEQHcb"
    "AAAAARIBBFuwhb8CBOQ4sUMDBEB3GwAAAAESAQQ5jqO/AgSO469DAwRAdxsAAAABEgEEjuO4"
    "vwIE5DivQwMEQHcbAAAAARIBBKVPur8CBBxHrgL/QwMEQAH/dxsAAAABEgEEpU+6vwIEHMet"
    "QwMEQHcbAAAAARIBBLy7u78CBFXVrUMDBEB3GwAAAAEF/xIBBKVPur8CBBzHrUMDBEB3GwAA"
    "AAEYAQS8u7u/AgRV1a1DAwRAdxsABASA7jYAAAABEgEEpU+6vwIEHMetQwMEQHcbAAAAARIB"
    "BHd3t78CBKsqrkMDBEB3GwAAAAESAQQGW7C/AgSO465DAwRAdxsAAAABEgEEZmamvwIEAICw"
    "QwMEQHcbAAAAARIBBJqZmb8CBAAAskMDBEB3GwAAAAESAQTNzIy/AgQAALVDAwRAdxsAAAAB"
    "EgEE0id9vwIEx3G4QwMEAv9AdxsAAAAB9wESAQSUPmm/AgQ5jr1DAwRAdxsAAAABEgEEMzMz"
    "vwIEAADEQwMEQHcbAAAAARIBBFuwBb8FtwIEchzMQwMEQHcbAAAAARIBBAZbML8CBMfx10MD"
    "BEB3GwAAAAESAQRyHEe/AgSOY+NDAwRAdxsAAAABEgEEsAVbvwIEHMfuQwMEQHcbAAAAARIB"
    "BLAFW78CBBxH+EMDBEB3GwAAAAESAQTv7m6/AgSrqv5DAwRAdxsAAAABEgEE3t1dvwIEVVX+"
    "QwMEQHcbAAAAARIBBBdsQb8CBBzH/UMDBIDGEwACAQoDDAEECgAAAAIEZAAAAAYCYOoIBMAn"
    "CQA="
)

# A fixed parse time keeps every interpolation test deterministic: the curve
# position is measured from the moment the schedule was parsed.
NOW_MILLIS = 1_800_000_000_000


def test_encode_variable_uint() -> None:
    """Values are encoded in the smallest little-endian width."""
    assert encode_variable_uint(2) == b"\x02"
    assert encode_variable_uint(300) == b"\x2c\x01"
    assert encode_variable_uint(70000) == b"\x70\x11\x01\x00"
    assert decode_variable_uint(b"\x70\x11\x01\x00") == 70000


def test_encode_variable_uint_rejects_impossible_values() -> None:
    """HAP has no encoding for a negative or larger than 32 bit value."""
    with pytest.raises(ValueError, match="negative"):
        encode_variable_uint(-1)
    with pytest.raises(ValueError, match="32 bits"):
        encode_variable_uint(2**32)


def test_encode_tlv_splits_long_values() -> None:
    """A value longer than 255 bytes is split across repeated entries."""
    assert encode_tlv(0x01, b"\x02") == b"\x01\x01\x02"
    assert (
        encode_tlv(0x09, b"\xaa" * 256) == b"\x09\xff" + b"\xaa" * 255 + b"\x09\x01\xaa"
    )
    assert encode_tlv(0x01, b"") == b"\x01\x00"


def test_encode_tlv_rejects_bad_arguments() -> None:
    """Tags and values are encoded in pairs of int and bytes."""
    with pytest.raises(ValueError, match="Even number"):
        encode_tlv(0x01)
    bad_value: Any = "not bytes"
    with pytest.raises(TypeError):
        encode_tlv(0x01, bad_value)


def test_encode_tlv_list_uses_the_empty_delimiter() -> None:
    """Repeated entries are separated by a zero length TLV, as HAP expects."""
    assert (
        encode_tlv_list(0x01, [b"\xaa", b"\xbb"]) == b"\x01\x01\xaa\x00\x00\x01\x01\xbb"
    )
    assert encode_tlv_list(0x01, []) == b"\x01\x00"


def test_supported_transition_configuration() -> None:
    """Brightness and colour temperature are advertised with their iids."""
    encoded = base64.b64decode(supported_transition_configuration(2, 4))
    assert encoded == bytes.fromhex("010601010202010100000106010104020102")


def test_parse_real_transition_control_write() -> None:
    """A schedule from the Home app is parsed into a usable curve."""
    transition = parse_transition_control(
        TRANSITION_CONTROL_WRITE, now_millis=NOW_MILLIS
    )

    assert transition is not None
    assert len(transition.curve) == 42
    assert transition.update_interval == 60000
    assert transition.notify_threshold == 600000
    assert (transition.min_multiplier, transition.max_multiplier) == (10, 100)
    assert len(transition.transition_id) == 16


def test_parse_transition_update_skips_unexpected_records() -> None:
    """Records ahead of the configuration one are ignored, not parsed."""
    configuration = encode_tlv(
        TAG_CFG_PARAMETERS,
        encode_tlv(
            TAG_PARAM_TRANSITION_ID,
            b"\x00" * 16,
            TAG_PARAM_START_TIME,
            (1_700_000_000_000).to_bytes(8, "little"),
        ),
        TAG_CFG_CURVE,
        encode_tlv_list(
            TAG_CURVE_ENTRY,
            [_curve_point(300.0, 0.0), _curve_point(400.0, 0.0, 60_000)],
        ),
    )
    update = encode_tlv(0x7F, b"\x01\x02\xaa\xbb", TAG_CFG_IID, configuration)

    transition = parse_transition_update(update, now_millis=NOW_MILLIS)

    assert transition is not None
    assert len(transition.curve) == 2


def test_interpolate_covers_a_full_day() -> None:
    """The schedule walks a full day of colour temperatures.

    The Home app may send points slightly outside the advertised range of the
    characteristic (it sent 509 mireds for a light advertising 500), which is
    why the consumer clamps the interpolated value before writing it.
    """
    transition = parse_transition_control(
        TRANSITION_CONTROL_WRITE, now_millis=NOW_MILLIS
    )
    assert transition is not None

    values = []
    for minutes in range(0, 24 * 60, 37):
        value = interpolate(transition, NOW_MILLIS + minutes * 60000)
        assert value is not None
        assert 100 <= value <= 600
        values.append(value)

    assert max(values) - min(values) > 100
    assert interpolate(transition, NOW_MILLIS + 25 * 3600 * 1000) is None


def test_interpolate_returns_none_past_the_end() -> None:
    """The schedule only covers 24 hours; afterwards there is nothing to apply."""
    transition = parse_transition_control(
        TRANSITION_CONTROL_WRITE, now_millis=NOW_MILLIS
    )
    assert transition is not None
    assert interpolate(transition, NOW_MILLIS + 48 * 3600 * 1000) is None
    assert interpolate_point(transition, NOW_MILLIS + 48 * 3600 * 1000) is None


def test_interpolate_point_interpolates_the_brightness_factor() -> None:
    """The factor moves smoothly between points, like the temperature.

    A factor that stepped at each point would shift the colour by up to
    factor * brightness mireds in a single update.
    """
    transition = parse_transition_control(
        TRANSITION_CONTROL_WRITE, now_millis=NOW_MILLIS
    )
    assert transition is not None

    previous: tuple[float, float] | None = None
    for minutes in range(24 * 60):
        point = interpolate_point(transition, NOW_MILLIS + minutes * 60000)
        assert point is not None
        temperature, factor = point
        if previous is not None:
            shift = abs(
                (temperature + factor * transition.max_multiplier)
                - (previous[0] + previous[1] * transition.max_multiplier)
            )
            assert shift < 10
        previous = point
        assert interpolate(transition, NOW_MILLIS + minutes * 60000) == temperature
    assert previous is not None


def test_transition_survives_serialization() -> None:
    """A stored schedule is restored unchanged after a restart."""
    transition = parse_transition_control(
        TRANSITION_CONTROL_WRITE, now_millis=NOW_MILLIS
    )
    assert transition is not None
    restored = ActiveTransition.from_dict(transition.to_dict())
    assert restored == transition
    # The dict form is plain JSON so any backend can persist it.
    stored = json.loads(json.dumps(transition.to_dict()))
    assert ActiveTransition.from_dict(stored) == transition


def test_parse_rejects_an_empty_write() -> None:
    """Clearing the characteristic does not produce a transition."""
    assert parse_transition_control(base64.b64encode(b"").decode()) is None


def test_parse_rejects_malformed_base64() -> None:
    """A value that is not valid base64 produces no transition."""
    assert parse_transition_control("abc") is None
    assert parse_transition_control("a!c=d") is None


def _control_write(configuration: bytes) -> str:
    """Wrap a configuration the way the Home app writes it."""
    return base64.b64encode(
        encode_tlv(TAG_UPDATE_TRANSITION, encode_tlv(TAG_CFG_IID, configuration))
    ).decode()


def _curve_write(
    entries: list[bytes],
    extra_config: list[int | bytes] | None = None,
    start_time: int = 1_700_000_000_000,
) -> str:
    """Build a minimal update write around the given curve entries."""
    config: list[int | bytes] = [
        TAG_CFG_PARAMETERS,
        encode_tlv(
            TAG_PARAM_TRANSITION_ID,
            b"\x00" * 16,
            TAG_PARAM_START_TIME,
            start_time.to_bytes(8, "little"),
        ),
        TAG_CFG_UNKNOWN_3,
        b"\x01",
        TAG_CFG_CURVE,
        encode_tlv_list(TAG_CURVE_ENTRY, entries),
    ]
    if extra_config:
        config += extra_config
    return _control_write(encode_tlv(*config))


def _curve_point(
    temperature: float,
    factor: float,
    offset: int = 0,
    duration: int | None = None,
) -> bytes:
    """Build one curve entry for _curve_write."""
    args: list[int | bytes] = [
        TAG_ENTRY_ADJUSTMENT_FACTOR,
        struct.pack("<f", factor),
        TAG_ENTRY_VALUE,
        struct.pack("<f", temperature),
        TAG_ENTRY_TRANSITION_OFFSET,
        encode_variable_uint(offset),
    ]
    if duration is not None:
        args += [TAG_ENTRY_DURATION, encode_variable_uint(duration)]
    return encode_tlv(*args)


def test_the_duration_belongs_to_the_previous_curve_point() -> None:
    """A wire entry's duration holds the previous point, like HAP-NodeJS."""
    write = _curve_write(
        [
            _curve_point(300.0, -10.0, 0, None),
            _curve_point(400.0, -20.0, 60_000, 30_000),
        ]
    )

    transition = parse_transition_control(write, now_millis=NOW_MILLIS)
    assert transition is not None
    assert transition.curve[0].duration == 30_000
    assert transition.curve[1].duration == 0

    # Inside the hold window the first point still applies exactly; without
    # the shift the value would already be interpolating towards the second.
    assert interpolate_point(transition, NOW_MILLIS + 15_000) == (300.0, -10.0)
    assert interpolate_point(transition, NOW_MILLIS + 45_000) == (325.0, -12.5)
    assert interpolate_point(transition, NOW_MILLIS + 60_000) == (350.0, -15.0)


def test_a_zero_update_interval_is_clamped() -> None:
    """A zero interval would busy-loop the timer, so it is raised to the minimum."""
    write = _curve_write(
        [_curve_point(300.0, -10.0), _curve_point(400.0, -20.0, 60_000)],
        [TAG_CFG_UPDATE_INTERVAL, encode_variable_uint(0)],
    )

    transition = parse_transition_control(write, now_millis=NOW_MILLIS)
    assert transition is not None
    assert transition.update_interval == 1000


def test_a_non_finite_curve_value_is_rejected() -> None:
    """NaN or infinite curve values would poison every interpolation."""
    write = _curve_write(
        [
            _curve_point(math.nan, -10.0),
            _curve_point(400.0, -20.0, 60_000),
        ]
    )

    with pytest.raises(ValueError, match="not finite"):
        parse_transition_control(write, now_millis=NOW_MILLIS)


def test_parse_rejects_incomplete_schedules() -> None:
    """A write that is not a complete schedule produces no transition."""
    curve = encode_tlv(
        TAG_CURVE_ENTRY,
        encode_tlv(
            TAG_ENTRY_ADJUSTMENT_FACTOR,
            b"\x00\x00\x00\x00",
            TAG_ENTRY_VALUE,
            b"\x00\x00\x7a\x43",
        ),
    )
    parameters = encode_tlv(
        TAG_PARAM_TRANSITION_ID,
        b"\x01" * 16,
        TAG_PARAM_START_TIME,
        b"\x00" * 8,
    )

    # A read request carries no update at all.
    assert (
        parse_transition_control(
            base64.b64encode(encode_tlv(0x01, b"\x00")).decode(),
            now_millis=NOW_MILLIS,
        )
        is None
    )
    # An update without the parameters and the curve.
    assert (
        parse_transition_control(
            _control_write(encode_tlv(TAG_CFG_IID, b"\x0b")),
            now_millis=NOW_MILLIS,
        )
        is None
    )
    # Parameters without the start time.
    assert (
        parse_transition_control(
            _control_write(
                encode_tlv(
                    TAG_CFG_PARAMETERS,
                    encode_tlv(TAG_PARAM_TRANSITION_ID, b"\x01" * 16),
                    TAG_CFG_CURVE,
                    curve,
                )
            ),
            now_millis=NOW_MILLIS,
        )
        is None
    )
    # A curve needs two points to interpolate between.
    assert (
        parse_transition_control(
            _control_write(
                encode_tlv(TAG_CFG_PARAMETERS, parameters, TAG_CFG_CURVE, curve)
            ),
            now_millis=NOW_MILLIS,
        )
        is None
    )


def test_an_incomplete_curve_entry_is_skipped() -> None:
    """A point that carries no value is dropped, the rest of the curve stands."""
    point = encode_tlv(
        TAG_ENTRY_ADJUSTMENT_FACTOR,
        b"\x00\x00\x00\x00",
        TAG_ENTRY_VALUE,
        b"\x00\x00\x7a\x43",
    )
    schedule = _control_write(
        encode_tlv(
            TAG_CFG_PARAMETERS,
            encode_tlv(
                TAG_PARAM_TRANSITION_ID,
                b"\x01" * 16,
                TAG_PARAM_START_TIME,
                b"\x00" * 8,
            ),
            TAG_CFG_CURVE,
            encode_tlv_list(
                TAG_CURVE_ENTRY,
                [
                    point,
                    encode_tlv(TAG_ENTRY_ADJUSTMENT_FACTOR, b"\x00\x00\x00\x00"),
                    point,
                ],
            ),
        )
    )

    transition = parse_transition_control(schedule, now_millis=NOW_MILLIS)

    assert transition is not None
    assert len(transition.curve) == 2


def test_parse_transition_update_handles_garbage() -> None:
    """An empty update returns None; a truncated one fails loudly."""
    assert parse_transition_update(b"", now_millis=NOW_MILLIS) is None
    with pytest.raises(ValueError, match="Truncated TLV record"):
        parse_transition_update(b"\x05", now_millis=NOW_MILLIS)


def test_first_tlv_value() -> None:
    """The first matching record wins; missing tags give None."""
    entries = [(1, b"\xaa"), (2, b"\xbb"), (1, b"\xcc")]
    assert first_tlv_value(entries, 1) == b"\xaa"
    assert first_tlv_value(entries, 3) is None


def test_module_constants() -> None:
    """The characteristic names match the HAP specification."""
    assert adaptive_lighting.ADAPTIVE_LIGHTING_CHARS == (
        "ActiveTransitionCount",
        "TransitionControl",
        "SupportedTransitionConfiguration",
    )


# --- AdaptiveLightingController ---------------------------------------------


def _controller(
    mock_driver: Any,
    clock: Any = None,
    extra_chars: list[str] | None = None,
    loop: Any = None,
    on_apply_temperature: Any = None,
) -> tuple[Accessory, AdaptiveLightingController]:
    """Build a lightbulb accessory and its adaptive lighting controller."""
    acc = Accessory(mock_driver, "Test Light", aid=1)
    service = acc.add_preload_service(
        "Lightbulb", ["Brightness", "ColorTemperature", *(extra_chars or [])]
    )
    return acc, AdaptiveLightingController(
        service,
        clock=clock or (lambda: NOW_MILLIS),
        loop=loop,
        on_apply_temperature=on_apply_temperature,
    )


def _iid(controller: AdaptiveLightingController, char: Any) -> int:
    """Return the iid the accessory assigned to a characteristic."""
    accessory = controller.service.broker
    assert accessory is not None  # noqa: S101
    iid = accessory.iid_manager.get_iid(char)
    assert iid is not None  # noqa: S101
    return iid


def _status_response(value: str) -> dict[int, bytes]:
    """Decode a base64 TransitionControl read response into its status tags."""
    outer = tlv.decode_ordered(base64.b64decode(value))
    status_tlv = first_tlv_value(outer, TAG_RESPONSE_STATUS)
    assert status_tlv is not None
    status = tlv.decode_ordered(status_tlv)
    return dict(status)


def _base_context(client_addr: tuple[str, int] | None = None) -> Context:
    """A request context, like the driver's read and write paths build."""
    return Context(
        client_addr=client_addr,
        client_uuid=None,
        connection=connection_of(client_addr),
        deadline=asyncio.get_running_loop().time() + RESPONSE_TIMEOUT,
    )


async def _write_chars(
    controller: AdaptiveLightingController,
    char_values: list[tuple[Characteristic, Any]],
    client_addr: tuple[str, int] | None = None,
) -> dict[Characteristic, Any]:
    """Write characteristics of the service like a controller's request.

    The service's gate runs first, like the driver's write path, then each
    characteristic's delegate. Returns each characteristic's write answer.
    """
    service = controller.service
    await service.dispatch_set(
        dict(char_values), _base_context(client_addr), is_admin=True
    )
    responses: dict[Characteristic, Any] = {}
    for char, value in char_values:
        responses[char] = await client_write(char, value, client_addr)
    return responses


async def _write_control(
    controller: AdaptiveLightingController,
    value: str,
    client_addr: tuple[str, int] | None = None,
) -> Any:
    """Write TransitionControl like a controller and return the ack."""
    responses = await _write_chars(
        controller, [(controller.char_control, value)], client_addr
    )
    return responses[controller.char_control]


async def _control_read(controller: AdaptiveLightingController) -> Any:
    """Read TransitionControl through its delegate, like the driver does."""
    return await controller.char_control.dispatch_get(_base_context())


async def _colour_write(
    controller: AdaptiveLightingController,
    value: Any,
    client_addr: tuple[str, int] | None = None,
) -> Any:
    """Write ColorTemperature like a controller and return the answer."""
    responses = await _write_chars(
        controller, [(controller.char_color_temp, value)], client_addr
    )
    return responses[controller.char_color_temp]


def test_controller_creates_the_adaptive_characteristics(mock_driver: Any) -> None:
    """The three characteristics are created when the service lacks them."""
    _, controller = _controller(mock_driver)
    for name in adaptive_lighting.ADAPTIVE_LIGHTING_CHARS:
        assert controller.service.get_characteristic(name) is not None
    assert controller.char_supported.value == supported_transition_configuration(
        _iid(controller, controller.char_brightness),
        _iid(controller, controller.char_color_temp),
    )
    assert controller.char_active_count.value == 0
    assert controller.char_control.value == ""


def test_controller_reuses_existing_characteristics(mock_driver: Any) -> None:
    """Characteristics the service already has are wired, not duplicated."""
    _, controller = _controller(
        mock_driver, extra_chars=list(adaptive_lighting.ADAPTIVE_LIGHTING_CHARS)
    )
    names = [char.display_name for char in controller.service.characteristics]
    for name in adaptive_lighting.ADAPTIVE_LIGHTING_CHARS:
        assert names.count(name) == 1


def test_controller_requires_colour_temperature(mock_driver: Any) -> None:
    """The configuration advertises iids that must already exist."""
    acc = Accessory(mock_driver, "Bare Light", aid=1)
    service = acc.add_preload_service("Lightbulb")
    with pytest.raises(ValueError, match="required for adaptive lighting"):
        AdaptiveLightingController(service)


async def test_controller_arms_a_transition_on_update_write(mock_driver: Any) -> None:
    """A real Home app write arms the transition and returns an ack."""
    _, controller = _controller(mock_driver)
    response = await _write_control(controller, TRANSITION_CONTROL_WRITE)

    assert controller.transition is not None
    assert controller.transition.curve
    assert controller.char_active_count.value == 1
    assert response is not None

    outer = tlv.decode_ordered(base64.b64decode(response))
    assert [tag for tag, _ in outer] == [TAG_UPDATE_TRANSITION]
    status = _status_response(base64.b64encode(outer[0][1]).decode())
    assert first_tlv_value(
        [(TAG_STATUS_IID, status[TAG_STATUS_IID])], TAG_STATUS_IID
    ) == encode_variable_uint(_iid(controller, controller.char_color_temp))
    assert decode_variable_uint(status[TAG_STATUS_TIME_SINCE_START]) == 0


async def test_controller_counts_elapsed_time_with_the_injected_clock(
    mock_driver: Any,
) -> None:
    """Reads report the time since the schedule started, not a frozen value."""
    now = [NOW_MILLIS]
    _, controller = _controller(mock_driver, clock=lambda: now[0])
    await _write_control(controller, TRANSITION_CONTROL_WRITE)

    now[0] += 5000
    status = _status_response(await _control_read(controller))
    assert decode_variable_uint(status[TAG_STATUS_TIME_SINCE_START]) == 5000


async def test_controller_answers_a_read_current_transition_request(
    mock_driver: Any,
) -> None:
    """A read request rebuilds the stored schedule for the Home app."""
    _, controller = _controller(mock_driver)
    await _write_control(controller, TRANSITION_CONTROL_WRITE)

    color_temp_iid = _iid(controller, controller.char_color_temp)
    request = base64.b64encode(
        encode_tlv(
            TAG_READ_CURRENT_TRANSITION,
            encode_tlv(TAG_CHARACTERISTIC_IID, encode_variable_uint(color_temp_iid)),
        )
    ).decode()
    response = await _write_control(controller, request)

    assert response is not None
    outer = tlv.decode_ordered(base64.b64decode(response))
    assert [tag for tag, _ in outer] == [TAG_READ_CURRENT_TRANSITION]
    rebuilt = tlv.decode_ordered(outer[0][1])
    assert first_tlv_value(rebuilt, TAG_CFG_PARAMETERS) is not None
    assert first_tlv_value(rebuilt, TAG_CFG_CURVE) is not None
    assert first_tlv_value(rebuilt, TAG_CFG_UPDATE_INTERVAL) is not None


async def test_controller_ignores_a_read_for_another_iid(mock_driver: Any) -> None:
    """A read request for an unknown characteristic gets no response."""
    _, controller = _controller(mock_driver)
    await _write_control(controller, TRANSITION_CONTROL_WRITE)

    request = base64.b64encode(
        encode_tlv(
            TAG_READ_CURRENT_TRANSITION,
            encode_tlv(TAG_CHARACTERISTIC_IID, encode_variable_uint(4000)),
        )
    ).decode()
    assert await _write_control(controller, request) is None


async def test_controller_disables_when_the_marker_is_missing(mock_driver: Any) -> None:
    """An update without the always-one marker disables adaptive lighting."""
    _, controller = _controller(mock_driver)
    await _write_control(controller, TRANSITION_CONTROL_WRITE)
    assert controller.transition is not None

    start = 1_700_000_000_000
    config = encode_tlv(
        TAG_CFG_PARAMETERS,
        encode_tlv(
            TAG_PARAM_TRANSITION_ID,
            b"\x00" * 16,
            TAG_PARAM_START_TIME,
            start.to_bytes(8, "little"),
        ),
        TAG_CFG_CURVE,
        encode_tlv_list(
            TAG_CURVE_ENTRY,
            [
                _curve_point(300.0, 1.0),
                _curve_point(400.0, 1.0, duration=60),
            ],
        ),
    )
    write = base64.b64encode(
        encode_tlv(TAG_UPDATE_TRANSITION, encode_tlv(TAG_CFG_IID, config))
    ).decode()
    response = await _write_control(controller, write)

    assert controller.transition is None
    assert controller.char_active_count.value == 0
    assert response == base64.b64encode(encode_tlv(TAG_UPDATE_TRANSITION, b"")).decode()


async def test_controller_disables_on_an_empty_write(mock_driver: Any) -> None:
    """Clearing the characteristic stops the transition."""
    _, controller = _controller(mock_driver)
    await _write_control(controller, TRANSITION_CONTROL_WRITE)

    assert await _write_control(controller, "") is None
    assert controller.transition is None
    assert controller.char_active_count.value == 0
    assert await _control_read(controller) == ""


async def test_controller_survives_a_malformed_write(mock_driver: Any) -> None:
    """Garbage in the characteristic does not kill the controller."""
    _, controller = _controller(mock_driver)
    await _write_control(controller, TRANSITION_CONTROL_WRITE)

    assert await _write_control(controller, "not base64!!") is None
    assert controller.transition is not None


# --- AdaptiveLightingController update loop ----------------------------------


class _FakeTimer:
    """Minimal stand-in for an asyncio timer handle."""

    def __init__(self, callback: Any) -> None:
        self.callback = callback
        self.delay: float | None = None
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    def cancelled(self) -> bool:
        return self._cancelled


class _FakeLoop:
    """Captures call_later timers so tests fire ticks manually."""

    def __init__(self) -> None:
        self.pending: list[_FakeTimer] = []

    def call_later(self, delay: float, callback: Any, *args: Any) -> _FakeTimer:
        timer = _FakeTimer(lambda: callback(*args))
        timer.delay = delay
        self.pending.append(timer)
        return timer

    def run_next(self) -> None:
        """Fire the oldest pending timer."""
        timer = self.pending.pop(0)
        assert not timer.cancelled()  # noqa: S101
        timer.callback()


def _looped_controller(
    mock_driver: Any,
    applied: list[int],
    now: list[int],
) -> tuple[_FakeLoop, AdaptiveLightingController]:
    """Build a controller with a fake loop and a recording apply callback."""
    loop = _FakeLoop()
    _, controller = _controller(
        mock_driver,
        clock=lambda: now[0],
        loop=loop,
        on_apply_temperature=applied.append,
    )
    return loop, controller


def _ramp_write() -> str:
    """A two point curve ramping 300 to 400 mireds over 60 seconds."""
    return _curve_write(
        [
            _curve_point(300.0, 0.0),
            _curve_point(400.0, 0.0, 60_000),
        ],
        [TAG_CFG_UPDATE_INTERVAL, encode_variable_uint(1000)],
    )


async def test_controller_applies_the_curve_once_on_arm(mock_driver: Any) -> None:
    """Arming evaluates the curve immediately and schedules the next tick."""
    now = [NOW_MILLIS]
    applied: list[int] = []
    loop, controller = _looped_controller(mock_driver, applied, now)

    await _write_control(controller, _ramp_write())

    assert applied == [300]
    timer = controller._update_timer
    assert isinstance(timer, _FakeTimer)  # noqa: S101
    assert timer.delay == 1.0
    assert len(loop.pending) == 1


async def test_controller_ticks_apply_new_points_and_reschedule(
    mock_driver: Any,
) -> None:
    """Each tick evaluates the curve at the current time and re-arms."""
    now = [NOW_MILLIS]
    applied: list[int] = []
    loop, controller = _looped_controller(mock_driver, applied, now)
    await _write_control(controller, _ramp_write())

    now[0] += 30_000
    loop.run_next()

    assert applied == [300, 350]
    assert controller._update_timer is not None
    assert len(loop.pending) == 1


async def test_controller_does_not_reapply_the_same_point(mock_driver: Any) -> None:
    """A tick that lands on the same mireds does not write again."""
    now = [NOW_MILLIS]
    applied: list[int] = []
    loop, controller = _looped_controller(mock_driver, applied, now)
    await _write_control(controller, _ramp_write())

    loop.run_next()
    loop.run_next()

    assert applied == [300]


async def test_controller_disables_at_the_end_of_the_curve(mock_driver: Any) -> None:
    """Running past the last curve point disables adaptive lighting."""
    now = [NOW_MILLIS]
    applied: list[int] = []
    loop, controller = _looped_controller(mock_driver, applied, now)
    await _write_control(controller, _ramp_write())

    now[0] += 60_001
    loop.run_next()

    assert controller.transition is None
    assert controller.char_active_count.value == 0
    assert controller._update_timer is None
    assert len(loop.pending) == 0


async def test_controller_disable_cancels_the_timer(mock_driver: Any) -> None:
    """Disabling stops the schedule instead of leaving a dangling timer."""
    now = [NOW_MILLIS]
    applied: list[int] = []
    loop, controller = _looped_controller(mock_driver, applied, now)
    await _write_control(controller, _ramp_write())
    assert controller._update_timer is not None

    await _write_control(controller, "")

    assert controller.transition is None
    assert controller._update_timer is None
    assert loop.pending[0].cancelled()


async def test_controller_stop_cancels_the_timer_but_keeps_the_transition(
    mock_driver: Any,
) -> None:
    """Tearing down pauses updates without dropping the reported status."""
    now = [NOW_MILLIS]
    applied: list[int] = []
    loop, controller = _looped_controller(mock_driver, applied, now)
    await _write_control(controller, _ramp_write())

    controller.stop()

    assert controller.transition is not None
    assert controller._update_timer is None
    assert await _control_read(controller) != ""

    now[0] += 30_000
    assert applied == [300]


async def test_controller_clamps_mireds_to_the_characteristic_range(
    mock_driver: Any,
) -> None:
    """Values outside 140-500 are clamped to the characteristic range."""
    now = [NOW_MILLIS]
    applied: list[int] = []
    loop, controller = _looped_controller(mock_driver, applied, now)
    await _write_control(
        controller,
        _curve_write(
            [
                _curve_point(600.0, 0.0),
                _curve_point(600.0, 0.0, 60_000),
            ]
        ),
    )
    assert applied == [500]

    controller.disable("test")
    applied.clear()
    await _write_control(
        controller,
        _curve_write(
            [
                _curve_point(100.0, 0.0),
                _curve_point(100.0, 0.0, 60_000),
            ]
        ),
    )
    assert applied == [140]


async def test_controller_applies_the_brightness_adjustment_factor(
    mock_driver: Any,
) -> None:
    """The curve factor shifts the temperature by the current brightness."""
    now = [NOW_MILLIS]
    applied: list[int] = []
    loop, controller = _looped_controller(mock_driver, applied, now)
    controller.char_brightness.set_value(50, should_notify=False)

    await _write_control(
        controller,
        _curve_write(
            [
                _curve_point(300.0, 1.0),
                _curve_point(300.0, 1.0, 60_000),
            ]
        ),
    )

    # multiplier = clamp(50, 10, 100) = 50 -> 300 + 1.0 * 50 = 350
    assert applied == [350]


async def test_controller_client_colour_write_disarms_and_forwards(
    mock_driver: Any,
) -> None:
    """A client write to ColorTemperature disables and reaches the old setter."""
    acc = Accessory(mock_driver, "Test Light", aid=1)
    service = acc.add_preload_service("Lightbulb", ["Brightness", "ColorTemperature"])
    received: list[int] = []
    service.configure_char("ColorTemperature", setter_callback=received.append)
    now = [NOW_MILLIS]
    loop = _FakeLoop()
    applied: list[int] = []
    controller = AdaptiveLightingController(
        service, clock=lambda: now[0], loop=loop, on_apply_temperature=applied.append
    )
    await _write_control(controller, _ramp_write())
    assert controller.transition is not None

    await _colour_write(controller, 400)

    assert controller.transition is None
    assert controller.char_active_count.value == 0
    assert controller._update_timer is None
    assert received == [400]


async def test_controller_own_apply_does_not_disarm(mock_driver: Any) -> None:
    """The controller's own colour writes keep the schedule running."""
    acc = Accessory(mock_driver, "Test Light", aid=1)
    service = acc.add_preload_service("Lightbulb", ["Brightness", "ColorTemperature"])
    received: list[int] = []
    service.configure_char("ColorTemperature", setter_callback=received.append)
    now = [NOW_MILLIS]
    applied: list[int] = []

    def apply(mireds: int) -> None:
        applied.append(mireds)
        controller.char_color_temp.set_value(mireds, should_notify=False)

    controller = AdaptiveLightingController(
        service,
        clock=lambda: now[0],
        loop=_FakeLoop(),
        on_apply_temperature=apply,
    )
    await _write_control(controller, _ramp_write())

    assert controller.transition is not None
    assert received == []


# --- AdaptiveLightingController persistence -----------------------------------


async def test_controller_persists_the_transition_on_arm(mock_driver: Any) -> None:
    """Arming writes the transition dict into the accessory state."""
    mock_driver.accessory_states.clear()
    persist_before = mock_driver.persist_calls
    _, controller = _controller(mock_driver)

    await _write_control(controller, _ramp_write())

    stored = mock_driver.accessory_states[1][adaptive_lighting.STATE_KEY]
    assert stored["update_interval"] == 1000
    assert stored["curve"]
    assert mock_driver.persist_calls > persist_before


async def test_controller_clears_the_stored_transition_on_disable(
    mock_driver: Any,
) -> None:
    """Disabling removes the saved transition so a restart stays off."""
    mock_driver.accessory_states.clear()
    _, controller = _controller(mock_driver)
    await _write_control(controller, _ramp_write())
    assert adaptive_lighting.STATE_KEY in mock_driver.accessory_states[1]

    await _write_control(controller, "")

    assert adaptive_lighting.STATE_KEY not in mock_driver.accessory_states[1]


async def test_controller_restore_rearms_a_still_valid_transition(
    mock_driver: Any,
) -> None:
    """A restart restores the schedule and resumes applying it."""
    mock_driver.accessory_states.clear()
    now = [NOW_MILLIS]
    _, first = _controller(mock_driver, clock=lambda: now[0])
    await _write_control(first, _ramp_write())

    applied: list[int] = []
    loop = _FakeLoop()
    _, second = _controller(
        mock_driver,
        clock=lambda: now[0],
        loop=loop,
        on_apply_temperature=applied.append,
    )
    second.restore()

    assert second.transition is not None
    assert applied == [300]
    assert second._update_timer is not None


async def test_controller_restore_discards_an_expired_transition(
    mock_driver: Any,
) -> None:
    """A curve that already ended is dropped instead of restored."""
    mock_driver.accessory_states.clear()
    now = [NOW_MILLIS]
    _, first = _controller(mock_driver, clock=lambda: now[0])
    await _write_control(first, _ramp_write())

    now[0] += 120_000
    _, second = _controller(mock_driver, clock=lambda: now[0])
    second.restore()

    assert second.transition is None
    assert adaptive_lighting.STATE_KEY not in mock_driver.accessory_states[1]


def test_controller_restore_discards_an_unreadable_transition(
    mock_driver: Any,
) -> None:
    """A corrupt stored value is cleared without breaking the accessory."""
    mock_driver.accessory_states.clear()
    mock_driver.accessory_states[1] = {adaptive_lighting.STATE_KEY: {"bogus": 1}}
    _, controller = _controller(mock_driver)

    controller.restore()

    assert controller.transition is None
    assert adaptive_lighting.STATE_KEY not in mock_driver.accessory_states[1]


def test_controller_restore_does_nothing_without_a_stored_transition(
    mock_driver: Any,
) -> None:
    """A fresh accessory has nothing to restore."""
    mock_driver.accessory_states.clear()
    _, controller = _controller(mock_driver)

    controller.restore()

    assert controller.transition is None


# --- AdaptiveLightingController review fixes (B1) ------------------------------


async def test_controller_rejects_a_schedule_with_too_few_points(
    mock_driver: Any,
) -> None:
    """A curve under two points fails the write and keeps the old schedule."""
    _, controller = _controller(mock_driver)
    await _write_control(controller, _ramp_write())
    armed = controller.transition
    assert armed is not None

    short = _curve_write([_curve_point(300.0, 0.0)])
    with pytest.raises(ValueError, match="incomplete"):
        await _write_control(controller, short)

    assert controller.transition is armed
    assert controller.char_active_count.value == 1


async def test_controller_ignores_an_undecodable_read_request(mock_driver: Any) -> None:
    """A malformed read request is skipped without failing the whole write."""
    _, controller = _controller(mock_driver)
    await _write_control(controller, _ramp_write())

    request = base64.b64encode(
        encode_tlv(TAG_READ_CURRENT_TRANSITION, b"\xff\x01")
    ).decode()
    assert await _write_control(controller, request) is None
    assert controller.transition is not None


def test_iid_requires_an_attached_accessory() -> None:
    """Advertising iids is impossible while the service has no accessory."""
    service = Service(uuid4(), "Lightbulb")
    loader = get_loader()
    for name in (
        "On",
        "Brightness",
        "ColorTemperature",
        *adaptive_lighting.ADAPTIVE_LIGHTING_CHARS,
    ):
        service.add_characteristic(loader.get_char(name))

    with pytest.raises(ValueError, match="not attached"):
        AdaptiveLightingController(service)


async def test_update_interval_is_clamped_to_the_timer_limit(mock_driver: Any) -> None:
    """An absurd update interval cannot overflow the asyncio timer."""
    now = [NOW_MILLIS]
    applied: list[int] = []
    loop, controller = _looped_controller(mock_driver, applied, now)

    await _write_control(
        controller,
        _curve_write(
            [_curve_point(300.0, 0.0), _curve_point(400.0, 0.0, 60_000)],
            [TAG_CFG_UPDATE_INTERVAL, encode_variable_uint(0xFFFFFFFF)],
        ),
    )

    timer = controller._update_timer
    assert isinstance(timer, _FakeTimer)  # noqa: S101
    assert timer.delay == (2**31 - 1) / 1000


# --- AdaptiveLightingController notifications (B2) -----------------------------


async def test_controller_notifies_active_transition_count(mock_driver: Any) -> None:
    """Arming and disabling push ActiveTransitionCount events."""
    _, controller = _controller(mock_driver)
    count_iid = _iid(controller, controller.char_active_count)

    with patch.object(mock_driver, "publish") as publish:
        await _write_control(controller, _ramp_write())
        # Re-arming while the count is already 1 does not re-notify.
        await _write_control(controller, _ramp_write())
        controller.disable("test")

    events = [
        call.args[0]
        for call in publish.call_args_list
        if call.args[0].get(HAP_REPR_IID) == count_iid
    ]
    assert [event[HAP_REPR_VALUE] for event in events] == [1, 0]


def test_example_applies_temperature_with_one_notification(
    mock_driver: Any,
) -> None:
    """The example notifies subscribers once per applied point."""
    example = (
        pathlib.Path(__file__).parents[1] / "accessories" / "adaptive_lightbulb.py"
    )
    spec = importlib.util.spec_from_file_location("adaptive_lightbulb_example", example)
    assert spec is not None and spec.loader is not None  # noqa: S101
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    bulb = module.LightBulb(mock_driver, "Lightbulb")
    with patch.object(mock_driver, "publish") as publish:
        bulb._apply_temperature(300)

    assert bulb.char_ct.value == 300
    events = [call.args[0] for call in publish.call_args_list]
    assert len(events) == 1
    assert events[0][HAP_REPR_VALUE] == 300


# --- AdaptiveLightingController review fixes (B3) -----------------------------


async def test_controller_treats_zero_brightness_as_a_real_value(
    mock_driver: Any,
) -> None:
    """Brightness 0 clamps to min_multiplier instead of reading as missing."""
    now = [NOW_MILLIS]
    applied: list[int] = []
    _, controller = _looped_controller(mock_driver, applied, now)
    controller.char_brightness.set_value(0, should_notify=False)

    await _write_control(
        controller,
        _curve_write(
            [_curve_point(300.0, -10.0), _curve_point(400.0, -10.0, 60_000)],
            [TAG_CFG_UPDATE_INTERVAL, encode_variable_uint(1000)],
        ),
    )

    # multiplier = min_multiplier (10): 300 + (-10 * 10) = 200 mireds.
    # Treating 0 as absent would use max_multiplier (100) and clamp to 140.
    assert applied == [200]


async def test_future_start_time_does_not_disarm_the_transition(
    mock_driver: Any,
) -> None:
    """Interpolation is relative to the parse time, not to start_time.

    ``parse_transition_update`` stores ``time_millis_offset = now -
    start_millis`` and ``interpolate_point`` evaluates ``now - offset -
    start_millis``, so the start time cancels out: a schedule whose start
    lies in the future still applies from the moment it was written.
    """
    now = [NOW_MILLIS]
    applied: list[int] = []
    _, controller = _looped_controller(mock_driver, applied, now)

    await _write_control(
        controller,
        _curve_write(
            [_curve_point(300.0, 0.0), _curve_point(400.0, 0.0, 60_000)],
            start_time=(NOW_MILLIS + 3_600_000 - adaptive_lighting.EPOCH_MILLIS_2001),
        ),
    )

    assert controller.transition is not None
    assert applied == [300]


async def test_controller_restore_is_a_noop_after_stop(mock_driver: Any) -> None:
    """After teardown the controller stays disarmed and keeps the state."""
    mock_driver.accessory_states.clear()
    now = [NOW_MILLIS]
    _, first = _controller(mock_driver, clock=lambda: now[0])
    await _write_control(first, _ramp_write())

    _, second = _controller(mock_driver, clock=lambda: now[0])
    second.stop()
    second.restore()

    assert second.transition is None
    assert adaptive_lighting.STATE_KEY in mock_driver.accessory_states[1]


# --- AdaptiveLightingController consumer hooks (P0) -----------------------------


async def test_controller_update_now_applies_the_current_point(
    mock_driver: Any,
) -> None:
    """update_now evaluates the curve immediately, outside the tick schedule."""
    now = [NOW_MILLIS]
    applied: list[int] = []
    _, controller = _looped_controller(mock_driver, applied, now)
    await _write_control(controller, _ramp_write())
    assert applied == [300]

    now[0] += 30_000
    controller.update_now()
    assert applied == [300, 350]

    # A repeated call at the same instant is deduplicated.
    controller.update_now()
    assert applied == [300, 350]

    # A stopped controller ignores it entirely.
    controller.stop()
    now[0] += 30_000
    controller.update_now()
    assert applied == [300, 350]


async def test_controller_discard_applied_forces_a_rewrite(mock_driver: Any) -> None:
    """discard_applied makes the next evaluation rewrite the same mireds."""
    now = [NOW_MILLIS]
    applied: list[int] = []
    loop, controller = _looped_controller(mock_driver, applied, now)
    await _write_control(controller, _ramp_write())

    loop.run_next()
    assert applied == [300]

    controller.discard_applied()
    loop.run_next()
    assert applied == [300, 300]


# --- AdaptiveLightingController edge cases ------------------------------------


async def test_controller_delegate_sees_the_writers_context(
    mock_driver: Any,
) -> None:
    """A delegate on ColorTemperature gets the writer's address via the context.

    The delegate context replaces the removed ``sender_client_addr`` magic
    parameter: the write still disarms the schedule and still applies.
    """
    acc = Accessory(mock_driver, "Test Light", aid=1)
    service = acc.add_preload_service("Lightbulb", ["Brightness", "ColorTemperature"])
    received: list[tuple[int, Any, Any]] = []

    class Recorder(CharacteristicDelegate):
        async def on_get(self, context: CharReadContext) -> Any:
            return context.characteristic.value

        async def on_set(self, value: Any, context: CharWriteContext) -> Any:
            received.append((value, context.client_addr, context.connection))

    service.configure_char("ColorTemperature", delegate=Recorder())
    controller = AdaptiveLightingController(service, clock=lambda: NOW_MILLIS)
    await _write_control(controller, _ramp_write())
    assert controller.transition is not None

    await _colour_write(controller, 400, ("192.0.2.1", 12345))

    assert controller.transition is None
    assert received == [
        (400, ("192.0.2.1", 12345), connection_of(("192.0.2.1", 12345)))
    ]


async def test_controller_colour_write_without_a_previous_setter(
    mock_driver: Any,
) -> None:
    """With no configured setter the gate just disarms."""
    _, controller = _controller(mock_driver)
    await _write_control(controller, _ramp_write())

    assert await _colour_write(controller, 400) is None
    assert controller.transition is None


async def test_controller_gate_skips_disarm_while_applying(mock_driver: Any) -> None:
    """The service gate does not disarm while the controller applies itself."""
    acc = Accessory(mock_driver, "Test Light", aid=1)
    service = acc.add_preload_service("Lightbulb", ["Brightness", "ColorTemperature"])
    received: list[int] = []
    service.configure_char("ColorTemperature", setter_callback=received.append)
    controller = AdaptiveLightingController(
        service, clock=lambda: NOW_MILLIS, loop=_FakeLoop()
    )
    await _write_control(controller, _ramp_write())
    assert controller.transition is not None

    controller.applying = True
    await _colour_write(controller, 300)
    assert controller.transition is not None
    assert received == [300]

    controller.applying = False
    await _colour_write(controller, 400)
    assert controller.transition is None
    assert received == [300, 400]


def test_controller_refuses_a_service_that_has_a_delegate(mock_driver: Any) -> None:
    """The controller owns the service gate: a service delegate conflicts."""
    acc = Accessory(mock_driver, "Test Light", aid=1)
    service = acc.add_preload_service("Lightbulb", ["Brightness", "ColorTemperature"])

    class Gate(ServiceDelegate):
        async def on_set(
            self, values: Mapping[Characteristic, Any], context: ServiceWriteContext
        ) -> None:
            return None

    service.delegate = Gate()
    with pytest.raises(ValueError, match="service gate"):
        AdaptiveLightingController(service, clock=lambda: NOW_MILLIS)


def test_controller_wiring_is_delegate_based(mock_driver: Any) -> None:
    """The controller wires no legacy callbacks, so it never trips its warning."""
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        _, controller = _controller(mock_driver)

    # Not the legacy callback wrappers: the controller wires delegates only,
    # so it never trips its own deprecation warning.
    assert not isinstance(
        controller.char_control.delegate, _LegacyCallbackDelegateWrapper
    )
    assert not isinstance(controller.service.delegate, _LegacySetterDelegateWrapper)


def test_controller_requires_an_accessory_for_new_characteristics() -> None:
    """A detached service cannot grow the adaptive characteristics."""
    service = Service(uuid4(), "Lightbulb")
    loader = get_loader()
    for name in ("Brightness", "ColorTemperature"):
        service.add_characteristic(loader.get_char(name))

    with pytest.raises(ValueError, match="not attached"):
        AdaptiveLightingController(service)


def test_iid_requires_an_assigned_characteristic(mock_driver: Any) -> None:
    """A characteristic the accessory never numbered has no iid."""
    _, controller = _controller(mock_driver)

    with pytest.raises(ValueError, match="has no iid"):
        controller._iid(get_loader().get_char("Name"))


async def test_controller_skips_unknown_transition_control_records(
    mock_driver: Any,
) -> None:
    """Records with unrelated tags are ignored, not answered."""
    _, controller = _controller(mock_driver)
    await _write_control(controller, _ramp_write())

    write = base64.b64encode(encode_tlv(0x07, b"\x01")).decode()
    assert await _write_control(controller, write) is None
    assert controller.transition is not None


async def test_controller_rejects_a_malformed_update_payload(mock_driver: Any) -> None:
    """An update record that is not TLV fails the write loudly."""
    _, controller = _controller(mock_driver)
    write = base64.b64encode(encode_tlv(TAG_UPDATE_TRANSITION, b"\x05")).decode()

    with pytest.raises(ValueError, match="malformed transition update"):
        await _write_control(controller, write)


async def test_controller_rejects_an_unparsable_schedule(mock_driver: Any) -> None:
    """A schedule parse_transition_update refuses fails the write."""
    _, controller = _controller(mock_driver)
    write = _curve_write(
        [_curve_point(math.nan, 0.0), _curve_point(400.0, 0.0, 60_000)]
    )

    with pytest.raises(ValueError, match="could not parse"):
        await _write_control(controller, write)


async def test_controller_read_request_without_a_transition(mock_driver: Any) -> None:
    """A read request while disarmed produces no response."""
    _, controller = _controller(mock_driver)
    request = base64.b64encode(
        encode_tlv(
            TAG_READ_CURRENT_TRANSITION,
            encode_tlv(TAG_CHARACTERISTIC_IID, b"\x01"),
        )
    ).decode()

    assert await _write_control(controller, request) is None


async def test_controller_ignores_an_empty_read_request(mock_driver: Any) -> None:
    """A read record with an empty payload is skipped."""
    _, controller = _controller(mock_driver)
    await _write_control(controller, _ramp_write())

    request = base64.b64encode(encode_tlv(TAG_READ_CURRENT_TRANSITION, b"")).decode()
    assert await _write_control(controller, request) is None


async def test_controller_uses_max_multiplier_without_brightness(
    mock_driver: Any,
) -> None:
    """A missing brightness value falls back to the curve's max factor."""
    now = [NOW_MILLIS]
    applied: list[int] = []
    _, controller = _looped_controller(mock_driver, applied, now)
    controller.char_brightness.value = None

    await _write_control(
        controller,
        _curve_write([_curve_point(300.0, -1.0), _curve_point(400.0, -1.0, 60_000)]),
    )

    # multiplier = max_multiplier (100): 300 + (-1.0 * 100) = 200 mireds.
    assert applied == [200]


def test_controller_disable_without_a_transition_is_a_noop(
    mock_driver: Any,
) -> None:
    """Disabling an idle controller does not touch persistence."""
    mock_driver.accessory_states.clear()
    persist_before = mock_driver.persist_calls
    _, controller = _controller(mock_driver)

    controller.disable("nothing running")

    assert controller.transition is None
    assert mock_driver.persist_calls == persist_before


async def test_controller_without_an_aid_never_persists(mock_driver: Any) -> None:
    """An accessory still waiting for its aid keeps everything in memory."""
    acc = Accessory(mock_driver, "No Aid")
    service = acc.add_preload_service("Lightbulb", ["Brightness", "ColorTemperature"])
    persist_before = mock_driver.persist_calls
    controller = AdaptiveLightingController(service, clock=lambda: NOW_MILLIS)

    await _write_control(controller, _ramp_write())
    assert controller.transition is not None
    controller.restore()
    controller._clear_stored_transition(acc)

    assert mock_driver.persist_calls == persist_before


def test_clear_stored_transition_without_a_key_skips_persist(
    mock_driver: Any,
) -> None:
    """Clearing an absent stored transition does not write state."""
    mock_driver.accessory_states.clear()
    persist_before = mock_driver.persist_calls
    _, controller = _controller(mock_driver)
    accessory = controller.service.broker
    assert accessory is not None  # noqa: S101

    controller._clear_stored_transition(accessory)

    assert mock_driver.persist_calls == persist_before


def _schedule_config(with_marker: bool = True) -> bytes:
    """A minimal valid configuration, with or without the disable marker."""
    parameters = encode_tlv(
        TAG_PARAM_TRANSITION_ID,
        b"\x00" * 16,
        TAG_PARAM_START_TIME,
        (1_700_000_000_000).to_bytes(8, "little"),
    )
    records: list[int | bytes] = [
        TAG_CFG_PARAMETERS,
        parameters,
        TAG_CFG_CURVE,
        encode_tlv_list(
            TAG_CURVE_ENTRY,
            [_curve_point(300.0, 0.0), _curve_point(400.0, 0.0, 60_000)],
        ),
    ]
    if with_marker:
        records[2:2] = [TAG_CFG_UNKNOWN_3, b"\x01"]
    return encode_tlv(*records)


def _update_write(update: bytes) -> str:
    """Wrap a raw update payload, the value of the TAG_UPDATE_TRANSITION record."""
    return base64.b64encode(encode_tlv(TAG_UPDATE_TRANSITION, update)).decode()


async def test_controller_arms_with_records_before_the_configuration(
    mock_driver: Any,
) -> None:
    """Records ahead of TAG_CFG_IID do not hide the configuration."""
    _, controller = _controller(mock_driver)
    update = encode_tlv(0x07, b"") + encode_tlv(TAG_CFG_IID, _schedule_config())

    await _write_control(controller, _update_write(update))

    assert controller.transition is not None


async def test_controller_decoy_record_cannot_fake_the_disable_marker(
    mock_driver: Any,
) -> None:
    """A 0x03 marker outside the configuration does not keep it armed."""
    _, controller = _controller(mock_driver)
    await _write_control(controller, _ramp_write())
    assert controller.transition is not None

    decoy = encode_tlv(0x07, encode_tlv(0x03, b"\x01"))
    update = decoy + encode_tlv(TAG_CFG_IID, _schedule_config(with_marker=False))
    await _write_control(controller, _update_write(update))

    assert controller.transition is None
