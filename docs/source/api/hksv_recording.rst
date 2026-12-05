.. _api-hksv-recording:

=========================
HKSV recording
=========================

The TLV codecs of classic HomeKit Secure Video recording configuration, and
the packets a camera yields as its recording.

.. autoclass:: pyhap.hksv_recording.MediaContainerConfiguration
   :members:

.. autoclass:: pyhap.hksv_recording.VideoCodecConfiguration
   :members:

.. autoclass:: pyhap.hksv_recording.AudioCodecConfiguration
   :members:

.. autoclass:: pyhap.hksv_recording.SelectedRecordingConfiguration
   :members:

.. autoclass:: pyhap.hksv_recording.EventTrigger
   :members:

Packets
=======

.. autoclass:: pyhap.hds_recording.RecordingPacket
   :members:

.. autoclass:: pyhap.hds_recording.RecordingReason
   :members:

.. autofunction:: pyhap.hds_recording.fmp4_recording_packets

.. autofunction:: pyhap.hds_recording.fmp4_recording_segments

Recording producer
==================

.. autoclass:: pyhap.hds_recording.RecordingProducer
   :members:
