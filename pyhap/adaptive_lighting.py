"""Codec and interpolator for HomeKit Adaptive Lighting schedules.

Apple's Adaptive Lighting pushes a ``TransitionControl`` characteristic
whose value is a base64 TLV8 schedule: a list of curve points covering
about 24 hours, each carrying a colour temperature in mireds, a
brightness adjustment factor and the timing until the next point. This
module decodes that schedule and evaluates it at a given moment.

The wire format is not documented by Apple; the implementation follows
the reference behaviour of HAP-NodeJS:
https://github.com/homebridge/HAP-NodeJS/blob/latest/src/lib/controller/AdaptiveLightingController.ts

This is protocol code only: evaluating the schedule at a moment and
wiring it to the Lightbulb service is provided by
:class:`AdaptiveLightingController`; scheduling evaluations, writing
values to accessories and persisting state are left to the consumer.
"""

import base64
from collections.abc import Callable, Mapping
from dataclasses import dataclass
import logging
import math
import struct
import time
from typing import TYPE_CHECKING, Any, Protocol

from pyhap import tlv
from pyhap.characteristic import Characteristic
from pyhap.context import CharReadContext, CharWriteContext, ServiceWriteContext
from pyhap.delegates import CharacteristicDelegate, ServiceDelegate
from pyhap.service import Service

if TYPE_CHECKING:
    from pyhap.accessory import Accessory

_LOGGER = logging.getLogger(__name__)

CHAR_ACTIVE_TRANSITION_COUNT = "ActiveTransitionCount"
CHAR_TRANSITION_CONTROL = "TransitionControl"
CHAR_SUPPORTED_TRANSITION_CONFIGURATION = "SupportedTransitionConfiguration"

ADAPTIVE_LIGHTING_CHARS = (
    CHAR_ACTIVE_TRANSITION_COUNT,
    CHAR_TRANSITION_CONTROL,
    CHAR_SUPPORTED_TRANSITION_CONFIGURATION,
)

EMPTY_TLV_TYPE = 0x00

# SupportedCharacteristicValueTransitionConfigurations
TAG_SUPPORTED_TRANSITION_CONFIGURATION = 0x01
TAG_CHARACTERISTIC_IID = 0x01
TAG_TRANSITION_TYPE = 0x02
TRANSITION_TYPE_BRIGHTNESS = 0x01
TRANSITION_TYPE_COLOR_TEMPERATURE = 0x02

# TransitionControl
TAG_READ_CURRENT_TRANSITION = 0x01
TAG_UPDATE_TRANSITION = 0x02

# ValueTransitionConfiguration
TAG_CFG_IID = 0x01
TAG_CFG_PARAMETERS = 0x02
TAG_CFG_UNKNOWN_3 = 0x03
TAG_CFG_CURVE = 0x05
TAG_CFG_UPDATE_INTERVAL = 0x06
TAG_CFG_NOTIFY_THRESHOLD = 0x08

# ValueTransitionParameters
TAG_PARAM_TRANSITION_ID = 0x01
TAG_PARAM_START_TIME = 0x02

# TransitionCurveConfiguration
TAG_CURVE_ENTRY = 0x01
TAG_CURVE_ADJUSTMENT_IID = 0x02
TAG_CURVE_MULTIPLIER_RANGE = 0x03
TAG_RANGE_MIN = 0x01
TAG_RANGE_MAX = 0x02

# TransitionEntry
TAG_ENTRY_ADJUSTMENT_FACTOR = 0x01
TAG_ENTRY_VALUE = 0x02
TAG_ENTRY_TRANSITION_OFFSET = 0x03
TAG_ENTRY_DURATION = 0x04

# ValueTransitionConfigurationResponse
TAG_RESPONSE_STATUS = 0x01
TAG_STATUS_IID = 0x01
TAG_STATUS_PARAMETERS = 0x02
TAG_STATUS_TIME_SINCE_START = 0x03

# HAP timestamps count from 2001-01-01, the Unix epoch counts from 1970-01-01.
EPOCH_MILLIS_2001 = 978307200000

# An update interval of zero would reschedule the timer immediately forever.
MIN_UPDATE_INTERVAL = 1000

# Key of the saved transition inside ``driver.accessory_state(aid)``.
STATE_KEY = "adaptive_lighting"

