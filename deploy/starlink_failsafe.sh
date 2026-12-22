#!/bin/sh
# Starlink power failsafe: run by smores-topside.service as ExecStopPost=,
# i.e. after the backend exits for any reason: crash, non-zero exit, failure to
# start at all (missing venv, bad config), or a normal stop/restart.
#
# It drives the Starlink MOSFET gate pin high (Starlink ON), so a broken
# backend never leaves the buoy unreachable. The one exception is while the
# whole system is shutting down (e.g. the Witty Pi halting the Pi): then the
# pin is left as the backend set it, which is OFF for a Witty Pi shutdown.
#
# Pin: $STARLINK_GPIO_PIN if set, else `starlink_gpio_pin` from
# $SMORES_DATA_DIR/config.json, else 19 (BCM numbering; physical pin 35).
#
# Needs `pinctrl` (Raspberry Pi OS Bookworm and later, package raspi-utils)
# or the older `raspi-gpio`. Both write the GPIO registers directly, so the
# level persists after this script exits. The service user needs to be in
# group `gpio`.

set -u

data_dir="${SMORES_DATA_DIR:-$HOME/SMORES_Data}"
pin="${STARLINK_GPIO_PIN:-}"
if [ -z "$pin" ]; then
    pin=$(python3 -c 'import json, sys; print(int(json.load(open(sys.argv[1])).get("starlink_gpio_pin", 19)))' \
        "$data_dir/config.json" 2>/dev/null) || pin=19
fi

if [ "$(systemctl is-system-running 2>/dev/null)" = "stopping" ]; then
    echo "System is shutting down; leaving Starlink GPIO $pin as the backend left it"
    exit 0
fi

echo "Backend stopped (result=${SERVICE_RESULT:-unknown}, ${EXIT_CODE:-?}=${EXIT_STATUS:-?});" \
    "switching Starlink ON (GPIO $pin high)"

if command -v pinctrl >/dev/null 2>&1; then
    exec pinctrl set "$pin" op dh
elif command -v raspi-gpio >/dev/null 2>&1; then
    exec raspi-gpio set "$pin" op dh
fi
echo "Neither pinctrl nor raspi-gpio is installed (sudo apt install raspi-utils);" \
    "cannot switch the Starlink on" >&2
exit 1
