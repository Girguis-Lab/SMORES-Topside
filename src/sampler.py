"""Periodic sampling task: polls every configured sensor and writes one DB
row per sensor on a fixed interval, aligned to the wall clock. Sits above
both `hardware.manager` and `db.database` — neither subsystem knows about
the other.
"""

import asyncio
import logging
import math
import time

from constants import BusScanError
from db.database import Database
from hardware.manager import SensorManager
from models.readings import SensorReading

logger = logging.getLogger(__name__)

# Longest single sleep. The wait re-reads the wall clock after each chunk, so
# a clock step (the Witty Pi RTC being written into the system clock shortly
# after boot, an NTP sync) is noticed within this many seconds.
_MAX_SLEEP_CHUNK_SECONDS = 30.0


def next_tick_index(now: float, interval_seconds: float) -> int:
    """Index of the first sampling tick strictly after `now` (Unix seconds).

    Tick `n` falls at `n * interval_seconds` seconds since the Unix epoch, so
    ticks sit on the clock face in UTC: every `600` s is :00, :10, :20, ...
    past the hour. Using an integer index, not a float timestamp, keeps
    consecutive ticks from colliding or being skipped through rounding.
    """
    return math.floor(now / interval_seconds) + 1


async def sample_once(manager: SensorManager, database: Database) -> list[SensorReading]:
    """Query every sensor via `manager.query_all_sensors()` and insert each
    resulting reading as its own row via `database.insert_reading()`.

    One row is written per sensor per call (not one row per call), per
    ARCHITECTURE.md §6. An unreachable sensor's reading (carrying
    `constants.UNREADABLE_VALUE` fields) is still inserted as a row.

    Returns:
        The readings written, each with `row_id` set to its new DB id.
    """
    readings = await manager.query_all_sensors()

    # Sequential inserts: `Database` owns a single aiosqlite connection, so
    # gathering these would only interleave statements on one cursor.
    saved: list[SensorReading] = []
    for reading in readings:
        row_id = await database.insert_reading(reading)
        saved.append(reading.model_copy(update={"row_id": row_id}))

    unreadable = sum(1 for reading in saved if reading.status_code != 0)
    logger.debug(
        "Sampled %d sensor(s) into rows %s (%d not OK)",
        len(saved),
        [reading.row_id for reading in saved],
        unreadable,
    )
    return saved


async def _sleep_until_tick(tick: int, interval_seconds: float) -> int:
    """Sleep until wall-clock tick `tick` is due; return the tick to run.

    Normally returns `tick` unchanged. If the wall clock jumps backwards so
    far that the tick is more than one interval away (it can never legitimately
    be), the tick is recomputed from the new time instead of sleeping for hours.
    """
    while True:
        remaining = tick * interval_seconds - time.time()
        if remaining <= 0:
            return tick
        if remaining > interval_seconds:
            tick = next_tick_index(time.time(), interval_seconds)
            logger.warning("System clock stepped backwards; next sample is now tick %d", tick)
            continue
        await asyncio.sleep(min(remaining, _MAX_SLEEP_CHUNK_SECONDS))


async def run_forever(manager: SensorManager, database: Database, interval_seconds: float) -> None:
    """Sample on wall-clock-aligned ticks, `interval_seconds` apart, until cancelled.

    Ticks are multiples of `interval_seconds` since the Unix epoch (UTC), so
    with `interval_seconds=600` every sample starts at :00, :10, :20, ... past
    the hour no matter how long each pass takes or when the process started.
    The first sample is at the first tick after startup, not immediately.

    After each pass the next tick is the first one still in the future. A pass
    that overruns its interval therefore skips the ticks it missed (logged as
    a warning) instead of firing a burst of back-to-back catch-up samples.
    Intended to be wrapped in an `asyncio.Task` by `main.py` and cancelled on
    shutdown.
    """
    tick = next_tick_index(time.time(), interval_seconds)
    logger.info(
        "Sampling every %.3fs on wall-clock ticks; first sample in %.1fs",
        interval_seconds,
        tick * interval_seconds - time.time(),
    )

    while True:
        tick = await _sleep_until_tick(tick, interval_seconds)

        try:
            await sample_once(manager, database)
        except asyncio.CancelledError:
            raise
        except BusScanError as exc:
            # Expected while the startup (or an on-demand) bus scan is still
            # building the sensor mapping — `main.py` starts this task before
            # that scan finishes so the API is up in the meantime.
            logger.info("Skipping this sample: %s", exc)
        except Exception:
            logger.exception("Sampling pass failed")

        next_tick = max(next_tick_index(time.time(), interval_seconds), tick + 1)
        if next_tick > tick + 1:
            logger.warning(
                "Sampling pass overran its %.3fs interval; skipping %d tick(s)",
                interval_seconds,
                next_tick - tick - 1,
            )
        tick = next_tick
