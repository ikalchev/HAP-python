.. _api-media:

=============
pyhap.media
=============

The shared media core of the camera streams; see
:doc:`/media/architecture` for the design.

Media source
============

.. autoclass:: pyhap.media.source.MediaSource
   :members:
   :special-members: __init__

.. autoclass:: pyhap.media.source.MediaConsumer
   :members:

Source pool
===========

.. autoclass:: pyhap.media.pool.SourcePool
   :members:
   :special-members: __init__

.. autoclass:: pyhap.media.pool.ChannelLease
   :members:

Multi-tier RTP
==============

.. autoclass:: pyhap.media.multi_tier_delegate.MultiTierMediaDelegate
   :members:
   :special-members: __init__

.. autoclass:: pyhap.media.multi_tier_delegate.PooledSourceProvider
   :members:

.. autoclass:: pyhap.media.multi_tier.MultiTierSender
   :members:
   :special-members: __init__

HKSV recording
==============

.. autoclass:: pyhap.media.recording_delegate.RecordingMediaDelegate
   :members:
   :special-members: __init__

.. autoclass:: pyhap.media.recording_delegate.ChannelProvider
   :members:

.. autoclass:: pyhap.media.recording.Recorder
   :members:
   :special-members: __init__

.. autoclass:: pyhap.media.recording.PrebufferRing
   :members:

.. autofunction:: pyhap.media.recording.recording_ffmpeg_args

.. autofunction:: pyhap.media.recording.passthrough_ffmpeg_args

.. autoclass:: pyhap.media.mpegts.MpegTsMuxer
   :members:

Clip packaging
==============

.. automodule:: pyhap.media.cmaf
   :no-members:

.. autofunction:: pyhap.media.cmaf.content_key

.. autoclass:: pyhap.media.cmaf.ContentKey
   :members:

.. autofunction:: pyhap.media.cmaf.seal

.. autofunction:: pyhap.media.cmaf.unseal

.. autofunction:: pyhap.media.cmaf.seal_text

.. autofunction:: pyhap.media.cmaf.unseal_text

.. autofunction:: pyhap.media.cmaf.start_time_text

.. autoclass:: pyhap.media.cmaf.Rendition
   :members:

.. autofunction:: pyhap.media.cmaf.multivariant_playlist

.. autofunction:: pyhap.media.cmaf.media_playlist

.. autofunction:: pyhap.media.cmaf.segment_seconds

.. autofunction:: pyhap.media.cmaf.segment_name

.. autofunction:: pyhap.media.cmaf.init_name

.. autofunction:: pyhap.media.cmaf.parse_init

.. autoclass:: pyhap.media.cmaf.InitInfo
   :members:

.. autoclass:: pyhap.media.cmaf.TrackInfo
   :members:

.. autofunction:: pyhap.media.cmaf.cmaf_header

.. autofunction:: pyhap.media.cmaf.parse_fragment

.. autoclass:: pyhap.media.cmaf.FragmentInfo
   :members:

.. autofunction:: pyhap.media.cmaf.prft_box

.. autofunction:: pyhap.media.cmaf.ntp_time

.. autofunction:: pyhap.media.cmaf.unix_time

Clip recording
==============

.. automodule:: pyhap.media.clip_recording
   :no-members:

.. autoclass:: pyhap.media.clip_recording.ClipRecordingMediaDelegate
   :members:
   :special-members: __init__

.. autoclass:: pyhap.media.clip_recording.ClipRecordingProducer
   :members:

.. autoclass:: pyhap.media.clip_recording.ClipBufferDelegate
   :members:

.. autoclass:: pyhap.media.clip_recording.FragmentDater
   :members:

.. autoclass:: pyhap.media.clip_recording.DatedFragment
   :members:

.. autodata:: pyhap.media.clip_recording.CLIP_RETENTION

Clip buffer
===========

.. automodule:: pyhap.media.clip_buffer
   :no-members:

.. autoclass:: pyhap.media.clip_buffer.ClipBuffer
   :members:

.. autoclass:: pyhap.media.clip_buffer.Clip
   :members:

.. autoclass:: pyhap.media.clip_buffer.ClipFragment
   :members:

.. autodata:: pyhap.media.clip_buffer.DEFAULT_MAX_SECONDS

.. autodata:: pyhap.media.clip_buffer.DEFAULT_MAX_BYTES

.. autodata:: pyhap.media.clip_buffer.FRAGMENT_TIMEOUT

.. autodata:: pyhap.media.clip_buffer.STOP_GRACE

