"""Unit tests for `starlink`: the midnight-aligned cycle grid, the Witty Pi
HALT_PIN guard, and `StarlinkController`'s schedule. The schedule runs in real
time with sub-second durations against `MockStarlinkSwitch`."""

import asyncio
import contextlib
import shutil
import time
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import pytest_asyncio

from config.schema import Config
from constants import StarlinkSwitchError
from network_activity import ApiActivityTracker
from starlink import (
    NullStarlinkSwitch,
    PinctrlStarlinkSwitch,
    StarlinkController,
    cycle_window,
    open_switch,
    wittypi_halt_pin,
)
from tests.mocks.mock_starlink import FakeSessions, MockStarlinkSwitch, fake_monitor

ON = 0.2
OFF = 0.4
EXTENSION = 0.3
TOLERANCE = 0.08


def _local(*args: int) -> float:
    return datetime(*args).timestamp()  # type: ignore[arg-type]


def _config(enabled: bool = True, on: float = ON, off: float = OFF) -> Config:
    return Config(
        starlink_enable_power_cycling=enabled,
        starlink_minimum_on_duration=on,
        starlink_off_duration=off,
    )


def _phase(at: float) -> float:
    """Seconds into the ON + OFF cycle (counted from local midnight) at `at`."""
    midnight = datetime.fromtimestamp(at).replace(hour=0, minute=0, second=0, microsecond=0)
    return (at - midnight.timestamp()) % (ON + OFF)


def _controller(
    config: Config, switch: MockStarlinkSwitch
) -> tuple[StarlinkController, ApiActivityTracker, FakeSessions]:
    monitor, api, sessions = fake_monitor()
    controller = StarlinkController(
        config,
        switch,
        monitor,
        extension_seconds=EXTENSION,
        poll_seconds=0.05,
        min_off_seconds=0.05,
    )
    return controller, api, sessions


@pytest_asyncio.fixture
async def tasks() -> AsyncIterator[list[asyncio.Task[None]]]:
    """Controller tasks to cancel at the end of the test."""
    started: list[asyncio.Task[None]] = []
    yield started
    for task in started:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


class TestCycleWindow:
    def test_cycles_count_from_local_midnight(self) -> None:
        on_end, next_start = cycle_window(_local(2026, 12, 22, 10, 7), 300, 900)
        assert on_end == _local(2026, 12, 22, 10, 5)
        assert next_start == _local(2026, 12, 22, 10, 20)

    def test_a_cycle_boundary_starts_a_new_cycle(self) -> None:
        on_end, next_start = cycle_window(_local(2026, 12, 22, 10, 20), 300, 900)
        assert on_end == _local(2026, 12, 22, 10, 25)
        assert next_start == _local(2026, 12, 22, 10, 40)

    def test_the_last_cycle_of_the_day_ends_at_midnight(self) -> None:
        # 7 h cycles: 00:00, 07:00, 14:00, 21:00 -> the last is cut to 3 h.
        on_end, next_start = cycle_window(_local(2026, 12, 22, 23, 0), 4 * 3600, 3 * 3600)
        assert on_end == _local(2026, 12, 23, 0, 0)
        assert next_start == _local(2026, 12, 23, 0, 0)
        assert cycle_window(_local(2026, 12, 22, 22, 0), 3600, 6 * 3600) == (
            _local(2026, 12, 22, 22, 0),
            _local(2026, 12, 23, 0, 0),
        )


