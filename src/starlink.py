"""Starlink Mini power control through a MOSFET on a GPIO pin (`pinctrl`).

The Starlink's supply ground is switched by a logic-level MOSFET whose gate is
on `config.starlink_gpio_pin` (BCM 19, physical pin 35, by default): pin high =
Starlink on.

`StarlinkController.run` is a background task started by `main.py`:

- The Starlink is switched **on as soon as the process starts**, and stays on
  for at least `starlink_minimum_on_duration` from then.
- With `starlink_enable_power_cycling` off (the default), it then stays on.
- With it on, the day is divided into cycles of
  `starlink_minimum_on_duration + starlink_off_duration` seconds counted from
  local midnight: on for the first part of each cycle, off for the rest
  (`cycle_window`). The startup window leads into this grid: once it ends the
  Starlink follows the grid, staying on if the grid says on.
- At the end of any on-window, if network activity was seen during it
  (`network_activity.NetworkActivityMonitor`: API requests, SSH and mosh
  sessions), the window is extended by `STARLINK_EXTENSION_SECONDS` (5 min),
  then again for as long as each extension also sees activity.
- If `power_cycle.run_once` schedules a Witty Pi shutdown
  (`schedule_pi_shutdown`), the Starlink is switched off at that time even
  mid-window or mid-extension, and stays off. The Pi's shorter awake time wins.

Switching runs `pinctrl` (Raspberry Pi OS), which writes the GPIO registers
directly, so the pin keeps its level when this process exits or restarts.

When the process stops, `aclose` leaves the Starlink on, unless a Witty Pi
shutdown is under way. If the process crashes or never starts,
`deploy/starlink_failsafe.sh` (the service's `ExecStopPost=`) switches it on.
"""

import abc
import asyncio
import logging
import math
import re
import shutil
import time
from datetime import datetime, timedelta
from pathlib import Path

from config.schema import Config
from constants import STARLINK_EXTENSION_SECONDS, StarlinkSwitchError
from network_activity import NetworkActivityMonitor

logger = logging.getLogger(__name__)

ACTIVITY_POLL_SECONDS = 30.0
"""How often SSH/mosh sessions are checked while the Starlink is on, so that a
session which starts and ends inside a window still counts."""

MIN_OFF_SECONDS = 60.0
"""An off period shorter than this is skipped (the Starlink stays on): a
power cut that short only costs a Starlink reboot."""

PINCTRL = "pinctrl"
"""Raspberry Pi OS GPIO tool (package raspi-utils) used to drive the gate pin."""

_PINCTRL_TIMEOUT_SECONDS = 5.0
_MAX_WAIT_CHUNK_SECONDS = 30.0
_HALT_PIN_LINE = re.compile(r"^\s*(?:readonly\s+)?HALT_PIN=(\d+)", re.MULTILINE)


class StarlinkSwitchInterface(abc.ABC):
    """The Starlink's power switch; satisfied by `PinctrlStarlinkSwitch`,
    `NullStarlinkSwitch` and `tests.mocks.mock_starlink.MockStarlinkSwitch`."""

    @abc.abstractmethod
    async def set_power(self, on: bool) -> None:
        """Drive the gate pin high (on) or low (off).

        Raises:
            StarlinkSwitchError: the pin could not be set.
        """

    async def aclose(self) -> None:  # noqa: B027 - optional hook, deliberately a no-op
        """Release the switch, leaving the pin driven as last set."""