# asyncio timers overflow past this delay; the curve never asks for more.
MAX_UPDATE_INTERVAL_MS = (2**31) - 1


class _UpdateTimer(Protocol):
    """The part of an ``asyncio`` timer handle the controller uses."""

    def cancel(self) -> None: ...


class _UpdateLoop(Protocol):
    """The part of an event loop the controller uses to schedule updates."""

    def call_later(
        self, delay: float, callback: Callable[..., Any], *args: Any
    ) -> _UpdateTimer: ...


def encode_variable_uint(value: int) -> bytes:
    """Encode an unsigned int in the smallest little-endian width HAP accepts."""
    if value < 0:
        raise ValueError("value must not be negative")
    if value <= 0xFF:
        return value.to_bytes(1, "little")
    if value <= 0xFFFF:
        return value.to_bytes(2, "little")
    if value <= 0xFFFFFFFF:
        return value.to_bytes(4, "little")
    raise ValueError("value does not fit in 32 bits")


def decode_variable_uint(value: bytes) -> int:
    """Decode a variable width little-endian unsigned int."""
    return int.from_bytes(value, "little")


def encode_tlv(*args: int | bytes) -> bytes:
    """Encode tag/value pairs, splitting values longer than 255 bytes.

    Tags are given as ints and values as bytes, alternating. The result is
    the raw TLV8 record sequence; see :func:`pyhap.tlv.decode_ordered` for
    the matching decoder.
    """
    return tlv.encode(*[bytes((arg,)) if isinstance(arg, int) else arg for arg in args])


def encode_tlv_list(tag: int, entries: list[bytes]) -> bytes:
    """Encode repeated entries under one tag, separated by the empty-TLV delimiter."""
    if not entries:
        return encode_tlv(tag, b"")
    parts: list[bytes] = []
    for position, entry in enumerate(entries):
        if position:
            parts.append(encode_tlv(EMPTY_TLV_TYPE, b""))
        parts.append(encode_tlv(tag, entry))
    return b"".join(parts)


def first_tlv_value(entries: list[tuple[int, bytes]], tag: int) -> bytes | None:
    """Return the first value for a tag, or None."""
    return next((value for entry_tag, value in entries if entry_tag == tag), None)


def supported_transition_configuration(
    brightness_iid: int, color_temperature_iid: int
) -> str:
    """Build the base64 value advertising which characteristics support transitions."""
    return base64.b64encode(
        encode_tlv_list(
            TAG_SUPPORTED_TRANSITION_CONFIGURATION,
            [
                encode_tlv(
                    TAG_CHARACTERISTIC_IID,
                    encode_variable_uint(brightness_iid),
                    TAG_TRANSITION_TYPE,
                    bytes((TRANSITION_TYPE_BRIGHTNESS,)),
                ),
                encode_tlv(
                    TAG_CHARACTERISTIC_IID,
                    encode_variable_uint(color_temperature_iid),
                    TAG_TRANSITION_TYPE,
                    bytes((TRANSITION_TYPE_COLOR_TEMPERATURE,)),
                ),
            ],
        )
    ).decode()


@dataclass(slots=True)
class CurveEntry:
    """One point of the 24 hour schedule Apple sends."""

    temperature: float  # mireds
    brightness_adjustment_factor: float
    transition_time: int  # milliseconds since the previous entry
    duration: int  # milliseconds this value is held before interpolating


