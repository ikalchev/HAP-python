.. _media-camera:

=================
Camera streaming
=================

:class:`pyhap.camera.Camera` is an Accessory that negotiates camera stream
settings with a HAP controller and leaves the media itself to you. The
negotiation — which codecs, resolutions and security parameters the camera
supports, which session the controller wants, when it starts and stops — is
HAP-python's; producing the video and audio is your part, either by
overriding a few methods or by implementing a *delegate*.

.. note::
   HomeKit Secure Video 17.99 is a **Developer Preview** of the guide: the
   multi-tier RTP and WebRTC services described here are experimental and
   their API may change.

.. contents:: On this page
   :local:
   :depth: 1

The camera and its options
===========================

A ``Camera`` is built from an ``options`` dict; each key switches on a part
of the camera (see :meth:`Camera.__init__ <pyhap.camera.Camera.__init__>` for
the full list):

.. list-table::
   :header-rows: 1
   :widths: 22 78

   * - Option
     - What it adds
   * - ``video``, ``audio``
     - The classic ``CameraRTPStreamManagement`` service: live view over
       RTP/SRTP, negotiated per session. Optional for a camera with
       ``multi_tier`` that uploads its clips, see
       :ref:`media-clip-recording`.
   * - ``recording``
     - HomeKit Secure Video recording: the controller configures what to
       record, and the camera sends fragments over the HomeKit Data Stream.
       With ``upload``, the camera also uploads the clips a hub picks
       itself, in H.265.
   * - ``sensors``
     - The 17.99 camera capabilities and motion zones: the image sensors of
       the camera (e.g. one motion sensor, or one per zone), each with its
       own stream services.
   * - ``multi_tier``
     - A 17.99 multi-tier RTP stream management service per sensor — H.265
       quality tiers the controller switches between.
   * - ``webrtc``
     - A 17.99 WebRTC stream management service per sensor — the path remote
       viewing takes.
   * - ``talkback``
     - Two-way audio: a ``Speaker`` service and a UDP channel the controller
       sends its audio to.
   * - ``global_operating_mode``
     - The 17.99 global operating mode service (e.g.
       ``ManuallyDisabled``, ``NightVision``); while streaming is disabled
       the camera refuses to set up live streams. Report changes made on the
       device itself with :meth:`~pyhap.camera.Camera.set_manually_disabled`
       and :meth:`~pyhap.camera.Camera.set_third_party_camera_active`.

Classic RTP live view
=====================

With ``video`` and ``audio`` options, the camera exposes the
``SelectedRTPStreamConfiguration`` flow: the controller writes its address
and SRTP keys to ``SetupEndpoints``, the camera answers, and a write to the
selected configuration starts the stream. HAP-python hands each session to
your methods:

* :meth:`Camera.start_stream <pyhap.camera.Camera.start_stream>` — start
  sending media with the negotiated parameters (resolution, ports, SRTP
  keys, …). The default runs the ``start_stream_cmd`` command (an ffmpeg
  template) with the negotiated parameters substituted in.
* :meth:`Camera.reconfigure_stream <pyhap.camera.Camera.reconfigure_stream>`
  — switch parameters of a running stream.
* :meth:`Camera.stop_stream <pyhap.camera.Camera.stop_stream>` — end it.
* :meth:`Camera.get_snapshot <pyhap.camera.Camera.get_snapshot>` — serve a
  still image in the requested size. A controller asks for it with the
  ``/resource`` request or, on a camera with ``recording``, over the HomeKit
  Data Stream. Observed with iOS 27: a camera with the Camera Buffer
  Management service is only asked the latter way.

All of the media hooks may be coroutines; a controller's request waits for
them, so they must answer quickly (see :doc:`/advanced/async`).

HomeKit Secure Video recording
==============================

With ``recording``, the controller configures what to record — the container,
video and audio settings — through the ``CameraRecordingManagement`` service.
When it turns recording on, your camera produces the fragments:

