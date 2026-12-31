"""Fixtures of the clip upload tests."""

from __future__ import annotations

from collections.abc import AsyncIterator
import pathlib
from unittest.mock import Mock, create_autospec, patch

import pytest

from pyhap.accessory_driver import AccessoryDriver
from pyhap.media._clip_upload import controller as cb
from pyhap.media._clip_upload.uploader import ClipUploader

from .bench import Bench
from .hub import ADMIN, Hub, build_camera, make_driver, pair

_time_number = cb._time_number


@pytest.fixture(name="short_numbers", autouse=True)
def short_numbers_fixture(monkeypatch: pytest.MonkeyPatch) -> None:
    """Session numbers from 1 on, not from the current time on."""
    monkeypatch.setattr(cb, "_time_number", lambda: 1)


@pytest.fixture(name="time_numbers")
def time_numbers_fixture(short_numbers: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Session numbers from the current time on, as a camera has them."""
    monkeypatch.setattr(cb, "_time_number", _time_number)


@pytest.fixture(name="driver")
async def driver_fixture(tmp_path: pathlib.Path) -> AsyncIterator[AccessoryDriver]:
    with patch("pyhap.accessory_driver.AccessoryDriver.async_persist"):
        driver = make_driver(tmp_path)
        pair(driver, ADMIN)
        yield driver


@pytest.fixture(name="uploader")
def uploader_fixture() -> Mock:
    uploader: Mock = create_autospec(ClipUploader, instance=True)
    return uploader


@pytest.fixture(name="controller")
def controller_fixture(
    driver: AccessoryDriver, uploader: Mock
) -> cb.ClipUploadController:
    return build_camera(driver, uploader)[1]


@pytest.fixture(name="hub")
def hub_fixture() -> Hub:
    return Hub()


@pytest.fixture(name="bench")
def bench_fixture() -> Bench:
    return Bench()
