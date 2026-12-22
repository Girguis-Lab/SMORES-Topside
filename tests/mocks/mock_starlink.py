"""Fakes for `starlink.StarlinkSwitchInterface` and the network activity
monitor, so the Starlink schedule runs without GPIO, `ss` or `who`."""

import time

from constants import StarlinkSwitchError
from network_activity import ApiActivityTracker, NetworkActivityMonitor
from starlink import StarlinkSwitchInterface


class MockStarlinkSwitch(StarlinkSwitchInterface):
    """Records `(time.time(), on)` for every switch; `fail` makes `set_power` raise."""

    def __init__(self, fail: bool = False) -> None:
        self.changes: list[tuple[float, bool]] = []
        self.closed = False
        self.fail = fail

    async def set_power(self, on: bool) -> None:
        if self.fail:
            raise StarlinkSwitchError("mock GPIO failure")
        self.changes.append((time.time(), on))

    async def aclose(self) -> None:
        self.closed = True

    @property
    def states(self) -> list[bool]:
        return [on for _, on in self.changes]


class FakeSessions:
    """A `network_activity.SessionProbe` whose session count the test sets."""

    def __init__(self) -> None:
        self.count = 0
        self.calls = 0

    async def __call__(self) -> int:
        self.calls += 1
        return self.count


def fake_monitor() -> tuple[NetworkActivityMonitor, ApiActivityTracker, FakeSessions]:
    """A real `NetworkActivityMonitor` over a fresh API tracker and `FakeSessions`."""
    api = ApiActivityTracker()
    sessions = FakeSessions()
    return NetworkActivityMonitor(api, sessions), api, sessions
