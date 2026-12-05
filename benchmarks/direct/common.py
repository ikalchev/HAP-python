"""Shared helpers for the direct-call scripts.

Run with ``PYTHONPATH=<HAP-python checkout>:<this directory>``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import tempfile
from typing import Any
from unittest.mock import MagicMock, patch
import warnings

warnings.simplefilter("ignore", DeprecationWarning)
logging.basicConfig(level=os.environ.get("LOGLEVEL", "CRITICAL"))

from pyhap.accessory import Accessory  # noqa: E402
from pyhap.accessory_driver import AccessoryDriver  # noqa: E402
from pyhap.characteristic import Characteristic  # noqa: E402
from pyhap.const import STANDALONE_AID  # noqa: E402
from pyhap.service import Service  # noqa: E402


def make_driver(loop: asyncio.AbstractEventLoop) -> AccessoryDriver:
    """A driver that does not open sockets or touch mDNS, usable for direct calls."""
    tmp = tempfile.mkdtemp()
    with patch("pyhap.util.get_local_address", return_value="127.0.0.1"):
        driver = AccessoryDriver(
            loop=loop, persist_file=os.path.join(tmp, "acc.state"), advertise=False
        )
    driver.persist = MagicMock()
    driver.async_persist = MagicMock()
    driver.aio_stop_event = asyncio.Event()
    return driver


def lightbulb(
    driver: AccessoryDriver, name: str = "Light", aid: int | None = None
) -> tuple[Accessory, Service, Characteristic, Characteristic]:
    """An accessory with a Lightbulb service (On, Brightness), like HA's."""
    acc = Accessory(driver, name, aid=aid if aid is not None else STANDALONE_AID)
    serv = acc.add_preload_service("Lightbulb", chars=["Brightness"])
    return (
        acc,
        serv,
        serv.get_characteristic("On"),
        serv.get_characteristic("Brightness"),
    )


def iid(acc: Accessory, char: Characteristic) -> Any:
    return acc.iid_manager.get_iid(char)


async def spin(n: int = 10) -> None:
    """Yield to the loop ``n`` times, letting scheduled jobs start."""
    for _ in range(n):
        await asyncio.sleep(0)


def collect_events(driver: AccessoryDriver) -> list[Any]:
    """Route EVENT pushes into a list, so tests can assert on them."""
    events: list[Any] = []

    def push_event(
        data: dict[str, Any], connection: Any, immediate: bool = False
    ) -> bool:
        events.append(data["value"])
        return True

    driver.http_server.push_event = push_event  # type: ignore[attr-defined]
    return events
