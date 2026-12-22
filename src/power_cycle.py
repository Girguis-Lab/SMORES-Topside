"""Duty-cycle power management with a Witty Pi 4.

When `config.power_cycle_enabled` is true, `main.py` runs `run_once` instead of
`sampler.run_forever`. Each time the Pi wakes, `run_once`:

  1. waits for the sensor bring-up, then takes one sample (one DB row per sensor);
  2. stays up for at least `power_cycle_min_awake_seconds`, so there is time to
     reach the Pi (Tailscale, the API) before it goes back to sleep;
  3. holds while the `PAUSE` file exists in the data directory, or a USB
     keyboard is plugged in (if `power_cycle_keyboard_guard`) -- remove the
     file / the keyboard and the cycle carries on without a reboot;
  4. stores the next wake-up on the Witty Pi (the next wall-clock multiple of
     `sample_interval_seconds`, in UTC, at least 90 s after the shutdown), then
     the shutdown time 20-80 s ahead. The Witty Pi daemon performs the halt
     itself, then cuts power and powers the Pi back on at the wake-up time.

The wake-up time is stored first and the shutdown second: if either fails the
Pi stays on, so it never powers off without a wake-up scheduled. Nothing in
here halts the Pi directly. The Witty Pi calls run as subprocesses under
`asyncio`, so the event loop is never blocked.
"""

import abc
import asyncio
import glob
import logging
import math
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from config.schema import Config
from constants import BusScanError, PowerCycleError
from db.database import Database
from hardware.manager import SensorManager
from sampler import sample_once

logger = logging.getLogger(__name__)

PAUSE_FILE_NAME = "PAUSE"
"""File in the data directory whose presence holds the power cycle."""

SHUTDOWN_LEAD_SECONDS = 80
"""The shutdown lands on the whole minute 20-80 s after scheduling."""

MIN_OFF_SECONDS = 90
"""Least time between the scheduled shutdown and the scheduled wake-up."""

_WITTYPI_CALL_TIMEOUT_SECONDS = 10.0
_HOLD_POLL_SECONDS = 5.0

# Positional args, never string interpolation: wittypi_dir comes from the config file.
_WITTYPI_SCRIPT = 'cur_dir="$1"; . "$1/utilities.sh"; "$2" "$3" "$4" "$5" "$6"'


class WittyPiInterface(abc.ABC):
    """The two Witty Pi operations the power cycle needs; satisfied by the
    real `WittyPiShell` and by `tests.mocks.mock_wittypi.MockWittyPi`."""

    @abc.abstractmethod
    async def set_startup_time(self, when: datetime) -> None:
        """Store the time the Witty Pi should next power the Pi on (local time).

        Raises:
            PowerCycleError: the Witty Pi did not accept it.
        """

    @abc.abstractmethod
    async def set_shutdown_time(self, when: datetime) -> None:
        """Store the time the Witty Pi daemon should next shut the Pi down (local time).

        Raises:
            PowerCycleError: the Witty Pi did not accept it.
        """


class WittyPiShell(WittyPiInterface):
    """Real implementation: calls `set_startup_time` / `set_shutdown_time` from
    the Witty Pi software's own `utilities.sh` in a bash subprocess."""

    def __init__(self, wittypi_dir: str, timeout_seconds: float = _WITTYPI_CALL_TIMEOUT_SECONDS):
        self._dir = wittypi_dir
        self._timeout = timeout_seconds

    async def set_startup_time(self, when: datetime) -> None:
        await self._call("set_startup_time", when)

    async def set_shutdown_time(self, when: datetime) -> None:
        await self._call("set_shutdown_time", when)

    async def _call(self, function: str, when: datetime) -> None:
        process = await asyncio.create_subprocess_exec(
            "bash", "-c", _WITTYPI_SCRIPT, "wittypi", self._dir, function,
            str(when.day), str(when.hour), str(when.minute), str(when.second),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )  # fmt: skip
        try:
            output, _ = await asyncio.wait_for(process.communicate(), self._timeout)
        except TimeoutError as exc:
            process.kill()
            await process.wait()
            raise PowerCycleError(f"{function} timed out after {self._timeout}s") from exc
        if process.returncode != 0:
            raise PowerCycleError(
                f"{function} exited {process.returncode}: {output.decode(errors='replace').strip()}"
            )
        logger.debug("%s(%s) ok", function, when)


