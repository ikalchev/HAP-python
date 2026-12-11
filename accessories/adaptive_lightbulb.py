"""This virtual lightbulb implements Adaptive Lighting.

It drives the Lightbulb service with ``AdaptiveLightingController``: the
Home app sends the 24 hour colour curve and the controller applies it.
"""

import logging
import signal
import time
from typing import Any

from pyhap.accessory import Accessory
from pyhap.accessory_driver import AccessoryDriver
from pyhap.adaptive_lighting import AdaptiveLightingController
from pyhap.const import CATEGORY_LIGHTBULB
from pyhap.context import CharReadContext, CharWriteContext
from pyhap.delegates import CharacteristicDelegate

logging.basicConfig(level=logging.DEBUG, format="[%(module)s] %(message)s")


class LightBulbDelegate(CharacteristicDelegate):
    """Log what the client writes; the context identifies the characteristic."""

    async def on_get(self, context: CharReadContext) -> Any:
        return context.characteristic.value

    async def on_set(self, value: Any, context: CharWriteContext) -> Any:
        logging.info(
            "Write %s: %s (from %s)",
            context.characteristic.display_name,
            value,
            context.client_addr,
        )


class LightBulb(Accessory):
    """Fake adaptive lightbulb, logs what the client sets."""

    category = CATEGORY_LIGHTBULB

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._last_notification = 0

        serv_light = self.add_preload_service(
            "Lightbulb", ["On", "Brightness", "ColorTemperature"]
        )

        delegate = LightBulbDelegate()
        self.char_on = serv_light.configure_char("On", delegate=delegate)
        self.char_br = serv_light.configure_char("Brightness", delegate=delegate)
        self.char_ct = serv_light.configure_char(
            "ColorTemperature", delegate=delegate, value=140
        )

        # Wire the adaptive lighting characteristics and the update loop.
        # The controller's service gate disarms the schedule when the Home
        # app writes the colour temperature itself.
        self.adaptive_lighting = AdaptiveLightingController(
            serv_light,
            loop=self.driver.loop,
            on_apply_temperature=self._apply_temperature,
        )

    def _apply_temperature(self, mireds: int) -> None:
        """Write the colour temperature the curve asks for.

        The characteristic is updated on every interval, but subscribers
        are only notified at the ``notify_threshold`` pace the Home app
        asked for in the schedule.
        """
        logging.info("Adaptive lighting applies %d mireds", mireds)
        self.char_ct.set_value(mireds, should_notify=False)
        transition = self.adaptive_lighting.transition
        threshold = transition.notify_threshold if transition else 0
        now = int(time.time() * 1000)
        if now - self._last_notification >= threshold:
            self._last_notification = now
            self.char_ct.notify()

    def restore_accessory_state(self) -> None:
        """Resume the adaptive lighting schedule saved before a restart."""
        self.adaptive_lighting.restore()


def main() -> None:
    driver = AccessoryDriver(port=51826, persist_file="adaptive_lightbulb.state")
    driver.add_accessory(accessory=LightBulb(driver, "Lightbulb"))
    signal.signal(signal.SIGTERM, driver.signal_handler)
    driver.start()


if __name__ == "__main__":
    main()
