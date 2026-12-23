"""Test fictures and mocks."""

import asyncio
from collections.abc import AsyncIterator, Callable, Iterator
import gc
import logging
import pathlib
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest

from pyhap import hksv3
from pyhap.accessory_driver import AccessoryDriver
from pyhap.camera import Camera
from pyhap.camera_multi_tier import MultiTierDelegate
from pyhap.camera_stream import StreamController, StreamSession
from pyhap.camera_webrtc import WebRTCDelegate
from pyhap.connection import HAPConnectionHandle
from pyhap.const import RESPONSE_TIMEOUT
from pyhap.context import CharWriteContext
from pyhap.loader import Loader

_TEST_CONNECTIONS: dict[tuple[str, int] | None, HAPConnectionHandle] = {}


def connection_of(client_addr: tuple[str, int] | None) -> HAPConnectionHandle:
    """The stable handle of a test connection, one identity per address.

    A controller's requests come with the handle of their connection; a
    test that writes twice as one connection gets the same handle here.
    """
    handle = _TEST_CONNECTIONS.get(client_addr)
    if handle is None:
        handle = _TEST_CONNECTIONS[client_addr] = HAPConnectionHandle(
            client_addr, len(_TEST_CONNECTIONS)
        )
    return handle


async def client_write(
    char: Any, value: Any, client_addr: tuple[str, int] | None = None
) -> Any:
    """Write a characteristic like a controller's request.

    The write goes through the delegate, like the driver's write path
    does: the value is stored, ``on_set`` runs under the write deadline -
    a legacy setter is wrapped into the delegate - and the subscribers
    are told once it succeeded. A handler that raises restores the
    previous value, like the driver does.
    """
    context = CharWriteContext(
        client_addr=client_addr,
        client_uuid=None,
        connection=connection_of(client_addr),
        deadline=asyncio.get_running_loop().time() + RESPONSE_TIMEOUT,
        characteristic=char,
        is_admin=True,
    )
    previous = char._store_client_update(value)
    try:
        response = await char.delegate.on_set(value, context)
    except Exception:
        char.value = previous
        raise
    char.client_update_finished(previous, client_addr)
    return response


async def run_scheduled_jobs(rounds: int = 8) -> None:
    """Let jobs scheduled by the driver and their tasks run."""
    for _ in range(rounds):
        await asyncio.sleep(0)


@pytest.fixture(scope="session")
def mock_driver() -> Iterator["MockDriver"]:
    yield MockDriver()


async def _noop() -> None:
    pass


@pytest.fixture(name="async_zeroconf")
def async_zc() -> Iterator[MagicMock]:
    with patch("pyhap.accessory_driver.AsyncZeroconf") as mock_async_zeroconf:
        aiozc = mock_async_zeroconf.return_value
        aiozc.async_register_service = AsyncMock(side_effect=lambda *a, **k: _noop())
        aiozc.async_update_service = AsyncMock(side_effect=lambda *a, **k: _noop())
        aiozc.async_unregister_service = AsyncMock(side_effect=lambda *a, **k: _noop())
        aiozc.async_close = AsyncMock()
        yield aiozc


@pytest.fixture
def driver(async_zeroconf: Any) -> Iterator[AccessoryDriver]:
    try:
        loop = asyncio.get_event_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
    with (
        patch("pyhap.accessory_driver.HAPServer.async_stop", new_callable=MagicMock),
        patch("pyhap.accessory_driver.HAPServer.async_start", new_callable=AsyncMock),
        patch("pyhap.accessory_driver.AccessoryDriver.persist"),
    ):
        yield AccessoryDriver(loop=loop)


@pytest.fixture(autouse=True)
def mock_local_address() -> Iterator[None]:
    with patch("pyhap.util.get_local_address", return_value="127.0.0.1"):
        yield


@pytest.fixture(autouse=True)
def fail_on_dangling_asyncio_objects() -> Iterator[None]:
    """Fail a test when asyncio reports an awaitable that was never awaited.

    An un-awaited coroutine raises ``RuntimeWarning("coroutine ... was never
    awaited")`` when finalized, which ``filterwarnings`` in pyproject.toml
    promotes to an error. A pending task that is garbage collected only logs
    "Task was destroyed but it is pending!" on the asyncio logger, so capture
    those records here and fail the test that was running when it happened.
    """
    records: list[logging.LogRecord] = []

    class _Handler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = _Handler(level=logging.ERROR)
    asyncio_logger = logging.getLogger("asyncio")
    asyncio_logger.addHandler(handler)
    try:
        yield
    finally:
        gc.collect()
        asyncio_logger.removeHandler(handler)
        dangling = [
            record.getMessage()
            for record in records
            if record.levelno >= logging.ERROR
            and (
                "was destroyed but it is pending" in record.getMessage()
                or "was never awaited" in record.getMessage()
            )
        ]
        if dangling:
            pytest.fail(
                "asyncio reported un-awaited or dangling awaitables:\n"
                + "\n".join(dangling),
                pytrace=False,
            )


