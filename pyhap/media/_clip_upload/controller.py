"""The clip upload services of a HomeKit Secure Video 17.99 camera (internal).

A camera that uploads its own clips has three more services. A home hub
provisions the camera through them and then tells it what to upload:

* Camera Client Certificate Management: the hub asks for a certificate
  request, the camera answers it on a key of its own, and the hub writes the
  client certificate the camera uploads with.
* Camera Key Management: the hub writes the Camera Key the clips are sealed
  under.
* Camera Buffer Management: the hub writes the publishing point the clips go
  to, its verdict on each fragment of a recording it pulls (Buffer Activity
  Command) and when a clip starts and stops (Buffer Upload Command).

What a hub does with them follows the HAP-NodeJS write-up of the protocol
(``guides/HKSV3Protocol.md``) and what hubs on tvOS 27 were seen to do.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import time
from typing import TYPE_CHECKING, Any

from pyhap.characteristic import ADMIN_ONLY_WRITE, PROP_ADMIN_ONLY_ACCESS
from pyhap.const import HAP_SERVER_STATUS, __version__
from pyhap.delegates import CharacteristicDelegate
from pyhap.errors import HapStatusError
from pyhap.media.clip_buffer import ClipBuffer
from pyhap.util import to_base64_str

from . import ingest, tlv
from .credentials import (
    CAMERA_KEY,
    CERTIFICATE,
    PUBLISHING_POINT,
    Credentials,
    UploadCredentials,
)
from .events import EventCommand, EventQueue, EventType
from .sessions import BufferUpload, HubSessions
from .uploader import ClipUploader

if TYPE_CHECKING:
    from collections.abc import Callable

    from pyhap.camera import Camera
    from pyhap.characteristic import Characteristic
    from pyhap.context import CharReadContext, CharWriteContext

logger = logging.getLogger(__name__)

# accessory_state key of what the hub provisioned.
_STATE_KEY = "buffer"
# Anything above is damage: the time in seconds stays far below it.
_MAX_SESSION_NUMBER = (1 << 48) - 1
# X.520 allows 64 characters, cryptography counts the bytes of their UTF-8.
_MAX_COMMON_NAME = 64
# The certificate is checked again at least this often, in seconds.
_RENEWAL_CHECK_INTERVAL = 6 * 3600.0


def check_option(delegate: Any, options: dict[str, Any]) -> ClipBuffer:
    """Refuse an upload of a camera's ``recording`` option that cannot work.

    Before the camera has a service: it may be built with an ``IIDManager``
    that stores the instance IDs.

    :param delegate: The delegate of the option.
    :param options: The options of the camera.
    :return: The fragments the clips are cut from.
    :raises TypeError: ``delegate`` is no
        :class:`~pyhap.media.clip_recording.ClipRecordingProducer`.
    :raises ValueError: The camera cannot upload what it records.
    :raises ImportError: The ``Recording`` extra is not installed.
    """
    clip_buffer = getattr(delegate, "clip_buffer", None)
    if not isinstance(clip_buffer, ClipBuffer):
        raise TypeError(
            "The upload of the recording option needs a delegate that keeps "
            "its clips, such as ClipRecordingMediaDelegate"
        )
    if len(options.get("sensors") or ()) > 1:
        # A clip names its sensor, and the clips come from one channel.
        raise ValueError(
            "The upload of the recording option takes a camera with one sensor"
        )
    ingest.require_http2()
    return clip_buffer


class _CharDelegate(CharacteristicDelegate):
    """Answers the hub's reads and writes through the controller."""

    def __init__(self, controller: ClipUploadController) -> None:
        self._controller = controller

    async def on_get(self, context: CharReadContext) -> Any:
        # A camera that joined its bridge since shows what is stored for it.
        self._controller._stored_state()
        return context.characteristic.value

    async def on_set(self, value: Any, context: CharWriteContext) -> Any:
        return self._controller._write(context.characteristic, value)


