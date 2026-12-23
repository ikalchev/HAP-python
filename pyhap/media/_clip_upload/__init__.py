"""Upload of the clips a home hub commands (internal).

HomeKit Secure Video 17.99, Developer Preview. The ``upload`` of the
``recording`` option of :class:`~pyhap.camera.Camera` is the way in:

* :mod:`.controller` has the HomeKit services and the stored state.
* :mod:`.credentials` checks and keeps what a hub provisions.
* :mod:`.sessions` follows the clips the hub starts and stops.
* :mod:`.events` is the queue of events a hub may read.
* :mod:`.tlv` is the wire format of the three.
* :mod:`.uploader` cuts each clip out of the recordings and sends it.
* :mod:`.ingest` is the connection it sends them over.
"""

from .controller import ClipUploadController, check_option

__all__ = ["ClipUploadController", "check_option"]
