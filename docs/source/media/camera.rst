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
       RTP/SRTP, negotiated per session.
   * - ``recording``
     - HomeKit Secure Video recording: the controller configures what to
       record, and the camera uploads fragments over the HomeKit Data Stream.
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
  still image in the requested size.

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
so they never appear in the Home app. Use recording on cameras without it.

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
(``pip install 'HAP-python[WebRTC]'``):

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