.. code-block:: python

    async def handle_recording_stream(self, stream_id):
        # the first packet is the MP4 init segment
        yield RecordingPacket(metadata=..., data=...)
        while ...:
            fragment = await read_fragment()
            yield RecordingPacket(metadata=..., data=fragment)

The async generator yields fragmented-MP4 packets
(:class:`pyhap.hds_recording.RecordingPacket`); HAP-python sets up the HomeKit
Data Stream connection with the controller and sends them, encrypted, as
they come. The controller decides when recording is active; your code
decides what a fragment contains. Motion starts a recording: call
:meth:`~pyhap.camera.Camera.set_motion_detected` when your detector fires, and
again with ``False`` when the motion is over.

Instead of overriding the method, you can pass a ``delegate`` that makes the
recordings, a :class:`~pyhap.hds_recording.RecordingProducer`. The camera
arms it while the hub has recording on and the camera is on.
:class:`~pyhap.media.recording_delegate.RecordingMediaDelegate` is one on the
media core: it transcodes one channel of a source provider to the H.264 the
hub selected and can keep a prebuffer, so a recording starts a few seconds
before the motion event:

.. code-block:: python

    from pyhap.media.recording_delegate import RecordingMediaDelegate

    # tier: the pyhap.hksv3.VideoStreamTier of the channel to record
    recording = RecordingMediaDelegate(provider, tier, prebuffer_ms=4000)
    camera = Camera({..., "recording": {"delegate": recording}}, driver, "Camera")

The channel comes from the same provider as the live sessions, so a channel
that is also watched live is pulled once. It must deliver H.265: a recording
whose first fragment has not come ``first_video_timeout`` seconds (10 s by
default) after the hub asked, e.g. from an H.264 camera or one that sends
nothing or stalls once its channel is open, fails and the hub is told so
instead of waiting. Opening the channel counts toward that time but is not cut
short: an input resolver and the media worker's own request timeout decide how
long it takes. A camera whose keyframe interval is longer than the bound needs
a prebuffer. Observed with iOS and tvOS 27: hubs
do not upload the HDS recordings of a camera that also has ``multi_tier``,
so they never appear in the Home app. Use recording on cameras without it,
or let the camera upload its clips itself, see below.

.. _media-clip-recording:

Recordings of a camera that uploads its clips
---------------------------------------------

.. note::
   HomeKit Secure Video 17.99 is a Developer Preview: this API is
   experimental and may change.

A camera with the Camera Buffer Management service (see
:doc:`/api/camera_buffer`) uploads its clips itself, in H.265. It still
sends each recording to a home hub over the data stream: the hub analyses
the fragments and answers with the clips to upload, named by the times of
their fragments.
:class:`~pyhap.media.clip_recording.ClipRecordingMediaDelegate` makes these
recordings from one channel:

.. code-block:: python

    from pyhap.media.clip_recording import ClipRecordingMediaDelegate

    recording = ClipRecordingMediaDelegate(provider, tier, prebuffer_ms=4000)
    camera = Camera(
        {..., "recording": {"delegate": recording, "upload": True}}, driver, "Camera"
    )

With ``upload`` the camera adds the Camera Buffer Management, Camera Key
Management and Camera Client Certificate Management services after its other
services, and uploads each clip a hub commands with a
:class:`~pyhap.media.clip_upload.ClipUploader`: sealed under the Camera Key,
to the publishing point the hub provisioned, while the hub still pulls the
recording. This needs the ``Recording`` extra, without it the camera raises
``ImportError`` when it is built. A recorder of your own also works as the
``delegate``, see
:class:`~pyhap.media.clip_recording.ClipRecordingProducer`; one that does not
keep its clips raises ``TypeError``. The camera has one sensor, and an
override of ``handle_recording_stream`` has to yield the packets of the
default: the clips are cut from what the default records. Only cameras with
``multi_tier`` were tried with home hubs.

