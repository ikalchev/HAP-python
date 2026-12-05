.. _api-camera-buffer:

=================
Clip upload setup
=================

The Camera Buffer Management, Camera Key Management and Camera Client
Certificate Management services: a home hub provisions a camera that uploads
its own clips through them, and tells it what to upload.

.. note::
   HomeKit Secure Video 17.99 is a Developer Preview: this API is
   experimental and may change.

The ``upload`` of the ``recording`` option of :class:`~pyhap.camera.Camera`
adds these services and uploads the clips, see :ref:`media-clip-recording`.
It builds what a camera can also build by hand: a
:class:`~pyhap.camera_buffer.BufferController` built on a camera before the
camera is added to its driver adds the services, keeps what the hub
provisions and calls a :class:`~pyhap.camera_buffer.BufferDelegate` with the
hub's verdicts and upload commands. The upload itself is the delegate's job.
:class:`~pyhap.media.clip_recording.ClipBufferDelegate` is a delegate that
turns the commands into clips of the camera's recordings and hands each
clip to a function, and
:meth:`ClipUploader.upload <pyhap.media.clip_upload.ClipUploader.upload>`
is the function that uploads it.

.. code-block:: python

   camera = Camera(options, driver, "Camera")
   buffer = BufferController(camera, delegate)
   driver.add_accessory(camera)

What the hub provisions is secret: the client key, the Camera Key and the
path of the publishing point. The controller keeps them out of its log
messages, its exceptions and the ``repr`` of its objects. They are stored in
the accessory's state file, and the driver's debug log of a controller's
requests shows every written value as it arrived, these included.

Controller and delegate
=======================

.. autoclass:: pyhap.camera_buffer.BufferController
   :members:

.. autoclass:: pyhap.camera_buffer.BufferDelegate
   :members:

.. autoclass:: pyhap.camera_buffer.BufferUpload
   :members:

.. autoclass:: pyhap.camera_buffer.UploadCredentials
   :members:

.. autodata:: pyhap.camera_buffer.STATE_KEY

.. autodata:: pyhap.camera_buffer.RENEWAL_WINDOW

.. autodata:: pyhap.camera_buffer.MAX_EVENTS

.. autodata:: pyhap.camera_buffer.CUT_TOLERANCE

Values a hub writes
===================

.. autofunction:: pyhap.camera_buffer.decode_csr_request

.. autoclass:: pyhap.camera_buffer.ClientCertificate
   :members:

.. autoclass:: pyhap.camera_buffer.CameraKey
   :members:

.. autodata:: pyhap.camera_buffer.CAMERA_KEY_SIZE

.. autoclass:: pyhap.camera_buffer.PublishingPoint
   :members:

.. autoclass:: pyhap.camera_buffer.BufferActivity
   :members:

.. autoclass:: pyhap.camera_buffer.BufferActivityType
   :members:

.. autoclass:: pyhap.camera_buffer.BufferUploadCommand
   :members:

.. autoclass:: pyhap.camera_buffer.BufferUploadCommandType
   :members:

.. autoclass:: pyhap.camera_buffer.BufferStopAction
   :members:

.. autoclass:: pyhap.camera_buffer.BufferEventCommand
   :members:

.. autoclass:: pyhap.camera_buffer.BufferEventCommandType
   :members:

.. autofunction:: pyhap.camera_buffer.ntp_to_unix

Values a camera answers
=======================

.. autofunction:: pyhap.camera_buffer.certificate_request

.. autofunction:: pyhap.camera_buffer.sign_nonce

.. autofunction:: pyhap.camera_buffer.encode_csr_response

.. autofunction:: pyhap.camera_buffer.encode_certificate_status

.. autofunction:: pyhap.camera_buffer.encode_key_id

.. autofunction:: pyhap.camera_buffer.encode_clip_id

.. autoclass:: pyhap.camera_buffer.BufferEvent
   :members:

.. autoclass:: pyhap.camera_buffer.BufferEventType
   :members:

.. autofunction:: pyhap.camera_buffer.encode_events
