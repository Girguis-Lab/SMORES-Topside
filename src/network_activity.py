"""Network activity detection for `starlink.StarlinkController`.

"Activity" means someone is using the Pi remotely, which keeps the Starlink on
past the end of its on-window:

- **API requests** to this process, counted by
  `api.middleware.create_activity_middleware` into an `ApiActivityTracker`.
  Every request counts whatever its source address: a request through
  `tailscale serve` arrives from 127.0.0.1.
- **SSH sessions**: established TCP connections to local port 22 from the
  local network or the tailnet, listed with `ss` (iproute2).
- **mosh sessions**: mosh talks UDP, so there is no connection to list.
  Instead, mosh-server writes a utmp record "<client ip> via mosh [<pid>]"
  while its client is in contact, and rewrites it to "mosh [<pid>]" about 30 s
  after the client goes quiet. `who` lists these, and only the "via mosh" ones
  count.

Both tools ship with Debian / Raspberry Pi OS. They run as `asyncio`
subprocesses, so the event loop is never blocked. If a tool is missing, as on
a development Mac, it counts as zero sessions, and a warning is logged once.
"""

import asyncio
import ipaddress
import logging
import re
import time
from collections.abc import Awaitable, Callable

logger = logging.getLogger(__name__)

SSH_PORT = 22

TAILSCALE_NETWORKS = (
    ipaddress.ip_network("100.64.0.0/10"),  # tailnet IPv4 (CGNAT range)
    ipaddress.ip_network("fd7a:115c:a1e0::/48"),  # tailnet IPv6
)

_COMMAND_TIMEOUT_SECONDS = 5.0
_SS_COMMAND = (
    "ss", "-H", "-t", "-n", "state", "established", "(", "sport", "=", f":{SSH_PORT}", ")",
)  # fmt: skip
_WHO_COMMAND = ("who",)
_MOSH_CLIENT = re.compile(r"\((\S+) via mosh \[\d+\]\)")

_missing_commands: set[str] = set()

type SessionProbe = Callable[[], Awaitable[int]]
"""Async callable returning how many remote SSH/mosh sessions are active now."""


def is_local_or_tailscale(host: str) -> bool:
    """True if `host` is a loopback, private (RFC 1918 / ULA), link-local, or
    Tailscale address. Accepts IPv4-mapped IPv6 and a `%zone` suffix."""
    try:
        address = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    if address.is_loopback or address.is_private or address.is_link_local:
        return True
    return any(address in network for network in TAILSCALE_NETWORKS)


def parse_ss_peers(output: str) -> list[str]:
    """Peer IP addresses from `ss -H -t -n state established ...` output.

    With a single `state` filter, `ss` drops the State column, so each line is
    `Recv-Q Send-Q Local:Port Peer:Port [Process]`. IPv6 addresses are
    bracketed: `[::ffff:100.64.0.1]:51514`.
    """
    peers = []
    for line in output.splitlines():
        fields = line.split()
        if len(fields) < 4:
            continue
        host = fields[3].rsplit(":", 1)[0]
        peers.append(host.removeprefix("[").removesuffix("]"))
    return peers


def parse_who_mosh_clients(output: str) -> list[str]:
    """Client addresses of mosh sessions whose client is in contact now,
    from `who` output (lines ending `(<ip> via mosh [<pid>])`)."""
    return _MOSH_CLIENT.findall(output)


async def _run_command(command: tuple[str, ...]) -> str | None:
    """Stdout of `command`, or None if it is missing, fails, or times out."""
    try:
        process = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except FileNotFoundError:
        if command[0] not in _missing_commands:
            _missing_commands.add(command[0])
            logger.warning("%r not found; its sessions cannot be detected", command[0])
        return None
    try:
        output, _ = await asyncio.wait_for(process.communicate(), _COMMAND_TIMEOUT_SECONDS)
    except TimeoutError:
        process.kill()
        await process.wait()
        logger.warning("%r timed out", command[0])
        return None
    if process.returncode != 0:
        logger.warning("%r exited %d", command[0], process.returncode)
        return None
    return output.decode(errors="replace")


async def count_remote_sessions() -> int:
    """Number of SSH connections plus connected mosh sessions from the local
    network or the tailnet. A failed tool counts as zero."""
    ss_output, who_output = await asyncio.gather(
        _run_command(_SS_COMMAND), _run_command(_WHO_COMMAND)
    )
    ssh = [peer for peer in parse_ss_peers(ss_output or "") if is_local_or_tailscale(peer)]
    mosh = [
        client
        for client in parse_who_mosh_clients(who_output or "")
        if is_local_or_tailscale(client)
    ]
    if ssh or mosh:
        logger.debug("Remote sessions: ssh from %s, mosh from %s", ssh, mosh)
    return len(ssh) + len(mosh)


class ApiActivityTracker:
    """Counts HTTP requests to this process; fed by the API's activity
    middleware. Times are `time.monotonic()` seconds."""

    def __init__(self) -> None:
        self.in_flight = 0
        self.last_request_at: float | None = None

    def request_started(self) -> None:
        self.in_flight += 1
        self.last_request_at = time.monotonic()

    def request_finished(self) -> None:
        self.in_flight -= 1


class NetworkActivityMonitor:
    """Answers "has anyone used the Pi remotely since time T?" from API
    requests and from SSH/mosh sessions seen by `poll()`."""

    def __init__(
        self, api: ApiActivityTracker, session_probe: SessionProbe = count_remote_sessions
    ) -> None:
        self._api = api
        self._probe = session_probe
        self._last_session_at: float | None = None

    async def poll(self) -> bool:
        """Check SSH/mosh sessions now and remember when any were last seen.
        Returns True if any are active."""
        if await self._probe() > 0:
            self._last_session_at = time.monotonic()
            return True
        return False

    async def active_since(self, since: float) -> bool:
        """True if an API request started at or after `since` (monotonic), one
        is in flight now, or an SSH/mosh session was seen then or is active now."""
        if self._api.in_flight > 0:
            return True
        if self._api.last_request_at is not None and self._api.last_request_at >= since:
            return True
        if await self.poll():
            return True
        return self._last_session_at is not None and self._last_session_at >= since
