#!/bin/sh
# Stop Wii mode and let the headset sleep again: undo the prox_close override, stop
# the headset app and remove the port tunnel.
#
#   sh stop-wii.sh [--port N]
#
# WHY.  Ctrl-C in the start-wii.sh window already does all of this.  The stop script
# is for when that window is gone (terminal closed, receiver started by hand or in
# the background): prox_close keeps the headset awake until automation_disable is
# sent or the headset reboots, so the battery drains with nothing using the pointer.
# Exit status 0 means the headset confirmed the broadcast; anything else is a failure
# the caller can test for.
set -e
HERE=$(cd "$(dirname "$0")" && pwd)
PKG=org.touchbridge

. "$HERE/common.sh"
wii_parse_port "$@"
need_headset

STATUS=0
adb_undo_wii "$PORT" "$PKG" || STATUS=1

# The broadcast is what the headset needs; the PC receiver is a separate process this
# script cannot see on every system.  Say so when one is still listening here.
if receiver_listening "$PORT"; then
    echo "note: a PC receiver is still listening on port $PORT; close it with Ctrl-C in its window" >&2
fi
exit $STATUS
