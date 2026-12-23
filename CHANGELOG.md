# Changelog

All notable changes to this project will be documented in this file (since version `1.1.8`).
If you notice that something is missing, please open an issue or submit a PR.

The format is based on [Keep a Changelog](http://keepachangelog.com/en/1.0.0/).

<!--
Sections
### Added
### Changed
### Deprecated
### Removed
### Fixed
### Breaking Changes
### Developers
-->

## [Unreleased]

### Added
- A camera with `multi_tier` and `webrtc` that uploads its clips
  (`"recording": {..., "upload": True}`) needs no `video` and `audio` options:
  without them it has no RTP stream management service and produces no H.264.
  Observed with iOS and tvOS 27: such a camera is shown and recorded like
  one with the service. Without `upload` the options stay required. Choose
  before the camera is paired: leaving the service out changes instance IDs.
  The camera documentation has a full example, "A camera without H.264".
- Camera option `"recording": {"delegate": recording, "upload": True}`: a
  camera uploads the HomeKit Secure Video clips a home hub commands itself
  (HomeKit Secure Video 17.99, Developer Preview). `recording` is a
  `ClipRecordingMediaDelegate`, or any other `ClipRecordingProducer`: a
  recorder that keeps its fragments in a `ClipBuffer`. The camera adds the
  Camera Buffer Management, Camera Key Management and Camera Client Certificate
  Management services after its other services and sends each clip to the hub's
  publishing point with the new `pyhap.media.clip_upload.ClipUploader`:
  multivariant playlist, opening media playlist and sealed initialization
  segment at the clip's first fragment, each sealed fragment as it arrives, the
  closing playlist at the hub's Stop. A clip whose upload fails is dropped and
  reported as a failed session, closed with what was sent if possible, and so
  is one whose upload falls behind its recording by more than the clip buffer
  holds. A clip on its way when the camera is stopped ends with the fragments
  already sent, one that had not started is reported as failed. At most eight
  clips are uploaded at once. A clip holds at most five minutes: the camera
  ends a longer one and carries on in a new clip under a new session number
  (`BufferController.continue_upload`, `BufferUpload.continues`), and a hub's
  own cut joins that clip instead of starting another. Credentials the
  publishing point refuses are reported to the controller
  (`BufferController.credentials_refused`), which asks the hub for new ones.
  Needs the `Recording` extra, without it the camera raises `ImportError` when
  it is built (`pyhap.media.ingest.require_http2`). With the option the camera
  does not warn that hubs drop the HDS recordings of a multi-tier camera.
  `Camera.stop()` ends the uploads and the recording listener also when a
  stream cannot be closed, and `Camera.stop_recording_transport()` ends the
  uploads for an application that overrides `stop()`. `Camera.clip_uploader` is
  the camera's uploader.
- Camera snapshots over the HomeKit Data Stream: a camera with `recording`
  answers `dataSend` streams of type `ipcamera.snapshot` from
  `get_snapshot`/`async_get_snapshot`, like the `/resource` request.
  Observed with iOS 27: a camera with the Camera Buffer Management service
  is only asked this way.
- `pyhap.media.cmaf`: packaging of the HomeKit Secure Video clips a camera
  with Camera Buffer Management uploads itself. Derives the content key from
  the Camera Key, seals segments with AES-256-GCM, builds the multivariant and
  media playlists and reads codecs, durations and the wall clock from
  fragmented MP4. The module does no I/O.
- `pyhap.camera_buffer`: the Camera Buffer Management, Camera Key Management
  and Camera Client Certificate Management services of HomeKit Secure Video
  17.99 (Developer Preview). A `BufferController` answers a hub's certificate
  request, keeps the client certificate, the Camera Key and the publishing
  point in the accessory's stored state, raises Needs Update when the set is
  incomplete, the certificate enters its last week or the publishing point
  refused it, and hands the hub's
  verdicts and upload commands to a `BufferDelegate`. An upload command is
  refused without a delegate or a complete set of credentials. Only a
  pairing with admin rights may provision the camera, write its commands
  and read the publishing point, which no other representation of the camera
  shows. The clip session numbers begin at the current time, the stored one
  runs ahead of the numbers in use and a restart skips to the current time,
  so a camera uses none twice, also after it was unpaired or its state file
  was put back from a backup. A motion event alone does not write the state
  file.
  `Camera.buffer_controller` is the camera's controller.
- `pyhap.media.clip_recording` and `pyhap.media.clip_buffer`: the recordings
  of a camera that uploads its clips itself. `ClipRecordingMediaDelegate`
  records a channel's H.265 as it is (`passthrough_ffmpeg_args`: video copied
  under the sample entry `hvc1`, sound as AAC), puts a `prft` box with the
  time of recording in front of each fragment and keeps the fragments in a
  `ClipBuffer`. `ClipBufferDelegate` turns a hub's upload commands into
  clips, asynchronous iterators over whole fragments between the start and
  the stop time. The recorder reports when the first picture of a recording
  arrived (`Recorder.on_origin`), also from the media worker, so a recording
  that starts with its prebuffer is dated in the past. `pyhap.media.cmaf`
  gained `prft_box`, `ntp_time` and `unix_time`; `pyhap.hds_recording` gained
  `fmp4_recording_segments`.
- `pyhap.media.ingest.IngestClient`: sends the objects of a recorded clip
  (playlists, initialization and media segments) to a publishing point, one
  HTTP/2 `PUT` each with mutual TLS. It sends to the publishing point's host
  only, follows no redirect and repeats an object on a new connection after
  a `5xx` answer or a failed connection, for about half a minute. The
  publishing point address, a credential, stays out of the module's logs,
  results and exceptions.
  `pyhap.media.ingest.user_agent` builds the `User-Agent` a publishing point
  expects. Needs the new `Recording` extra (`httpx` with HTTP/2).
- `CharacteristicDelegate.store_reads`: turned off, the driver does not store
  what `on_get` answers on the characteristic. For values not everybody may
  see: the stored value is part of `AccessoryDriver.get_accessories`.
- `State.on_unpaired`: called once the last pairing is gone.

### Changed
- A camera with `recording` now answers snapshot requests over the HomeKit
  Data Stream (`ipcamera.snapshot`) with `get_snapshot`/`async_get_snapshot`.
  Before, such a request was refused.
- A multi-tier camera that records over HDS warns that hubs do not upload
  its recordings when it starts (`Camera.run()`), no longer when it is
  built: a `BufferController` may be built on the camera after it.

### Fixed
- Reset the accessories also when an application removes the last pairing with
  `State.remove_paired_client`, as Home Assistant does. Only
  `AccessoryDriver.unpair` did.
- Do not end an HDS recording whose prebuffer is larger than 32 MiB as one
  whose transcoder fell behind.
- Keep what a stopped recording transcoder still writes, and its end, out of
  the recording after it, also with a media worker.
- Enable TCP keepalive on controller connections, so that connections whose
  close never reached the accessory are dropped after about 20 minutes instead
  of accumulating until the 90 hour idle timeout.

## [6.0.1] - 2026-12-14