@dataclass(slots=True)
class ActiveTransition:
    """The schedule currently driving a light."""

    transition_id: bytes
    parameters: bytes
    start_millis: int  # unix millis, in the controller's clock
    time_millis_offset: int  # our clock minus the controller's clock
    curve: list[CurveEntry]
    update_interval: int
    notify_threshold: int
    min_multiplier: int
    max_multiplier: int

    def to_dict(self) -> dict[str, Any]:
        """Serialise the transition so it survives a restart."""
        return {
            "transition_id": self.transition_id.hex(),
            "parameters": self.parameters.hex(),
            "start_millis": self.start_millis,
            "time_millis_offset": self.time_millis_offset,
            "update_interval": self.update_interval,
            "notify_threshold": self.notify_threshold,
            "min_multiplier": self.min_multiplier,
            "max_multiplier": self.max_multiplier,
            "curve": [
                [
                    entry.temperature,
                    entry.brightness_adjustment_factor,
                    entry.transition_time,
                    entry.duration,
                ]
                for entry in self.curve
            ],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ActiveTransition":
        """Rebuild a stored transition."""
        return cls(
            transition_id=bytes.fromhex(data["transition_id"]),
            parameters=bytes.fromhex(data["parameters"]),
            start_millis=data["start_millis"],
            time_millis_offset=data["time_millis_offset"],
            curve=[CurveEntry(*entry) for entry in data["curve"]],
            update_interval=data["update_interval"],
            notify_threshold=data["notify_threshold"],
            min_multiplier=data["min_multiplier"],
            max_multiplier=data["max_multiplier"],
        )


def parse_transition_control(
    value: str, *, now_millis: int | None = None
) -> ActiveTransition | None:
    """Parse an UpdateValueTransitionConfiguration write from the Home app.

    :param value: The base64 value written to the TransitionControl characteristic.
    :param now_millis: The current time in unix millis; defaults to the wall clock.
        Pass an explicit value to make parsing deterministic.
    """
    try:
        raw = base64.b64decode(value, validate=True)
    except ValueError:
        return None
    update = first_tlv_value(tlv.decode_ordered(raw), TAG_UPDATE_TRANSITION)
    if not update:
        return None
    return parse_transition_update(update, now_millis=now_millis)


def parse_transition_update(
    update: bytes, *, now_millis: int | None = None
) -> ActiveTransition | None:
    """Parse the VALUE_TRANSITION_CONFIGURATION payload of an update write.

    :param update: The TLV8 payload carried under the update tag.
    :param now_millis: The current time in unix millis; defaults to the wall clock.
    """
    configuration_raw = first_tlv_value(tlv.decode_ordered(update), TAG_CFG_IID)
    if configuration_raw is None:
        return None
    configuration = tlv.decode_ordered(configuration_raw)
    parameters_raw = first_tlv_value(configuration, TAG_CFG_PARAMETERS)
    curve_raw = first_tlv_value(configuration, TAG_CFG_CURVE)
    if not parameters_raw or not curve_raw:
        return None

    parameters = tlv.decode_ordered(parameters_raw)
    start_time = first_tlv_value(parameters, TAG_PARAM_START_TIME)
    transition_id = first_tlv_value(parameters, TAG_PARAM_TRANSITION_ID)
    if not start_time or not transition_id or len(start_time) != 8:
        return None
    start_millis = struct.unpack("<Q", start_time)[0] + EPOCH_MILLIS_2001

    curve_entries = tlv.decode_ordered(curve_raw)
    curve: list[CurveEntry] = []
    for tag, raw in curve_entries:
        if tag != TAG_CURVE_ENTRY:
            continue
        entry = tlv.decode_ordered(raw)
        factor = first_tlv_value(entry, TAG_ENTRY_ADJUSTMENT_FACTOR)
        value_raw = first_tlv_value(entry, TAG_ENTRY_VALUE)
        if not factor or not value_raw or len(factor) != 4 or len(value_raw) != 4:
            _LOGGER.warning("Adaptive lighting curve entry is incomplete")
            continue
        temperature = struct.unpack("<f", value_raw)[0]
        adjustment_factor = struct.unpack("<f", factor)[0]
        if not math.isfinite(temperature) or not math.isfinite(adjustment_factor):
            raise ValueError("adaptive lighting curve entry is not finite")
        offset_raw = first_tlv_value(entry, TAG_ENTRY_TRANSITION_OFFSET)
        duration_raw = first_tlv_value(entry, TAG_ENTRY_DURATION)
        # On the wire the duration of an entry is the hold time of the
        # *previous* curve point, matching the reference implementation.
        if curve and duration_raw:
            curve[-1].duration = decode_variable_uint(duration_raw)
        curve.append(
            CurveEntry(
                temperature=temperature,
                brightness_adjustment_factor=adjustment_factor,
                transition_time=(decode_variable_uint(offset_raw) if offset_raw else 0),
                duration=0,
            )
        )
    if len(curve) < 2:
        return None

    min_multiplier, max_multiplier = 10, 100
    if multiplier_raw := first_tlv_value(configuration, TAG_CURVE_MULTIPLIER_RANGE):
        try:
            multiplier = tlv.decode_ordered(multiplier_raw)
        except ValueError:
            multiplier = []
        if (raw_min := first_tlv_value(multiplier, TAG_RANGE_MIN)) is not None:
            min_multiplier = decode_variable_uint(raw_min)
        if (raw_max := first_tlv_value(multiplier, TAG_RANGE_MAX)) is not None:
            max_multiplier = decode_variable_uint(raw_max)

    update_interval_raw = first_tlv_value(configuration, TAG_CFG_UPDATE_INTERVAL)
    notify_threshold_raw = first_tlv_value(configuration, TAG_CFG_NOTIFY_THRESHOLD)

    now = int(time.time() * 1000) if now_millis is None else now_millis
    return ActiveTransition(
        transition_id=transition_id,
        parameters=parameters_raw,
        start_millis=start_millis,
        time_millis_offset=now - start_millis,
        curve=curve,
        update_interval=(
            max(MIN_UPDATE_INTERVAL, decode_variable_uint(update_interval_raw))
            if update_interval_raw
            else 60000
        ),
        notify_threshold=(
            decode_variable_uint(notify_threshold_raw)
            if notify_threshold_raw
            else 600000
        ),
        min_multiplier=min_multiplier,
        max_multiplier=max_multiplier,
    )


def interpolate_point(
    transition: ActiveTransition, now_millis: int
) -> tuple[float, float] | None:
    """Return (mired, brightness adjustment factor) for this moment.

    Both values are interpolated between the two surrounding curve points, so
    the factor does not jump when the curve moves on to the next point. None is
    returned past the end of the curve.
    """
    offset = now_millis - transition.time_millis_offset - transition.start_millis
    if offset < 0:
        return None

    lower_bound_time_offset = 0
    for index in range(len(transition.curve) - 1):
        lower = transition.curve[index]
        upper = transition.curve[index + 1]
        lower_bound_time_offset += lower.transition_time
        if offset >= lower_bound_time_offset:
            if (
                offset
                <= lower_bound_time_offset + lower.duration + upper.transition_time
            ):
                transition_offset = offset - lower_bound_time_offset
                if lower.duration and transition_offset <= lower.duration:
                    return lower.temperature, lower.brightness_adjustment_factor
                if not upper.transition_time:
                    return upper.temperature, upper.brightness_adjustment_factor
                percentage = (
                    transition_offset - lower.duration
                ) / upper.transition_time
                return (
                    lower.temperature
                    + (upper.temperature - lower.temperature) * percentage,
                    lower.brightness_adjustment_factor
                    + (
                        upper.brightness_adjustment_factor
                        - lower.brightness_adjustment_factor
                    )
                    * percentage,
                )
        lower_bound_time_offset += lower.duration
    return None


def interpolate(transition: ActiveTransition, now_millis: int) -> float | None:
    """Return the mired value for this moment, or None past the end of the curve."""
    point = interpolate_point(transition, now_millis)
    return None if point is None else point[0]


class _TransitionControlDelegate(CharacteristicDelegate):
    """Serve the ``TransitionControl`` characteristic through the controller.

    Reads answer the status of the running transition, writes arm, renew
    or stop the schedule and return the acknowledgement the writing
    connection reads back.
    """

    def __init__(self, controller: "AdaptiveLightingController") -> None:
        self._controller = controller

    async def on_get(self, context: CharReadContext) -> Any:
        return self._controller._build_control_response(context)

    async def on_set(self, value: Any, context: CharWriteContext) -> Any:
        return self._controller._handle_transition_control_write(value, context)


class _ColorWriteGate(ServiceDelegate):
    """Disarm adaptive lighting when a controller writes the colour itself.

    The gate of the lightbulb service: it sees every write of the
    service before the per-characteristic delegates run, so a write of
    ``ColorTemperature`` disarms the schedule while the write itself is
    still applied by the characteristic's own delegate or legacy setter.
    """

    def __init__(self, controller: "AdaptiveLightingController") -> None:
        self._controller = controller

    async def on_set(
        self, values: Mapping[Characteristic, Any], context: ServiceWriteContext
    ) -> None:
        controller = self._controller
        if not controller.applying and controller.char_color_temp in values:
            controller.disable("manual colour change")


class AdaptiveLightingController:
    """Drive a Lightbulb service from the schedule the Home app sends.

    Obtains (or creates) the ``ActiveTransitionCount``,
    ``TransitionControl`` and ``SupportedTransitionConfiguration``
    characteristics on the service, decodes the schedules the Home app
    writes to ``TransitionControl`` and keeps the active transition on
    :attr:`transition`.

    While a transition is armed the controller evaluates the curve every
    ``update_interval`` on the given event loop and reports the resulting
    colour temperature, in mireds, through ``on_apply_temperature``. The
    consumer is responsible for writing the value to the accessory and
    for notifying subscribers; persisting the transition across restarts
    is also left to the consumer.

    ``ActiveTransitionCount`` notifies subscribers when a schedule arms
    (1) and when it is disabled (0). The curve's ``notify_threshold`` is
    the minimum interval, in milliseconds, at which the Home app wants
    event notifications about the colour. The controller reports every
    applied point and leaves the notification pacing to the consumer,
    which owns the characteristic writes and their notifications.

    Everything the controller does runs on the driver's event loop:
    the delegates are invoked there, so ``loop`` must be ``driver.loop``
    and :meth:`restore` — which also reaches ``driver.async_persist`` —
    must be called from accessory code that already runs on that loop.
    ``loop.call_later`` is not thread-safe, so the controller cannot be
    armed or ticked from another thread.

    The controller wires itself with delegates, like the rest of pyhap:
    a :class:`~pyhap.delegates.CharacteristicDelegate` serves
    ``TransitionControl``'s reads and writes, and a
    :class:`~pyhap.delegates.ServiceDelegate` gate of the service
    disarms adaptive lighting when a paired controller writes
    ``ColorTemperature`` itself, like Apple expects. The gate owns the
    service's delegate, so give the service no other one; handle the
    individual characteristics with characteristic delegates or the
    legacy callbacks instead. Local ``set_value`` calls run no delegate,
    so the controller's own applies never disarm it.

    Create the controller after the service characteristics are
    configured.
    """

    def __init__(
        self,
        service: Service,
        *,
        clock: Callable[[], int] | None = None,
        loop: _UpdateLoop | None = None,
        on_apply_temperature: Callable[[int], None] | None = None,
    ) -> None:
        """Attach the adaptive lighting characteristics to ``service``.

        :param service: A Lightbulb ``Service`` already added to an
            ``Accessory``; ``Brightness`` and ``ColorTemperature`` must be
            present as their iids are advertised in the configuration.
        :param clock: Callable returning the current unix time in millis;
            defaults to the wall clock. Pass one to make the controller
            deterministic in tests.
        :param loop: Event loop used to schedule the periodic curve
            evaluation; pass ``driver.loop``. Without it the transition
            is still decoded and reported but never applied.
        :param on_apply_temperature: Called with the mireds value the
            curve asks for, once when the schedule arms and then on every
            update interval until it is disabled or ends. It fires on
            every interval regardless of the transition's
            ``notify_threshold``: that threshold paces event
            notifications to HomeKit subscribers, which the consumer
            sends itself when it writes the characteristic.
        """
        self.service = service
        self._now = clock or (lambda: int(time.time() * 1000))
        self._loop = loop
        self._on_apply_temperature = on_apply_temperature
        self.transition: ActiveTransition | None = None
        self.applying = False
        self._stopped = False
        self._last_applied: int | None = None
        self._update_timer: _UpdateTimer | None = None

        self.char_brightness = self._required_characteristic("Brightness")
        self.char_color_temp = self._required_characteristic("ColorTemperature")
        self.char_active_count = self._get_or_create_characteristic(
            CHAR_ACTIVE_TRANSITION_COUNT
        )
        self.char_control = self._get_or_create_characteristic(CHAR_TRANSITION_CONTROL)
        self.char_supported = self._get_or_create_characteristic(
            CHAR_SUPPORTED_TRANSITION_CONFIGURATION
        )

        self.char_supported.set_value(
            supported_transition_configuration(
                self._iid(self.char_brightness), self._iid(self.char_color_temp)
            ),
            should_notify=False,
        )
        self.char_active_count.set_value(0, should_notify=False)
        self.char_control.delegate = _TransitionControlDelegate(self)
        self.char_control.set_value("", should_notify=False)
        if service._legacy is None:
            raise ValueError(
                f"{service.display_name} already has a ServiceDelegate; the"
                " adaptive lighting controller needs the service gate - move"
                " your checks to characteristic delegates"
            )
        service.delegate = _ColorWriteGate(self)

    def _required_characteristic(self, name: str) -> Characteristic:
        """Return a characteristic the adaptive lighting protocol needs."""
        try:
            return self.service.get_characteristic(name)
        except ValueError:
            raise ValueError(
                f"{name} is required for adaptive lighting; add it to the "
                "Lightbulb service before creating the controller"
            ) from None

    def _get_or_create_characteristic(self, name: str) -> Characteristic:
        """Return the characteristic, creating it from the loader if absent."""
        try:
            return self.service.get_characteristic(name)
        except ValueError:
            pass
        accessory = self.service.broker
        if accessory is None:
            raise ValueError(
                f"{name} is missing and the service is not attached to an accessory"
            )
        char: Characteristic = accessory.driver.loader.get_char(name)
        self.service.add_characteristic(char)
        char.broker = accessory
        accessory.iid_manager.assign(char)
        return char

    def _iid(self, char: Characteristic) -> int:
        """Return the iid the accessory assigned to a characteristic."""
        accessory = self.service.broker
        if accessory is None:
            raise ValueError(
                f"{char.display_name} has no iid: the service is not "
                "attached to an accessory"
            )
        iid = accessory.iid_manager.get_iid(char)
        if iid is None:
            raise ValueError(
                f"{char.display_name} has no iid: add it to the service "
                "before the accessory assigns iids"
            )
        return iid

    def _handle_transition_control_write(
        self, value: str, context: CharWriteContext
    ) -> str | None:
        """Start, renew or stop the schedule the Home app just wrote.

        Returns the base64 TLV8 acknowledgement the controller expects back.
        """
        if not value:
            self.disable("TransitionControl was cleared")
            return None

        try:
            request = tlv.decode_ordered(base64.b64decode(value))
        except ValueError:
            _LOGGER.exception("Could not decode the transition request")
            return None

        responses: list[bytes] = []
        for tag, raw in request:
            if tag == TAG_READ_CURRENT_TRANSITION:
                if response := self._build_read_response(raw):
                    responses.append(encode_tlv(TAG_READ_CURRENT_TRANSITION, response))
            elif (
                tag == TAG_UPDATE_TRANSITION
                and (response := self._handle_update_write(raw)) is not None
            ):
                responses.append(response)

        # The driver stored the raw request as the characteristic value for
        # the write; put the status of the running transition back.
        self.char_control.value = self._build_control_response(context)
        if not responses:
            return None
        return base64.b64encode(b"".join(responses)).decode()

    def _handle_update_write(self, update: bytes) -> bytes | None:
        """Arm, renew or disable the schedule carried by an update write.

        Raises ``ValueError`` when the payload is not a valid schedule, so
        the driver fails the write instead of acknowledging it; the
        running transition is left untouched. Like HAP-NodeJS, which
        answers INVALID_VALUE_IN_REQUEST, pyhap reports a setter exception
        as a failed write.
        """
        try:
            outer = tlv.decode_ordered(update)
            configuration_raw = first_tlv_value(outer, TAG_CFG_IID)
            configuration = (
                tlv.decode_ordered(configuration_raw)
                if configuration_raw is not None
                else []
            )
        except (IndexError, ValueError) as err:
            raise ValueError("malformed transition update") from err

        unknown_3 = first_tlv_value(configuration, TAG_CFG_UNKNOWN_3)
        if configuration_raw is not None and (not unknown_3 or unknown_3[0] == 0):
            # Like the reference implementation, an update without the
            # always-one marker is how the Home app disables adaptive
            # lighting.
            self.disable("Home app sent no transition configuration")
            return encode_tlv(TAG_UPDATE_TRANSITION, b"")

        try:
            transition = parse_transition_update(update, now_millis=self._now())
        except (IndexError, ValueError, struct.error) as err:
            raise ValueError("could not parse the transition schedule") from err

        if transition is None:
            raise ValueError("incomplete transition schedule")

        self._arm(transition)
        return encode_tlv(TAG_UPDATE_TRANSITION, self._status_tlv())

    def _build_read_response(self, read_request: bytes) -> bytes | None:
        """Rebuild the stored schedule for a read-current-transition request."""
        transition = self.transition
        if transition is None:
            return None

        try:
            read_entries = tlv.decode_ordered(read_request)
        except ValueError:
            _LOGGER.exception("Malformed read-current-transition request")
            return None
        if not read_entries:
            return None
        if (
            requested_iid := first_tlv_value(read_entries, TAG_CHARACTERISTIC_IID)
        ) is not None and decode_variable_uint(requested_iid) != self._iid(
            self.char_color_temp
        ):
            _LOGGER.warning("Read request for an unknown characteristic iid")
            return None

        curve_entries = []
        previous_duration = 0
        for entry in transition.curve:
            curve_entries.append(
                encode_tlv(
                    TAG_ENTRY_ADJUSTMENT_FACTOR,
                    struct.pack("<f", entry.brightness_adjustment_factor),
                    TAG_ENTRY_VALUE,
                    struct.pack("<f", entry.temperature),
                    TAG_ENTRY_TRANSITION_OFFSET,
                    encode_variable_uint(entry.transition_time),
                    TAG_ENTRY_DURATION,
                    encode_variable_uint(previous_duration),
                )
            )
            previous_duration = entry.duration

        return encode_tlv(
            TAG_CFG_IID,
            encode_variable_uint(self._iid(self.char_color_temp)),
            TAG_CFG_PARAMETERS,
            transition.parameters,
            TAG_CFG_UNKNOWN_3,
            b"\x01",
            TAG_CFG_CURVE,
            encode_tlv_list(TAG_CURVE_ENTRY, curve_entries)
            + encode_tlv(
                TAG_CURVE_ADJUSTMENT_IID,
                encode_variable_uint(self._iid(self.char_brightness)),
                TAG_CURVE_MULTIPLIER_RANGE,
                encode_tlv(
                    TAG_RANGE_MIN,
                    encode_variable_uint(transition.min_multiplier),
                    TAG_RANGE_MAX,
                    encode_variable_uint(transition.max_multiplier),
                ),
            ),
            TAG_CFG_UPDATE_INTERVAL,
            encode_variable_uint(transition.update_interval),
            TAG_CFG_NOTIFY_THRESHOLD,
            encode_variable_uint(transition.notify_threshold),
        )

    def _arm(self, transition: ActiveTransition, *, persist: bool = True) -> None:
        """Start applying a schedule, whether it just arrived or was renewed."""
        self._stopped = False
        self.transition = transition
        self.char_active_count.set_value(1)
        self.char_control.value = self._build_control_response()
        _LOGGER.debug(
            "Adaptive lighting armed with %d curve points, updating every %dms",
            len(transition.curve),
            transition.update_interval,
        )
        if persist:
            self._persist_transition()

        self._cancel_update_timer()
        if self._loop is None:
            return
        self._update()
        self._schedule_next_update()

    def _schedule_next_update(self) -> None:
        """Arm the timer for the next curve evaluation, if still running."""
        if (
            self._loop is None
            or self._stopped
            or self.transition is None
            or self._update_timer is not None
        ):
            return
        interval = (
            min(
                max(self.transition.update_interval, MIN_UPDATE_INTERVAL),
                MAX_UPDATE_INTERVAL_MS,
            )
            / 1000
        )
        self._update_timer = self._loop.call_later(interval, self._tick)

    def _cancel_update_timer(self) -> None:
        """Cancel a pending curve evaluation, if any."""
        if self._update_timer is not None:
            self._update_timer.cancel()
            self._update_timer = None

    def _tick(self) -> None:
        """Evaluate the curve and reschedule while the transition runs."""
        self._update_timer = None
        self._update()
        self._schedule_next_update()

    def _update(self) -> None:
        """Apply the point of the curve that belongs to this moment."""
        if self._stopped or (transition := self.transition) is None:
            return

        point = interpolate_point(transition, self._now())
        if point is None:
            self.disable("reached the end of the curve")
            return
        temperature, adjustment_factor = point

        # Apple sends a factor that shifts the colour with the brightness level.
        brightness = self.char_brightness.value
        if brightness is None:
            brightness = transition.max_multiplier
        multiplier = min(
            transition.max_multiplier, max(transition.min_multiplier, brightness)
        )
        temperature += adjustment_factor * multiplier

        mireds = round(temperature)
        properties = self.char_color_temp.properties
        mireds = min(
            properties.get("maxValue", 500),
            max(properties.get("minValue", 140), mireds),
        )

        if self._on_apply_temperature is None or self._last_applied == mireds:
            return
        self._last_applied = mireds
        _LOGGER.debug("Adaptive lighting applying %d mireds", mireds)
        self.applying = True
        try:
            self._on_apply_temperature(mireds)
        finally:
            self.applying = False

    def _status_tlv(self) -> bytes:
        """The ValueTransitionConfigurationResponse TLV of the running transition."""
        if not (transition := self.transition):
            return b""
        elapsed = self._now() - transition.time_millis_offset - transition.start_millis
        return encode_tlv(
            TAG_RESPONSE_STATUS,
            encode_tlv(
                TAG_STATUS_IID,
                encode_variable_uint(self._iid(self.char_color_temp)),
                TAG_STATUS_PARAMETERS,
                transition.parameters,
                TAG_STATUS_TIME_SINCE_START,
                encode_variable_uint(max(0, elapsed)),
            ),
        )

    def _build_control_response(self, context: CharReadContext | None = None) -> str:
        """Answer a control read with the status of the running transition."""
        return base64.b64encode(self._status_tlv()).decode()

    def disable(self, reason: str) -> None:
        """Drop the active transition, as Apple expects on disable writes."""
        if self.transition is None:
            return
        _LOGGER.debug("Adaptive lighting disabled (%s)", reason)
        self.transition = None
        self._last_applied = None
        self._persist_transition()
        self.stop()
        self.char_active_count.set_value(0)
        self.char_control.value = ""

    def stop(self) -> None:
        """Cancel the update timer but keep the transition for status reads.

        Called when the accessory is torn down. A later schedule write arms
        the controller again.
        """
        self._stopped = True
        self._cancel_update_timer()

    def update_now(self) -> None:
        """Re-evaluate the curve and apply the current point immediately.

        Runs the same logic as a scheduled tick — interpolation at the
        current time, the brightness adjustment, the characteristic
        range clamp and the applied-value deduplication — without waiting
        for the next ``update_interval``. Call it when the consumer knows
        the light's state changed outside the curve, e.g. it was switched
        on. Does nothing while stopped or without an active transition.
        """
        self._update()

    def discard_applied(self) -> None:
        """Forget the last applied mireds value.

        The next evaluation applies the curve point again even when it
        computes the same mireds, rewriting the colour temperature on the
        accessory. Useful when the consumer knows the physical state
        drifted, e.g. the bulb was power-cycled.
        """
        self._last_applied = None

    def _persist_transition(self) -> None:
        """Save the active transition, or clear it, in the accessory state."""
        accessory = self.service.broker
        if accessory is None or accessory.aid is None:
            return
        state = accessory.driver.accessory_state(accessory.aid)
        if self.transition is None:
            state.pop(STATE_KEY, None)
        else:
            state[STATE_KEY] = self.transition.to_dict()
        accessory.driver.async_persist()

    def restore(self) -> None:
        """Re-arm the transition persisted before the last restart.

        The consumer calls this once the accessory state is loaded, e.g.
        from ``Accessory.restore_accessory_state``, on the driver's event
        loop. A schedule whose curve already ended is discarded instead
        of restored. After :meth:`stop` — accessory teardown — the
        controller stays disarmed and this is a no-op.
        """
        accessory = self.service.broker
        if accessory is None or accessory.aid is None:
            return
        if self._stopped or self.transition is not None:
            return
        stored = accessory.driver.accessory_state(accessory.aid).get(STATE_KEY)
        if stored is None:
            return

        try:
            transition = ActiveTransition.from_dict(stored)
        except (KeyError, TypeError, ValueError):
            _LOGGER.warning("Stored adaptive lighting transition is unreadable")
            self._clear_stored_transition(accessory)
            return

        if interpolate(transition, self._now()) is None:
            # The schedule only covers about 24 hours; the Home app sends a
            # new one.
            _LOGGER.debug("Stored adaptive lighting transition expired")
            self._clear_stored_transition(accessory)
            return

        _LOGGER.debug("Restoring adaptive lighting after restart")
        self._arm(transition, persist=False)

    def _clear_stored_transition(self, accessory: "Accessory") -> None:
        """Drop an unusable stored transition from the accessory state."""
        if accessory.aid is None:
            return
        state = accessory.driver.accessory_state(accessory.aid)
        if state.pop(STATE_KEY, None) is not None:
            accessory.driver.async_persist()