def plan_times(now: float, interval_seconds: float) -> tuple[datetime, datetime]:
    """Choose `(shutdown, wake)` as naive local datetimes for the Witty Pi.

    The shutdown is the whole minute 20-80 s after `now` (Unix seconds). The
    wake is the first multiple of `interval_seconds` since the epoch (UTC) at
    least `MIN_OFF_SECONDS` after that, the same grid `sampler.py` samples on.
    """
    shutdown = datetime.fromtimestamp(now + SHUTDOWN_LEAD_SECONDS).replace(second=0, microsecond=0)
    tick = math.ceil((shutdown.timestamp() + MIN_OFF_SECONDS) / interval_seconds)
    wake = datetime.fromtimestamp(tick * interval_seconds).replace(microsecond=0)
    return shutdown, wake


def _keyboard_present() -> bool:
    """True if a USB/Bluetooth keyboard has an input device node."""
    return bool(
        glob.glob("/dev/input/by-id/*-kbd") + glob.glob("/dev/input/by-path/*-kbd")
    )


def _hold_reason(config: Config, data_dir: Path) -> str | None:
    """Why the cycle must not schedule a shutdown right now, or None."""
    if (data_dir / PAUSE_FILE_NAME).exists():
        return f"{PAUSE_FILE_NAME} file present"
    if config.power_cycle_keyboard_guard and _keyboard_present():
        return "keyboard plugged in"
    return None


async def run_once(
    config: Config,
    manager: SensorManager,
    database: Database,
    data_dir: Path,
    sensors_ready: asyncio.Future[None],
    witty: WittyPiInterface,
    on_shutdown_scheduled: Callable[[datetime], None] | None = None,
) -> None:
    """Run one wake's worth of the duty cycle (see the module docstring).

    Returns once the shutdown and wake-up are stored (the Witty Pi daemon halts
    the Pi shortly after), or earlier if the Witty Pi calls fail, in which case
    the Pi simply stays on. A failed sample never prevents the shutdown.

    Args:
        sensors_ready: `main.py`'s sensor bring-up task; awaited before sampling.
            It logs its own failures instead of raising.
        on_shutdown_scheduled: called with the shutdown time (naive local)
            once both Witty Pi calls succeed; `main.py` passes
            `starlink.StarlinkController.schedule_pi_shutdown`, so the
            Starlink switches off with the Pi.
    """
    if config.scan_on_startup:
        logger.warning(
            "power_cycle_enabled with scan_on_startup=true: every wake runs a bus scan; "
            "set scan_on_startup=false once the sensor_mapping is saved"
        )
    started = time.monotonic()
    await sensors_ready

    try:
        await sample_once(manager, database)
    except BusScanError as exc:
        logger.warning("No sample this wake: %s", exc)
    except Exception:
        logger.exception("Sampling failed; continuing with the power cycle")

    remaining = config.power_cycle_min_awake_seconds - (time.monotonic() - started)
    if remaining > 0:
        logger.info("Staying awake %.0fs more before scheduling the shutdown", remaining)
        await asyncio.sleep(remaining)

    reason = _hold_reason(config, data_dir)
    if reason is not None:
        logger.warning("Power cycle on hold (%s); staying awake until it clears", reason)
        while reason is not None:
            await asyncio.sleep(_HOLD_POLL_SECONDS)
            reason = _hold_reason(config, data_dir)
        logger.info("Hold cleared; resuming the power cycle")

    shutdown, wake = plan_times(time.time(), config.sample_interval_seconds)
    try:
        await witty.set_startup_time(wake)
        await witty.set_shutdown_time(shutdown)
    except PowerCycleError as exc:
        logger.error("Witty Pi scheduling failed, staying awake: %s", exc)
        return
    logger.info("Power cycle: shutdown at %s, next boot at %s", shutdown, wake)
    if on_shutdown_scheduled is not None:
        on_shutdown_scheduled(shutdown)
