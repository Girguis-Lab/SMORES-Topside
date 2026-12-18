"""Unit tests for `power_cycle`: the (shutdown, wake) planner and the real
`WittyPiShell`, run against a fake `utilities.sh` in a temp directory so the
actual bash subprocess path (argument passing, exit codes, timeout) is covered."""

from datetime import datetime, timedelta
from pathlib import Path

import pytest

from constants import PowerCycleError
from power_cycle import MIN_OFF_SECONDS, WittyPiShell, plan_times

INTERVAL = 600.0


@pytest.mark.parametrize("seconds_past_the_hour", [0, 1, 39, 40, 41, 200, 599, 3599])
def test_plan_times_shutdown_is_a_near_whole_minute_and_wake_is_on_the_grid(
    seconds_past_the_hour: int,
) -> None:
    now = 1_781_730_000.0 + seconds_past_the_hour  # arbitrary instant
    shutdown, wake = plan_times(now, INTERVAL)

    assert shutdown.second == 0
    assert 20 - 1e-6 <= shutdown.timestamp() - now <= 80 + 1e-6
    assert wake.timestamp() % INTERVAL == 0  # on the UTC grid sampler.py uses
    assert wake.timestamp() - shutdown.timestamp() >= MIN_OFF_SECONDS
    assert wake.timestamp() - shutdown.timestamp() < MIN_OFF_SECONDS + INTERVAL


def test_plan_times_wake_is_the_next_mark_not_a_later_one() -> None:
    shutdown, wake = plan_times(1_781_730_000.0, INTERVAL)
    assert wake - timedelta(seconds=INTERVAL) < shutdown + timedelta(seconds=MIN_OFF_SECONDS)


def _fake_wittypi(tmp_path: Path, body: str) -> Path:
    (tmp_path / "utilities.sh").write_text(body)
    return tmp_path


async def test_shell_passes_day_hour_minute_second_and_sets_cur_dir(tmp_path: Path) -> None:
    folder = _fake_wittypi(
        tmp_path,
        'set_startup_time() { echo "$cur_dir|$*" >> "$cur_dir/calls.txt"; }\n'
        'set_shutdown_time() { echo "$cur_dir|$*" >> "$cur_dir/calls.txt"; }\n',
    )
    shell = WittyPiShell(str(folder))

    await shell.set_startup_time(datetime(2026, 12, 17, 22, 20, 0))
    await shell.set_shutdown_time(datetime(2026, 12, 3, 4, 5, 6))

    assert (folder / "calls.txt").read_text().splitlines() == [
        f"{folder}|17 22 20 0",
        f"{folder}|3 4 5 6",
    ]


async def test_shell_treats_the_directory_as_data_not_shell_code(tmp_path: Path) -> None:
    folder = tmp_path / 'we ird; touch "pwned"'
    folder.mkdir()
    _fake_wittypi(folder, "set_startup_time() { :; }\n")

    await WittyPiShell(str(folder)).set_startup_time(datetime(2026, 12, 17, 22, 20, 0))

    assert not (tmp_path / "pwned").exists() and not Path("pwned").exists()


async def test_shell_raises_on_a_failing_function(tmp_path: Path) -> None:
    folder = _fake_wittypi(tmp_path, 'set_startup_time() { echo "i2c busy"; return 3; }\n')

    with pytest.raises(PowerCycleError, match=r"exited 3: i2c busy"):
        await WittyPiShell(str(folder)).set_startup_time(datetime(2026, 12, 17, 22, 20, 0))


async def test_shell_raises_when_utilities_is_missing(tmp_path: Path) -> None:
    with pytest.raises(PowerCycleError):
        await WittyPiShell(str(tmp_path)).set_startup_time(datetime(2026, 12, 17, 22, 20, 0))


async def test_shell_kills_and_raises_on_timeout(tmp_path: Path) -> None:
    folder = _fake_wittypi(tmp_path, "set_startup_time() { sleep 30; }\n")

    with pytest.raises(PowerCycleError, match="timed out"):
        await WittyPiShell(str(folder), timeout_seconds=0.2).set_startup_time(
            datetime(2026, 12, 17, 22, 20, 0)
        )