class _PublishingPointDelegate(_CharDelegate):
    """Answers admins with the publishing point, which nobody else may see."""

    # Stored on the characteristic it would be in every representation of the
    # accessory, e.g. in ``AccessoryDriver.get_accessories`` and its log.
    store_reads = False

    async def on_get(self, context: CharReadContext) -> Any:
        controller = self._controller
        controller._stored_state()
        if not controller.camera.driver.state.is_admin(context.client_uuid):
            # The address is a credential. The driver has no admin only
            # reads, and its status for them is not a callback's to answer.
            raise HapStatusError(HAP_SERVER_STATUS.INSUFFICIENT_AUTHORIZATION)
        return controller._credentials.written(PUBLISHING_POINT)


def _time_number() -> int:
    """A number no camera has used yet for a clip or an event.

    None uploads a clip a second, so the current time is ahead of the
    numbers used. That also holds for a camera that does not know them: its
    state file is new, damaged or from a backup, or it was unpaired.
    """
    return int(time.time())


class ClipUploadController:
    """The clip upload services of a camera and what the hub provisioned.

    Adds Camera Buffer Management, Camera Key Management and Camera Client
    Certificate Management to ``camera``, so build it before the camera is
    added to its driver or bridge. One per camera.

    The client key, the certificate, the Camera Key, the publishing point
    and the next session number live in the accessory's stored state and are
    gone when the last pairing is removed. The session numbers still count
    on. Until the stored state can be used, see :meth:`_stored_state`, the
    controller holds nothing, refuses a hub's write, queues no event and
    saves nothing.

    Camera Client Certificate Status reads Needs Update while any of
    certificate, Camera Key and publishing point is missing, from seven
    days before the certificate runs out and once the publishing point
    refused the credentials, which makes a hub provision the camera again.

    Only a pairing with admin rights may write, and read the publishing
    point: whoever provisions the camera gets its clips. Hubs were seen to
    write with an admin pairing.

    Its :class:`~pyhap.media._clip_upload.uploader.ClipUploader` cuts the clips
    out of ``clip_buffer`` and uploads them. Without a complete set of
    credentials an upload command is refused: a clip is never uploaded
    unsealed.

    :param camera: The camera, with its sensors set up.
    :param clip_buffer: The fragments of the camera's recordings.
    """

    def __init__(self, camera: Camera, clip_buffer: ClipBuffer) -> None:
        self.camera = camera
        self.clip_buffer = clip_buffer
        # A clip names its sensor, and the clips come from one channel.
        sensor_id = camera._sensors[0].sensor_uuid if camera._sensors else None
        self.uploader = ClipUploader(
            self, clip_buffer, user_agent=self._user_agent, sensor_id=sensor_id
        )
        # The subject of the certificate request.
        name = str(sensor_id).upper() if sensor_id else str(camera.display_name)
        name = name.encode(errors="ignore")[:_MAX_COMMON_NAME].decode(errors="ignore")
        self._common_name = name or "Camera"
        self._credentials = Credentials()
        self._sessions = HubSessions(
            self._begin_upload, self.uploader.stop, camera.driver.loop
        )
        self._events = EventQueue(_time_number())
        self._next_session = _time_number()
        self._motion = False
        # Whether the stored state is held.
        self._loaded = False
        self._renewal_timer: asyncio.TimerHandle | None = None
        self._closed = False

        buffer = camera.add_preload_service("CameraBufferManagement")
        keys = camera.add_preload_service("CameraKeyManagement")
        certificates = camera.add_preload_service("CameraClientCertificateManagement")
        self._upload_char = buffer.get_characteristic("BufferUploadCommand")
        self._activity_char = buffer.get_characteristic("BufferActivityCommand")
        self._event_char = buffer.get_characteristic("BufferEventCommand")
        self._sequence_char = buffer.get_characteristic("BufferEventSequenceNumber")
        self._publishing_point_char = buffer.get_characteristic(
            "CameraRecordingPublishingPoint"
        )
        self._key_char = keys.get_characteristic("CameraKey")
        self._key_id_char = keys.get_characteristic("CameraKeyID")
        self._csr_char = certificates.get_characteristic("CameraClientCSR")
        self._certificate_char = certificates.get_characteristic(
            "CameraClientCertificate"
        )
        self._status_char = certificates.get_characteristic(
            "CameraClientCertificateStatus"
        )
        # How a write is read, and what it does then.
        self._handlers: dict[
            Characteristic,
            tuple[Callable[[bytes], Any], Callable[[Any], bytes | None]],
        ] = {
            self._csr_char: (tlv.decode_csr_request, self._answer_request),
            self._certificate_char: (
                lambda data: self._credentials.write(CERTIFICATE, data),
                self._provisioned,
            ),
            self._key_char: (
                lambda data: self._credentials.write(CAMERA_KEY, data),
                self._provisioned,
            ),
            self._publishing_point_char: (
                lambda data: self._credentials.write(PUBLISHING_POINT, data),
                self._provisioned,
            ),
            self._activity_char: (tlv.decode_activity, self._note_verdict),
            self._upload_char: (tlv.UploadCommand.decode, self._command_upload),
            self._event_char: (EventCommand.decode, self._events.answer),
        }
        delegate = _CharDelegate(self)
        for char in (self._sequence_char, self._key_id_char, self._status_char):
            char.delegate = delegate
        for char in self._handlers:
            char.delegate = delegate
            char.override_properties({PROP_ADMIN_ONLY_ACCESS: [ADMIN_ONLY_WRITE]})
        self._publishing_point_char.delegate = _PublishingPointDelegate(self)
        self.restore()

    def _user_agent(self) -> str:
        """The ``User-Agent`` of the uploads."""
        info = self.camera.get_service("AccessoryInformation")

        def value(name: str) -> str:
            if info is None:
                return ""
            try:
                return str(info.get_characteristic(name).value or "")
            except ValueError:
                return ""

        return ingest.user_agent(
            f"HAP-python/{__version__}",
            value("Manufacturer"),
            value("Model"),
            value("FirmwareRevision"),
        )

    # --- State ---------------------------------------------------------------

    def restore(self) -> None:
        """Load what the stored state holds, without notifying.

        The camera calls this when its driver loaded the state file.
        """
        self._loaded = False
        if self._stored_state() is None:
            self._show(notify=False)

    def _stored_state(self) -> dict[str, Any] | None:
        """The camera's part of the state file, loaded with the first call.

        None before the camera has its aid, and before its driver has an
        accessory: the driver loads its state file when it is given one. A
        save before that would replace the file with a state that was never
        loaded, pairings included.

        A camera gets its aid when it joins a bridge. If that bridge is on
        its driver already nobody restores the camera, so whatever comes in
        from outside calls this first.
        """
        camera = self.camera
        if camera.aid is None or camera.driver.accessory is None:
            return None
        state: dict[str, Any] = camera.driver.accessory_state(camera.aid)
        if not self._loaded:
            self._loaded = True
            stored = state.get(_STATE_KEY)
            self._load(stored if isinstance(stored, dict) else {})
        return state

    def _load(self, stored: dict[str, Any]) -> None:
        aid = self.camera.aid
        self._credentials = Credentials.load(stored, aid)
        try:
            number = int(stored.get("next_session", 1))
            if not 0 < number <= _MAX_SESSION_NUMBER:
                raise ValueError("Not a session number")  # noqa: TRY301
        except (TypeError, ValueError, OverflowError):
            logger.warning("Ignoring the stored session number of aid %s", aid)
            number = 1
        # A camera that stopped before it saved, or whose state file was put
        # back from a backup, does not know the numbers used since.
        self._next_session = max(number, self._next_session, _time_number())
        self._show(notify=False)

    def _save(self) -> None:
        """Put the state into the accessory's stored state and save it."""
        state = self._stored_state()
        # It is gone with the last pairing. Nothing may put it back before
        # the next one: a new home must not get the old one's.
        if state is None or not self.camera.driver.state.paired:
            return
        state[_STATE_KEY] = {
            "next_session": self._next_session,
            **self._credentials.store(),
        }
        self.camera._schedule_save("camera")

    def reset(self) -> None:
        """Forget everything the hub provisioned, without notifying.

        The camera calls this when its last pairing is removed. The
        credentials are void, so the clips on their way are dropped, and the
        next home must not get the footage of this one. Its clips count on:
        the numbers are the camera's.
        """
        self.uploader.abort()
        self.clip_buffer.close()
        if (state := self._stored_state()) is not None:
            state.pop(_STATE_KEY, None)
            self.camera._schedule_save("camera")
        self._credentials = Credentials()
        self._sessions.clear()
        self._events.events.clear()
        self._motion = False
        self._show(notify=False)

    def open(self) -> None:
        """Take clips again after :meth:`close`. Does nothing while open."""
        if self._closed:
            self._closed = False
            self.uploader.open()
            self._show()

    async def close(self) -> None:
        """End the uploads and the checks of the certificate.

        An application can have a new camera on the same state file while the
        uploads still end: how they end saves nothing.
        """
        self._closed = True
        self._cancel_renewal_check()
        await self.uploader.close()

    def _show(self, notify: bool = True) -> None:
        """Put the state into the readable characteristics.

        Only what changed: a hub repeats its writes, and a notification of
        Needs Update makes it provision the camera again. Runs again by
        itself when the certificate enters its last seven days.
        """
        held = self._credentials
        due = held.renewal_due
        # Nobody subscribes to it.
        self._certificate_char.value = held.written(CERTIFICATE)
        number = held.key_number
        for char, value in (
            (self._sequence_char, self._events.sequence_number),
            (
                self._key_id_char,
                "" if number is None else to_base64_str(tlv.encode_key_id(number)),
            ),
            (
                self._status_char,
                to_base64_str(tlv.encode_certificate_status(needs_update=not due)),
            ),
        ):
            char.set_value(value, should_notify=notify)
        self._cancel_renewal_check()
        if not due or self._closed:
            return
        loop = self.camera.driver.loop
        if self._in_loop():
            # In steps: the loop's clock stands still while the host sleeps.
            self._renewal_timer = loop.call_later(
                min(due + 1.0, _RENEWAL_CHECK_INTERVAL), self._show
            )
        else:
            # An application may load the state in an executor.
            loop.call_soon_threadsafe(self._show, notify)

    def _in_loop(self) -> bool:
        """Whether this is the driver's loop, or that does not run yet."""
        loop = self.camera.driver.loop
        try:
            return asyncio.get_running_loop() is loop
        except RuntimeError:
            return not loop.is_running()

    def _cancel_renewal_check(self) -> None:
        if self._renewal_timer is not None:
            self._renewal_timer.cancel()
            self._renewal_timer = None

    # --- Writes --------------------------------------------------------------

    def _write(self, char: Characteristic, value: Any) -> str | None:
        """Answer a write of one of the services' characteristics."""
        if self._stored_state() is None:
            # Nothing is taken or answered ahead of the stored state.
            raise HapStatusError(HAP_SERVER_STATUS.RESOURCE_BUSY)
        if char in (self._key_char, self._publishing_point_char, self._activity_char):
            # Not to be read back, the publishing point through its delegate.
            char.value = ""
        read, handle = self._handlers[char]
        try:
            request = read(base64.b64decode(value, validate=True))
        except (TypeError, ValueError) as err:
            # Never the value, it can be a secret.
            logger.warning("Refusing a %s write: %s", char.display_name, err)
            raise HapStatusError(HAP_SERVER_STATUS.INVALID_VALUE_IN_REQUEST) from None
        answer = handle(request)
        return None if answer is None else to_base64_str(answer)

    def _answer_request(self, nonce: bytes) -> bytes:
        """Answer the certificate request and the nonce's signature."""
        first = self._credentials.client_key is None
        answer = self._credentials.answer_request(nonce, self._common_name)
        if first:
            self._save()
        return answer

    def _provisioned(self, changed: bool) -> None:
        """Keep a value the hub wrote. Clips that run keep the ones they have."""
        if changed:
            self._save()
            self._show()

    def _note_verdict(self, verdict: tuple[int, int, int]) -> None:
        """The hub's verdict on a fragment: the upload commands say it all."""
        logger.debug("Verdict on a fragment: start %d, %d ms, %d", *verdict)

    def _command_upload(self, command: tlv.UploadCommand) -> bytes:
        """Start or stop a clip and answer its Clip ID."""
        number = 0
        if command.type != tlv.UploadCommandType.STOP:
            number = self._sessions.start(command)
        if command.type != tlv.UploadCommandType.START:
            number = self._sessions.stop(command)
        return tlv.encode_clip_id(number)

    def _begin_upload(self, session_id: bytes, start: int | None) -> BufferUpload:
        """Begin the upload of a clip."""
        credentials = self._credentials.for_upload
        if credentials is None:
            logger.warning("Refusing an upload command, the camera is not provisioned")
            raise HapStatusError(HAP_SERVER_STATUS.RESOURCE_DOES_NOT_EXIST)
        upload = BufferUpload(session_id, self._take_number(), start, credentials)
        try:
            self.uploader.start(upload)
        except RuntimeError as err:
            logger.warning("Refusing an upload command: %s", err)
            raise HapStatusError(
                HAP_SERVER_STATUS.SERVICE_COMMUNICATION_FAILURE
            ) from None
        return upload

    def _take_number(self) -> int:
        """Take the next session number.

        Each clip is uploaded under a number of its own. The numbers begin
        at the current Unix time, count up and are never used twice, also
        not across restarts, for a new publishing point or after the camera
        was unpaired: the service takes numbers with gaps (observed), and a
        number used again could hit a clip that is there already.
        """
        number = self._next_session
        self._next_session += 1
        self._save()
        return number

    # --- What the uploader reports -------------------------------------------

    def continue_upload(self, upload: BufferUpload, start: int) -> BufferUpload:
        """Carry on a clip the uploader cut in a new one, from ``start`` on.

        The new clip has the credentials and a Stop of ``upload``. The hub's
        commands treat the two as one, see :mod:`.sessions`.
        """
        return self._sessions.carry_on(upload, self._take_number(), start)

    def credentials_refused(self, credentials: UploadCredentials) -> None:
        """Ask the hub for new credentials: the service refused these."""
        if self._credentials.refuse(credentials):
            logger.warning(
                "The publishing point refused the camera's credentials, "
                "asking the hub for new ones"
            )
            self._show()

    def session_started(self, upload: BufferUpload) -> None:
        """Queue the event that the session of ``upload`` started."""
        self._push_event(EventType.SESSION_START, upload.number)

    def session_stopped(self, upload: BufferUpload) -> None:
        """Queue the event that the session of ``upload`` is complete."""
        upload.ended = True
        self._push_event(EventType.SESSION_STOP, upload.number)

    def session_failed(self, upload: BufferUpload) -> None:
        """Queue the event that the session of ``upload`` failed.

        The hub's clip is over then: a repeated Start begins another one.
        """
        upload.ended = upload.failed = True
        self._push_event(EventType.SESSION_ERROR, upload.number)

    # --- Events --------------------------------------------------------------

    def motion_changed(self, active: bool) -> None:
        """Queue a motion event if the motion state changed.

        The camera calls this with what Motion Detected reads. Like every
        event it is dropped while the camera has no pairing.

        Safe to call from any thread, like ``set_value``: from another
        thread than the one of the driver's loop the event is queued in
        the loop.
        """
        if not self._in_loop():
            try:
                self.camera.driver.loop.call_soon_threadsafe(
                    self.motion_changed, active
                )
            except RuntimeError:
                logger.debug("Dropping a motion event, the loop is closed")
            return
        active = bool(active)
        if active != self._motion:
            self._motion = active
            self._push_event(EventType.MOTION, active)

    def _push_event(self, kind: EventType, value: int) -> None:
        # The next home must not find the event.
        if self._stored_state() is not None and self.camera.driver.state.paired:
            self._events.push(kind, value)
            self._sequence_char.set_value(self._events.sequence_number)