### Fixed
- Match SRP pair-setup proofs to Apple's HomeKit ADK encoding, while still
  accepting the proof encodings of other controllers.
  [#609](https://github.com/ikalchev/HAP-python/pull/609)
- Decrypt a frame of exactly `MIN_BLOCK_LENGTH` bytes immediately instead of
  buffering it until more data arrives.
  [#608](https://github.com/ikalchev/HAP-python/pull/608)

### Developers
- CI: let xdist pick the worker count instead of a fixed `-n 8`.
  [#607](https://github.com/ikalchev/HAP-python/pull/607)

## [6.0.0] - 2026-12-11

### Added
- `pyhap.client`: a HAP client (controller) package speaking the real
  protocol - pair-verify, encrypted transport, characteristic reads/writes,
  event subscriptions and `EVENT` push frames. Moved out of
  `benchmarks/client.py` (now `pyhap.client.HAPClient`) and extended with
  batch reads/writes, unsubscribe, raw event access and
  `ClientIdentity.save`/`load` for persisting the controller identity (UUID
  + private key, written atomically with 0600 permissions), plus the
  `HAPClient.new_persistent(filepath=...)` convenience that loads the
  identity from a file or creates and backs it up there. The accessory LTPK
  is optional: pass it once (raw bytes via `accessory_ltpk=`, or read from
  the accessory's state file via `accessory_state=` /
  `load_accessory_ltpk`) to pin it in the file (trust on first use; a
  conflicting pinned LTPK raises `ValueError` — migrating to another
  accessory means editing the client file), or
  omit it for an encrypted but unauthenticated session. Also
  `add_client_pairing(state_file, identity)` registers a client identity in
  the accessory's `accessory.state` offline (atomic write, no driver
  needed), for running the client on a different machine than the
  accessory. The API docs spell
  out the pairing assumptions (pair-verify only; pair the identity with
  `AccessoryDriver.pair` first) and the cross-machine steps. Covered by the
  new integration tests in `tests/integration/`.
  [#582](https://github.com/ikalchev/HAP-python/pull/582)
- `python -m pyhap.client` CLI for offline controller management:
  `new -f client.state` creates a persistent controller identity and prints
  the public (uuid + public key) JSON to register elsewhere; `register -f
  client.json -a accessory.state` adds the pairing to the accessory's state
  file without a running driver; `list -a accessory.state` prints
  `<uuid>: <permissions>`; `deregister -a accessory.state <uuid> [--yes]`
  removes a pairing (guarded, since removing the last admin wipes all
  pairings). Also `load_accessory_state`/`save_accessory_state`/
  `remove_client_pairing` in `pyhap.client` for the programmatic equivalent.
- Test tooling that fails on awaitables that are never awaited: pytest now
  promotes `RuntimeWarning` ("coroutine ... was never awaited", surfacing as
  `PytestUnraisableExceptionWarning` under the error filter) to test
  failures via `filterwarnings` in `pyproject.toml`, a guard fixture in
  `tests/conftest.py` fails any test during which asyncio logs "Task was
  destroyed but it is pending!", and ruff's `RUF006` flags
  `create_task`/`ensure_future` results that are not kept. Together with the
  `_noop()` side effect of the `async_zeroconf` mock, this makes the existing
  start/stop tests fail if the driver ever stops awaiting the broadcast
  awaitables zeroconf returns (the
  [#580](https://github.com/ikalchev/HAP-python/pull/580) bug class).
  `tests/test_asyncio_guards.py` guards the `filterwarnings` config itself.
- Characteristic and service delegates (`pyhap.delegates`) with request
  contexts (`pyhap.context`): the reads, writes and event subscriptions of a
  characteristic dispatch to a delegate — every call an awaited coroutine
  function under a request deadline, with a frozen context carrying the
  controller's connection, identity and privileges. A service delegate is
  the pre-check of the grouped writes of its service: it may refuse them by
  raising `HapStatusError`, which restores the previous values and notifies
  nobody. `delegate` is never `None`: without an assigned one the default
  delegate — the wrapper of the legacy callbacks without any — answers,
  and reading the legacy callbacks of a delegate-wired object raises
  `ValueError`.
  [#584](https://github.com/ikalchev/HAP-python/pull/584)
- `HapStatusError` (`pyhap.errors`): a callback answers a curated HAP status
  code by raising it, so a busy or refusing accessory no longer fails with
  the generic `-70402`. A legacy callback may raise it too.
  [#75](https://github.com/ikalchev/HAP-python/issues/75)
- Async getters: `GET /characteristics` and `GET /accessories` await the
  `on_get` of every readable characteristic under the request deadline — a
  legacy getter wrapped into the delegate — so a getter may do IO. A getter
  that fails or misses the deadline answers per characteristic
  (`-70402` / `-70408`).
- Connection lifecycle hooks on `Accessory`: `client_connected` and
  `client_verified`, async and isolated like the existing
  `client_disconnected`.
- A stable per-connection identity (`HAPConnectionHandle`,
  `pyhap.connection`), which camera streaming sessions are keyed by: a new
  connection reusing a closed one's address can no longer control its
  sessions.
- `accessories/busy_lock.py`, an example accessory that refuses a lock with
  `RESOURCE_BUSY` instead of answering a silent failure.
- `accessories/delegate_lightbulb.py`, an example accessory built on
  delegates, contexts and `HapStatusError`.
- `pyhap.adaptive_lighting.AdaptiveLightingController` is wired with
  delegates like the rest of pyhap: a `CharacteristicDelegate` serves the
  `TransitionControl` reads and writes, and a `ServiceDelegate` gate of the
  lightbulb service disarms the schedule when a controller writes
  `ColorTemperature` itself — no legacy callback and no
  `sender_client_addr` parameter anywhere in the module.
  [#589](https://github.com/ikalchev/HAP-python/pull/589)
- Camera talkback receive path is extensible: override
  `Camera.create_talkback_receiver()` to return a custom
  implementation of `TalkbackReceiverProtocol` instead of the
  built-in `TalkbackReceiver`. The receiver is started only after
  the stream starts successfully and is given the negotiated audio
  configuration (at least `a_codec`).
  [#564](https://github.com/ikalchev/HAP-python/pull/564)
  [#585](https://github.com/ikalchev/HAP-python/pull/585)
- HomeKit Secure Video 17.99 camera support: camera capabilities, motion
  zones and the global operating mode service
  ([#532](https://github.com/ikalchev/HAP-python/pull/532)), the multi-tier
  RTP and WebRTC stream services
  ([#545](https://github.com/ikalchev/HAP-python/pull/545)) built on a shared
  media core and source pool
  ([#546](https://github.com/ikalchev/HAP-python/pull/546)), multi-tier
  streaming sessions from that pool
  ([#547](https://github.com/ikalchev/HAP-python/pull/547)), HKSV clip
  recording with a prebuffer
  ([#548](https://github.com/ikalchev/HAP-python/pull/548)), WebRTC streaming
  for remote live view
  ([#549](https://github.com/ikalchev/HAP-python/pull/549)), the audio
  receiver category
  ([#554](https://github.com/ikalchev/HAP-python/pull/554)), and trims and
  fixes to those services
  ([#551](https://github.com/ikalchev/HAP-python/pull/551)).
- Adaptive Lighting transition codec and interpolator behind the
  `TransitionControl` characteristic.
  [#588](https://github.com/ikalchev/HAP-python/pull/588)

### Fixed

- `HAPServerProtocol.close` no longer raises when `write_eof()` fails on an
  already disconnected socket, so `HAPServer.async_stop` always closes the
  listening server ([#591](https://github.com/ikalchev/HAP-python/issues/591)).
- Drop the write response of a coroutine setter that answers only after its
  connection closed. The per-connection response was kept under the closed
  connection's address forever, where a later connection reusing the address
  could read it, e.g. a Setup Endpoints answer with its session's SRTP keys.
- Cancel tasks still pending on the loop before `AccessoryDriver.start`
  closes it, so e.g. a `run_at_interval` wrapper is not destroyed pending at
  shutdown ("Task was destroyed but it is pending!").
- Stop full test-suite runs on macOS from producing `Python-*.ips` crash
  reports ([#558](https://github.com/ikalchev/HAP-python/issues/558)).
- Await the mDNS broadcast tasks returned by zeroconf's
  `async_register_service`, `async_unregister_service`, and
  `async_update_service`. Shutdown no longer leaves a pending
  `_async_broadcast_service` task ("Task was destroyed but it is
  pending!"), and after a server restart HomeKit clients more
  reliably observe the disconnect and reconnect.
  [#580](https://github.com/ikalchev/HAP-python/pull/580)
- Show pairing information again when the last client is unpaired.
  [#586](https://github.com/ikalchev/HAP-python/pull/586)
- Handle SRTCP packets in the talkback receiver (use
  `unprotect_rtcp` for RTCP-range packet types) so mixed RTP/RTCP
  talkback traffic no longer causes recurring authentication
  failures.
  [#587](https://github.com/ikalchev/HAP-python/pull/587)
- Fix `tlv.encode` for values of 510, 765, ... bytes.
  [#533](https://github.com/ikalchev/HAP-python/pull/533)
- Pin the DTLS maximum protocol version to 1.2.
- Hold requests and events while a delayed response is pending, and count the
  data still held when the next response is delayed.
  [#526](https://github.com/ikalchev/HAP-python/pull/526)
  [#527](https://github.com/ikalchev/HAP-python/pull/527)
- Harden HKSV recording: end a running recording when the hub turns recording
  off or changes its audio, fail a recording that gets no video in time
  instead of leaving the hub waiting, leave media from before an outage out
  of the prebuffer, stop a cancelled recording start in the worker, do not
  arm the recording delegate when a stop overtakes the transport start, warn
  when a changed recording configuration drops the hub's selection, and keep
  the media worker when the caller's loop was blocked past a request's
  timeout.
  [#570](https://github.com/ikalchev/HAP-python/pull/570)
  [#571](https://github.com/ikalchev/HAP-python/pull/571)
  [#572](https://github.com/ikalchev/HAP-python/pull/572)
  [#573](https://github.com/ikalchev/HAP-python/pull/573)
  [#574](https://github.com/ikalchev/HAP-python/pull/574)
  [#575](https://github.com/ikalchev/HAP-python/pull/575)
  [#576](https://github.com/ikalchev/HAP-python/pull/576)

### Changed

- Regenerate the service/characteristic catalog from current Apple metadata:
  adds the `ProximityControl` service and `ProximityControlEnabled`
  characteristic, `ManuallyDisabled` is now `uint8` (0/1) and
  `RecordingAudioActive` is admin-only for writes.
  [#605](https://github.com/ikalchev/HAP-python/pull/605)
- Require Python 3.11 or newer
  ([#542](https://github.com/ikalchev/HAP-python/pull/542)), and add Python
  3.14 and 3.15 to the supported versions (tox envs, CI matrix, and package
  classifiers).
- Enforce the `pr`, `pw`, `ev` and `wr` permissions
  ([#535](https://github.com/ikalchev/HAP-python/pull/535)) and admin-only
  characteristic access
  ([#538](https://github.com/ikalchev/HAP-python/pull/538)).
- Await async characteristic setters before answering the write.
  [#537](https://github.com/ikalchev/HAP-python/pull/537)
- Tell accessories when a connection closes, check the Setup Endpoints
  addresses, keep the Setup Endpoints answer per connection, and format
  stream command arguments one by one.
  [#543](https://github.com/ikalchev/HAP-python/pull/543)
  [#544](https://github.com/ikalchev/HAP-python/pull/544)
- Keep `ConfiguredName`, `IsConfigured` and `DisplayOrder` writable
  ([#565](https://github.com/ikalchev/HAP-python/pull/565)), let the
  multi-tier service announce a configured accessory address
  ([#577](https://github.com/ikalchev/HAP-python/pull/577)), and keep the
  required characteristics of existing services stable in the catalog
  ([#579](https://github.com/ikalchev/HAP-python/pull/579)).
- Performance: 62% fewer allocations in HDS protocol encoding (one shared
  buffer) ([#552](https://github.com/ikalchev/HAP-python/pull/552)), and 43x
  faster talkback sender checks on IPv4/IPv6 mismatch
  ([#529](https://github.com/ikalchev/HAP-python/pull/529)).
- Break the import cycle between the camera and its stream services:
  `parse_setup_address` moved from `pyhap.camera` to `pyhap.util` (still
  importable from `pyhap.camera`) and `RESPONSE_TIMEOUT` moved from
  `pyhap.hap_handler` to `pyhap.const` (still importable from
  `pyhap.hap_handler`). `pyhap.camera` now imports the multi-tier and WebRTC
  stream services at the top, which makes the cycle gone instead of hidden in
  a deferred import.
- Speed up test execution by enabling parallel test runs with pytest-xdist
  and reducing garbage-collection overhead.
  [#601](https://github.com/ikalchev/HAP-python/pull/601)
- A failing getter answers its own status per characteristic instead of
  failing the whole `/accessories` response.
- One dispatch pipeline for every write and read: the legacy callbacks run
  wrapped inside the delegate calls, so a characteristic without a delegate
  and one with one take the same path — the values are stored, the written
  services' pre-checks run first (a legacy grouped setter of a service or an
  accessory among them), then each written characteristic's `on_set`, and
  a refused or failed write is restored and notifies nobody. An explicit
  `null` write answers `-70410`, like before, without reaching a callback.
- A camera delegate hook gets at most `hook_timeout` seconds, or as long as
  the request has left: whichever ends first, the answer still fits in the
  request.
- The camera stack (stream management, recording, operating mode, multi-tier
  and WebRTC) dispatches through delegates and contexts internally; the
  author-facing camera methods keep their signatures.
- The driver's per-controller state is keyed by the connection, not by its
  address: event subscriptions, prepared timed writes, write responses and
  the server's connections, all by `HAPConnectionHandle`. Nothing of a
  closed connection reaches a later one that reuses its address, and a
  write response that arrives only after its connection closed is dropped
  instead of kept. A direct call (`driver.set_characteristics` and
  friends) without a connection acts as a virtual connection of its
  client address, so its prepared writes and read-backs pair up across
  calls as before.

### Deprecated

- The legacy callbacks: assigning `setter_callback` or `getter_callback` on
  a characteristic, `setter_callback` on a service or an accessory, or
  passing them to `configure_char`, warns `DeprecationWarning`. They keep
  working, wrapped into the delegate calls; move new code to the delegates.

### Developers

- Revived the documentation and added an `AGENTS.md` and AI skills
  ([#553](https://github.com/ikalchev/HAP-python/pull/553)), documented the
  camera recording state, motion and persistence
  ([#555](https://github.com/ikalchev/HAP-python/pull/555)), removed the
  outdated Avahi/Bonjour requirement
  ([#597](https://github.com/ikalchev/HAP-python/pull/597)), and updated the
  changelog and camera documentation
  ([#598](https://github.com/ikalchev/HAP-python/pull/598)).
- Added an on-demand workflow running the Home Assistant homekit tests
  against a HAP-python ref, and an on-demand benchmark workflow with a
  benchmark suite for the HAP server.

### Breaking Changes

- Direct calls answer at once, optimistically: `driver.set_characteristics`
  answers a plain success and runs the setters as a job, and
  `driver.get_characteristics` / `driver.get_accessories` answer the stored
  values and run the reads as a job — a write response or a getter's fresh
  value is no longer part of the synchronous answer. The HAP representation
  (`to_HAP`) answers the stored value; a fresh answer comes from the read
  path.
- A legacy grouped setter — `Service.setter_callback` or
  `Accessory.setter_callback` — runs *before* the per-characteristic
  setters, as the pre-check of its service or accessory, and its
  `HapStatusError` now refuses the writes (restores the values, notifies
  nobody) instead of answering a status after they were applied.
- The notify chain takes the writing connection, not its address: the
  third parameter of `Accessory.publish` and `Camera.publish` and the
  second of `Characteristic.client_update_value`,
  `Characteristic.client_update_finished` and `Characteristic.notify`
  is a `HAPConnectionHandle` (or `None`), so a controller is not sent its
  own write back even while another connection reuses its address.
  `AccessoryDriver.derive_session_key` takes the connection instead of its
  address (`AccessoryDriver.prepare` and the other direct-call entry points
  keep their signatures, taking an optional `connection`).
- A legacy setter is always called with the value alone: the
  `(value, sender_client_addr)` two-argument form, detected by parameter
  name, is gone. What a callback needs to know about the writer arrives
  through a delegate's context instead.

## [5.2.0] - 2026-11-07

- Harden the pairing flow: validate TLV records, reject SRP A values divisible
  by N, and rate-limit pair-setup after repeated failed proofs.
  [#512](https://github.com/ikalchev/HAP-python/pull/512)
  [#515](https://github.com/ikalchev/HAP-python/pull/515)
  [#517](https://github.com/ikalchev/HAP-python/pull/517)
- Require a secured session for `POST /resource`, cap the size of buffered
  request bodies, bound the TTL and number of pending prepared writes, and
  reject unsafe controller-supplied stream configuration values.
  [#513](https://github.com/ikalchev/HAP-python/pull/513)
  [#514](https://github.com/ikalchev/HAP-python/pull/514)
  [#516](https://github.com/ikalchev/HAP-python/pull/516)
  [#518](https://github.com/ikalchev/HAP-python/pull/518)
- Redact SRTP keys and client public keys from logs and filter talkback audio
  by the negotiated controller address.
  [#519](https://github.com/ikalchev/HAP-python/pull/519)
  [#520](https://github.com/ikalchev/HAP-python/pull/520)
- Improve HomeKit Secure Video: mark the camera inactive and end recording
  when turned off, persist recording state across restarts, send fMP4 init
  and fragments as soon as they are complete, send the status in the HDS
  dataSend open response, expose recording accessors and the transport port,
  and harden the HDS lifecycle.
  [#499](https://github.com/ikalchev/HAP-python/pull/499)
  [#500](https://github.com/ikalchev/HAP-python/pull/500)
  [#501](https://github.com/ikalchev/HAP-python/pull/501)
  [#502](https://github.com/ikalchev/HAP-python/pull/502)
  [#503](https://github.com/ikalchev/HAP-python/pull/503)
  [#504](https://github.com/ikalchev/HAP-python/pull/504)
  [#505](https://github.com/ikalchev/HAP-python/pull/505)
  [#508](https://github.com/ikalchev/HAP-python/pull/508)
  [#509](https://github.com/ikalchev/HAP-python/pull/509)
  [#510](https://github.com/ikalchev/HAP-python/pull/510)
- Performance: speed up pairing key conversion (39% less runtime), join TLV
  decoded fragments once (96% less time), join decrypted blocks once, skip
  request body UTF-8 decoding, decode request headers lazily, and use the
  driver event loop.
  [#505](https://github.com/ikalchev/HAP-python/pull/505)
  [#521](https://github.com/ikalchev/HAP-python/pull/521)
  [#522](https://github.com/ikalchev/HAP-python/pull/522)
  [#523](https://github.com/ikalchev/HAP-python/pull/523)
  [#524](https://github.com/ikalchev/HAP-python/pull/524)
  [#525](https://github.com/ikalchev/HAP-python/pull/525)
- Add a benchmark suite and an on-demand benchmark workflow.
  [#511](https://github.com/ikalchev/HAP-python/pull/511)
- Adopt ruff and ty, enforce stronger linting and typing rules, restore
  codecov checks, and add a `client_side` HAPCrypto with an `advertise=False`
  driver option.
  [#506](https://github.com/ikalchev/HAP-python/pull/506)
  [#507](https://github.com/ikalchev/HAP-python/pull/507)

## [5.1.0] - 2026-11-04

- Add support for camera talkback (two-way) audio.
  [#494](https://github.com/ikalchev/HAP-python/pull/494)
- Add classic HomeKit Secure Video recording.
  [#493](https://github.com/ikalchev/HAP-python/pull/493)
- Add AirPlayEnable characteristic and SmartSpeaker service.
  [#492](https://github.com/ikalchev/HAP-python/pull/492)
- Respect availability when reading standalone accessories.
  [#496](https://github.com/ikalchev/HAP-python/pull/496)
- Silence ERROR log on the override_properties recovery path.
  [#491](https://github.com/ikalchev/HAP-python/pull/491)
- Drop support for Python 3.9 (EOL); fix tests and lints.

## [5.0.0] - 2025-08-25

- Modernize packaging + drop support for 3.7 and 3.8.
  [#487](https://github.com/ikalchev/HAP-python/pull/487)

## [4.9.2] - 2024-11-03

- Implement zerocopy writes for the encrypted protocol. [#476](https://github.com/ikalchev/HAP-python/pull/476)
- Linter and test fixe.

## [4.9.1] - 2023-10-25

- Fix handling of explict close. [#467](https://github.com/ikalchev/HAP-python/pull/467)

## [4.9.0] - 2023-10-15

- Hashing of accessories no longer includes their values, resulting in more reliable syncs between
  devices. [#464](https://github.com/ikalchev/HAP-python/pull/464)

## [4.8.0] - 2023-10-06

- Add AccessoryInformation:HardwareFinish and NFCAccess characteristics/services.
  [#454](https://github.com/ikalchev/HAP-python/pull/454)
- Fix handling of multiple pairings. [#456](https://github.com/ikalchev/HAP-python/pull/456)
- Save raw client username bytes if they are missing on successful pair verify.[#458](https://github.com/ikalchev/HAP-python/pull/458)
- Add support for Write Responses. [#459](https://github.com/ikalchev/HAP-python/pull/459)
- Ensure tasks are not garbage-collected before they finish. [#460](https://github.com/ikalchev/HAP-python/pull/460)

## [4.7.1] - 2023-07-31

- Improve encryption performance. [#448](https://github.com/ikalchev/HAP-python/pull/448)
- Switch timeouts to use `async_timeout`. [#447](https://github.com/ikalchev/HAP-python/pull/447)

## [4.7.0] - 2023-06-18

- Allow passing multiple ip to advertise on to AccessoryDriver. [#442](https://github.com/ikalchev/HAP-python/pull/442)
- Fix for the new home architecture - retain the original format of the UUID. [#441](https://github.com/ikalchev/HAP-python/pull/441)
- Add python 3.11 to the CI. [#440](https://github.com/ikalchev/HAP-python/pull/440)
- Use orjson.loads in loader to speed up startup. [#436](https://github.com/ikalchev/HAP-python/pull/436)

## [4.6.0] - 2022-12-10

- Patch for [WinError 5] Access Denied. [#421](https://github.com/ikalchev/HAP-python/pull/421)
- Add support for a custom iid manager. [#423](https://github.com/ikalchev/HAP-python/pull/423)
- Fix pairing with iOS 16. [#424](https://github.com/ikalchev/HAP-python/pull/424)
- Fix error logging when `get_characteristics` fails. [#425](https://github.com/ikalchev/HAP-python/pull/425)
- Add necessary support for Adaptive Lightning. [#428](https://github.com/ikalchev/HAP-python/pull/428)

## [4.5.0] - 2022-06-28

- Speed up "get accessories". [#418](https://github.com/ikalchev/HAP-python/pull/418)
- Increase minimum python version to 3.7. [#417](https://github.com/ikalchev/HAP-python/pull/417)
- Speed up encryption by using ChaCha20Poly1305Reusable. [#413](https://github.com/ikalchev/HAP-python/pull/413)
- Speed up serialization using orjson. [#412](https://github.com/ikalchev/HAP-python/pull/412)
- Avoid redundant parsing of the URL. [#402](https://github.com/ikalchev/HAP-python/pull/402)

## [4.4.0] - 2022-11-01

### Added
- Allow invalid client values when enabled. [#392](https://github.com/ikalchev/HAP-python/pull/392)

## [4.3.0] - 2021-10-07

### Fixed
- Only send the latest state in case of multiple events for the same characteristic. [#385](https://github.com/ikalchev/HAP-python/pull/385)
- Handle invalid formats from clients. [#387](https://github.com/ikalchev/HAP-python/pull/387)

## [4.2.1] - 2021-09-06

### Fixed
- Fix floating point values with minStep. [#382](https://github.com/ikalchev/HAP-python/pull/382)

## [4.2.0] - 2021-09-04

### Changed
- Bump zeroconf to 0.36.2. [#380](https://github.com/ikalchev/HAP-python/pull/380)

### Fixed
- Handle additional cases of invalid values. [#378](https://github.com/ikalchev/HAP-python/pull/378)

### Added
- Allow passing the zeroconf server name when creating the AccessoryDriver. [#379](https://github.com/ikalchev/HAP-python/pull/379)

## [4.1.0] - 2021-08-22

### Added
- Add support for saving permissions when pairing. [#372](https://github.com/ikalchev/HAP-python/pull/372)
- Add accessory-level callbacks. [#373](https://github.com/ikalchev/HAP-python/pull/373)

### Changed
- Increment the config version when the accessory changes. [#376](https://github.com/ikalchev/HAP-python/pull/376)

## [4.0.0] - 2021-07-22

- Add support for HAP v 1.1. [#365](https://github.com/ikalchev/HAP-python/pull/365)

## [3.6.0] - 2021-07-22

- Reduce event overhead. [#360](https://github.com/ikalchev/HAP-python/pull/360)
- Ensure floating point values are truncated for int formats. [#361](https://github.com/ikalchev/HAP-python/pull/361)
- Remove python 3.10 alpha from ci workflow. [#362](https://github.com/ikalchev/HAP-python/pull/362)
- Protocol 1.1: Add support for prepared writes. [#366](https://github.com/ikalchev/HAP-python/pull/366)
- Decrease snapshot timeout to avoid being disconnected. [#367](https://github.com/ikalchev/HAP-python/pull/367)
- Avoid writing delayed camera snapshots when the connection is closed. [#368](https://github.com/ikalchev/HAP-python/pull/368)

## [3.5.2] - 2021-07-22

- Switch from ed25519 to pynacl. [#355](https://github.com/ikalchev/HAP-python/pull/355)

## [3.5.1] - 2021-07-04

# Changed
- Bumped zeroconf to 0.32. [#351](https://github.com/ikalchev/HAP-python/pull/351)

# Fixed
- Handle additional cases of invalid hostnames. [#348](https://github.com/ikalchev/HAP-python/pull/348)

# Breaking Changes
- Python 3.5 is no longer supported. [#354](https://github.com/ikalchev/HAP-python/pull/354)

## [3.5.0] - 2021-05-31

# Changed
- Add async registration for zeroconf. [#342](https://github.com/ikalchev/HAP-python/pull/342)
- Reduce payload sizes by adding support for short UUIDs and compact json (~40% reduction). [#345](https://github.com/ikalchev/HAP-python/pull/345)

# Fixed
- Coalesce events when possible. [#346](https://github.com/ikalchev/HAP-python/pull/346)
- Remove watcher from Windows. [#343](https://github.com/ikalchev/HAP-python/pull/343)

## [3.4.1] - 2021-03-28

# Fixed
- Fix `run_at_interval` with multiple accessories. [#335](https://github.com/ikalchev/HAP-python/pull/335)
- Ensure HTTP 200 status is sent when there are no failures for `get_characteristics`. Improves battery life. [#337](https://github.com/ikalchev/HAP-python/pull/337)

## [3.4.0] - 2021-03-06

### Added
- Python 3.10 support. [#328](https://github.com/ikalchev/HAP-python/pull/328)

### Fixed
- Improve connection stability with large responses. [#320](https://github.com/ikalchev/HAP-python/pull/320)
- Fix `Accessroy.run` not being awaited from a bridge. [#323](https://github.com/ikalchev/HAP-python/pull/323)
- Clean up event subscriptions on client disconnect. [#324](https://github.com/ikalchev/HAP-python/pull/324)

### Removed
- Remove legacy python code. [#321](https://github.com/ikalchev/HAP-python/pull/321)
- Remove deprecated `get_char_loader` and `get_serv_loader`. [#322](https://github.com/ikalchev/HAP-python/pull/322)

### Developers
- Increase code coverage. [#325](https://github.com/ikalchev/HAP-python/pull/325), [#326](https://github.com/ikalchev/HAP-python/pull/326), [#330](https://github.com/ikalchev/HAP-python/pull/330), [#331](https://github.com/ikalchev/HAP-python/pull/331), [#332](https://github.com/ikalchev/HAP-python/pull/332)
- Add bandit to CI. [#329](https://github.com/ikalchev/HAP-python/pull/329)


## [3.3.2] - 2021-03-01

### Fixed
- Resolve unavailable condition on restart. [#318](https://github.com/ikalchev/HAP-python/pull/318)
- Resolve config version overflow. [#318](https://github.com/ikalchev/HAP-python/pull/318)

## [3.3.1] - 2021-02-28

### Changed
- Implement partial success response for `set_characteristics` (was `BAD_REQUEST` on error). [#316](https://github.com/ikalchev/HAP-python/pull/316) 

## [3.3.0] - 2021-02-13

### Fixed
- Fix an issue that would cause pairing to fail (implement `list pairings`). [#307](https://github.com/ikalchev/HAP-python/pull/307)
- Remove unsupported characters from Accessory names. [#310](https://github.com/ikalchev/HAP-python/pull/310)
- Speed up event subscription for new connections. [#308](https://github.com/ikalchev/HAP-python/pull/308)
- Properly handle camera snapshots. [#311](https://github.com/ikalchev/HAP-python/pull/311)
- Properly handle pairing attempt when already paired. [#314](https://github.com/ikalchev/HAP-python/pull/314)

### Changed
- Use github actions for codecov. [#312](https://github.com/ikalchev/HAP-python/pull/312), [#313](https://github.com/ikalchev/HAP-python/pull/313)

## [3.2.0] - 2021-01-31

### Changed
- HTTP server is now based on asyncio. [#301](https://github.com/ikalchev/HAP-python/pull/301)

### Fixed
- Fix a bug in the pairing URL generator. [#303](https://github.com/ikalchev/HAP-python/pull/303)

## [3.1.0] - 2020-12-13

### Fixed
- Ensure an error response is generated on exception. [#292](https://github.com/ikalchev/HAP-python/pull/292)
- Improve error reporting during pairing. [#289](https://github.com/ikalchev/HAP-python/pull/289)
- Handle request for an empty read instead of throwing an exception. [#288](https://github.com/ikalchev/HAP-python/pull/288)
- Fix thread safety in get characteristics. [#287](https://github.com/ikalchev/HAP-python/pull/287) 

## [3.0.0] - 2020-07-25

### Added
- Support for multiple camera streams. [#273](https://github.com/ikalchev/HAP-python/pull/273)

### Changed
- Use SimpleQueue instead of Queue when available (performance improvements). [#274](https://github.com/ikalchev/HAP-python/pull/274)

### Fixed
- Make sure accessory setup code appears when running under systemd. [#276](https://github.com/ikalchev/HAP-python/pull/276)

## [2.9.2] - 2020-07-05

### Added
- Improve event loop handling. [#270](https://github.com/ikalchev/HAP-python/pull/270)
- Auto-detect the IP address in the camera demo so it can work out of the box. [#268](https://github.com/ikalchev/HAP-python/pull/268)

### Fixed
- Correctly handling of a single byte read request. [#267](https://github.com/ikalchev/HAP-python/pull/267)

## [2.9.1] - 2020-05-31

### Added
- Add compatibility with zeroconf 0.27. [#263](https://github.com/ikalchev/HAP-python/pull/263)

## [2.9.0] - 2020-05-29

### Fixed
- Fix random disconnect after upgrade to encrypted. [#253](https://github.com/ikalchev/HAP-python/pull/253)
- Convert the characteristic UUID to string only once. [#256](https://github.com/ikalchev/HAP-python/pull/256)
- Fix pairing failure - split read/write encryption upgrade. [#258](https://github.com/ikalchev/HAP-python/pull/258)
- Allow negotiated framerate to be used - add "-framerate" parameterto avfoundation. [#260](https://github.com/ikalchev/HAP-python/pull/260)

### Added
- Add support for unavailable accessories. [#252](https://github.com/ikalchev/HAP-python/pull/252)

### Developers
- Cleanup and fixes for python 3.7 and 3.8. Enable pylint in Travis. [#255](https://github.com/ikalchev/HAP-python/pull/255)

## [2.8.4] - 2020-05-12

### Fixed
- Fix race condition that causes pairing and unpairing failures. [#246](https://github.com/ikalchev/HAP-python/pull/246)
- Fix loop on dropped connections that causes temporary stalls and connection loss. [#249](https://github.com/ikalchev/HAP-python/pull/249)
- Fix exception on missing video fields. [#245](https://github.com/ikalchev/HAP-python/pull/245)

## [2.8.3] - 2020-05-01

### Fixed
- Fix exception caused by wrong parameter encoding to tlv.encode in camera.py. [#243](https://github.com/ikalchev/HAP-python/pull/243)
- Log exceptions when handling a request in the HTTP server. [#241](https://github.com/ikalchev/HAP-python/pull/241)

## [2.8.2] - 2020-04-10

### Added
- Add an option to select the zeroconf broadcast interface. [#239](https://github.com/ikalchev/HAP-python/pull/239)
- Allow service callbacks to handle multiple AIDs. [#237](https://github.com/ikalchev/HAP-python/pull/237)

## [2.8.1] - 2020-04-06

### Fixed
- Fix an issue where reading just one byte at the beginning of a block can crash the connection. [#235](https://github.com/ikalchev/HAP-python/pull/235)
- Improve camera accessory integration. [#231](https://github.com/ikalchev/HAP-python/pull/231)

## [2.8.0] - 2020-04-02

### Added
- Add support for service-level callbacks. You can now register a callback that will be called for all characteristics that belong to it. [#229](https://github.com/ikalchev/HAP-python/pull/229)

### Fixed
-  - Switch the symmetric cipher to use the cryptography module. This greatly improves performance. [#232](https://github.com/ikalchev/HAP-python/pull/232)

## [2.7.0] - 2020-01-26

### Added
- Example Accessory that exposes the raspberry pi GPIO pins as a relay. [#220](https://github.com/ikalchev/HAP-python/pull/220)

### Fixed
- The HAP server is now HTTP version 1.1. [#216](https://github.com/ikalchev/HAP-python/pull/216)
- Fixed an issue where accessories on the server can appear non-responsive. [#216](https://github.com/ikalchev/HAP-python/pull/216)
- Correctly end HAP responses in some error cases. [#217](https://github.com/ikalchev/HAP-python/pull/217)
- Fixed an issue where an accessory can appear as non-responsive after an event. Events for value updates will not be sent to the client that initiated them. [#215](https://github.com/ikalchev/HAP-python/pull/215)

## [2.6.0] - 2019-09-21

### Added
- The `AccessoryDriver` can now advertise on a different address than the one the server is running on. This is useful when pyhap is running behind a NAT. [#203](https://github.com/ikalchev/HAP-python/pull/203)

## [2.5.0] - 2019-04-10

### Added
- Added support for Television accessories.

## [2.4.2] - 2019-01-04

### Fixed
- Fixed an issue where stopping the `AccessoryDriver` can fail with `RuntimeError('dictionary changed size during iteration')`.
- Fixed an issue where the `HAPServer` can crash when sending events to clients.

### Added
- Tests for `hap_server`.

## [2.4.1] - 2018-11-11

### Fixed
- Correctly proxy `_io_refs` to the socket. [#145](https://github.com/ikalchev/HAP-python/issues/145)


## [2.4.0] - 2018-11-10

### Added
- Added a `asyncio.SafeChildWatcher` as part of `AccessoryDriver.start` if started in the main thread.
- Added `Camera.stop`, which terminates all streaming processes.
- `AccessoryDriver.safe_mode` parameter. Set with `driver.safe_mode = True` before `driver.start` to disable `update_advertisement` call for `pair` and `unpair`. After unpairing a restart is necessary. [#168](https://github.com/ikalchev/HAP-python/pull/168)

### Changed
- The default implementations of the `Camera`'s `start_stream`, `stop_stream` and
`reconfigure_stream` are now async.
- The streaming process is started with `asyncio.create_subprocess_exec` instead of
`subprocess.Popen`
- Moved most of the metadata from `setup.py` to `setup.cfg`. Added long description.

### Fixed
- `AccessoryDriver.add_job` now correctly schedules coroutines wrapped in functools.partial.
- Fixed the slow shutdown in python 3.7, which was caused by the changed
behavior of `ThreadingMixIn.server_close`.
- Fixed an issue where sockets are blocked on `recv` while in `CLOSE_WAIT` state, which
can eventually exhausts the limit of open sockets. [#145](https://github.com/ikalchev/HAP-python/issues/145)

### Reverted
- `Char.client_update_value` no longer ignores duplicate values. Reverts [#162](https://github.com/ikalchev/HAP-python/pull/162). [#166](https://github.com/ikalchev/HAP-python/pull/166)


## [2.3.0] - 2018-10-25

### Added
- Added support for the camera accessory. [#161](https://github.com/ikalchev/HAP-python/pull/161)
- Added a demo script that starts four fake accessories.
- Added `NeoPixelsLightStrip` accessory. [#144](https://github.com/ikalchev/HAP-python/pull/144)
- Added new Accessory categories. [Commit](https://github.com/ikalchev/HAP-python/commit/dbf1d5d8fea814af52098f3a2f3cd5a47cd889c1)

### Changed
- Updated the README with information on how to setup a camera accessory.
- Spelling fix - executor (accessory_driver). [#159](https://github.com/ikalchev/HAP-python/pull/159)
- Char.client_update_value now ignores call if value is already set. This could happen during automations. [#162](https://github.com/ikalchev/HAP-python/pull/162)

### Fixed
- Updated README. [#138](https://github.com/ikalchev/HAP-python/pull/138)
- Accessory return codes for characteristics. [#143](https://github.com/ikalchev/HAP-python/pull/143)
- Deprecation notice in `accessory.py/config_changed`. [#150](https://github.com/ikalchev/HAP-python/pull/150)
- Add end_response in set_characteristics. [#153](https://github.com/ikalchev/HAP-python/pull/153)



## [2.2.2] - 2018-05-29

### Fixed
- Spelling mistake in `setup.cfg` that caused broken builds. [#130](https://github.com/ikalchev/HAP-python/pull/130)



## [2.2.1] - 2018-05-29 - Broken

### Fixed
- Package data is now included again. [#128](https://github.com/ikalchev/HAP-python/pull/128)



## [2.2.0] - 2018-05-26 - Broken

### Added
- Option to pass custom loader object to `driver` with parameter `loader`. [#105](https://github.com/ikalchev/HAP-python/pull/105)
- Default port for `accessory_driver.port = 51234`. [#105](https://github.com/ikalchev/HAP-python/pull/105)

### Changed
- The `loader` object is now stored in the `driver` and can be accessed through `driver.loader`. [#105](https://github.com/ikalchev/HAP-python/pull/105)
- Use the `Accessory.run_at_interval` decorator for the `run` method, instead of `while True: sleep(x); do_stuff()`. [#124](https://github.com/ikalchev/HAP-python/pull/124)

### Breaking Changes
- The `driver` doesn't take the top `accessory` anymore. Instead it's added through `driver.add_accessory()` after the initialization. [#105](https://github.com/ikalchev/HAP-python/pull/105)
- All `driver` init parameter are now required to be passed as keywords. [#105](https://github.com/ikalchev/HAP-python/pull/105)
- Any `accessory` needs the `driver` object for its initialization, passed as first argument. [#105](https://github.com/ikalchev/HAP-python/pull/105)
- Removed class `AsyncAccessory`. All of its methods are now fully integrated into the `Accessory` class. `run`, `stop` can be either normal or async methods and `run_at_interval` works with both as well. [#124](https://github.com/ikalchev/HAP-python/pull/124)

### Developers
- Removed `acc.set_driver()` and `acc.set_sentinel()` methods. `acc.run_sentinel`, `acc.aio_stop_event` and `acc.loop` are now accessed through `acc.driver.xxx`. `run_sentinel` is changed to `stop_event`. [#105](https://github.com/ikalchev/HAP-python/pull/105)
- Added scripts for `setup` and `release`.  [#125](https://github.com/ikalchev/HAP-python/pull/125)
- Added `async` helper methods and restructured `start` and `stop` methods for `async` conversion. [#124](https://github.com/ikalchev/HAP-python/pull/124)



## [2.1.0] - 2018-05-18

### Added
- Added `getter_callback` to Characteristics. [#90](https://github.com/ikalchev/HAP-python/pull/90)
- The `pincode` can now be assigned as a parameter for the driver. [#120](https://github.com/ikalchev/HAP-python/pull/120)

### Changed
- Improved documentation for version `2.0.0`. [#114](https://github.com/ikalchev/HAP-python/pull/114)

### Deprecated
- The `accessory` and `bridge` parameter `mac` and `pincode` are now deprecated. [#120](https://github.com/ikalchev/HAP-python/pull/120)
- `Accessory.config_changed`, use `driver.config_changed` instead. [#120](https://github.com/ikalchev/HAP-python/pull/120)
- `Accessory.paired`, use `driver.state.paired` instead. [#120](https://github.com/ikalchev/HAP-python/pull/120)

### Fixed
- Typo in log message in `accessory_driver.stop`. [#112](https://github.com/ikalchev/HAP-python/pull/112)

### Breaking Changes
- Moved all accessories from `pyhap.accessories` to an `accessories` folder at the root of the project. [#115](https://github.com/ikalchev/HAP-python/pull/115)
- Removed unused method `accessory.create`. [#117](https://github.com/ikalchev/HAP-python/pull/117)
- Removed `iid_manager` and `setup_id` parameter from `accessory` and `bridge` `init` calls. [#117](https://github.com/ikalchev/HAP-python/pull/117)

### Developers
- The `driver` event loop name changed from `event_loop` to `loop`. [#107](https://github.com/ikalchev/HAP-python/pull/107)
- `pyhap.accessories` is now a native namespace package. See `pyhap/accessories/README.md` for details on how to integrate third party Accessories. [#115](https://github.com/ikalchev/HAP-python/pull/115)
- Added static code checks. To run them locally use `tox -e lint` and `tox -e pylint`. [#118](https://github.com/ikalchev/HAP-python/pull/118)
- Added `State` helper class to keep track of (semi-)static information. [#120](https://github.com/ikalchev/HAP-python/pull/120)
- Variables that are related to pairing and storing static information have been moved to `driver.state`. That includes from `accessory`: `config_version`, `mac`, `setup_id`, `private_key`, `public_key` and `paired_clients` as well as the `add_paired_client` and `removed_paired_client` methods. For `accessory_driver`: `address` and `port`. [#120](https://github.com/ikalchev/HAP-python/pull/120)



## [2.0.0] - 2018-05-04

### Added
- New helper methods to run the `run` method repeatedly, until the driver is stopped. `Accessory.repeat(time)` or `AsyncAccessory.repeat(time)`. [#74](https://github.com/ikalchev/HAP-python/pull/74)
- New helper method `service.configure_char`. Shortcut to configuring a characteristic. [#84](https://github.com/ikalchev/HAP-python/pull/84)
- Characteristics and Services can now be created from a json dictionary with `from_dict`. [#85](https://github.com/ikalchev/HAP-python/pull/85)
- Added helper method to enable easy override of the `AccessoryInformation` service. [#102](https://github.com/ikalchev/HAP-python/pull/102)
- Added helper method to load a service and chars and add it to an accessory. [#102](https://github.com/ikalchev/HAP-python/pull/102)

### Changed
- Accessory.run method is now called through an event loop. You can either inherit from `Accessory` like before: The `run` method will be wrapped in a thread. Or inherit from `AsyncAccessory` and implement `async def run`. This will lead to the execution in the event loop. [#74](https://github.com/ikalchev/HAP-python/pull/74)
- Scripts are now located in a separate directory: `scripts`. [#81](https://github.com/ikalchev/HAP-python/pull/81)
- `driver.start` starts the event loop with `loop.run_forever()`. [#83](https://github.com/ikalchev/HAP-python/pull/83)
- Debug logs for `char.set_value` and `char.client_update_value`. [#99](https://github.com/ikalchev/HAP-python/pull/99)
- Changed default values associated with the `AccessoryInformation` service. [#102](https://github.com/ikalchev/HAP-python/pull/102)
- `Accessory._set_services` is now deprecated. Instead services should be initialized in the accessories `init` method. [#102](https://github.com/ikalchev/HAP-python/pull/102)

### Fixed
- Overriding properties now checks that value is still a valid value, otherwise value will be set to the default value. [#82](https://github.com/ikalchev/HAP-python/pull/82)
- The `AccessoryInformation` service will always have the `iid=1`. [#102](https://github.com/ikalchev/HAP-python/pull/102)

### Breaking Changes
- With introduction of async methods the min required Python version changes to `3.5`. [#74](https://github.com/ikalchev/HAP-python/pull/74)
- The `Accessory.Category` class was removed and the `Category` constants moved to `pyhap/const.py` with the naming: `CATEGORY_[OLD_NAME]` (e.g. `CATEGORY_OTHER`) [#86](https://github.com/ikalchev/HAP-python/pull/86)
- Updated `Accessories` to work with changes. [#74](https://github.com/ikalchev/HAP-python/pull/74), [#89](https://github.com/ikalchev/HAP-python/pull/89)
- Renamed `Accessory.broker` to `Accessory.Driver`. `acc.set_broker` is now `acc.set_driver`. [#104](https://github.com/ikalchev/HAP-python/pull/104)
- QR Code is now optional. It requires `pip install HAP-python[QRCode]`. [#103](https://github.com/ikalchev/HAP-python/pull/103)
- `Loader.get_serv_loader` and `Loader.get_char_loader` are replaced by `Loader.get_loader`, since it now handles loading chars and services in one class. [#108](https://github.com/ikalchev/HAP-python/pull/108)

### Developers
- `to_HAP` methods don't require the `iid_manager` any more [#84](https://github.com/ikalchev/HAP-python/pull/84), [#85](https://github.com/ikalchev/HAP-python/pull/85)
- `Service._add_chars` is now integrated in `Service.add_characteristic` [85](https://github.com/ikalchev/HAP-python/pull/85)
- `driver.update_advertisment` is now `driver.update_advertisement` [85](https://github.com/ikalchev/HAP-python/pull/85)
- `TypeLoader`, `CharLoader` and `ServiceLoader` are now combined into the `Loader` with the new methods `get_char` and `get_service` to load new chars and services. [85](https://github.com/ikalchev/HAP-python/pull/85)
- Moved some constants to `pyhap/const.py` and removed `HAP_FORMAT`, `HAP_UNITS` and `HAP_PERMISSIONS` in favor for `HAP_FORMAT_[OLD_FORMAT]`, etc. [#86](https://github.com/ikalchev/HAP-python/pull/86)
- Updated tests and added new test dependency `pytest-timeout` [#88](https://github.com/ikalchev/HAP-python/pull/88)
- Rewrote `IIDManager` and split `IIDManager.remove` into `remove_obj` and `remove_iid`. [#100](https://github.com/ikalchev/HAP-python/pull/100)
- `requirements.txt` file has been added for min, `requirements_all.txt` covers all requirements. [#103](https://github.com/ikalchev/HAP-python/pull/103)



## [1.1.9] - 2018-04-06

### Breaking Changes
- `Characteristics` are now initialized with only `display_name`, `type_id` and `properties` as parameter. Removed `value` and `broker`. [73](https://github.com/ikalchev/HAP-python/pull/73)
- Split `Characteristic.set_value` method into `set_value` and `client_update_value`. `set_value` is intended to send value updates to HomeKit, it won't call the `setter_callback` anymore. `client_update_value` is now used by the `driver` to update the `value` of the char accordingly and call `setter_callback`. It will also notify any other clients about the value change. [73](https://github.com/ikalchev/HAP-python/pull/73)

### Developers
- Removed `Characteristic.NotConfiguredError`. [73](https://github.com/ikalchev/HAP-python/pull/73)
- Updated tests. [73](https://github.com/ikalchev/HAP-python/pull/73)
- `Characteristic.to_HAP` doesn't require the `iid_manager` any more. [73](https://github.com/ikalchev/HAP-python/pull/73)
- `Characteristic.notify` doesn't check if broker is set anymore. [73](https://github.com/ikalchev/HAP-python/pull/73)
- Added helper function `Characteristic._get_default_value`. [73](https://github.com/ikalchev/HAP-python/pull/73)
- Added helper function `Characterisitc.to_valid_value`. [73](https://github.com/ikalchev/HAP-python/pull/73)



## [1.1.8] - 2018-03-29

### Added
- New method `Characteristic.override_properties`. [#66](https://github.com/ikalchev/HAP-python/pull/62)
- Added new `Apple-defined` types. Please check the [commit](https://github.com/ikalchev/HAP-python/commit/eaccedb8ba5a5a90b71584a477a19aa099e3cf8f) to see which have changed.

### Changed
- Driver calls `char.set_value` now with `should_notify=True` instead of `False` to notify other clients about the value change as well. [#62](https://github.com/ikalchev/HAP-python/pull/62)

### Fixes
- Accessories with `AID=7` stopped working [#61](https://github.com/ikalchev/HAP-python/pull/61). Don't assign it to new accessories.

### Breaking Changes
- Default value for `ValidValues` parameter is now the `valid value` with the least value. Mostly `0` or `1`. [#57](https://github.com/ikalchev/HAP-python/pull/57)
- Removed the deprecated method `char.get_value`. [#67](https://github.com/ikalchev/HAP-python/pull/67)
- Removed optional characteristics (`Service.opt_characteristics`) from the service characterization. They have been handled similar to `Service.characteristics` internally. They are still part of `pyhap/resources/services.json` however. [#67](https://github.com/ikalchev/HAP-python/pull/67)
- Updated the `Apple-defined` types. Unsupported once have been removed. Please check the [commit](https://github.com/ikalchev/HAP-python/commit/eaccedb8ba5a5a90b71584a477a19aa099e3cf8f) to see which have changed.

### Developers
- Removed `Characteristic._create_hap_template()` and merged it into `Characteristic.to_HAP`. [#66](https://github.com/ikalchev/HAP-python/pull/66)
- Removed `char.has_valid_values` and replaced it with runtime checks. [#66](https://github.com/ikalchev/HAP-python/pull/66)
- Added a `requirements_all.txt` file. [#65](https://github.com/ikalchev/HAP-python/pull/65)



## [1.1.7] - 2018-02-25

No changelog for this version has been added yet.
