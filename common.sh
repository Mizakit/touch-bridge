# Shared by start-wii.sh and stop-wii.sh: find adb, read the --port flag, check the
# headset is reachable, check for a running receiver, and undo what Wii mode does to
# the headset.  Sourced, not run:
#     . "$HERE/common.sh"
#
# WHY SOURCED.  Both scripts must agree on how adb is found, how a missing headset is
# reported, how --port is read, what "stopping" does to the headset and how a running
# receiver is detected; a copy in each script would drift apart the first time one of
# them is fixed.

# adb: on PATH, or the Android SDK location, or overridable with ADB=...
if [ -z "${ADB:-}" ]; then
    if command -v adb >/dev/null 2>&1; then
        ADB=adb
    else
        for d in "${ANDROID_SDK_ROOT:-}" "${ANDROID_HOME:-}" "$HOME/AppData/Local/Android/Sdk"; do
            [ -n "$d" ] || continue
            if [ -x "$d/platform-tools/adb.exe" ]; then ADB="$d/platform-tools/adb.exe"; break; fi
            if [ -x "$d/platform-tools/adb" ]; then ADB="$d/platform-tools/adb"; break; fi
        done
    fi
fi
if [ -z "${ADB:-}" ]; then
    echo "adb not found: put platform-tools on PATH or set ADB=/path/to/adb" >&2
    exit 1
fi

# wii_parse_port ARGS...: set PORT from --port N or --port=N in the arguments, else
# 47800.  The receiver's --port flag must drive adb reverse, the busy probe and the
# cleanup alike, or they would talk about a port the receiver is not using.
wii_parse_port() {
    PORT=47800
    _prev=
    for _arg in "$@"; do
        case "$_arg" in
            --port=*) PORT=${_arg#--port=} ;;
            *) if [ "${_prev:-}" = "--port" ]; then PORT=$_arg; fi ;;
        esac
        _prev=$_arg
    done
}

# need_headset: stop with a plain message unless one headset is ready on adb.
# The headset must be on USB and awake for the adb commands to reach it.
need_headset() {
    _state=$("$ADB" get-state 2>&1) || true
    if [ "$_state" != "device" ]; then
        echo "the headset is not ready on adb ($ADB): ${_state:-no answer from adb}" >&2
        echo "connect the USB cable, wake the headset and accept the debugging prompt;" >&2
        echo "with several devices attached, pick one with ANDROID_SERIAL=<serial>" >&2
        "$ADB" devices >&2 || true
        exit 1
    fi
}

# receiver_listening PORT: true when a PC receiver is already listening on PORT.
# The socket table is the honest check.  A TCP connect probe does not work for this:
# the receiver's listen backlog (size 1) is already full while the headset app is
# connected, so a probe times out and reads as "free" -- and on Windows SO_REUSEADDR
# then lets a second receiver bind too, leaving two of them fighting over the one
# cursor.  A TIME_WAIT row left by a receiver that was just stopped is not LISTENING,
# so an immediate restart is not refused.  (netstat -ano -p tcp is the Windows one Git
# Bash ships; where it does not fit, the check simply answers no and the caller
# carries on.)
receiver_listening() {
    netstat -ano -p tcp 2>/dev/null | grep -Eq "TCP[[:space:]]+127\.0\.0\.1:$1[[:space:]]+0\.0\.0\.0:0[[:space:]]+LISTENING"
}

# adb_undo_wii PORT PKG: let the headset sleep again and leave nothing running on it.
# Runs the automation_disable broadcast -- the opposite of prox_close, which is what
# kept the headset awake -- then stops the app so its VR session ends and removes the
# reverse rule for PORT.  The force-stop and the rule removal are best effort.  The
# return status is the one that matters: 0 only when the broadcast was accepted, so
# stop-wii.sh can fail loudly when the headset was not released (the exit trap of
# start-wii.sh ignores it -- by then it has no better answer left).
adb_undo_wii() {
    _port=$1
    _pkg=$2
    _out=$("$ADB" shell am broadcast -a com.oculus.vrpowermanager.automation_disable 2>&1) || true
    _status=1
    case "$_out" in
        *"Broadcast completed: result=0"*)
            echo "automation_disable ok: the headset can sleep again"
            _status=0 ;;
        *)
            echo "warning: could not turn off prox_close: $_out" >&2
            echo "warning: the headset stays awake until this works or it reboots:" >&2
            echo "warning: adb shell am broadcast -a com.oculus.vrpowermanager.automation_disable" >&2 ;;
    esac
    "$ADB" shell am force-stop "$_pkg" >/dev/null 2>&1 || true
    "$ADB" reverse --remove "tcp:$_port" >/dev/null 2>&1 || true
    return $_status
}
