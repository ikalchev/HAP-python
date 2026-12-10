.. _api-adaptive-lighting:

==================
Adaptive Lighting
==================

Codec, interpolator and service wiring for HomeKit Adaptive Lighting
transition schedules.

:class:`~pyhap.adaptive_lighting.AdaptiveLightingController` wires itself
with the delegate interface: a
:class:`~pyhap.delegates.CharacteristicDelegate` serves the
``TransitionControl`` reads and writes, and a
:class:`~pyhap.delegates.ServiceDelegate` gate of the lightbulb service
disarms the schedule when a controller writes ``ColorTemperature`` itself.
Give the service no other delegate — the controller needs its gate; handle
the individual characteristics with characteristic delegates instead.

.. automodule:: pyhap.adaptive_lighting
   :members:
   :undoc-members:
