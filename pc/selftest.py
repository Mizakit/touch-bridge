#!/usr/bin/env python3
"""Self-tests for touch_bridge.py, using fake headset streams on spare ports.

    py -3 pc/selftest.py

pad mode (port 47899): sends one pressed state and one neutral state and reads the
virtual pad back through XInput -- buttons, triggers, sticks and the zero rest state.
wheel (no server, no real input): drives WiiBackend.update with a recording _mouse and
checks right stick up/down sends whole +-120 wheel notches, the deadzone is quiet, the
rate limit holds, and releasing the stick lets the next push scroll at once.
wii mode (port 47898): sends aim rays and checks the first tracked pose puts the cursor
at the screen centre whatever direction it points, that turning the ray moves the
cursor right and left from there, that a right-stick click recentres on the direction
held, and that a new stream (new connection) centres on its first pose again.  The
user's cursor is put back where it was afterwards.
"""
import ctypes
import math
import os
import socket
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import touch_bridge  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
PAD_PORT = 47899
WII_PORT = 47898
# LX=+1, LT=0.5, LB; RY=-1, RB, A, R3
PRESSED = b"T 10000 0 5000 10000 4 0 -10000 0 10000 65\n"
NEUTRAL = b"T 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0\n"
WANT_BUTTONS = 0x1000 | 0x4000 | 0x0100 | 0x0200 | 0x0080   # A X LB RB R3


