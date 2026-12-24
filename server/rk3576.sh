#!/bin/bash
# MYIR #8 only. Run as the video user, with exclusive access to the cameras.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
bin="$here/bin/rawcam-rk"
[[ -x "$bin" ]] || { echo 'Build with make rk3576 first' >&2; exit 1; }
# Serialize this wrapper across working directories for the same user.
exec 9<"$here"
flock -n 9 || { echo 'RK3576 capture already running' >&2; exit 1; }
changed=()
restore() {
    local b
    for b in "${changed[@]}"; do
        echo 1 | sudo -n tee "$b" >/dev/null || echo "Failed restoring $b" >&2
    done
}
trap restore EXIT
trap 'exit 130' INT TERM HUP
for b in /sys/devices/platform/rkcif-mipi-lvds{,1,3}/is_use_dummybuf; do
    [[ -e "$b" ]] || continue
    old=$(sudo -n cat "$b")
    case "$old" in
        0) ;;
        1) changed+=("$b"); echo 0 | sudo -n tee "$b" >/dev/null ;;
        *) echo "Unexpected value in $b" >&2; exit 1 ;;
    esac
done
# Only the child can raise its own recording threads to nice -15.
(
    sudo -n prlimit --pid "$BASHPID" --nice=35:35 || echo "Recording priority unavailable" >&2
    exec "$bin"
)
