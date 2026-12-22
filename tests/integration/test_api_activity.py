"""Integration test for the API's activity middleware: real HTTP requests to
the aiohttp app must reach the `ApiActivityTracker` that keeps the Starlink on
(`starlink.StarlinkController`), including requests the concurrency limit
rejects."""

import asyncio
import time
from pathlib import Path

from aiohttp.pytest_plugin import AiohttpClient

from api.app import create_app
from config.schema import Config
from db.database import Database
from hardware.manager import SensorManager
from network_activity import ApiActivityTracker, NetworkActivityMonitor


async def _no_sessions() -> int:
    return 0


async def test_requests_are_counted_as_network_activity(
    aiohttp_client: AiohttpClient,
    test_config: Config,
    sensor_manager: SensorManager,
    database: Database,
    data_dir: Path,
) -> None:
    tracker = ApiActivityTracker()
    monitor = NetworkActivityMonitor(tracker, _no_sessions)
    client = await aiohttp_client(
        create_app(test_config, sensor_manager, database, data_dir, tracker)
    )
    window_start = time.monotonic()
    assert not await monitor.active_since(window_start)

    resp = await client.get("/api/data")
    assert resp.status == 200

    assert await monitor.active_since(window_start)
    assert tracker.in_flight == 0


async def test_requests_rejected_at_capacity_still_count(
    aiohttp_client: AiohttpClient,
    test_config: Config,
    sensor_manager: SensorManager,
    database: Database,
    data_dir: Path,
) -> None:
    tracker = ApiActivityTracker()
    config = test_config.model_copy(update={"api_max_concurrent_clients": 1})
    client = await aiohttp_client(create_app(config, sensor_manager, database, data_dir, tracker))

    responses = await asyncio.gather(*(client.get("/api/sensors/current") for _ in range(3)))

    statuses = sorted(resp.status for resp in responses)
    assert 503 in statuses
    assert tracker.last_request_at is not None
    assert tracker.in_flight == 0


async def test_ping_returns_the_time_without_counting_as_activity(
    aiohttp_client: AiohttpClient,
    test_config: Config,
    sensor_manager: SensorManager,
    database: Database,
    data_dir: Path,
) -> None:
    tracker = ApiActivityTracker()
    monitor = NetworkActivityMonitor(tracker, _no_sessions)
    client = await aiohttp_client(
        create_app(test_config, sensor_manager, database, data_dir, tracker)
    )
    window_start = time.monotonic()

    before = time.time()
    resp = await client.get("/api/ping")
    after = time.time()

    assert resp.status == 200
    body = await resp.json()
    assert set(body) == {"timestamp_utc"}
    assert before <= body["timestamp_utc"] <= after
    assert tracker.last_request_at is None
    assert not await monitor.active_since(window_start)

    # Any other endpoint still counts.
    await client.get("/api/config")
    assert await monitor.active_since(window_start)


async def test_ping_is_documented(
    aiohttp_client: AiohttpClient,
    test_config: Config,
    sensor_manager: SensorManager,
    database: Database,
    data_dir: Path,
) -> None:
    client = await aiohttp_client(create_app(test_config, sensor_manager, database, data_dir))

    resp = await client.get("/api/docs/swagger.json")

    assert "get" in (await resp.json())["paths"]["/api/ping"]
