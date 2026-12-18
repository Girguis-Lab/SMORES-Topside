"""Fake `power_cycle.WittyPiInterface` that records calls instead of touching a Witty Pi."""

from datetime import datetime

from constants import PowerCycleError
from power_cycle import WittyPiInterface


class MockWittyPi(WittyPiInterface):
    """Records `(function_name, when)` in call order; `fail_on` makes the named
    function raise `PowerCycleError`, like a failed I2C write would."""

    def __init__(self, fail_on: str | None = None) -> None:
        self.calls: list[tuple[str, datetime]] = []
        self._fail_on = fail_on

    async def set_startup_time(self, when: datetime) -> None:
        self._record("set_startup_time", when)

    async def set_shutdown_time(self, when: datetime) -> None:
        self._record("set_shutdown_time", when)

    def _record(self, function: str, when: datetime) -> None:
        self.calls.append((function, when))
        if function == self._fail_on:
            raise PowerCycleError(f"mock {function} failure")
