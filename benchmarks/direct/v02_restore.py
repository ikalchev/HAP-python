"""Head only (needs delegates): a refused or timed-out write must not restore
its previous value over a newer value that landed meanwhile.
"""

from __future__ import annotations

import asyncio
import inspect
from typing import Any

from common import collect_events, iid, lightbulb, make_driver  # ty: ignore[import-not-found]

from pyhap.const import HAP_REPR_CHARS
from pyhap.context import CharReadContext, CharWriteContext
from pyhap.delegates import CharacteristicDelegate
from pyhap.errors import HapStatusError

ADDR_A = ("192.0.2.1", 1)
ADDR_B = ("192.0.2.2", 2)
SUB = ("192.0.2.9", 9)


class Dev(CharacteristicDelegate):
    """A delegate whose on_set refuses 10 late, and hangs on 11."""

    async def on_get(self, context: CharReadContext) -> Any:
        return context.characteristic.value

    async def on_set(self, value: Any, context: CharWriteContext) -> Any:
        if value == 10:
            await asyncio.sleep(0.2)
            raise HapStatusError(-70403)
        if value == 11:
            await asyncio.sleep(5)
        return None


def q(char_iid: int, value: int) -> dict[str, Any]:
    return {HAP_REPR_CHARS: [{"aid": 1, "iid": char_iid, "value": value}]}


async def write(driver: Any, query: dict[str, Any], addr: Any, timeout: float) -> Any:
    result = driver._set_characteristics_for_controller(query, addr, timeout)
    return await result if inspect.isawaitable(result) else result


async def main() -> None:
    loop = asyncio.get_running_loop()
    driver = make_driver(loop)
    acc, _serv, _on, bri = lightbulb(driver)
    driver.add_accessory(acc)
    bri.delegate = Dev()
    events = collect_events(driver)
    driver.async_subscribe_client_topic(
        driver._connection_of(SUB), f"1.{iid(acc, bri)}", True
    )

    bri.set_value(1)
    events.clear()
    task = asyncio.ensure_future(write(driver, q(iid(acc, bri), 10), ADDR_A, 9))
    await asyncio.sleep(0.05)
    await write(driver, q(iid(acc, bri), 80), ADDR_B, 9)
    result = await task
    ok = "OK " if bri.value == 80 else "BUG"
    print(
        f"{ok} refused write A, write B=80 in between: "
        f"stored={bri.value} events={events} result={result}"
    )

    bri.set_value(1)
    events.clear()
    task = asyncio.ensure_future(write(driver, q(iid(acc, bri), 11), ADDR_A, 0.2))
    await asyncio.sleep(0.05)
    bri.set_value(42)
    result = await task
    ok = "OK " if bri.value == 42 else "BUG"
    print(
        f"{ok} timed-out write A, set_value(42) in between: "
        f"stored={bri.value} events={events} result={result}"
    )


asyncio.run(main())