* The camera sends to the publishing point's host only, over HTTP/2 with
  mutual TLS. It follows no redirect and uses no proxy from the environment.
* An object that does not arrive is sent again for about half a minute, e.g.
  while a router restarts, and for about a minute and a half if the
  publishing point takes the connection but does not answer. After that, or
  once the publishing point refuses an object, the clip is dropped and
  reported to the hub as a failed session, with a warning in the log. If the
  publishing point still takes it, a closing playlist ends the clip with
  what was sent. Nothing is kept or sent again later.
* A fragment is one object, so its size is limited: the `HAP-NodeJS
  write-up of the protocol`_ saw 9.1 MB taken and 11.9 MB refused (``413``),
  which drops the clip. A fragment is as long as the channel's IRAP interval. At
  4 s that is about 18 Mbit/s, at 10 s about 7 Mbit/s.
* If the publishing point refuses the credentials (``401``), the camera asks
  the hub for new ones.
* A clip holds at most five minutes. The camera ends a longer one itself
  and carries on at once in a new clip. Hubs on tvOS 27 were seen to cut a
  recording at the same length; such a Start joins the clip the camera has
  begun.
* Stopping the camera, or its recording transport alone, ends the clips on
  their way with the fragments already sent: each gets its closing playlist.
  Observed with tvOS 27: such a clip stays in the Home app at that length.
  Removing the last pairing drops the uploads and what the hub provisioned.

A camera with ``multi_tier`` that uploads its clips needs no ``video`` and
``audio`` options. Without them it has no ``CameraRTPStreamManagement``
service and produces no H.264 at all: live view runs over the multi-tier and
WebRTC services, recordings are uploaded in H.265.

* Controllers that do not know the 17.99 services cannot view such a
  camera.
* Without ``upload`` the options stay required. Observed with iOS 27: a
  camera with neither the RTP stream management service nor the Camera
  Buffer Management service is shown as not responding.
* Observed with home hubs on tvOS 27: they record a camera without the
  service like one with it.
* Choose before the camera is paired. Leaving the service out changes the
  instance IDs of the services after it, and when it was taken from a
  paired camera, the hubs stopped recording that camera and did not start
  again when the service came back (observed once).

It differs from the H.264 recording above:

* The channel's H.265 is recorded as it is; ffmpeg only repackages it and
  encodes the sound to AAC. A recording costs no video transcode. Size,
  frame rate and bit rate are the channel's, not what the hub selected, and
  a fragment is as long as the channel's IRAP interval: give the channel an
  IRAP picture every few seconds. The sample entry is ``hvc1``; with
  ``hev1`` a hub ends the recording (observed with tvOS 27).
* The Camera Recording Management service offers the H.264 recording
  configurations all the same, and a hub selects one of them. Observed with
  tvOS 27: hubs take the H.265 recordings of such a camera, and a camera
  that named H.265 in the offered configuration was not recorded (observed
  once).
* Each fragment starts with a ``prft`` box, written by HAP-python, that
  states when the fragment begins: the wall clock time the recording's first
  picture arrived, plus the media time since. With a prebuffer that is in
  the past. A hub counts the same way, from the time of the first fragment
  (observed with tvOS 27), so its commands name the fragments exactly.
* The fragments also go into a :class:`~pyhap.media.clip_buffer.ClipBuffer`,
  :attr:`~pyhap.media.clip_recording.ClipRecordingMediaDelegate.clip_buffer`, and
  stay there for a minute after the recording ended.

:class:`~pyhap.media.clip_recording.ClipBufferDelegate` takes the hub's
commands from the :class:`~pyhap.camera_buffer.BufferController`. For each
clip the hub starts it calls ``on_clip`` with the command and a
:class:`~pyhap.media.clip_buffer.Clip`: the initialization segment and an
asynchronous iterator over the clip's whole fragments, from the one that
holds the start time to the one that ends at the stop time. The hub's stop
can come after the recording has ended, so a clip holds its newest fragment
back until the next one arrives or the stop is known. The hub's verdicts
are noted on the fragments and change no clip.

