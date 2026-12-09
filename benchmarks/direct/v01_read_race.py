"""Runs on base and head: a plain characteristic, set_value() lands while a
controller read is in flight. Prints OK or BUG per case.
"""

from __future__ import annotations

import asyncio
import inspect
from typing import Any

from common import collect_events, iid, lightbulb, make_driver, spin  # ty: ignore[import-not-found]

from pyhap.const import HAP_REPR_CHARS

ADDR = ("192.0.2.1", 1)
SUB = ("192.0.2.3", 3)


async def read(driver: Any, ids: list[str], addr: Any) -> Any:
    if hasattr(driver, "_get_characteristics_for_controller"):
        result = driver._get_characteristics_for_controller(ids, addr, 9)
    else:
        result = driver.get_characteristics(ids, addr)
    return await result if inspect.isawaitable(result) else result


async def run(n: int, legacy_getter: bool) -> None:
    loop = asyncio.get_running_loop()
    driver = make_driver(loop)
    acc, _serv, on, _bri = lightbulb(driver)
    if legacy_getter:
        on.getter_callback = lambda: on.value
    driver.add_accessory(acc)
    events = collect_events(driver)
    sub = driver._connection_of(SUB) if hasattr(driver, "_connection_of") else SUB
    driver.async_subscribe_client_topic(sub, f"1.{iid(acc, on)}", True)
    task = asyncio.ensure_future(read(driver, [f"1.{iid(acc, on)}"], ADDR))
    await spin(n)
    on.set_value(True)
    result = await task
    ok = "OK " if on.value is True else "BUG"
    print(
        f"{ok} getter={legacy_getter!s:5} set_value after {n} turns: "
        f"read={result[HAP_REPR_CHARS][0].get('value')!r} events={events} "
        f"stored={on.value!r}"
    )


async def main() -> None:
    for getter in (False, True):
        for n in range(5):
            await run(n, getter)


asyncio.run(main())
