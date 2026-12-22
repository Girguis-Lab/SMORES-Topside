"""Integration tests for `power_cycle.run_once`: the real sampler path (mocked
sensors, real SQLite DB) followed by a `MockWittyPi` standing in for the
hardware, covering the sequence, the PAUSE/keyboard holds, and failure handling."""

import asyncio
from datetime import datetime
from pathlib import Path

import pytest

import power_cycle
from config.schema import Config
from constants import BusScanError
from db.database import Database
from hardware.manager import SensorManager
from tests.mocks.mock_rdo_blue import MockBlueRDOSensor
from tests.mocks.mock_wittypi import MockWittyPi

NO_KEYBOARD = lambda: False  # noqa: E731


@pytest.fixture
def cycle_config(test_config: Config) -> Config:
    return test_config.model_copy(
        update={
            "power_cycle_enabled": True,
            "power_cycle_min_awake_seconds": 0.05,
            "sample_interval_seconds": 600.0,
        }
    )


@pytest.fixture(autouse=True)
def fast_hold_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(power_cycle, "_HOLD_POLL_SECONDS", 0.02)
    monkeypatch.setattr(power_cycle, "_keyboard_present", NO_KEYBOARD)


def _ready() -> asyncio.Future[None]:
    future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    future.set_result(None)
    return future


async def _run(
    config: Config, manager: SensorManager, database: Database, data_dir: Path, witty: MockWittyPi
) -> None:
    await asyncio.wait_for(
        power_cycle.run_once(config, manager, database, data_dir, _ready(), witty), timeout=5
    )


async def test_one_wake_samples_once_then_stores_wake_before_shutdown(
    cycle_config: Config,
    sensor_manager: SensorManager,
    database: Database,
    data_dir: Path,
    mock_sensors: dict[int, MockBlueRDOSensor],
) -> None:
    witty = MockWittyPi()

    await _run(cycle_config, sensor_manager, database, data_dir, witty)

    assert await database.count_rows() == len(mock_sensors)  # exactly one sample
    assert [name for name, _ in witty.calls] == ["set_startup_time", "set_shutdown_time"]
    (_, wake), (_, shutdown) = witty.calls
    assert wake.timestamp() % 600 == 0
    assert wake > shutdown


async def test_reports_the_shutdown_time_so_the_starlink_switches_off_with_the_pi(
    cycle_config: Config, sensor_manager: SensorManager, database: Database, data_dir: Path
) -> None:
    witty = MockWittyPi()
    reported: list[datetime] = []

    await asyncio.wait_for(
        power_cycle.run_once(
            cycle_config, sensor_manager, database, data_dir, _ready(), witty, reported.append
        ),
        timeout=5,
    )

    assert reported == [witty.calls[1][1]]  # the shutdown time stored on the Witty Pi


async def test_no_shutdown_is_reported_when_the_witty_pi_fails(
    cycle_config: Config, sensor_manager: SensorManager, database: Database, data_dir: Path
) -> None:
    reported: list[datetime] = []

    await asyncio.wait_for(
        power_cycle.run_once(
            cycle_config,
            sensor_manager,
            database,
            data_dir,
            _ready(),
            MockWittyPi(fail_on="set_shutdown_time"),
            reported.append,
        ),
        timeout=5,
    )

    assert reported == []


async def test_pause_file_holds_the_shutdown_until_removed(
    cycle_config: Config, sensor_manager: SensorManager, database: Database, data_dir: Path
) -> None:
    witty = MockWittyPi()
    pause = data_dir / power_cycle.PAUSE_FILE_NAME
    pause.touch()
    task = asyncio.create_task(
        power_cycle.run_once(cycle_config, sensor_manager, database, data_dir, _ready(), witty)
    )

    await asyncio.sleep(0.4)
    assert not task.done() and witty.calls == []  # still awake, nothing scheduled

    pause.unlink()
    await asyncio.wait_for(task, timeout=5)
    assert len(witty.calls) == 2  # resumed without a reboot


async def test_keyboard_guard_holds_until_unplugged_and_can_be_disabled(
    cycle_config: Config,
    sensor_manager: SensorManager,
    database: Database,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugged = {"in": True}
    monkeypatch.setattr(power_cycle, "_keyboard_present", lambda: plugged["in"])
    witty = MockWittyPi()
    task = asyncio.create_task(
        power_cycle.run_once(cycle_config, sensor_manager, database, data_dir, _ready(), witty)
    )

    await asyncio.sleep(0.4)
    assert not task.done() and witty.calls == []

    plugged["in"] = False
    await asyncio.wait_for(task, timeout=5)
    assert len(witty.calls) == 2

    # With the guard off, a plugged-in keyboard no longer matters.
    plugged["in"] = True
    unguarded = cycle_config.model_copy(update={"power_cycle_keyboard_guard": False})
    witty = MockWittyPi()
    await _run(unguarded, sensor_manager, database, data_dir, witty)
    assert len(witty.calls) == 2


@pytest.mark.parametrize("failing", ["set_startup_time", "set_shutdown_time"])
async def test_a_witty_pi_failure_leaves_the_pi_awake_without_raising(
    cycle_config: Config,
    sensor_manager: SensorManager,
    database: Database,
    data_dir: Path,
    failing: str,
) -> None:
    witty = MockWittyPi(fail_on=failing)

    await _run(cycle_config, sensor_manager, database, data_dir, witty)  # must not raise

    called = [name for name, _ in witty.calls]
    # A failed wake-up is never followed by a shutdown.
    assert ("set_shutdown_time" in called) == (failing == "set_shutdown_time")


async def test_a_failed_sample_still_cycles(
    cycle_config: Config,
    sensor_manager: SensorManager,
    database: Database,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def not_ready(manager: object, db: object) -> list[object]:
        raise BusScanError("mapping not established")

    monkeypatch.setattr(power_cycle, "sample_once", not_ready)
    witty = MockWittyPi()

    await _run(cycle_config, sensor_manager, database, data_dir, witty)

    assert await database.count_rows() == 0
    assert len(witty.calls) == 2


async def test_waits_for_the_sensor_bring_up_before_sampling(
    cycle_config: Config,
    sensor_manager: SensorManager,
    database: Database,
    data_dir: Path,
    mock_sensors: dict[int, MockBlueRDOSensor],
) -> None:
    witty = MockWittyPi()
    ready: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    task = asyncio.create_task(
        power_cycle.run_once(cycle_config, sensor_manager, database, data_dir, ready, witty)
    )

    await asyncio.sleep(0.2)
    assert await database.count_rows() == 0 and witty.calls == []

    ready.set_result(None)
    await asyncio.wait_for(task, timeout=5)
    assert await database.count_rows() == len(mock_sensors)
