#!/bin/sh
# Start Wii mode in one go: connect the PC port to the headset, keep the headset
# tracking while it is set down, launch the headset app and run the PC receiver.
# When Wii mode ends -- Ctrl-C in this window, a closed terminal, a failed launch --
# it undoes itself so the headset can sleep again.
#
#   sh start-wii.sh [extra receiver flags, e.g. --verbose]
#
# WHY A SCRIPT.  Four separate commands have to run in the right order and two of
# them must be repeated after every USB replug or headset sleep: "adb reverse" is
# forgotten after a replug (the app then sits on the grey panel), and prox_close is
# forgotten after a sleep (the session pauses as soon as the headset is taken off).
# This runs all of them, checks each one, and stops with a plain message at the
# first step that did not work instead of leaving a half-started bridge behind.
set -e
HERE=$(cd "$(dirname "$0")" && pwd)
PKG=org.touchbridge

. "$HERE/common.sh"
wii_parse_port "$@"

# Python: the Windows launcher first ("py -3" is the interpreter that exists here),
# then the usual names.  The receiver is started with this same command.
if command -v py >/dev/null 2>&1; then PY="py -3"
elif command -v python3 >/dev/null 2>&1; then PY=python3
elif command -v python >/dev/null 2>&1; then PY=python
else
    echo "no Python 3 found (tried py -3, python3, python)" >&2
    exit 1
fi

need_headset

# 1. Refuse to start a second receiver on the same port -- before anything is changed
#    on the headset, so this exit needs no cleanup.  receiver_listening (common.sh)
#    explains why the check reads the socket table instead of connecting.
if receiver_listening "$PORT"; then
    echo "port $PORT already has a receiver: close the other touch_bridge.py first" >&2
    exit 1
fi

# 2. The lock screen also blocks VR launches, and nothing sent over adb clears it: the
#    Quest 3S sensor lock waits for the physical power button (the web sources agree,
#    and force-stopping the lock screen, key events and dismiss-keyguard all failed on
#    this headset).  Look before touching anything; a sleeping headset wakes into this
#    screen when prox_close arrives, and the wait after the launch catches that case.
top_activity() {
    "$ADB" shell "dumpsys activity activities | grep -m1 topResumedActivity" 2>/dev/null | tr -d '\r' || true
}
TOP=$(top_activity)
case "$TOP" in
    *vrlockscreen*)
        echo "the headset is showing its lock screen (sensor lock): press its power button," >&2
        echo "or put it on for a moment, then run this again" >&2
        exit 1 ;;
esac

# 2. The headset app dials 127.0.0.1:47800; this makes that port on the headset land
#    on this PC.  It does not survive a USB replug or an adb server restart.
if ! "$ADB" reverse "tcp:$PORT" "tcp:$PORT" >/dev/null; then
    echo "adb reverse failed; is the headset still connected?" >&2
    exit 1
fi
echo "reverse tcp:$PORT ok"

# 3. Keep the session and controller tracking alive while the headset is set down.
#    result=0 means the broadcast was delivered; anything else is worth a warning,
#    not a stop -- the pointer still works with the headset on.  This is the one
#    step that outlives the script: it keeps the headset awake and drains its battery
#    until the opposite broadcast, automation_disable, is sent.  So from here on
#    every way out of the script goes through cleanup, which sends it.
OUT=$("$ADB" shell am broadcast -a com.oculus.vrpowermanager.prox_close 2>&1) || true
case "$OUT" in
    *"Broadcast completed: result=0"*)
        echo "prox_close ok (turned off again when this stops, or with: sh stop-wii.sh)" ;;
    *)
        echo "warning: prox_close was not accepted: $OUT" >&2
        echo "warning: the app will pause when the headset is not worn" >&2 ;;
esac

# The receiver runs as a child of this shell instead of with exec precisely so the
# shell is still here afterwards to undo step 3.  SIGINT/SIGTERM/SIGHUP are turned
# into an exit so the EXIT trap is the one place that cleans up; it therefore covers
# Ctrl-C (Python turns it into a normal exit), a closed terminal, the receiver dying
# on its own, and a failed app launch below.  Inside the cleanup those signals are
# ignored: a second Ctrl-C must not cut the broadcast short.  The cleanup also stops
# the app and removes the reverse rule, so the next start begins from a clean headset.
cleanup() {
    trap '' INT TERM HUP
    trap - EXIT
    echo "stopping Wii mode"
    adb_undo_wii "$PORT" "$PKG" || true
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

# 4. Launch the headset app.  Force-stop first so every start is a fresh session
#    (a fresh frame loop and fresh controller tracking) instead of resuming a paused
#    one from the last sitting.
#
#    "am start" is not proof of a launch.  For a missing activity it prints
#    "Starting: Intent" AND "Error: ..." (exit code 0), and a system dialog in the
#    headset -- the shutdown prompt did this -- blocks VR app launches while the
#    command still looks successful.  So check the output for Error, then wait for
#    the app to actually be the top activity and name what is in the way if it is not.
"$ADB" shell am force-stop "$PKG" >/dev/null 2>&1 || true
OUT=$("$ADB" shell am start -n "$PKG/android.app.NativeActivity" 2>&1) || true
case "$OUT" in
    *Error*|*Exception*)
        echo "could not start the headset app: $OUT" >&2
        echo "install it first: sh headset/build-apk.sh && $ADB install -r -t headset/app/build/outputs/apk/debug/app-debug.apk" >&2
        exit 1 ;;
esac
UP=
TOP=
for _ in 1 2 3 4 5 6 7 8 9 10 11 12; do
    TOP=$(top_activity)
    case "$TOP" in
        *"$PKG/"*) UP=1; break ;;
    esac
    sleep 0.25
done
if [ -z "$UP" ]; then
    echo "the headset app did not come to the front" >&2
    echo "on top instead: ${TOP:-unknown}" >&2
    case "$TOP" in
        *vrlockscreen*)
            echo "the headset woke into its lock screen (sensor lock): press its power button," >&2
            echo "or put it on for a moment, then run this again" >&2 ;;
        *)
            echo "a dialog in the headset can block VR apps (the shutdown prompt did); dismiss it and run again" >&2 ;;
    esac
    exit 1
fi
echo "headset app started"

# The receiver stays in the foreground so its log is visible and Ctrl-C stops it.
# The app retries the connection every 0.4 s, so it finds the receiver as soon as
# the receiver is listening.  When the receiver exits, the EXIT trap above runs.
echo "Wii mode: point at the screen; right stick scrolls, R3 recentres; Ctrl-C stops"
$PY "$HERE/pc/touch_bridge.py" --mode wii "$@"