class TestOpenSwitch:
    def test_reads_the_witty_pi_halt_pin(self, tmp_path: Path) -> None:
        (tmp_path / "utilities.sh").write_text(
            "#!/bin/bash\nreadonly I2C_MC_ADDRESS=0x08\nreadonly HALT_PIN=4    # halt by GPIO-4\n"
        )
        assert wittypi_halt_pin(str(tmp_path)) == 4
        assert wittypi_halt_pin(str(tmp_path / "missing")) is None

    def test_refuses_the_witty_pi_halt_pin(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / "utilities.sh").write_text("HALT_PIN=4\n")
        monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/pinctrl")

        config = Config(wittypi_dir=str(tmp_path), starlink_gpio_pin=4)
        assert isinstance(open_switch(config), NullStarlinkSwitch)

    def test_opens_another_pin(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        (tmp_path / "utilities.sh").write_text("HALT_PIN=4\n")
        monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/pinctrl")

        switch = open_switch(Config(wittypi_dir=str(tmp_path), starlink_gpio_pin=19))
        assert isinstance(switch, PinctrlStarlinkSwitch)

    def test_falls_back_without_pinctrl(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(shutil, "which", lambda name: None)
        assert isinstance(open_switch(Config(wittypi_dir=str(tmp_path))), NullStarlinkSwitch)


def _fake_pinctrl(tmp_path: Path, body: str) -> str:
    script = tmp_path / "pinctrl"
    script.write_text("#!/bin/sh\n" + body)
    script.chmod(0o755)
    return str(script)


class TestPinctrlSwitch:
    async def test_drives_the_pin_high_and_low(self, tmp_path: Path) -> None:
        log = tmp_path / "calls.txt"
        switch = PinctrlStarlinkSwitch(19, _fake_pinctrl(tmp_path, f'echo "$*" >> "{log}"\n'))

        await switch.set_power(True)
        await switch.set_power(False)

        assert log.read_text().splitlines() == ["set 19 op dh", "set 19 op dl"]

    async def test_raises_on_a_failing_pinctrl(self, tmp_path: Path) -> None:
        switch = PinctrlStarlinkSwitch(19, _fake_pinctrl(tmp_path, 'echo "no gpiomem"; exit 2\n'))

        with pytest.raises(StarlinkSwitchError, match=r"exited 2: no gpiomem"):
            await switch.set_power(True)

    async def test_raises_when_pinctrl_is_missing(self, tmp_path: Path) -> None:
        with pytest.raises(StarlinkSwitchError, match="cannot run"):
            await PinctrlStarlinkSwitch(19, str(tmp_path / "missing")).set_power(True)

    async def test_kills_and_raises_on_timeout(self, tmp_path: Path) -> None:
        switch = PinctrlStarlinkSwitch(
            19, _fake_pinctrl(tmp_path, "exec sleep 30\n"), timeout_seconds=0.2
        )
        with pytest.raises(StarlinkSwitchError, match="timed out"):
            await switch.set_power(True)


class TestController:
    async def test_disabled_stays_on(self, tasks: list[asyncio.Task[None]]) -> None:
        switch = MockStarlinkSwitch()
        controller, _, _ = _controller(_config(enabled=False), switch)
        tasks.append(asyncio.create_task(controller.run()))

        await asyncio.sleep(1.5 * (ON + OFF))
        assert switch.states == [True]

    async def test_follows_the_midnight_grid_without_activity(
        self, tasks: list[asyncio.Task[None]]
    ) -> None:
        switch = MockStarlinkSwitch()
        controller, _, _ = _controller(_config(), switch)
        started = time.time()
        tasks.append(asyncio.create_task(controller.run()))

        await asyncio.sleep(4 * (ON + OFF))

        assert switch.states[0] is True
        assert switch.states.count(False) >= 3
        assert switch.states == [i % 2 == 0 for i in range(len(switch.states))]
        first_off = switch.changes[1][0]
        assert first_off >= started + ON - 0.01  # the whole startup window
        for at, on in switch.changes[1:]:
            phase = _phase(at)
            if on:  # at a cycle start
                assert phase < TOLERANCE or phase > ON + OFF - 0.01
            else:  # once the grid's on-phase is over
                assert phase >= ON - 0.01

    async def test_activity_extends_the_window_until_it_stops(
        self, tasks: list[asyncio.Task[None]]
    ) -> None:
        switch = MockStarlinkSwitch()
        # Long off phase, so the grid alone would switch off right after startup.
        controller, _, sessions = _controller(_config(on=ON, off=30.0), switch)
        sessions.count = 1  # e.g. an SSH session
        tasks.append(asyncio.create_task(controller.run()))

        await asyncio.sleep(ON + 3 * EXTENSION)
        assert switch.states == [True]

        sessions.count = 0
        stopped = time.time()
        async with asyncio.timeout(2 * EXTENSION + 0.5):
            while not switch.states or switch.states[-1]:
                await asyncio.sleep(0.01)
        # The extension running when activity stopped may already have seen it,
        # which earns one more; the one after that sees none and is the last.
        assert time.time() - stopped <= 2 * EXTENSION + TOLERANCE

    async def test_an_api_request_during_the_window_extends_it(
        self, tasks: list[asyncio.Task[None]]
    ) -> None:
        switch = MockStarlinkSwitch()
        controller, api, _ = _controller(_config(on=ON, off=30.0), switch)
        started = time.time()
        tasks.append(asyncio.create_task(controller.run()))

        await asyncio.sleep(ON / 2)
        api.request_started()
        api.request_finished()

        async with asyncio.timeout(ON + 2 * EXTENSION + 0.5):
            while not switch.states or switch.states[-1]:
                await asyncio.sleep(0.01)
        assert time.time() - started >= ON + EXTENSION - 0.01

    @pytest.mark.parametrize("enabled", [True, False])
    async def test_switches_off_with_a_witty_pi_shutdown_and_stays_off(
        self, enabled: bool, tasks: list[asyncio.Task[None]]
    ) -> None:
        switch = MockStarlinkSwitch()
        controller, _, sessions = _controller(_config(enabled=enabled, on=5.0), switch)
        sessions.count = 1  # activity does not delay a Pi shutdown
        task = asyncio.create_task(controller.run())
        tasks.append(task)
        await asyncio.sleep(0.05)

        shutdown_at = time.time() + 0.2
        controller.schedule_pi_shutdown(datetime.fromtimestamp(shutdown_at))
        await asyncio.wait_for(task, timeout=1)

        assert switch.states == [True, False]
        assert abs(switch.changes[-1][0] - shutdown_at) < TOLERANCE
        await controller.aclose()
        assert switch.states == [True, False]  # not switched back on
        assert switch.closed

    async def test_close_leaves_the_starlink_on(self, tasks: list[asyncio.Task[None]]) -> None:
        switch = MockStarlinkSwitch()
        controller, _, _ = _controller(_config(on=0.05, off=30.0), switch)
        tasks.append(asyncio.create_task(controller.run()))
        async with asyncio.timeout(1):
            while not switch.states or switch.states[-1]:
                await asyncio.sleep(0.01)

        tasks[0].cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await tasks[0]
        await controller.aclose()

        assert switch.states[-1] is True
        assert switch.closed

    async def test_a_failing_switch_is_logged_not_raised(
        self, tasks: list[asyncio.Task[None]], caplog: pytest.LogCaptureFixture
    ) -> None:
        switch = MockStarlinkSwitch(fail=True)
        controller, _, _ = _controller(_config(), switch)
        task = asyncio.create_task(controller.run())
        tasks.append(task)

        await asyncio.sleep(ON + OFF)
        assert not task.done()
        assert "Switching the Starlink on failed: mock GPIO failure" in caplog.text
        assert controller.is_on is None


def test_schedule_pi_shutdown_takes_local_time() -> None:
    switch = MockStarlinkSwitch()
    controller, _, _ = _controller(_config(), switch)
    when = datetime.now().replace(microsecond=0) + timedelta(minutes=1)
    controller.schedule_pi_shutdown(when)
    assert controller._pi_shutdown_at == when.timestamp()