To do something else with the clips, leave ``upload`` out and build the
controller yourself:

.. code-block:: python

    from pyhap.camera_buffer import BufferController
    from pyhap.media.clip_recording import ClipBufferDelegate

    camera = Camera({..., "recording": {"delegate": recording}}, driver, "Camera")

    def on_clip(upload, clip):
        # start a task: clip.init, then "async for fragment in clip"
        ...

    delegate = ClipBufferDelegate(recording.clip_buffer, on_clip)
    controller = BufferController(camera, delegate)

The camera does not know these clips. Once the last pairing is gone, in
:meth:`~pyhap.accessory.Accessory.reset_accessory_state`, close the
``ClipBufferDelegate`` and ``recording.clip_buffer``, so that the next home
gets no footage of the last one. Such a camera keeps its ``video`` and ``audio``
options: only the ``upload`` option lets a camera leave them out.

.. _HAP-NodeJS write-up of the protocol: https://github.com/homebridge/HAP-NodeJS/blob/latest/guides/HKSV3Protocol.md

:attr:`~pyhap.camera.Camera.recording_active` and
:attr:`~pyhap.camera.Camera.recording_audio_active` tell whether the hub turned
recording and its audio on. To react to a change, override
:meth:`~pyhap.camera.Camera.recording_state_changed`; it runs once per burst of
writes from the hub, after the state is saved. The camera closes a running
recording before that when the hub turned recording off or changed its audio
setting. The recording settings survive
a restart, see :ref:`advanced-state-camera`. With the ``sensors`` option,
:attr:`~pyhap.camera.Camera.camera_zones` holds the motion zones the
controller drew.

The 17.99 stream services
==========================

The ``sensors``, ``multi_tier`` and ``webrtc`` options add the newer stream
services, one set per image sensor. A controller drives them through the same
write/answer handshake, but the media is no longer a method override — it is
a **delegate**, one object per camera:

* :class:`~pyhap.camera_multi_tier.MultiTierDelegate` sends the media of
  multi-tier RTP sessions;
* :class:`~pyhap.camera_webrtc.WebRTCDelegate` runs the media of WebRTC
  sessions.

A delegate is called with *hooks* — one coroutine per thing the controller
asks for:

.. list-table::
   :header-rows: 1
   :widths: 30 70

   * - :class:`~pyhap.camera_multi_tier.MultiTierDelegate` hook
     - Called when the controller …
   * - ``handle_prepare(session)``
     - prepares a session (before the Setup Endpoints answer)
   * - ``handle_start(session, video_tier, audio_tier)``
     - starts streaming in the selected tiers
   * - ``handle_reconfigure(session, video_tier, audio_tier)``
     - switches a running stream to other tiers
   * - ``handle_end(session)``
     - releases a session that ended — exactly once per session the
       delegate saw

.. list-table::
   :header-rows: 1
   :widths: 30 70

   * - :class:`~pyhap.camera_webrtc.WebRTCDelegate` hook
     - Called when the controller …
   * - ``handle_solicit_offer(session, video_tier, audio_tier)``
     - asks for the offer of a new session
   * - ``handle_answer(session, sdp, candidates)``
     - sends its answer — start the media now
   * - ``handle_reoffer(session, sdp, options)``
     - makes a new offer for an active session
   * - ``handle_update_session(session, add_keys, remove_kids)``
     - changes the SFrame keys it sends with
   * - ``handle_end(session)``
     - releases a session that ended — exactly once per session the
       delegate saw

Raise :class:`pyhap.camera_stream.StreamError` from a hook to answer the
controller's request with a specific status; anything else answers with an
error. A hook that runs past its deadline (``hook_timeout``, bounded by the
HAP response timeout) is cancelled and its session ends.

