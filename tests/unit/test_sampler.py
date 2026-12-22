"""Unit tests for the wall-clock tick scheduling in `sampler.py`."""

import asyncio
import time

import pytest

import sampler
from sampler import next_tick_index, run_forever

TEN_MINUTES = 600.0


@pytest.mark.parametrize(
    ("now", "expected_next_mark"),
    [
        (0.0, 600.0),  # exactly on a mark -> the following one
        (1.0, 600.0),
        (599.999, 600.0),
        (600.0, 1200.0),
        (1_700_000_000.0, 1_700_000_400.0),  # 22:13:20 UTC -> 22:20:00
    ],
)
def test_next_tick_is_the_next_ten_minute_mark(now: float, expected_next_mark: float) -> None:
    assert next_tick_index(now, TEN_MINUTES) * TEN_MINUTES == expected_next_mark


def test_ticks_fall_at_ten_minute_marks_in_utc() -> None:
    # 2026-06-17 22:13:20 UTC.
    now = 1_781_734_400.0
    tick_time = next_tick_index(now, TEN_MINUTES) * TEN_MINUTES
    assert time.gmtime(tick_time)[3:6] == (22, 20, 0)


async def test_run_forever_samples_on_interval_multiples_even_when_a_pass_is_slow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    interval = 0.2
    started: list[float] = []

    async def slow_sample(manager: object, database: object) -> list[object]:
        started.append(time.time())
        await asyncio.sleep(0.07)  # the "other stuff" taking a variable time
        return []

    monkeypatch.setattr(sampler, "sample_once", slow_sample)

    task = asyncio.create_task(run_forever(object(), object(), interval))  # type: ignore[arg-type]
    await asyncio.sleep(1.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert len(started) >= 4
    for start in started:
        lateness = start - round(start / interval) * interval
        # Never early; a little late is event-loop latency.
        assert -0.001 <= lateness <= 0.1


async def test_run_forever_skips_missed_ticks_instead_of_bursting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    interval = 0.1
    started: list[float] = []

    async def overrunning_sample(manager: object, database: object) -> list[object]:
        started.append(time.time())
        await asyncio.sleep(0.35)  # overruns three ticks
        return []

    monkeypatch.setattr(sampler, "sample_once", overrunning_sample)

    task = asyncio.create_task(run_forever(object(), object(), interval))  # type: ignore[arg-type]
    await asyncio.sleep(1.2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    gaps = [later - earlier for earlier, later in zip(started, started[1:], strict=False)]
    assert gaps
    # No back-to-back catch-up samples: each pass starts a full pass-length later.
    assert all(gap >= 0.35 for gap in gaps)
    assert all(
        abs(start / interval - round(start / interval)) < 0.5 for start in started
    )  # still on the tick grid
