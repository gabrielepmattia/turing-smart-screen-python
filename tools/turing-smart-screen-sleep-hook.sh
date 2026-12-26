#!/bin/bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# systemd system-sleep hook for the Turing Smart Screen monitor.
#
# Turns the screen OFF cleanly before the machine suspends and brings the
# monitor back UP at resume. Without this, on Linux the running process keeps a
# now-dead serial handle open across suspend: at resume the rev C data port has
# re-enumerated (it disappears for several seconds) and the next blocking serial
# write hangs forever, leaving the display frozen until a manual restart. Worse,
# a write that hits the screen at the wrong moment can wedge its internal SoC
# into a hard hang where the data port is enumerated but never drains writes;
# the only recovery is a USB-level reset (verified) or unplugging the cable.
#
# Strategy:
#   pre  -> stop the user service so it calls ScreenOff while the device is
#           still healthy (no stale writes survive into the suspend window).
#   post -> USB-reset the screen (recovers any hung SoC; harmless on a healthy
#           one) and start the service, which then re-runs the proven startup
#           path (auto-detect -> wake via /dev/ttyACM1 -> redraw).
#
# Install (as root):
#   sudo install -m 0755 tools/turing-smart-screen-sleep-hook.sh \
#       /usr/lib/systemd/system-sleep/turing-smart-screen
#
# systemd calls this with: $1 = pre|post, $2 = suspend|hibernate|hybrid-sleep|...

# User running the turing-smart-screen.service user unit. Change if needed.
SERVICE_USER="gpm"
SERVICE_UNIT="turing-smart-screen.service"

# USB id of the Turing rev C data interface (the screen's internal SoC).
SCREEN_VID="1d6b"
SCREEN_PID="0106"

USER_UID="$(id -u "$SERVICE_USER" 2>/dev/null)"
[ -z "$USER_UID" ] && exit 0

# Run systemctl --user against the target user's manager (we are root here).
sc() {
    runuser -u "$SERVICE_USER" -- \
        env "XDG_RUNTIME_DIR=/run/user/$USER_UID" \
        systemctl --user "$@"
}

# Issue a USBDEVFS_RESET to the screen if it is currently enumerated. This
# un-wedges a hung SoC; on a healthy device it just forces a clean
# re-enumeration. No-op (exit 0) if the device or python3 is absent.
reset_screen_usb() {
    command -v python3 >/dev/null 2>&1 || return 0
    python3 - "$SCREEN_VID" "$SCREEN_PID" <<'PY'
import fcntl, os, sys, glob
vid, pid = sys.argv[1], sys.argv[2]
USBDEVFS_RESET = (ord('U') << 8) | 20
for d in glob.glob('/sys/bus/usb/devices/*'):
    try:
        if open(d + '/idVendor').read().strip() != vid:
            continue
        if open(d + '/idProduct').read().strip() != pid:
            continue
        b = int(open(d + '/busnum').read())
        n = int(open(d + '/devnum').read())
    except OSError:
        continue
    node = '/dev/bus/usb/%03d/%03d' % (b, n)
    try:
        fd = os.open(node, os.O_WRONLY)
        try:
            fcntl.ioctl(fd, USBDEVFS_RESET, 0)
        finally:
            os.close(fd)
    except OSError:
        pass
PY
}

# Set before sleep when the service was already stopped (screen turned off on
# purpose, e.g. from the desktop menu): at resume it is left off. /run is a
# tmpfs, so a flag left behind by a sleep that never resumed dies with the boot.
WAS_OFF="/run/turing-smart-screen.was-off"

# Pending wake-up after the suspend half of suspend-then-hibernate (see post).
WAKE_UNIT="turing-smart-screen-wake"

# Recover a possibly-hung screen, then start fresh. Type=simple unit: start
# returns as soon as the process is forked; the program itself waits for the
# display to re-enumerate.
wake_screen() {
    reset_screen_usb
    sleep 1
    sc start "$SERVICE_UNIT"
}

case "$1" in
    wake)
        wake_screen
        ;;
    pre)
        # A wake-up still pending means the screen was on before the suspend:
        # cancel it, and remember to turn the screen on at the next resume.
        if systemctl is-active --quiet "$WAKE_UNIT.timer" ||
            [ "$(systemctl show -p ActiveState --value "$WAKE_UNIT.service" 2>/dev/null)" = activating ]; then
            systemctl stop "$WAKE_UNIT.timer" "$WAKE_UNIT.service" 2>/dev/null
            rm -f "$WAS_OFF"
            sc stop "$SERVICE_UNIT"
            exit 0
        fi
        # Block suspend until the screen has been turned off cleanly.
        # "activating" counts as on: between two attempts of Restart=always
        # (the rev C port re-enumerating) the unit is meant to be running.
        case "$(sc show -p ActiveState --value "$SERVICE_UNIT" 2>/dev/null)" in
            inactive|failed)
                touch "$WAS_OFF"
                ;;
            *)
                rm -f "$WAS_OFF"
                sc stop "$SERVICE_UNIT"
                ;;
        esac
        ;;
    post)
        if [ -e "$WAS_OFF" ]; then
            rm -f "$WAS_OFF"
            exit 0
        fi
        # suspend-then-hibernate: when the RTC ends the suspend, "post" is
        # followed at once by the "pre" of the hibernation. Waking the screen
        # here makes it re-enumerate ~10 s later, while the kernel preallocates
        # the hibernation image, and kernels 7.2+ deadlock on a USB device
        # added in that window (session lost on 2026-12-25 and 2026-12-26,
        # https://github.com/CachyOS/linux-cachyos/issues/1253). So wait 5 s:
        # if it was the user who woke the machine, the screen comes back.
        if [ "$2" = suspend-then-hibernate ] &&
            systemd-run --quiet --collect --unit="$WAKE_UNIT" --on-active=5 \
                --timer-property=AccuracySec=1s --service-type=oneshot "$(realpath "$0")" wake; then
            exit 0
        fi
        wake_screen
        ;;
esac

exit 0