Sessions
--------

Every controller connection's stream is a *session* — a
:class:`~pyhap.camera_stream.StreamSession` — and the camera keeps a state
machine per session:

.. mermaid::
   :align: center

   stateDiagram-v2
       direction LR
       [*] --> NEW
       NEW --> PREPARED: handle_prepare (multi-tier)
       NEW --> SOLICITED: handle_solicit_offer (WebRTC)
       SOLICITED --> ANSWERING: answer received
       ANSWERING --> ACTIVE: answer applied
       PREPARED --> STARTED: handle_start
       STARTED --> STARTED: handle_reconfigure
       ACTIVE --> ACTIVE: handle_reoffer / keys updated
       PREPARED --> ENDED
       STARTED --> ENDED
       ACTIVE --> ENDED
       ENDED --> [*]

Three rules shape the lifecycle:

* **A session belongs to the connection that set it up.** Its
  :class:`~pyhap.connection.HAPConnectionHandle` identifies the connection —
  stable even when a later connection reuses the same address — and only
  that connection may control the session. When the connection closes, its
  sessions end (the camera calls your ``handle_end`` for them).
* **A hook runs as a task the session owns**, with a deadline; a HAP request
  waits for it until the deadline and is then answered — a slow hook does
  not stall the camera forever.
* **``handle_end`` runs exactly once** per session the delegate saw, in the
  background if need be — whatever failed or timed out before. Until it
  finishes, the session still counts towards the limits
  (``max_sessions`` per sensor, ``max_sessions_per_connection``).

A delegate keeps per-session state on the *session object* (``session.data``
is yours) — not keyed by session ID: a controller may reuse the ID of a
session that is still being released. When the media fails on your side, end
the session yourself with :meth:`StreamSession.end
<pyhap.camera_stream.StreamSession.end>` — e.g. when a viewer hangs up their
WebRTC connection, which the HAP side cannot see.

Where the media core fits
=========================

Sessions of one camera should not each pull the camera themselves, and
per-packet work should not run on the caller's loop. The
:mod:`pyhap.media` package is the shared core for delegates that want both:
one media *pull* per *channel* (one camera input, e.g. a quality tier),
fanned out to every session of that channel, with the reassembly and
protection running on a media *worker* — a thread or a child process, one
per application.

The delegates are free to use it or not: the
:class:`~pyhap.camera_multi_tier.MultiTierDelegate` and
:class:`~pyhap.camera_webrtc.WebRTCDelegate` protocols say only what the
hooks must do. See :doc:`/media/architecture` for the design of that core —
channels and sessions, the worker, and the lease lifecycle.

For multi-tier RTP there is a ready delegate on that core:
:class:`~pyhap.media.multi_tier_delegate.MultiTierMediaDelegate` sends each
session from the source of its tier's channel, and moves it to another
channel when the controller switches tiers. Give it a source provider with
one ffmpeg input per tier:

.. code-block:: python

    from pyhap.media.ffmpeg import FFmpegSourceProvider
    from pyhap.media.multi_tier_delegate import MultiTierMediaDelegate
    from pyhap.media.worker import MediaWorker

    worker = MediaWorker()
    provider = FFmpegSourceProvider({"high": [...], "medium": [...]}, worker=worker)
    camera = Camera(
        {
            ...,
            "multi_tier": {"delegate": MultiTierMediaDelegate(provider)},
        },
        driver,
        "Camera",
    )

Start the worker before the first session; see
:class:`~pyhap.media.multi_tier_delegate.MultiTierMediaDelegate`.

For WebRTC, :class:`~pyhap.media.webrtc_delegate.WebRTCMediaDelegate` makes
the offer the controller asks for (host ICE candidates, DTLS-SRTP, SFrame)
and sends from the same provider, so a channel watched locally and remotely is
pulled once. The offer only binds ports; the camera is pulled when the
controller answers. It needs the ``WebRTC`` extra
(``pip install HAP-python[WebRTC]``):