class MockDriver:
    def __init__(self) -> None:
        self.loader = Loader()
        self.loop = None
        self.jobs: list[asyncio.Future[Any]] = []
        self.accessory_states: dict[int, dict[str, Any]] = {}
        self.persist_calls = 0

    def accessory_state(self, aid: int) -> dict[str, Any]:
        return self.accessory_states.setdefault(aid, {})

    def async_persist(self) -> None:
        self.persist_calls += 1

    def publish(
        self, data: Any, client_addr: Any = None, immediate: bool = False
    ) -> None:
        pass

    def add_job(self, target: Callable[..., Any], *args: Any) -> None:
        try:
            running_loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if running_loop is not None:
            # Called from inside a running loop (an async test): schedule the
            # job on that loop instead of blocking a second one.
            self.jobs.append(asyncio.ensure_future(target(*args)))
        else:
            asyncio.new_event_loop().run_until_complete(target(*args))


STREAM_SENSOR = hksv3.SensorConfiguration(
    UUID("00112233-4455-6677-8899-aabbccddeeff"),
    3840,
    2160,
    video_streams=[
        hksv3.VideoStreamCapability(UUID(int=1), 2, 1920, 1080, 30, 1700, 1800),
        hksv3.VideoStreamCapability(UUID(int=2), 3, 1280, 720, 30, 768, 800),
        hksv3.VideoStreamCapability(UUID(int=3), 4, 640, 360, 15, 180, 190),
    ],
)
STREAM_CAMERA_AID = 2
# The RTP stream management service the 17.99 services need, unless the
# camera uploads its clips.
STREAM_VIDEO = {
    "codec": {"profiles": [b"\x01"], "levels": [b"\x02"]},
    "resolutions": [[640, 360, 30]],
}
STREAM_AUDIO = {"codecs": [{"type": "OPUS", "samplerate": 24}]}


@pytest.fixture(name="stream_driver")
async def stream_driver_fixture(
    tmp_path: pathlib.Path,
) -> AsyncIterator[AccessoryDriver]:
    """A driver on the running loop for HKSV 17.99 stream tests."""
    with patch("pyhap.accessory_driver.AccessoryDriver.async_persist"):
        yield AccessoryDriver(
            loop=asyncio.get_running_loop(),
            listen_address="127.0.0.1",
            persist_file=str(tmp_path / "accessory.state"),
        )


@pytest.fixture
def stream_sensor() -> hksv3.SensorConfiguration:
    """A 4K sensor with High, Medium and Low encodings."""
    return STREAM_SENSOR


class _StubStreamController(StreamController[StreamSession]):
    """A controller whose delegate only releases sessions."""

    def __init__(self, sensor: hksv3.SensorConfiguration, release: AsyncMock) -> None:
        camera = MagicMock()
        camera.driver.loop = asyncio.get_running_loop()
        super().__init__(camera, sensor, 0.05, 5, 3)
        self.release = release

    async def _release_hook(self, session: StreamSession) -> None:
        await self.release(session)


@pytest.fixture
def session_release() -> AsyncMock:
    """The release hook of ``session_controller``."""
    return AsyncMock()


@pytest.fixture
async def session_controller(
    stream_sensor: hksv3.SensorConfiguration, session_release: AsyncMock
) -> StreamController[StreamSession]:
    """A stream controller with a hook timeout of 50 ms and 5 sessions, 3 each."""
    return _StubStreamController(stream_sensor, session_release)


@pytest.fixture
def add_session(
    session_controller: StreamController[StreamSession],
) -> Callable[[Any], StreamSession]:
    """Add a new session of a connection to ``session_controller``."""

    def _add(client_addr: Any) -> StreamSession:
        session = StreamSession(
            id=uuid4(),
            sensor=session_controller.sensor,
            connection=connection_of(client_addr),
        )
        session_controller._add(session)
        return session

    return _add


@pytest.fixture
def multi_tier_delegate() -> AsyncMock:
    """A multi-tier delegate whose hooks succeed."""
    return AsyncMock(spec=MultiTierDelegate)


@pytest.fixture
def webrtc_delegate() -> AsyncMock:
    """A WebRTC delegate that offers with SFrame and answers reoffers."""
    delegate = AsyncMock(spec=WebRTCDelegate)
    delegate.handle_solicit_offer.return_value = hksv3.WebRTCOffer(
        "v=0\r\n", hksv3.SFrameKey(bytes(32), 7)
    )
    delegate.handle_reoffer.return_value = hksv3.WebRTCReofferAnswer(
        "v=0\r\na=answer\r\n"
    )
    return delegate


@pytest.fixture
def stream_camera(
    stream_driver: AccessoryDriver,
    multi_tier_delegate: AsyncMock,
    webrtc_delegate: AsyncMock,
) -> Callable[..., Camera]:
    """Build a camera with the multi-tier and WebRTC services and delegates."""

    def _make(**options: Any) -> Camera:
        return Camera(
            {
                "address": "127.0.0.1",
                "video": STREAM_VIDEO,
                "audio": STREAM_AUDIO,
                "sensors": [STREAM_SENSOR],
                "global_operating_mode": ["ManuallyDisabled"],
                "recording": True,
                "multi_tier": {"delegate": multi_tier_delegate},
                "webrtc": {"delegate": webrtc_delegate},
                **options,
            },
            stream_driver,
            "Cam",
            aid=STREAM_CAMERA_AID,
        )

    return _make


def pytest_collection_finish(session: pytest.Session) -> None:
    """Reduce test execution time by avoiding repeated GC scans.

    Collect garbage created during test collection, then freeze the
    remaining tracked objects so per-test gc.collect() calls don't
    repeatedly scan long-lived objects imported during collection.

    Frozen objects are never collected, so a leak in one of them that
    only becomes garbage during a test is not reported.
    """
    gc.collect()
    gc.freeze()
