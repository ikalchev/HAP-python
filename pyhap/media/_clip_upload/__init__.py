"""Upload of the clips a home hub commands (internal).

HomeKit Secure Video 17.99, Developer Preview. The ``upload`` of the
``recording`` option of :class:`~pyhap.camera.Camera` is the way in:

* :mod:`.controller` has the HomeKit services: it keeps what a hub
  provisions and takes its upload commands.
* :mod:`.uploader` cuts each clip out of the recordings and sends it.
"""

from .controller import BufferController

__all__ = ["BufferController"]