.. autodata:: pyhap.media.clip_buffer.TOLERANCE

The values of :attr:`Clip.reason <pyhap.media.clip_buffer.Clip.reason>`:

.. autodata:: pyhap.media.clip_buffer.ENDED_STOPPED

.. autodata:: pyhap.media.clip_buffer.ENDED_RECORDING

.. autodata:: pyhap.media.clip_buffer.ENDED_NEW_RECORDING

.. autodata:: pyhap.media.clip_buffer.ENDED_NO_RECORDING

.. autodata:: pyhap.media.clip_buffer.ENDED_OTHER_RECORDING

.. autodata:: pyhap.media.clip_buffer.ENDED_TIMEOUT

.. autodata:: pyhap.media.clip_buffer.ENDED_BEHIND

.. autodata:: pyhap.media.clip_buffer.ENDED_CLOSED

Clip uploader
=============

.. automodule:: pyhap.media.clip_upload
   :no-members:

.. autoclass:: pyhap.media.clip_upload.ClipUploader
   :members:

.. autoclass:: pyhap.media.clip_upload.ClipSink
   :members:

.. autodata:: pyhap.media.clip_upload.MAX_CLIP_SECONDS

.. autodata:: pyhap.media.clip_upload.MAX_UPLOADS

.. autodata:: pyhap.media.clip_upload.CLOSE_TIMEOUT

.. autodata:: pyhap.media.clip_upload.TARGET_DURATION

.. autodata:: pyhap.media.clip_upload.PEAK_HEADROOM

.. autodata:: pyhap.media.clip_upload.RENDITION

.. autodata:: pyhap.media.clip_upload.UPLOAD_ERROR

Publishing point client
=======================

.. automodule:: pyhap.media.ingest
   :no-members:

.. autoclass:: pyhap.media.ingest.IngestClient
   :members:
   :special-members: __init__

.. autoclass:: pyhap.media.ingest.PutResult
   :members:

.. autofunction:: pyhap.media.ingest.user_agent

.. autofunction:: pyhap.media.ingest.require_http2

.. autodata:: pyhap.media.ingest.MIN_RETRIES

.. autodata:: pyhap.media.ingest.DEFAULT_RETRY_TIME

.. autodata:: pyhap.media.ingest.DEFAULT_TIMEOUT

.. autodata:: pyhap.media.ingest.SLOW_UPLINK

.. autodata:: pyhap.media.ingest.KEEPALIVE

WebRTC
======

.. autoclass:: pyhap.media.webrtc_delegate.WebRTCMediaDelegate
   :members:
   :special-members: __init__

.. autoclass:: pyhap.media.sender.WebRTCSender
   :members:
   :special-members: __init__

.. autoclass:: pyhap.media.transport.DtlsSrtpTransport
   :members:

.. autoclass:: pyhap.media.ice.IceAgent
   :members:

.. autoclass:: pyhap.media.sframe.SFrameSender
   :members:

.. autoclass:: pyhap.media.sframe.SFrameReceiver
   :members:

.. autoclass:: pyhap.media.sdp.SessionDescription
   :members:

Worker
======

.. autoclass:: pyhap.media.worker.MediaWorker
   :members:
   :special-members: __init__

.. autoclass:: pyhap.media.worker.RemoteMediaSource
   :members:
   :special-members: __init__

RTP and H.265
=============

.. autoclass:: pyhap.media.rtp.OutboundStream
   :members:

.. autoclass:: pyhap.media.hevc.HevcDepacketizer
   :members:

.. autoclass:: pyhap.media.hevc.HevcPacketizer
   :members:

FFmpeg provider
================

.. autoclass:: pyhap.media.ffmpeg.FFmpegSourceProvider
   :members:
   :special-members: __init__

.. autoclass:: pyhap.media.ffmpeg.FFmpegPull
   :members:

.. autoclass:: pyhap.media.ffmpeg.FFmpegInput
   :members:

Errors
======

.. autoclass:: pyhap.media.MediaError
   :members:

.. autoclass:: pyhap.media.worker.MediaWorkerError
   :members:

.. autoclass:: pyhap.media.recording_delegate.RecordingError
   :members:

.. autoclass:: pyhap.media.transport.TransportError
   :members:

.. autoclass:: pyhap.media.ingest.IngestError
   :members:

.. autoclass:: pyhap.media.sdp.SdpError
   :members:

.. autoclass:: pyhap.media.sframe.SFrameError
   :members:

.. autoclass:: pyhap.media.cmaf.CmafError
   :members: