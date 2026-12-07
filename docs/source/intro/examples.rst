.. _intro-examples:

========
Examples
========

The `accessories directory`_ of the repository ships runnable examples, one
file per accessory. Each builds on the same shape as the tutorial — a
subclass of :class:`~pyhap.accessory.Accessory` with services and callbacks
— so they work both as a starting point and as a reference for a particular
device.

.. _accessories directory: https://github.com/ikalchev/HAP-python/tree/master/accessories

.. list-table::
   :header-rows: 1
   :widths: 26 74

   * - Example
     - What it shows
   * - ``LightBulb.py``
     - A light with On/Brightness/Hue/Saturation characteristics and
       setter callbacks driving the state.
   * - ``TemperatureSensor.py``
     - A sensor reporting a value periodically from ``run``.
   * - ``MotionSensor.py``
     - A sensor that triggers characteristics on motion.
   * - ``adaptive_lightbulb.py``
     - A light driven by ``AdaptiveLightingController``: the Home app's
       colour curve is decoded, interpolated every update interval and
       applied, surviving restarts through the accessory state. The
       example also shows the consumer side of the protocol: it updates
       the characteristic every interval but paces event notifications
       to subscribers at the schedule's ``notify_threshold``. Its writes
       go through a :class:`~pyhap.delegates.CharacteristicDelegate`, and
       the controller's service gate disarms the schedule on a manual
       colour write.
   * - ``TV.py``, ``FakeFan.py``, ``DisplaySwitch.py``
     - TVs, fans and switches: services with several linked characteristics.
   * - ``AudioReceiver.py``
     - An audio receiver: the ``CATEGORY_AUDIO_RECEIVER`` category with a
       ``Speaker`` service for volume and mute.
   * - ``BMP180.py``, ``AM2302.py``, ``TSL2591.py``, ``SDS011.py``
     - Reading real hardware (I²C, GPIO, serial) and publishing it, polled
       from ``run`` with ``run_at_interval``.
   * - ``camera_main.py``
     - A full camera accessory with negotiated streams (see
       :doc:`/media/camera`) and the default ffmpeg streaming.
   * - ``ShutdownSwitch.py``, ``RPI_Relay.py``, ``NeoPixelLightStrip.py``
     - Acting on the host: system commands, GPIO, LED strips.
   * - ``Http.py``
     - An accessory that fetches its state over HTTP.
   * - ``busy_home.py``
     - A bridge with many accessories of mixed kinds.
   * - ``busy_lock.py``
     - Answering with a HAP status: a lock that refuses commands with
       RESOURCE_BUSY while its bolt is moving, and an offline sensor whose
       reads answer a status instead of a value
       (:class:`pyhap.errors.HapStatusError`).
   * - ``delegate_lightbulb.py``
     - The delegate interface end to end: one
       :class:`~pyhap.delegates.CharacteristicDelegate` serving several
       characteristics through the context, a
       :class:`~pyhap.delegates.ServiceDelegate` gate refusing a grouped
       write, async ``on_get``/``on_set`` and ``HapStatusError`` refusals
       (see :doc:`/api/delegates`).

To run one, install the repository and run the file with the project's
virtualenv active — or copy it into your own script and adapt it. The
``main.py`` at the root of the repository is the minimal standalone version
of the tutorial's sensor.

For cameras, start from ``accessories/camera_main.py``: the options dict
describes what the camera supports, and HAP-python negotiates the sessions
(see :doc:`/media/camera`).

Driving an accessory from Python
--------------------------------

The ``examples/client`` directory of the repository shows the other
direction: a :doc:`HAP client </api/client>` (``pyhap.client.HAPClient``)
connecting to an accessory over the real HAP protocol.
``examples/client/lightbulb_accessory.py`` runs a small Lightbulb accessory
and ``examples/client/control_lightbulb.py`` toggles its ``On``
characteristic from a controller with a persistent identity — see
``examples/client/README.md`` for the same-machine and two-machine
workflows.