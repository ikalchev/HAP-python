.. _media-architecture:

===========================
Camera streaming design
===========================

The HomeKit camera stream services — multi-tier live view, WebRTC and HKSV
recording — leave the media to a delegate. Everything a media delegate needs
is shared in :mod:`pyhap.media`, added with the "media core": **one camera
connection per channel** instead of per session, and the per-packet work kept
off the loop that serves the HAP protocol.

.. note::
   The multi-tier RTP sender (:mod:`pyhap.media.multi_tier`), the HKSV
   recorder (:mod:`pyhap.media.recording`) and the WebRTC sender
   (:mod:`pyhap.media.sender`) use this core. This page describes the shared
   part they are built on: :mod:`pyhap.media`.

The problem
===========

Before the media core, every stream session cost its own camera connection:
one ffmpeg per session pulled the camera, trans-coded it, and sent it to one
controller. Two phones watching the same camera meant two camera connections
and two transcodes.

Two pressures shaped the design:

* *Sessions of one camera must share the camera.* A channel — one media input
  of the camera, for example one quality tier — has one media pull and one
  input source, fanned out to every session of that channel.
* *Per-packet work must not run on the caller's loop.* An application that
  embeds HAP-python usually runs everything on one event loop; Home Assistant
  runs the HAP accessory on its main loop. RTP reassembly and SRTP for every
  packet of every session belong on a loop of their own.

Channels and sessions
=====================

channel
    One media input of a camera, identified by any hashable key. Tiers that
    resolve to the same input share a channel. The ffmpeg provider resolves
    the input for every lease and again for every restart of its process, so
    an input whose URL changes, for example with a token that expires, names
    its channel with the ``key`` of :class:`~pyhap.media.ffmpeg.FFmpegInput`
    to stay shared.

session
    One HomeKit stream session. It attaches to the channel's source as a
    *consumer* and gets a *lease* on it.

Per channel (shared):

* the :class:`~pyhap.media.source.MediaSource` — two loopback UDP ports and
  the H.265 reassembly, done **once** for all sessions, plus the measured
  input bit rate and GOP;
* the media *pull* — for example one ffmpeg process started by
  :class:`~pyhap.media.ffmpeg.FFmpegSourceProvider` (video copied with
  ``dump_extra``, audio transcoded to Opus).

Per session (not shared):

* the RTP output stream — SSRC, sequence and timestamp rewriting, sender
  reports, NACK history — see :class:`pyhap.media.rtp.OutboundStream`;
* SRTP/SFrame protection and RTCP for that one controller.

The worker
==========

The sources (and, with the sender PRs, the session senders) run in a
:class:`~pyhap.media.worker.MediaWorker`: **one event loop shared by all
cameras of the application**. Only HAP signalling stays on the caller's
loop; the worker's proxies have the same async API as the real objects and
call their events back on the caller's loop.

Two modes:

* a **thread** of the caller's process (the default) — shares the loggers,
  costs no second interpreter, but shares the GIL with the application;
* a **child process** (``MediaWorker(separate_process=True)``, POSIX only) —
  logs to its own rotating file ``<log_dir>/pyhap-media-<pid>.log``, with its
  stderr and stdout redirected there so a crash leaves its traceback;
  starting a worker process removes such files that were not written for a
  week. ``log_dir`` is configurable, defaulting to a per-user directory in
  the temp dir.

Either way the worker talks over a socket pair in length-prefixed frames: a
4-byte JSON length, a 4-byte binary length, then a JSON object and raw bytes.
**Nothing is pickled.** When the worker ends, every session and source of it
ends with a reason and the next use starts a new one.

The flow
========

.. mermaid::
   :align: center

   flowchart TD
       CAM["Camera / RTSP source"]

       subgraph "Caller process — control plane (HAP signalling)"
           SRV["Stream services + session senders"]
           POOL["SourcePool<br>one source and one pull per channel"]
           PULL["FFmpegPull<br>spawn / restart / terminate"]
           FF["ffmpeg child process<br>one per channel"]
       end

       subgraph "MediaWorker — data plane<br>a thread by default, or a child process"
           SRC["MediaSource<br>two UDP ports, H.265 reassembly,<br>bitrate + GOP measurement"]
           SND["Session senders<br>RTP rewriting, SRTP, RTCP, pacing"]
       end

       CAM -->|"one pull per channel"| FF
       SRV -->|"lease / activate / release"| POOL
       POOL -->|"first answered session"| PULL
       PULL -->|"spawn / restart / terminate"| FF
       POOL -.->|"open / close source<br>(socketpair, JSON frames)"| SRC
       FF -->|"plain RTP to the loopback ports"| SRC
       SRC -->|"access units, reassembled once"| SND
       SND -->|"SRTP / SFrame"| CTRL["HomeKit controllers"]

The pull (ffmpeg) lives on the caller's side: it does not matter which
process owns the loopback ports, and its lifecycle — start on the first
answered session, restart with backoff, stop — is low-frequency control work
tied to the pool's lease counting. The worker carries the per-packet load:
reassembly, and with the sender PRs the RTP rewriting and SRTP of every
session.

The lifecycle of a channel
===========================

