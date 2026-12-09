"""Hot-path timing, the same script for base and head.

A bridge with N lightbulbs (On, Brightness, Hue, Saturation plus
AccessoryInformation), no getters, no delegates; one legacy
``Service.setter_callback`` per light, like Home Assistant uses.

Usage::

    PYTHONPATH=<HAP-python checkout>:<this dir> python v04_perf.py [N] [--count]

``--count`` also prints the tasks created per request.
"""

from __future__ import annotations

import asyncio
import inspect
import sys
import time
import tracemalloc
from typing import Any

from common import make_driver  # ty: ignore[import-not-found]

from pyhap.accessory import Accessory, Bridge
from pyhap.const import HAP_REPR_CHARS
from pyhap.util import to_hap_json

ADDR = ("192.0.2.1", 1111)


async def maybe(x: Any) -> Any:
    return await x if inspect.isawaitable(x) else x


async def bench(name: str, fn: Any, rounds: int) -> float:
    for _ in range(3):  # warm up
        await fn()
    start = time.perf_counter()
    for _ in range(rounds):
        await fn()
    elapsed = (time.perf_counter() - start) / rounds
    print(f"{name:42s} {elapsed * 1e3:9.3f} ms/request")
    return elapsed


async def main() -> None:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    count = "--count" in sys.argv
    n_lights = int(args[0]) if args else 150

    loop = asyncio.get_running_loop()
    driver = make_driver(loop)
    bridge = Bridge(driver, "Bridge")
    lights = []
    for i in range(n_lights):
        acc = Accessory(driver, f"Light {i}", aid=i + 2)
        serv = acc.add_preload_service(
            "Lightbulb", chars=["Brightness", "Hue", "Saturation"]
        )

        def _setter(_chars: Any) -> None:
            return None

        serv.setter_callback = _setter
        bridge.add_accessory(acc)
        lights.append((acc, serv))
    driver.add_accessory(bridge)
    head = hasattr(driver, "_get_accessories_for_controller")

    n_chars = sum(len(s.characteristics) for a, _ in lights for s in a.services)
    print(
        f"{'head' if head else 'base'}: "
        f"{n_lights} accessories, {n_chars} characteristics"
    )

    created = [0]

    def factory(loop_: asyncio.AbstractEventLoop, coro: Any, **kwargs: Any) -> Any:
        created[0] += 1
        return asyncio.Task(coro, loop=loop_, **kwargs)

    if count:
        loop.set_task_factory(factory)

    if head:

        async def accessories() -> Any:
            return to_hap_json(
                await maybe(driver._get_accessories_for_controller(ADDR, 9))
            )

    else:

        async def accessories() -> Any:
            return to_hap_json(driver.get_accessories())

    ids = []
    for acc, serv in lights:
        for ch in serv.characteristics:
            ids.append(f"{acc.aid}.{acc.iid_manager.get_iid(ch)}")

    if head:

        async def characteristics() -> Any:
            return to_hap_json(
                await maybe(driver._get_characteristics_for_controller(ids, ADDR, 9))
            )

    else:

        async def characteristics() -> Any:
            return to_hap_json(driver.get_characteristics(ids, ADDR))

    acc0, serv0 = lights[0]
    on0 = serv0.get_characteristic("On")
    flip = [False]

    async def write_one() -> Any:
        flip[0] = not flip[0]
        return await maybe(
            driver._set_characteristics_for_controller(
                {
                    HAP_REPR_CHARS: [
                        {
                            "aid": acc0.aid,
                            "iid": acc0.iid_manager.get_iid(on0),
                            "value": flip[0],
                        }
                    ]
                },
                ADDR,
                9,
            )
        )

    scene: dict[str, Any] = {HAP_REPR_CHARS: []}
    for acc, serv in lights[:50]:
        for name, value in (("On", True), ("Brightness", 50)):
            ch = serv.get_characteristic(name)
            scene[HAP_REPR_CHARS].append(
                {"aid": acc.aid, "iid": acc.iid_manager.get_iid(ch), "value": value}
            )

    async def write_scene() -> Any:
        return await maybe(driver._set_characteristics_for_controller(scene, ADDR, 9))

    for name, fn, rounds in (
        ("GET /accessories", accessories, 30),
        (f"GET /characteristics ({len(ids)} ids)", characteristics, 50),
        ("PUT /characteristics (1 char)", write_one, 2000),
        ("PUT /characteristics (scene, 100 chars)", write_scene, 200),
    ):
        created[0] = 0
        await bench(name, fn, rounds)
        if count:
            print(
                f"{'':42s} tasks created per request: {created[0] / (rounds + 3):.1f}"
            )

    tracemalloc.start()
    current0, _peak0 = tracemalloc.get_traced_memory()
    tracemalloc.reset_peak()
    await accessories()
    _current1, peak1 = tracemalloc.get_traced_memory()
    peak_kib = (peak1 - current0) / 1024
    print(f"GET /accessories peak allocation during request: {peak_kib:.0f} KiB")
    tracemalloc.stop()


asyncio.run(main())
