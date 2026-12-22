"""Unit tests for `network_activity`: parsing `ss`/`who` output, the
local/tailnet address filter, and the monitor's "active since" rule."""

import time

import pytest

import network_activity
from network_activity import (
    ApiActivityTracker,
    NetworkActivityMonitor,
    count_remote_sessions,
    is_local_or_tailscale,
    parse_ss_peers,
    parse_who_mosh_clients,
)
from tests.mocks.mock_starlink import fake_monitor

SS_OUTPUT = """\
0      0             192.168.1.10:22         192.168.1.50:51514
0      0      [::ffff:100.101.1.2]:22   [::ffff:100.101.1.3]:50000
0      36               10.0.0.2:22              8.8.8.8:4444
0      0         [fe80::1%eth0]:22         [fe80::2%eth0]:5555
"""

WHO_OUTPUT = """\
pi       pts/0        2026-12-22 10:00 (100.64.1.2 via mosh [1234])
pi       pts/1        2026-12-22 10:01 (mosh [2345])
pi       pts/2        2026-12-22 10:02 (192.168.1.50)
pi       pts/3        2026-12-22 10:03 (52.1.2.3 via mosh [3456])
pi       pts/4        2026-12-22 10:04 (fd7a:115c:a1e0::1 via mosh [4567])
"""


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("192.168.1.50", True),
        ("10.1.2.3", True),
        ("172.16.0.1", True),
        ("127.0.0.1", True),
        ("100.64.0.1", True),  # tailnet
        ("100.127.255.254", True),  # tailnet
        ("fd7a:115c:a1e0::1", True),  # tailnet IPv6
        ("::ffff:100.101.1.3", True),
        ("fe80::2%eth0", True),
        ("8.8.8.8", False),
        ("100.128.0.1", False),  # just outside 100.64.0.0/10
        ("52.1.2.3", False),
        ("not-an-ip", False),
    ],
)
def test_is_local_or_tailscale(host: str, expected: bool) -> None:
    assert is_local_or_tailscale(host) is expected


def test_parse_ss_peers() -> None:
    assert parse_ss_peers(SS_OUTPUT) == [
        "192.168.1.50",
        "::ffff:100.101.1.3",
        "8.8.8.8",
        "fe80::2%eth0",
    ]
    assert parse_ss_peers("") == []


def test_parse_who_counts_only_connected_mosh_sessions() -> None:
    assert parse_who_mosh_clients(WHO_OUTPUT) == [
        "100.64.1.2",
        "52.1.2.3",
        "fd7a:115c:a1e0::1",
    ]


async def test_count_remote_sessions_keeps_only_local_and_tailnet_peers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_run(command: tuple[str, ...]) -> str | None:
        return SS_OUTPUT if command[0] == "ss" else WHO_OUTPUT

    monkeypatch.setattr(network_activity, "_run_command", fake_run)
    # ssh: 3 of 4 peers are local/tailnet; mosh: 2 of 3 connected clients.
    assert await count_remote_sessions() == 5


async def test_count_remote_sessions_treats_a_failed_tool_as_no_sessions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_run(command: tuple[str, ...]) -> str | None:
        return None

    monkeypatch.setattr(network_activity, "_run_command", fake_run)
    assert await count_remote_sessions() == 0


async def test_run_command_returns_none_for_a_missing_tool() -> None:
    assert await network_activity._run_command(("smores-no-such-command",)) is None


async def test_run_command_returns_none_for_a_failing_tool() -> None:
    assert await network_activity._run_command(("false",)) is None


async def test_run_command_returns_stdout() -> None:
    assert await network_activity._run_command(("echo", "hi")) == "hi\n"


async def test_api_requests_count_from_their_start_and_while_in_flight() -> None:
    monitor, api, _ = fake_monitor()
    before = time.monotonic()
    assert not await monitor.active_since(before)

    api.request_started()
    after_start = time.monotonic()
    assert await monitor.active_since(before)
    assert await monitor.active_since(after_start)  # still in flight

    api.request_finished()
    assert await monitor.active_since(before)
    assert not await monitor.active_since(time.monotonic())


async def test_a_session_seen_by_poll_counts_after_it_ends() -> None:
    monitor, _, sessions = fake_monitor()
    window_start = time.monotonic()

    sessions.count = 1
    assert await monitor.poll()
    sessions.count = 0

    assert await monitor.active_since(window_start)
    assert not await monitor.active_since(time.monotonic())


async def test_active_since_checks_sessions_now() -> None:
    api = ApiActivityTracker()

    async def one_session() -> int:
        return 1

    assert await NetworkActivityMonitor(api, one_session).active_since(time.monotonic())
