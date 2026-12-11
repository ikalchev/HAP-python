"""Runs on base and head: a legacy setter_callback raises; set_value() lands n
loop turns after the write started. Is the newer value clobbered by the
restore? Prints OK or BUG per case.
"""

from __future__ import annotations

import asyncio
import inspect
from typing import Any

from common import iid, lightbulb, make_driver, spin  # ty: ignore[import-not-found]

from pyhap.const import HAP_REPR_CHARS

ADDR = ("192.0.2.1", 1)


async def write(driver: Any, query: dict[str, Any], addr: Any) -> Any:
    result = driver._set_characteristics_for_controller(query, addr, 9)
    return await result if inspect.isawaitable(result) else result


def refuse(_value: Any) -> None:
    raise ValueError("refused")


async def run(n: int) -> None:
    loop = asyncio.get_running_loop()
    driver = make_driver(loop)
    acc, _serv, _on, bri = lightbulb(driver)
    driver.add_accessory(acc)
    bri.setter_callback = refuse
    bri.set_value(1)
    query = {HAP_REPR_CHARS: [{"aid": 1, "iid": iid(acc, bri), "value": 10}]}
    task = asyncio.ensure_future(write(driver, query, ADDR))
    await spin(n)
    bri.set_value(42)
    result = await task
    status = result[HAP_REPR_CHARS][0].get("status") if result else result
    ok = "OK " if bri.value == 42 else "BUG"
    print(f"{ok} set_value(42) after {n} turns: status={status} stored={bri.value}")


async def main() -> None:
    for n in range(6):
        await run(n)


asyncio.run(main())