class PinctrlStarlinkSwitch(StarlinkSwitchInterface):
    """Real switch: runs `pinctrl set <pin> op dh|dl` (Raspberry Pi OS,
    package raspi-utils) as an `asyncio` subprocess.

    `pinctrl` writes the GPIO registers directly and holds nothing open, so
    the pin keeps its level after `pinctrl` exits and after this process
    exits. A restart therefore never leaves the MOSFET gate undriven. This is
    the same tool `deploy/starlink_failsafe.sh` uses.
    """

    def __init__(
        self,
        pin: int,
        executable: str = PINCTRL,
        timeout_seconds: float = _PINCTRL_TIMEOUT_SECONDS,
    ) -> None:
        self._pin = pin
        self._executable = executable
        self._timeout = timeout_seconds

    async def set_power(self, on: bool) -> None:
        level = "dh" if on else "dl"
        try:
            process = await asyncio.create_subprocess_exec(
                self._executable, "set", str(self._pin), "op", level,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )  # fmt: skip
        except OSError as exc:
            raise StarlinkSwitchError(f"cannot run {self._executable}: {exc}") from exc
        try:
            output, _ = await asyncio.wait_for(process.communicate(), self._timeout)
        except TimeoutError as exc:
            process.kill()
            await process.wait()
            raise StarlinkSwitchError(
                f"{self._executable} timed out after {self._timeout}s"
            ) from exc
        if process.returncode != 0:
            raise StarlinkSwitchError(
                f"{self._executable} set {self._pin} op {level} exited {process.returncode}: "
                f"{output.decode(errors='replace').strip()}"
            )


class NullStarlinkSwitch(StarlinkSwitchInterface):
    """Stand-in when the GPIO cannot be used: the schedule still runs and is
    logged, but nothing is switched."""

    async def set_power(self, on: bool) -> None:
        logger.debug("Starlink switch unavailable; would switch %s", "on" if on else "off")


def wittypi_halt_pin(wittypi_dir: str) -> int | None:
    """The `HALT_PIN` the installed Witty Pi software listens on, or None if
    there is no Witty Pi software in `wittypi_dir`."""
    try:
        text = (Path(wittypi_dir) / "utilities.sh").read_text(errors="replace")
    except OSError:
        return None
    match = _HALT_PIN_LINE.search(text)
    return int(match.group(1)) if match else None


def open_switch(config: Config) -> StarlinkSwitchInterface:
    """Return a `PinctrlStarlinkSwitch`, or a `NullStarlinkSwitch` (with an
    error logged) if switching the pin would be unsafe or impossible.

    It is impossible if `pinctrl` is not installed (e.g. a development machine).

    It is unsafe if the Witty Pi software uses the same pin as its HALT_PIN:
    the Witty Pi daemon halts the Pi when that pin goes low, so the first
    "Starlink off" would shut the Pi down.
    """
    pin = config.starlink_gpio_pin
    halt_pin = wittypi_halt_pin(config.wittypi_dir)
    if halt_pin == pin:
        logger.error(
            "Starlink power control DISABLED: GPIO %d is the Witty Pi's HALT_PIN "
            "(%s/utilities.sh). Driving it low would shut the Pi down. Move the Starlink "
            "MOSFET gate to another pin and set starlink_gpio_pin.",
            pin,
            config.wittypi_dir,
        )
        return NullStarlinkSwitch()
    executable = shutil.which(PINCTRL)
    if executable is None:
        logger.error(
            "Starlink power control unavailable: %r not found (sudo apt install raspi-utils)",
            PINCTRL,
        )
        return NullStarlinkSwitch()
    logger.info("Starlink power switch: GPIO %d via %s", pin, executable)
    return PinctrlStarlinkSwitch(pin, executable)


def cycle_window(now: float, on_seconds: float, off_seconds: float) -> tuple[float, float]:
    """`(on_end, next_cycle_start)` as Unix times for the cycle containing `now`.

    Cycles of `on_seconds + off_seconds` start at local midnight. The Starlink
    is on from a cycle's start until `on_end`, then off until `next_cycle_start`.
    The grid restarts at the next midnight, which cuts the day's last cycle
    short if the cycle length does not divide 24 h.
    """
    midnight_dt = datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0)
    midnight = midnight_dt.timestamp()
    next_midnight = (midnight_dt + timedelta(days=1)).timestamp()
    period = on_seconds + off_seconds
    start = midnight + math.floor((now - midnight) / period) * period
    return min(start + on_seconds, next_midnight), min(start + period, next_midnight)