The ports of a source are bound by the first lease; the pull starts with the
first answered session and stops with the last one; the source is closed
with the last lease.

.. mermaid::
   :align: center

   sequenceDiagram
       autonumber
       participant A as Session 1
       participant B as Session 2
       participant P as SourcePool
       participant F as ChannelPull (ffmpeg)
       participant S as MediaSource

       A->>P: lease(channel)
       P->>S: bind the input ports
       A->>P: activate()
       P->>F: start pull
       B->>P: lease(channel)
       Note over P,S: same channel: source and pull are reused
       B->>P: activate()
       Note over F: pull already running
       A->>P: release()
       Note over F: pull keeps running for session 2
       B->>P: release()
       P->>F: stop pull
       P->>S: close source ("no sessions left")

A lease (:class:`~pyhap.media.pool.ChannelLease`) is:

``lease(channel, pull)``
    Take a claim on the channel's source, opening the source and the pull
    if the channel has none yet. ``pull`` is a factory so that a failing
    one leaves no source behind.

``activate()``
    The session was answered: count it, and start the pull if it is the
    first answered session of the channel.

``keyframe_requested(age, gop)``
    Forward a controller's keyframe request to the pull. The ffmpeg provider
    restarts its process only when no IRAP picture arrived for twice the GOP
    and ffmpeg has run at least that long — a copied stream gets its next
    IRAP picture with the next GOP anyway.

``release()``
    The session ended, exactly once. The last release stops the pull and
    closes the source.

If the source ends on its own — its worker exited, or the camera is gone —
every attached session is told and ends, and the channel is forgotten; the
next lease opens a fresh source.

Clips a camera uploads itself
=============================

A camera with the ``upload`` of the ``recording`` option sends the clips a
hub asks for to the hub's publishing point (see
:ref:`media-clip-recording`). Four objects share the work:

* The :class:`~pyhap.media.clip_recording.ClipRecordingMediaDelegate`
  records as every recording delegate does and also puts each dated fragment
  into its :class:`~pyhap.media.clip_buffer.ClipBuffer`.
* The :class:`~pyhap.camera_buffer.BufferController` owns what a hub
  provisions: client certificate, Camera Key and publishing point. It keeps
  them in the accessory's stored state and takes the hub's Start and Stop.
* The :class:`~pyhap.media.clip_recording.ClipBufferDelegate` cuts a
  :class:`~pyhap.media.clip_buffer.Clip` out of the buffer for each Start.
* The :class:`~pyhap.media.clip_upload.ClipUploader` runs one task per clip.
  It packages and seals with :mod:`pyhap.media.cmaf` and sends with an
  :class:`~pyhap.media.ingest.IngestClient`.

All four run on the camera's loop. Only the TLS setup of a new connection
and the writing of the state file leave it, for a thread.

A clip begins with the hub's Start and ends with its Stop, with the end of
its recording, or after five minutes, where the camera carries on in a new
clip. Memory is bounded per clip: one that is recorded faster than it is
sent, or that nobody reads, is dropped and reported to the hub as failed.
Nothing is kept to be sent later. ``Camera.stop()`` closes the clips on
their way with what was sent, and removing the last pairing drops them
together with what the hub provisioned.

The modules
===========

.. list-table::
   :header-rows: 1

   * - Module
     - Responsibility
   * - :mod:`pyhap.media`
     - ``MediaError``, lazy exports of the package
   * - :mod:`pyhap.media.rtp`
     - RTP/RTCP (RFC 3550, RFC 4585), an SRTP output stream
   * - :mod:`pyhap.media.hevc`
     - H.265 RTP depacketizer and packetizer (RFC 7798)
   * - :mod:`pyhap.media.source`
     - ``MediaSource``: the RTP input ports and the one reassembly
   * - :mod:`pyhap.media.pool`
     - ``SourcePool``: channels, leases, pull start/stop
   * - :mod:`pyhap.media.ffmpeg`
     - ``FFmpegSourceProvider``: the reference pull per channel
   * - :mod:`pyhap.media.clip_recording`
     - ``ClipRecordingMediaDelegate``: recordings of a camera that uploads
       its clips itself, H.265 as it is in dated fragments
   * - :mod:`pyhap.media.clip_buffer`
     - ``ClipBuffer``: the fragments of a recording and the clips a hub
       cuts from them
   * - :mod:`pyhap.media.clip_upload`
     - ``ClipUploader``: packages, seals and uploads the clips, one session
       of at most five minutes each
   * - :mod:`pyhap.media.cmaf`
     - Clip packaging: content key, sealing, playlists, reading fragmented
       MP4 (no I/O)
   * - :mod:`pyhap.media.ingest`
     - ``IngestClient``: HTTP/2 with mutual TLS to the publishing point
   * - :mod:`pyhap.media.worker`
     - ``MediaWorker``: the loop the sources run on
   * - :mod:`pyhap.media._worker`
     - The worker thread/process itself (internal)

Dependencies
============

``pylibsrtp`` became a regular dependency of HAP-python with the media core:
talkback, multi-tier streams and the media package all need SRTP. The
``Talkback`` extra remains as an empty alias for existing installs.