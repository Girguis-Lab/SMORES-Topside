"""Typed config schema for SMORES-Topside.

Single source of truth for `<data_dir>/config.json`'s shape, defaults, and
validation. See ARCHITECTURE.md §3 for the field table and rationale.
`config.loader` (a later step) loads/saves this file and wraps pydantic's
`ValidationError` in `constants.ConfigValidationError`.
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from constants import (
    MODBUS_MAX_UNIT_ADDRESS,
    MODBUS_MIN_UNIT_ADDRESS,
    POWER_CYCLE_OVERHEAD_SECONDS,
    STARLINK_DEFAULT_GPIO_PIN,
)

_VALID_LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
SECONDS_PER_DAY = 86_400


class Config(BaseModel):
    """Full contents of `<data_dir>/config.json`."""

    model_config = ConfigDict(extra="forbid")

    serial_port_devices: list[str] = Field(
        default_factory=list,
        description=(
            "Stable device identifiers for RS485-to-USB serial adapters, "
            "e.g. '/dev/serial/by-id/usb-FTDI_...-port0'."
        ),
    )
    sensor_mapping: dict[str, list[int]] = Field(
        default_factory=dict,
        description=(
            "Converter device path -> list of Modbus addresses present on "
            "it. Populated by the startup scan or GET /api/scan; used "
            "directly (no scan) when scan_on_startup is false."
        ),
    )
    scan_on_startup: bool = Field(
        default=True,
        description=(
            "If false, trust sensor_mapping as-is and skip the startup "
            "bus scan."
        ),
    )
    sample_interval_seconds: float = Field(
        default=600.0,
        gt=0,
        description=(
            "Interval between DB-writing polls. Samples fall on wall-clock "
            "multiples of this many seconds (UTC), e.g. 600 -> :00, :10, "
            ":20 ... past the hour (sampler.py)."
        ),
    )

    power_cycle_enabled: bool = Field(
        default=False,
        description=(
            "Duty-cycle the Pi with a Witty Pi: sample once after each wake, "
            "then shut down and wake at the next sample_interval_seconds "
            "tick (power_cycle.py). Off: sample in a loop and stay powered."
        ),
    )
    power_cycle_min_awake_seconds: float = Field(
        default=180.0,
        gt=0,
        description=(
            "Least time the process stays up after starting before it "
            "schedules the shutdown: the window for Tailscale, the API and "
            "creating the PAUSE file."
        ),
    )
    power_cycle_keyboard_guard: bool = Field(
        default=True,
        description=(
            "Never schedule a shutdown while a USB keyboard is plugged in "
            "(recovery from a shutdown/boot loop)."
        ),
    )
    wittypi_dir: str = Field(
        default="/home/pi/wittypi",
        description="Folder holding the Witty Pi software's utilities.sh.",
    )

    starlink_enable_power_cycling: bool = Field(
        default=False,
        description=(
            "Switch the Starlink off and on in a repeating cycle of "
            "starlink_minimum_on_duration then starlink_off_duration seconds, "
            "counted from local midnight (starlink.py). The cycle restarts at "
            "midnight, so a cycle length that does not divide 24 h makes the "
            "last cycle of the day shorter. Off: the Starlink stays on."
        ),
    )
    starlink_minimum_on_duration: float = Field(
        default=300.0,
        gt=0,
        description=(
            "Seconds the Starlink is on at the start of each cycle, and after "
            "the process starts. Extended 5 min at a time while API requests, "
            "SSH or mosh sessions are seen."
        ),
    )
    starlink_off_duration: float = Field(
        default=900.0,
        gt=0,
        description="Seconds the Starlink is off in each cycle.",
    )
    starlink_gpio_pin: int = Field(
        default=STARLINK_DEFAULT_GPIO_PIN,
        ge=0,
        le=27,
        description=(
            "BCM GPIO driving the Starlink power MOSFET gate; high = on. "
            "19 is physical pin 35. Must not be the Witty Pi's HALT_PIN."
        ),
    )

    modbus_baudrate: int = Field(
        default=19200,
        gt=0,
        description="Serial baud rate; matches RDO Blue factory default.",
    )
    modbus_parity: Literal["N", "E", "O"] = Field(
        default="E",
        description="Serial parity; E matches RDO Blue factory default.",
    )
    modbus_stopbits: int = Field(
        default=1,
        ge=1,
        le=2,
        description="Serial stop bits; 1 matches RDO Blue factory default.",
    )
    modbus_bytesize: Literal[5, 6, 7, 8] = Field(
        default=8,
        description="Serial byte size; 8 matches RDO Blue factory default.",
    )

    modbus_request_timeout_seconds: float = Field(
        default=1.0,
        gt=0,
        description=(
            "Per-Modbus-request (single register read) timeout — the "
            "'serial timeout'."
        ),
    )
    sensor_read_timeout_seconds: float = Field(
        default=3.0,
        gt=0,
        description=(
            "Timeout for one sensor's full multi-register read "
            "(read_all()) — the 'sensor timeout'."
        ),
    )
    scan_probe_timeout_seconds: float = Field(
        default=1.0,
        gt=0,
        description=(
            "Timeout probing the Modbus address space of one "
            "RS485-to-USB serial converter."
        ),
    )
    scan_min_address: int = Field(
        default=MODBUS_MIN_UNIT_ADDRESS,
        ge=MODBUS_MIN_UNIT_ADDRESS,
        le=MODBUS_MAX_UNIT_ADDRESS,
        description="Lowest Modbus address a bus scan probes (inclusive).",
    )
    scan_max_address: int = Field(
        default=MODBUS_MAX_UNIT_ADDRESS,
        ge=MODBUS_MIN_UNIT_ADDRESS,
        le=MODBUS_MAX_UNIT_ADDRESS,
        description=(
            "Highest Modbus address a bus scan probes (inclusive). Defaults "
            "to the whole legal RTU address space; narrow it to the highest "
            "address actually installed to cut scan time, since every absent "
            "address costs a full scan_probe_timeout_seconds."
        ),
    )

    api_host: str = Field(default="0.0.0.0", description="aiohttp bind address.")
    api_port: int = Field(
        default=8080, ge=1, le=65535, description="aiohttp bind port."
    )
    api_request_timeout_seconds: float = Field(
        default=10.0,
        gt=0,
        description="Default per-request timeout for most endpoints (504 on expiry).",
    )
    poll_timeout_seconds: float = Field(
        default=8.0,
        gt=0,
        description="Timeout specific to GET /api/sensors/current.",
    )
    api_max_concurrent_clients: int = Field(
        default=5,
        ge=1,
        description="asyncio.Semaphore size in api/middleware.py.",
    )

    min_free_disk_space_mb: int = Field(
        default=500,
        ge=0,
        description=(
            "Free space floor in MB; below this, retention starts "
            "deleting oldest rows."
        ),
    )
    disk_check_interval_seconds: float = Field(
        default=300.0,
        gt=0,
        description="How often db/retention.py checks free space.",
    )
    retention_delete_batch_size: int = Field(
        default=50,
        ge=1,
        description="Rows deleted per batch until free space recovers.",
    )

    log_level: str = Field(
        default="INFO",
        description="Passed to logging.basicConfig. One of: " + f"{sorted(_VALID_LOG_LEVELS)}",
    )

    @model_validator(mode="after")
    def _validate_scan_range(self) -> "Config":
        if self.scan_min_address > self.scan_max_address:
            raise ValueError(
                f"scan_min_address ({self.scan_min_address}) must be <= "
                f"scan_max_address ({self.scan_max_address})"
            )
        return self

    @model_validator(mode="after")
    def _validate_power_cycle(self) -> "Config":
        if not self.power_cycle_enabled:
            return self
        if self.sample_interval_seconds % 60 != 0:
            raise ValueError(
                "sample_interval_seconds must be a multiple of 60 when power_cycle_enabled"
            )
        minimum = self.power_cycle_min_awake_seconds + POWER_CYCLE_OVERHEAD_SECONDS
        if self.sample_interval_seconds < minimum:
            raise ValueError(
                f"sample_interval_seconds ({self.sample_interval_seconds}) must be at least "
                f"power_cycle_min_awake_seconds + {POWER_CYCLE_OVERHEAD_SECONDS} = {minimum}"
            )
        return self

    @model_validator(mode="after")
    def _validate_starlink_cycle(self) -> "Config":
        if not self.starlink_enable_power_cycling:
            return self
        cycle = self.starlink_minimum_on_duration + self.starlink_off_duration
        if cycle > SECONDS_PER_DAY:
            raise ValueError(
                f"starlink_minimum_on_duration + starlink_off_duration ({cycle:g}) must be "
                f"at most one day ({SECONDS_PER_DAY} s): the cycle restarts at midnight"
            )
        return self

    @field_validator("log_level")
    @classmethod
    def _validate_log_level(cls, v: str) -> str:
        upper = v.upper()
        if upper not in _VALID_LOG_LEVELS:
            raise ValueError(
                f"log_level must be one of {sorted(_VALID_LOG_LEVELS)}, got {v!r}"
            )
        return upper
