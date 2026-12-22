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

Only a pairing with admin rights may provision the camera, write its
commands and read the publishing point. The write of any other pairing is refused
with status -70401 before it reaches the controller, its read of the
publishing point with -70411. The publishing point is in no other
representation of the camera: the characteristic itself reads empty, e.g. in
:meth:`~pyhap.accessory_driver.AccessoryDriver.get_accessories`.

The controller loads what is stored for the camera once the camera has its
aid and its driver has loaded the state file, also when the camera is added
to a bridge that is on its driver already. Before that it holds nothing: it
refuses a hub's write, queues no event and hands out no session number,
and it never saves, which would replace the state file by one that was not
loaded.

The session number in the state file runs ahead of the numbers in use. A
camera that restarts carries on from the stored number, or from the current
Unix time if that is higher, so it skips numbers and uses none again, also
if the state file was put back from an older backup or its number is
damaged. That relies on the clock: one that is wrong at the start of such a
camera leaves it with the stored number. A motion event is kept in the stored state but
does not write the state file by itself, and no event is queued while the
camera has no pairing.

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

Values a hub writes
===================

.. autoclass:: pyhap.camera_buffer.ClientCertificate
   :members:

.. autoclass:: pyhap.camera_buffer.CameraKey
   :members:

.. autoclass:: pyhap.camera_buffer.PublishingPoint
   :members:

.. autoclass:: pyhap.camera_buffer.BufferActivity
   :members:

.. autoclass:: pyhap.camera_buffer.BufferActivityType
   :members:
   :undoc-members:

.. autoclass:: pyhap.camera_buffer.BufferUploadCommand
   :members:

.. autoclass:: pyhap.camera_buffer.BufferUploadCommandType
   :members:
   :undoc-members:

.. autoclass:: pyhap.camera_buffer.BufferStopAction
   :members:
   :undoc-members:

.. autoclass:: pyhap.camera_buffer.BufferEventCommand
   :members:

.. autoclass:: pyhap.camera_buffer.BufferEventCommandType
   :members:
   :undoc-members:

Values a camera answers
=======================

.. autoclass:: pyhap.camera_buffer.BufferEvent
   :members:

.. autoclass:: pyhap.camera_buffer.BufferEventType
   :members:
   :undoc-members:
