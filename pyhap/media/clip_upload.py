"""Upload of the clips a home hub tells a camera to keep.

A camera with the Camera Buffer Management service sends each recording to
a home hub, and the hub answers with the clips to upload, see
:mod:`pyhap.camera_buffer`. :class:`ClipUploader` uploads them: it takes
each clip :class:`~pyhap.media.clip_recording.ClipBufferDelegate` hands out,
packages its fragments with :mod:`pyhap.media.cmaf`, seals them under the
Camera Key and sends them to the publishing point with
:class:`~pyhap.media.ingest.IngestClient`, while the hub still pulls the
recording::

    recording = ClipRecordingMediaDelegate(provider, tier, prebuffer_ms=4000)
    camera = Camera({..., "recording": {"delegate": recording}}, driver, "Camera")
    buffer = BufferController(camera)
    uploader = ClipUploader(buffer, user_agent=user_agent(...))
    buffer.delegate = ClipBufferDelegate(recording.clips, uploader.upload)

The ``upload`` key of the camera's ``recording`` option does this wiring.

Developer Preview: HomeKit Secure Video 17.99 is a preview, so this uploader
is experimental and may change.

A clip goes out as one session: the multivariant playlist, the opening
media playlist and the sealed initialization segment as soon as its first
fragment is there, then each sealed fragment as it arrives, and the closing
media playlist once the hub stopped the clip. Nothing is sent unsealed, and
nothing is kept: a clip whose upload fails is dropped and reported to the
controller as a failed session. An object the publishing point cannot be
reached for is sent again for a while first, see
:class:`~pyhap.media.ingest.IngestClient`.

A clip that is on its way when the uploader closes, e.g. as the camera is
stopped, ends there: its closing playlist names the fragments the
publishing point holds. Observed with the Home app on macOS 27: without it
the clip is listed with a length of 0:00. A failed clip is closed the same
way if the publishing point still takes the playlist. A clip whose session
has not started by then is reported as failed.

A session holds at most :data:`MAX_CLIP_SECONDS`. The uploader ends a clip
where its next fragment would end later than that after the clip's start
and carries the recording on at once in a new clip, under a new session
number it takes from the controller, see
:meth:`~pyhap.camera_buffer.BufferController.continue_upload`.

Observed with home hubs on tvOS 27: clips sent this way, of fragments about
5 s long under a target duration of 6, appear in the Home app. The order of
the objects and the longest clip follow the HAP-NodeJS write-up of the
protocol (``guides/HKSV3Protocol.md``).

Needs the ``Recording`` extra (``httpx`` with HTTP/2).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable, Coroutine
import contextlib
from dataclasses import dataclass, field
import functools
import logging
import math
from typing import TYPE_CHECKING, Any, Protocol

from . import cmaf, ingest
from .clip_buffer import (
    ENDED_BEHIND,
    ENDED_NEW_RECORDING,
    ENDED_RECORDING,
    ENDED_STOPPED,
    NTP_SECOND,
)

if TYPE_CHECKING:
    import uuid

    from pyhap.camera_buffer import BufferController, BufferUpload, UploadCredentials

    from .clip_buffer import Clip, ClipFragment

logger = logging.getLogger(__name__)

__all__ = [
    "CLOSE_TIMEOUT",
    "MAX_CLIP_SECONDS",
    "MAX_UPLOADS",
    "MIN_TARGET_DURATION",
    "PEAK_HEADROOM",
    "RENDITION",
    "UPLOAD_ERROR",
    "ClipSink",
    "ClipUploader",
]

# The longest clip, in seconds. A hub cuts a recording into clips of this
# length too.
MAX_CLIP_SECONDS = 300.0
# The most clips uploaded at once. Each is an upload of its own, of the same
# fragments where clips overlap.
MAX_UPLOADS = 8
# The smallest target duration a media playlist states, in seconds.
MIN_TARGET_DURATION = 6
# The multivariant playlist goes out before the clip is recorded. It states
# the bit rate of the clip's first fragment, and this much more as the peak.
PEAK_HEADROOM = 1.2
# The folder of a clip's one rendition, picture and sound together.
RENDITION = "video"
# The error code of the session error event for an upload that failed. No
# hub was seen to read the event.
UPLOAD_ERROR = 1
# Seconds a clip gets to send its closing playlist when the uploader closes.
# The object that was on its way took its connection along, so this covers
# connecting anew.
CLOSE_TIMEOUT = ingest.DEFAULT_CONNECT_TIMEOUT + 5.0


# How a clip ends that holds all the hub asked for.
_WHOLE = (ENDED_STOPPED, ENDED_RECORDING, ENDED_NEW_RECORDING)
# Why the uploader cancelled the task of a clip: it closes and the session
# ends with what was sent, or the credentials are void and nothing is said.
_CLOSING = "closing"
_DROPPED = "dropped"


class ClipSink(Protocol):
    """Where the objects of a clip go, :class:`~pyhap.media.ingest.IngestClient`."""

    async def put(self, path: str, body: bytes, content_type: str) -> ingest.PutResult:
        """Send one object below the publishing point."""

    async def close(self) -> None:
        """Close the connection."""


class _UploadFailed(Exception):
    """An object was not taken. The message has no secret."""


@dataclass
class _Session:
    """One clip on its way to the publishing point."""

    number: int
    key: cmaf.ContentKey
    # The 64-bit NTP timestamp of the first fragment.
    start: int
    target: int
    durations: list[float] = field(default_factory=list)
    started: bool = False
    done: bool = False

    @property
    def folder(self) -> str:
        return f"session_{self.number}"

    def takes(self, fragment: ClipFragment, max_seconds: float) -> bool:
        """Whether ``fragment`` still fits the session."""
        if fragment.end - self.start > round(max_seconds * NTP_SECOND):
            return False
        # The closing playlist states the target of the opening one.
        return cmaf.segment_seconds(fragment.duration) <= self.target


@dataclass
class _Run:
    """A clip being uploaded, the sessions it is cut into one after another."""

    upload: BufferUpload
    clip: Clip
    session: _Session | None = None
    # Whether the controller knows how the session of ``upload`` ended.
    settled: bool = False
    # Why the uploader cancelled the task, kept from when it did.
    cancelled: str | None = None


@dataclass(eq=False)
class _Lease:
    """The connection of one set of credentials and the clips that use it."""

    credentials: UploadCredentials
    sink: ClipSink
    users: int = 0
    # Set once the credentials are gone: closed when its last clip ends.
    void: bool = False
    # Closes the connection once no clip has used it for a while.
    expiry: asyncio.TimerHandle | None = field(default=None, repr=False)

    def keep(self) -> None:
        """Stop the timer that closes the connection."""
        if self.expiry is not None:
            self.expiry.cancel()
            self.expiry = None


class ClipUploader:
    """Uploads the clips of a camera as the hub commands them.

    :meth:`upload` takes a clip and returns at once, the upload runs in a
    task of its own. Give it to a
    :class:`~pyhap.media.clip_recording.ClipBufferDelegate` as ``on_clip``.
    The uploader tells ``controller`` when a session started, is complete
    or failed, and takes the session number of a clip it had to cut from
    it.

    One connection per set of credentials is kept and used by every clip
    that runs. It is closed, and the credentials are let go, once no clip
    has used it for :data:`pyhap.media.ingest.KEEPALIVE` seconds.

    A clip that is recorded faster than it is uploaded keeps the fragments
    that wait, up to the ``max_bytes`` of its
    :class:`~pyhap.media.clip_buffer.ClipBuffer`, 128 MiB by default. Past
    that the clip has lost fragments: it is dropped and its session is
    reported as failed.

    :param controller: The camera's buffer controller.
    :param user_agent: The ``User-Agent`` of the uploads, see
        :func:`~pyhap.media.ingest.user_agent`, or a function returning it,
        asked for each new connection.
    :param sensor_id: The sensor the clips come from, stated in their
        multivariant playlist. ``None`` leaves it out.
    :param max_clip_seconds: The longest clip.
    :param timeout: Seconds one attempt to send an object may take, on top
        of the time its body takes at 1 Mbit/s, see
        :class:`~pyhap.media.ingest.IngestClient`. ``None`` is the default
        of the client. Not used with a ``sink_factory``.
    :param sink_factory: Makes the connection for a set of credentials and
        a ``User-Agent``, by default an
        :class:`~pyhap.media.ingest.IngestClient`.
    :raises ImportError: With the default connection, if the ``Recording``
        extra is not installed.
    """

    def __init__(
        self,
        controller: BufferController,
        *,
        user_agent: str | Callable[[], str],
        sensor_id: uuid.UUID | None = None,
        max_clip_seconds: float = MAX_CLIP_SECONDS,
        timeout: float | None = None,
        sink_factory: Callable[[UploadCredentials, str], ClipSink] | None = None,
    ) -> None:
        if max_clip_seconds <= 0:
            raise ValueError("A clip needs a length")
        if sink_factory is None:
            ingest.require_http2()
            sink_factory = _ingest_client
            if timeout is not None:
                sink_factory = functools.partial(_ingest_client, timeout=timeout)
        self.controller = controller
        self.sensor_id = sensor_id
        self.max_clip_seconds = max_clip_seconds
        self._user_agent = user_agent
        self._sink_factory = sink_factory
        self._runs: dict[asyncio.Task[None], _Run] = {}
        self._leases: list[_Lease] = []
        self._closing: set[asyncio.Task[None]] = set()
        self._closed = False
        self._shutdown: asyncio.Task[None] | None = None

    @property
    def running(self) -> int:
        """The number of clips being uploaded."""
        return len(self._runs)

    def upload(self, upload: BufferUpload, clip: Clip) -> None:
        """Start uploading ``clip``. Must be called in the event loop.

        :param upload: The hub's command, with the session number and the
            credentials of the clip.
        :param clip: The clip. The uploader reads it to its end and closes
            it.
        :raises RuntimeError: The uploader is closed, or it uploads
            :data:`MAX_UPLOADS` clips already.
        """
        if self._closed:
            raise RuntimeError("The clip uploader is closed")
        if len(self._runs) >= MAX_UPLOADS:
            raise RuntimeError("The clip uploader takes no more clips at once")
        run = _Run(upload, clip)
        task = asyncio.get_running_loop().create_task(self._upload(run, clip))
        self._runs[task] = run
        task.add_done_callback(self._done)

    def abort(self) -> None:
        """Drop the clips being uploaded without a word to the controller.

        For a camera that lost its last pairing: the credentials are void
        and the controller has forgotten its sessions. The uploader stays
        usable.
        """
        for task, run in self._runs.items():
            if run.cancelled == _DROPPED:
                continue
            run.cancelled = _DROPPED
            # A task that has not run yet never gets to close its clip.
            run.clip.close()
            task.cancel()
        for lease in self._leases:
            lease.void = True
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._track(loop, self._drop_idle())

    async def close(self) -> None:
        """End the uploads and close the connections, e.g. on shutdown.

        A session that was started ends with the fragments the publishing
        point holds: its closing playlist is sent, for at most
        :data:`CLOSE_TIMEOUT` seconds, and the session is complete. If it
        holds no fragment or the playlist is not taken, the session is
        reported as failed, and so is a clip whose session had not started.
        The uploader takes no clip afterwards.

        A call while the uploader closes waits for that to end.
        """
        if self._shutdown is None:
            self._closed = True
            runs = dict(self._runs)
            for task, run in runs.items():
                if run.cancelled is not None:
                    # Dropped and on its way out, nothing is said about it.
                    continue
                run.cancelled = _CLOSING
                # A task that has not run yet never gets to close its clip.
                run.clip.close()
                task.cancel()
            self._shutdown = asyncio.get_running_loop().create_task(
                self._shut_down(runs)
            )
        # A caller that gives up must not take the shutdown along.
        await asyncio.shield(self._shutdown)

    async def _shut_down(self, runs: dict[asyncio.Task[None], _Run]) -> None:
        """Wait for the cancelled uploads and close the connections."""
        if runs:
            await asyncio.gather(*runs, return_exceptions=True)
        for run in runs.values():
            if run.cancelled == _CLOSING and not run.settled:
                # The hub has the number of a session that never started, or
                # of a clip whose task never ran.
                run.settled = True
                self._report_failed(run.upload.number)
        # The connections the uploads and an abort were closing as they ended.
        while closing := [task for task in self._closing if not task.done()]:
            await asyncio.gather(*closing, return_exceptions=True)
        leases, self._leases = self._leases, []
        for lease in leases:
            lease.keep()
            await _close(lease.sink)

    def _done(self, task: asyncio.Task[None]) -> None:
        self._runs.pop(task, None)
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error("The upload of a clip crashed", exc_info=error)

    # --- Connections -----------------------------------------------------------

    def _acquire(self, credentials: UploadCredentials) -> _Lease:
        """The connection for a clip under ``credentials``."""
        lease = next(
            (
                held
                for held in self._leases
                if held.credentials == credentials and not held.void
            ),
            None,
        )
        if lease is None:
            agent = self._user_agent
            lease = _Lease(
                credentials,
                self._sink_factory(
                    credentials, agent if isinstance(agent, str) else agent()
                ),
            )
        else:
            self._leases.remove(lease)
            lease.keep()
        # The newest credentials last.
        self._leases.append(lease)
        lease.users += 1
        return lease

    def _track(
        self, loop: asyncio.AbstractEventLoop, closing: Coroutine[Any, Any, None]
    ) -> asyncio.Task[None]:
        """Run ``closing`` in a task :meth:`close` waits for."""
        task = loop.create_task(closing)
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)
        return task

    async def _close_idle(self) -> None:
        """Run :meth:`_drop_idle` to its end, also if the caller is cancelled."""
        await asyncio.shield(self._track(asyncio.get_running_loop(), self._drop_idle()))

    async def _drop_idle(self) -> None:
        """Close the connections of credentials the hub has replaced."""
        newest = self._leases[-1] if self._leases else None
        idle = [
            lease
            for lease in self._leases
            if lease.users <= 0 and (lease.void or lease is not newest)
        ]
        # All gone from the list before the first wait: this runs for
        # several clips at once.
        for lease in idle:
            self._leases.remove(lease)
            lease.keep()
        if (
            newest is not None
            and newest.users <= 0
            and newest.expiry is None
            and not newest.void
        ):
            # Kept for the next clip, but not for ever: with it the client
            # key stays loaded.
            newest.expiry = asyncio.get_running_loop().call_later(
                ingest.KEEPALIVE, self._expire, newest
            )
        for lease in idle:
            await _close(lease.sink)

    def _expire(self, lease: _Lease) -> None:
        """Close a connection no clip has used for the keepalive time."""
        lease.expiry = None
        if lease.users > 0 or lease not in self._leases:
            return
        self._leases.remove(lease)
        self._track(asyncio.get_running_loop(), _close(lease.sink))

    # --- One clip ----------------------------------------------------------------

    async def _upload(self, run: _Run, clip: Clip) -> None:
        """Send the clip, cut into sessions where it grows too long."""
        credentials = run.upload.credentials
        lease: _Lease | None = None
        try:
            lease = self._acquire(credentials)
            await self._close_idle()
            key = cmaf.content_key(credentials.camera_key, credentials.key_number)
            async with contextlib.aclosing(aiter(clip)) as fragments:
                await self._sessions(run, clip, fragments, lease.sink, key)
            if not run.settled:
                # Nothing to send: the hub named fragments that are gone.
                logger.info(
                    "Clip %d has no fragment: %s", run.upload.number, clip.reason
                )
                run.settled = True
                self._report_failed(run.upload.number)
        except asyncio.CancelledError:
            if run.cancelled == _CLOSING and lease is not None:
                await self._end_early(lease.sink, run)
            raise
        except Exception as err:  # noqa: BLE001
            self._log_failure(run, err)
            if lease is not None:
                await self._close_failed(lease.sink, run)
            self._failed(run)
        finally:
            clip.close()
            if lease is not None:
                lease.users -= 1
                # Cancelled or not, a connection nobody needs is closed.
                with contextlib.suppress(asyncio.CancelledError):
                    await self._close_idle()

    async def _sessions(
        self,
        run: _Run,
        clip: Clip,
        fragments: AsyncGenerator[ClipFragment, None],
        sink: ClipSink,
        key: cmaf.ContentKey,
    ) -> None:
        init: cmaf.InitInfo | None = None
        async for fragment in fragments:
            session = run.session
            if session is not None and not session.takes(
                fragment, self.max_clip_seconds
            ):
                await self._finish(sink, run)
                run.upload = self.controller.continue_upload(run.upload, fragment.start)
                run.settled = False
                logger.info(
                    "Clip %d carries on as clip %d", session.number, run.upload.number
                )
            if run.session is None:
                if init is None:
                    init = cmaf.parse_init(clip.init)
                run.session = _Session(
                    run.upload.number,
                    key,
                    fragment.start,
                    max(MIN_TARGET_DURATION, math.ceil(fragment.duration)),
                )
                await self._open(sink, run.session, init, clip.init, fragment)
            session = run.session
            await self._put(
                sink,
                session,
                f"{RENDITION}/{cmaf.segment_name(len(session.durations))}",
                cmaf.seal(key, fragment.data),
                cmaf.SEGMENT_CONTENT_TYPE,
            )
            session.durations.append(fragment.duration)
        if clip.reason == ENDED_BEHIND:
            # The fragments that waited are gone: not the clip the hub asked
            # for, so it must not be closed as if it were.
            raise _UploadFailed("the upload fell behind the recording")
        if run.session is not None:
            await self._finish(sink, run)
        if clip.reason not in _WHOLE:
            logger.warning("Clip %d ended early: %s", run.upload.number, clip.reason)

    async def _open(
        self,
        sink: ClipSink,
        session: _Session,
        init: cmaf.InitInfo,
        init_segment: bytes,
        first: ClipFragment,
    ) -> None:
        """Send what a session starts with and tell the controller."""
        rate = math.ceil(len(first.data) * 8 / max(first.duration, 0.001))
        rendition = cmaf.Rendition(
            RENDITION,
            init.codecs,
            math.ceil(rate * PEAK_HEADROOM),
            rate,
            init.video.width,
            init.video.height,
        )
        key = session.key
        playlist = cmaf.multivariant_playlist(
            [rendition], key, cmaf.unix_time(session.start), self.sensor_id
        )
        await self._put(
            sink,
            session,
            cmaf.PLAYLIST_NAME,
            playlist.encode(),
            cmaf.PLAYLIST_CONTENT_TYPE,
        )
        await self._put(
            sink,
            session,
            f"{RENDITION}/{cmaf.PLAYLIST_NAME}",
            cmaf.media_playlist(RENDITION, key, session.target).encode(),
            cmaf.PLAYLIST_CONTENT_TYPE,
        )
        await self._put(
            sink,
            session,
            f"{RENDITION}/{cmaf.init_name(RENDITION)}",
            cmaf.seal(key, cmaf.cmaf_header(init_segment)),
            cmaf.INIT_CONTENT_TYPE,
        )
        session.started = True
        self.controller.session_started(session.number)

    async def _finish(self, sink: ClipSink, run: _Run) -> None:
        """Send the closing playlist of the run's session, tell the controller."""
        session = run.session
        assert session is not None  # noqa: S101
        await self._put_closing_playlist(sink, session)
        session.done = True
        run.session = None
        run.settled = True
        self.controller.session_stopped(session.number)
        logger.info(
            "Clip %d uploaded: %d fragments, %.1f s",
            session.number,
            len(session.durations),
            sum(session.durations),
        )

    async def _put_closing_playlist(self, sink: ClipSink, session: _Session) -> None:
        playlist = cmaf.media_playlist(
            RENDITION, session.key, session.target, session.durations
        )
        await self._put(
            sink,
            session,
            f"{RENDITION}/{cmaf.PLAYLIST_NAME}",
            playlist.encode(),
            cmaf.PLAYLIST_CONTENT_TYPE,
        )

    async def _close_failed(self, sink: ClipSink, run: _Run) -> None:
        """Close the failed session with the fragments the publishing point holds."""
        session = run.session
        if session is None or not session.durations:
            return
        try:
            async with asyncio.timeout(CLOSE_TIMEOUT):
                await self._put_closing_playlist(sink, session)
        except Exception as err:  # noqa: BLE001
            logger.debug(
                "Clip %d stays without a closing playlist: %s",
                session.number,
                type(err).__name__,
            )

    async def _end_early(self, sink: ClipSink, run: _Run) -> None:
        """End the run's session with the fragments sent, as the uploader closes."""
        session = run.session
        if session is None or not session.started or session.done:
            return
        if session.durations:
            try:
                async with asyncio.timeout(CLOSE_TIMEOUT):
                    await self._finish(sink, run)
            except Exception as err:  # noqa: BLE001
                logger.warning(
                    "Clip %d could not be closed on shutdown: %s",
                    session.number,
                    err if isinstance(err, _UploadFailed) else type(err).__name__,
                )
            else:
                return
        session.done = True
        run.settled = True
        self._report_failed(session.number)

    async def _put(
        self,
        sink: ClipSink,
        session: _Session,
        path: str,
        body: bytes,
        content_type: str,
    ) -> None:
        result = await sink.put(f"{session.folder}/{path}", body, content_type)
        if not result.ok:
            raise _UploadFailed(
                f"{path} ({len(body)} bytes) was answered "
                f"{result.status or result.error}"
            )

    def _log_failure(self, run: _Run, err: Exception) -> None:
        logger.warning(
            "Dropping clip %d, its upload failed: %s",
            run.upload.number,
            err,
            # The answer to a refused object says it all.
            exc_info=not isinstance(err, _UploadFailed),
        )

    def _failed(self, run: _Run) -> None:
        """Report the session of a dropped clip as failed."""
        if run.session is not None:
            run.session.done = True
        if not run.settled:
            self._report_failed(run.upload.number)
        run.settled = True

    def _report_failed(self, number: int) -> None:
        try:
            self.controller.session_failed(number, UPLOAD_ERROR)
        except Exception:
            logger.exception("Could not report the failed clip %d", number)


def _ingest_client(
    credentials: UploadCredentials,
    user_agent: str,
    timeout: float = ingest.DEFAULT_TIMEOUT,
) -> ClipSink:
    """The connection to the publishing point of ``credentials``."""
    return ingest.IngestClient(
        credentials.publishing_point,
        credentials.client_key,
        credentials.certificate,
        user_agent=user_agent,
        timeout=timeout,
        certificate_chain=[credentials.authority] if credentials.authority else [],
        server_authorities=list(credentials.server_authorities),
    )


async def _close(sink: ClipSink) -> None:
    try:
        await sink.close()
    except Exception:
        logger.debug("Closing an upload connection failed", exc_info=True)