class StarlinkController:
    """Runs the Starlink power schedule described in the module docstring."""

    def __init__(
        self,
        config: Config,
        switch: StarlinkSwitchInterface,
        activity: NetworkActivityMonitor,
        *,
        extension_seconds: float = STARLINK_EXTENSION_SECONDS,
        poll_seconds: float = ACTIVITY_POLL_SECONDS,
        min_off_seconds: float = MIN_OFF_SECONDS,
    ) -> None:
        self._config = config
        self._switch = switch
        self._activity = activity
        self._extension = extension_seconds
        self._poll = poll_seconds
        self._min_off = min_off_seconds
        self._pi_shutdown_at: float | None = None
        self._wake = asyncio.Event()
        self.is_on: bool | None = None

    def schedule_pi_shutdown(self, when: datetime) -> None:
        """Switch the Starlink off at `when` (naive local time, as handed to the
        Witty Pi), when the Witty Pi will shut the Pi down."""
        self._pi_shutdown_at = when.timestamp()
        self._wake.set()
        logger.info("Starlink will switch off with the Pi at %s", when)

    async def aclose(self) -> None:
        """Leave the Starlink on for remote access, unless the Pi is shutting
        down through the Witty Pi, then release the switch."""
        try:
            if self._pi_shutdown_at is None:
                await self._set(True, "backend stopping")
        finally:
            await self._switch.aclose()

    async def run(self) -> None:
        """Run the schedule until cancelled, or until a Pi shutdown is due."""
        await self._set(True, "startup")
        on_seconds = self._config.starlink_minimum_on_duration
        off_seconds = self._config.starlink_off_duration

        if not self._config.starlink_enable_power_cycling:
            logger.info("Starlink power cycling disabled; leaving it on")
            await self._wait_until(math.inf, poll_activity=False)
            await self._set(False, "Pi shutting down")
            return

        logger.info(
            "Starlink power cycling: %gs on / %gs off from midnight, +%gs while in use",
            on_seconds,
            off_seconds,
            self._extension,
        )
        on_until = time.time() + on_seconds
        window_start = time.monotonic()
        while await self._wait_until(on_until, poll_activity=True):
            if await self._activity.active_since(window_start):
                on_until = time.time() + self._extension
                window_start = time.monotonic()
                logger.info("Network activity seen; keeping Starlink on %gs more", self._extension)
                continue

            now = time.time()
            on_end, next_start = cycle_window(now, on_seconds, off_seconds)
            window_start = time.monotonic()
            if now < on_end:
                on_until = on_end  # The grid says on: carry on to its end.
                continue
            if next_start - now < self._min_off:
                on_until, _ = cycle_window(next_start, on_seconds, off_seconds)
                continue

            await self._set(False, f"off until {datetime.fromtimestamp(next_start):%H:%M:%S}")
            if not await self._wait_until(next_start, poll_activity=False):
                return  # Already off for the Pi shutdown.
            await self._set(True, "cycle start")
            window_start = time.monotonic()
            now = time.time()
            on_end, _ = cycle_window(now, on_seconds, off_seconds)
            on_until = on_end if on_end > now else now + on_seconds
        await self._set(False, "Pi shutting down")

    async def _wait_until(self, deadline: float, *, poll_activity: bool) -> bool:
        """Wait for wall-clock `deadline`. Returns False instead if a Pi
        shutdown comes due first. While waiting, polls SSH/mosh sessions every
        `poll_seconds` if `poll_activity`."""
        next_poll = time.monotonic() + self._poll
        while True:
            now = time.time()
            if self._pi_shutdown_at is not None and now >= self._pi_shutdown_at:
                return False
            if now >= deadline:
                return True
            if poll_activity and time.monotonic() >= next_poll:
                await self._activity.poll()
                next_poll = time.monotonic() + self._poll
            timeout = min(deadline - now, _MAX_WAIT_CHUNK_SECONDS)
            if self._pi_shutdown_at is not None:
                timeout = min(timeout, self._pi_shutdown_at - now)
            if poll_activity:
                timeout = min(timeout, max(0.0, next_poll - time.monotonic()))
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=max(0.0, timeout))
            except TimeoutError:
                pass

    async def _set(self, on: bool, reason: str) -> None:
        if self.is_on == on:
            return
        try:
            await self._switch.set_power(on)
        except StarlinkSwitchError as exc:
            logger.error("Switching the Starlink %s failed: %s", "on" if on else "off", exc)
            return
        self.is_on = on
        logger.info("Starlink %s (%s)", "ON" if on else "OFF", reason)