def wait_for(pred, timeout=2.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        v = pred()
        if v:
            return v
        time.sleep(0.02)
    return None


def start_server(mode, port):
    proc = subprocess.Popen([sys.executable, os.path.join(HERE, "touch_bridge.py"),
                             "--mode", mode, "--port", str(port)],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    for _ in range(10):
        line = proc.stdout.readline()
        if not line:
            break
        if "listening" in line:
            return proc
    proc.kill()
    raise RuntimeError("bridge (%s) did not start" % mode)


def stop_server(proc):
    proc.terminate()
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        proc.kill()


def line_aim(x, y, z, rbits=0):
    """A stream line with the right hand pointing along (x, y, z); left hand and sticks idle."""
    return b"T 0 0 0 0 0 0 0 0 0 %d 0 0 0 %d %d %d\n" % (
        rbits, int(round(x * 10000)), int(round(y * 10000)), int(round(z * 10000)))


def aim_at(yaw_deg, pitch_deg=0.0):
    """Unit ray pointing yaw degrees right and pitch degrees up from straight ahead."""
    y, p = math.radians(yaw_deg), math.radians(pitch_deg)
    return math.sin(y) * math.cos(p), math.sin(p), -math.cos(y) * math.cos(p)


def send_for(c, line, seconds=0.4):
    """Send a sample at about the headset's own rate: the pointer smooths across samples."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        c.sendall(line)
        time.sleep(0.01)


def test_wheel():
    """Right stick = mouse wheel, checked through WiiBackend.update with _mouse recorded."""
    b = touch_bridge.WiiBackend(0.15)
    sent = []
    b._mouse = lambda flags, dx=0, dy=0, data=0: sent.append((flags, data))
    idle = (0.0, 0.0, 0.0, 0.0, 0, 0.0, 0.0, 0.0, 0.0, 0)
    small = idle[:6] + (0.1,) + idle[7:]      # inside the 0.15 deadzone
    push_up = idle[:6] + (1.0,) + idle[7:]
    push_down = idle[:6] + (-1.0,) + idle[7:]
    notch_up = (b.MOUSEEVENTF_WHEEL, 120)
    notch_down = (b.MOUSEEVENTF_WHEEL, -120)

    b.update(small)
    if sent:
        print("FAIL wheel: a stick inside the deadzone sent %r" % (sent,))
        return False
    b.update(push_up)                          # first push: one notch up at once
    if sent != [notch_up]:
        print("FAIL wheel: stick up did not send one +120 notch: %r" % (sent,))
        return False
    b.wheel_next = time.monotonic() + 5.0      # a long interval ahead: must hold back
    b.update(push_up)
    if sent != [notch_up]:
        print("FAIL wheel: a notch went out before wheel_next: %r" % (sent,))
        return False
    b.wheel_next = 0.0                         # interval over: the next notch repeats
    b.update(push_up)
    if sent != [notch_up, notch_up]:
        print("FAIL wheel: a held stick did not repeat the notch: %r" % (sent,))
        return False
    b.update(idle)                             # release, then push down at once
    b.update(push_down)
    if sent != [notch_up, notch_up, notch_down]:
        print("FAIL wheel: stick down did not send one -120 notch: %r" % (sent,))
        return False
    # Clicking the stick to recentre pushes it off centre a little: that must not
    # scroll the page behind the click.
    b.update(idle)
    b.update(push_up[:9] + (touch_bridge.BIT_R3,))
    if sent != [notch_up, notch_up, notch_down]:
        print("FAIL wheel: right stick click also scrolled: %r" % (sent,))
        return False
    # Through the real _mouse, with only _send recorded: the wire format is what the
    # window manager sees -- mouse input, flags 0x0800, mouseData 120 / 0xFFFFFF88.
    w = touch_bridge.WiiBackend(0.15)
    wire = []
    w._send = lambda inp: wire.append((inp.type, inp.u.mi.dwFlags, inp.u.mi.mouseData))
    w.update(push_up)
    w.update(idle)
    w.update(push_down)
    if wire != [(0, 0x0800, 120), (0, 0x0800, 0xFFFFFF88)]:
        print("FAIL wheel: SendInput wire format wrong: %r" % (wire,))
        return False
    print("PASS wheel: +-120 notches, deadzone quiet, rate limited, R3 click quiet, SendInput format ok")
    return True


def test_pad():
    proc = start_server("pad", PAD_PORT)
    try:
        c = socket.create_connection(("127.0.0.1", PAD_PORT))
        c.sendall(PRESSED)
        hit = wait_for(lambda: next(((i, v) for i, v in touch_bridge.xinput_pads().items()
                                     if v[0] == WANT_BUTTONS), None))
        if not hit:
            print("FAIL pad: no XInput pad showed buttons 0x%04x; saw %r"
                  % (WANT_BUTTONS, touch_bridge.xinput_pads()))
            return False
        slot, v = hit
        if not (abs(v[1] - 127) <= 1 and abs(v[3] - 32767) <= 1 and abs(v[6] + 32767) <= 1):
            print("FAIL pad: slot %d has wrong axes: %r" % (slot, v))
            return False
        c.sendall(NEUTRAL)
        if not wait_for(lambda: touch_bridge.xinput_pads().get(slot) == (0, 0, 0, 0, 0, 0, 0)):
            print("FAIL pad: did not return to rest: %r"
                  % (touch_bridge.xinput_pads().get(slot),))
            return False
        c.close()
        print("PASS pad: buttons 0x%04x, axes and rest state read back from the virtual pad"
              % WANT_BUTTONS)
        return True
    finally:
        stop_server(proc)


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


def test_wii():
    # A live bridge on the default port sets the cursor at 120 Hz; two writers would
    # fight over it and this test would fail through no fault of its own.
    try:
        socket.create_connection(("127.0.0.1", 47800), timeout=0.2).close()
        print("SKIP wii: a bridge is live on port 47800; stop it and run again")
        return True
    except OSError:
        pass
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    # The pointer maps the whole virtual desktop, so the test measures the same
    # rectangle: 76..79 are SM_X/Y/CX/CYVIRTUALSCREEN.
    vx = user32.GetSystemMetrics(76)
    vy = user32.GetSystemMetrics(77)
    w = max(1, user32.GetSystemMetrics(78))
    h = max(1, user32.GetSystemMetrics(79))

    def pos():
        p = _POINT()
        user32.GetCursorPos(ctypes.byref(p))
        return p.x, p.y

    def centred():
        x, y = pos()
        return abs(x - (vx + w // 2)) < w * 0.05 and abs(y - (vy + h // 2)) < h * 0.05

    orig = pos()
    proc = start_server("wii", WII_PORT)
    try:
        c = socket.create_connection(("127.0.0.1", WII_PORT), timeout=2.0)
        # The FIRST tracked pose becomes the centre whatever direction it points: 30
        # degrees right and 8 up must still land the cursor in the middle.
        send_for(c, line_aim(*aim_at(30.0, 8.0)))
        if not wait_for(centred):
            print("FAIL wii: first tracked pose did not centre the cursor: %r (desktop %dx%d at %d,%d)"
                  % (pos(), w, h, vx, vy))
            return False
        send_for(c, line_aim(*aim_at(40.0, 8.0)))            # 10 degrees right of the centre
        if not wait_for(lambda: pos()[0] > vx + w * 0.6):
            print("FAIL wii: pointing 10 degrees right did not move the cursor right: %r"
                  % (pos(),))
            return False
        send_for(c, line_aim(*aim_at(20.0, 8.0)))            # 10 degrees left of the centre
        if not wait_for(lambda: pos()[0] < vx + w * 0.4):
            print("FAIL wii: pointing 10 degrees left did not move the cursor left: %r"
                  % (pos(),))
            return False
        # Right stick click while pointing 20 degrees left of the first centre: the
        # direction held at that moment becomes the new middle.
        send_for(c, line_aim(*aim_at(10.0, 8.0), rbits=touch_bridge.BIT_R3))
        if not wait_for(centred):
            print("FAIL wii: right stick click did not recentre the pointer: %r" % (pos(),))
            return False
        send_for(c, line_aim(*aim_at(20.0, 8.0)))            # 10 right of the NEW centre
        if not wait_for(lambda: pos()[0] > vx + w * 0.6):
            print("FAIL wii: after R3 the pointer did not follow pointing from the new centre: %r"
                  % (pos(),))
            return False
        # A right stick click after a gap in tracking must count as a new click: hold
        # R3 while pointing 25 degrees, lose tracking (the hand is hidden), then press
        # R3 again pointing 40 degrees the other way -- the pointer must recentre.
        send_for(c, line_aim(*aim_at(25.0, 8.0), rbits=touch_bridge.BIT_R3))
        if not wait_for(centred):
            print("FAIL wii: right stick click at 25 degrees did not recentre: %r" % (pos(),))
            return False
        send_for(c, NEUTRAL, 0.3)                              # untracked, R3 released
        send_for(c, line_aim(*aim_at(-15.0, 8.0), rbits=touch_bridge.BIT_R3))
        if not wait_for(centred):
            print("FAIL wii: R3 after a tracking gap did not recentre the pointer: %r" % (pos(),))
            return False
        # A new stream is a new sitting: its first pose centres the pointer again.
        c.close()
        time.sleep(0.3)
        c = socket.create_connection(("127.0.0.1", WII_PORT), timeout=2.0)
        send_for(c, line_aim(*aim_at(-35.0, -5.0)))
        if not wait_for(centred):
            print("FAIL wii: a new stream did not centre on its first pose: %r" % (pos(),))
            return False
        c.sendall(NEUTRAL)
        c.close()
        print("PASS wii: first pose centred, followed pointing, recentred on R3, new stream centred")
        return True
    finally:
        stop_server(proc)
        user32.SetCursorPos(orig[0], orig[1])


def main():
    ok = test_pad()
    ok = test_wheel() and ok
    ok = test_wii() and ok
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