.. code-block:: python

    from pyhap.media.webrtc_delegate import WebRTCMediaDelegate

    camera = Camera(
        {
            ...,
            "multi_tier": {"delegate": MultiTierMediaDelegate(provider)},
            "webrtc": {"delegate": WebRTCMediaDelegate(provider)},
        },
        driver,
        "Camera",
    )

Pass ``on_audio`` to receive the controller's talkback as Opus packets.

A controller may name itself by an mDNS ``.local`` name in its answer. The
delegate resolves such names with the Zeroconf instance of the camera's
driver: the one it advertises with, or the ``async_zeroconf_instance`` the
application gave it, which has to run on the driver's loop. It asks for at
most four names and waits up to two seconds for them, at most a quarter of
the ``hook_timeout`` the answer has: with a short one, an answer that takes
more than a second is missed. Without an instance, and for a name that does
not resolve, the controller is only reached when its own connectivity checks
get to the camera.

.. _media-camera-without-h264:

A camera without H.264
----------------------

.. note::
   HomeKit Secure Video 17.99 is a Developer Preview: this API is
   experimental and may change.

With the three delegates of the media core a camera needs no H.264 at all:
live view runs over the multi-tier and WebRTC services, and the camera
uploads its recordings itself (see :ref:`media-clip-recording`). Leave the
``video`` and ``audio`` options out and turn ``upload`` on:

.. code-block:: python

    from pyhap import hksv3
    from pyhap.camera import Camera
    from pyhap.media.clip_recording import ClipRecordingMediaDelegate
    from pyhap.media.ffmpeg import FFmpegSourceProvider
    from pyhap.media.multi_tier_delegate import MultiTierMediaDelegate
    from pyhap.media.webrtc_delegate import WebRTCMediaDelegate
    from pyhap.media.worker import MediaWorker

    # sensor: the pyhap.hksv3.SensorConfiguration of the camera
    worker = MediaWorker()
    provider = FFmpegSourceProvider(
        {"high": [...], "medium": [...], "low": [...]}, worker=worker
    )
    # Records the sensor's first video encoding.
    recording = ClipRecordingMediaDelegate(
        provider, hksv3.tiers_from_sensor(sensor)[0], prebuffer_ms=4000
    )
    camera = Camera(
        {
            "address": "192.168.1.226",
            "sensors": [sensor],
            "global_operating_mode": [],
            "multi_tier": {"delegate": MultiTierMediaDelegate(provider)},
            "webrtc": {"delegate": WebRTCMediaDelegate(provider)},
            "recording": {"delegate": recording, "upload": True},
        },
        driver,
        "Camera",
    )

This needs the ``WebRTC`` and ``Recording`` extras. The camera has no
``CameraRTPStreamManagement`` service: controllers that do not know the
17.99 services cannot view it, and whether it has the service is to be
chosen before it is paired.

Talkback
========

With ``talkback``, the camera answers the Setup Endpoints handshake with a
local UDP port, and the controller sends its microphone to it, SRTP-encrypted
with the session's keys. :class:`pyhap.camera_talkback.TalkbackReceiver`
binds the port, decrypts and depacketizes, and calls
:meth:`Camera.talkback_audio_received <pyhap.camera.Camera.talkback_audio_received>`
with the audio payload of each packet — however your platform wants to
consume it.

To replace the entire receive path (UDP socket, SRTP, RTP parse, and
playback), override
:meth:`pyhap.camera.Camera.create_talkback_receiver`. It must return an
object that implements
:class:`pyhap.camera_talkback.TalkbackReceiverProtocol`.
The receiver is created during ``set_endpoints`` and started after the
stream is successfully configured (with the negotiated audio codec
available). The default implementation returns a
:class:`pyhap.camera_talkback.TalkbackReceiver` that calls
:meth:`pyhap.camera.Camera.talkback_audio_received`.