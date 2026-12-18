#!/usr/bin/env python3
"""TouchBridge, PC half: turn the headset's controller stream into PC input.

WHY TWO HALVES.  A Quest 3 Touch controller pairs with the headset, not with the PC: it
speaks the headset's radio protocol and never shows up as a Bluetooth gamepad.  So the
headset app (../headset) reads the controllers through OpenXR and streams their state,
and this script turns that stream into something the PC can use:

    pad    a virtual Xbox 360 controller, through ViGEmBus (vgamepad).  The preferred
           mode for games: every modern game sees a normal XInput pad.
    wii    Wii-style pointer.  Point the right controller at the screen and the Windows
           mouse cursor goes where it points.  The first tracked pose puts the cursor
           at the centre of the screen: point at what you want in the middle.  Right
           stick up/down turns the mouse wheel, faster the further it is pushed.  A
           or the right trigger = left click, the left trigger = right click.  Left
           stick = W A S D, left grip = Shift, Y = E, X = R, menu = Escape.  Press
           the right stick click (R3) to recentre the pointer on the direction held
           at that moment.  Turning the hand 22 degrees either side of centre sweeps
           the cursor across the whole desktop.
    keys   keyboard and mouse through SendInput, for a machine without ViGEmBus.
           Left stick WASD, right stick mouse, RT left click, LT right click,
           A space, B left Ctrl, X R, Y E, LB Q, RB F, menu Escape, L3 Shift, R3 C.
    print  print the state when it changes; for checking the link without a game.
    auto   pad if it can be created, otherwise print.

HOW TO RUN (headset on USB, developer mode on).  From the touch-bridge folder:
    start-wii.bat                          Wii mode in one step on Windows: run it from
                                           cmd, or double-click it; flags pass through
                                           as in start-wii.bat --verbose.  Same checks
                                           as start-wii.sh; the receiver turns
                                           prox_close off itself when it exits, because
                                           cmd asks "Terminate batch job (Y/N)?" after
                                           Ctrl-C before a batch file can run again
    stop-wii.bat                           the stop-wii.sh of cmd
    sh start-wii.sh                        Wii mode in one step: runs the four lines
                                           below, keeps the headset awake, checks
                                           each step and lets the headset sleep again
                                           when it ends (Ctrl-C); extra flags go to
                                           this script, e.g. sh start-wii.sh --verbose
    sh stop-wii.sh                         stop from another window: turns prox_close
                                           off, stops the app and the tunnel
    py -3 -m pip install vgamepad          once; pad mode also needs the ViGEmBus driver
    py -3 pc/touch_bridge.py --mode wii    or --mode pad; leave it running
    adb reverse tcp:47800 tcp:47800        REPEAT after a USB replug or an adb restart
    adb shell am broadcast -a com.oculus.vrpowermanager.prox_close   Wii mode, unworn
    adb shell am start -n org.touchbridge/android.app.NativeActivity
    --verbose prints every change of buttons and sticks.

USE WITHOUT WEARING THE HEADSET (Wii-style).  When the headset is taken off, Meta's
runtime pauses every VR app and stops controller tracking.  The headset's proximity
sensor can be overridden for development, which keeps the session and the tracking
alive with the headset set down:

    adb shell am broadcast -a com.oculus.vrpowermanager.prox_close

Set the headset down facing the area where you hold the controllers: its cameras track
them, and if they cannot see them the pointer holds still while the buttons still work.
Turn the override off when done -- it stops the headset from sleeping.  start-wii.sh
sends the opposite broadcast itself when it ends (Ctrl-C); from another window run
sh stop-wii.sh, or send it by hand:

    adb shell am broadcast -a com.oculus.vrpowermanager.automation_disable

Once the headset has slept, it wakes at its lock screen (the Quest 3S sensor lock) and
no adb command clears that: press the headset's power button, or put it on for a
moment, then run start-wii.sh again.

The app connects to 127.0.0.1:47800 on the headset, which "adb reverse" forwards to this
script's listener on the PC's 127.0.0.1:47800.

PROTOCOL: one ASCII line per sample, about 120 a second, from the headset:
    T lx ly lt lg lbits rx ry rt rg rbits lax lay laz rax ray raz
  sticks -10000..10000 (+y forward/up), triggers/squeeze 0..10000,
  bits 1 A, 2 B, 4 X, 8 Y, 16 menu, 32 L3, 64 R3,
  aim rays: the direction each hand points, x,y,z times 10000; all zeros = no pose.
  The shorter 11-number form without the rays is still accepted.

If the stream goes quiet for 0.75 s (headset asleep, app closed, cable unplugged) the
script sends one neutral state, so a button held when the link dropped is released and
does not stick down in the game.
"""
import argparse
import ctypes
import math
import os
import select
import signal
import socket
import subprocess
import sys
import time

BIT_A, BIT_B, BIT_X, BIT_Y, BIT_MENU, BIT_L3, BIT_R3 = 1, 2, 4, 8, 16, 32, 64
NEUTRAL = (0.0, 0.0, 0.0, 0.0, 0, 0.0, 0.0, 0.0, 0.0, 0)


def parse_line(line):
    """'T lx ly lt lg lbits rx ry rt rg rbits [lax lay laz rax ray raz]' -> (state, aim).

    state is the normalised 10-tuple the back-ends use.  aim is the right hand's
    pointing direction (x, y, z), or (0, 0, 0) when the hand was not tracked.  Returns
    None for anything that is not one of the two accepted forms.
    """
    try:
        tok = line.decode("ascii").split()
        if tok[0] != "T" or len(tok) not in (11, 17):
            return None
        v = [int(x) for x in tok[1:]]
    except (UnicodeDecodeError, ValueError, IndexError):
        return None
    # Clamp to the documented ranges before converting: a line with 99999 would become
    # +10.0, and in pad mode that overflows the 16-bit XInput stick field (32767 * 1.0
    # is the limit).  The stream comes from our own app, but the receiver should not be
    # able to push a value out of range whatever arrives.
    for i in (0, 1, 5, 6):
        v[i] = max(-10000, min(10000, v[i]))
    for i in (2, 3, 7, 8):
        v[i] = max(0, min(10000, v[i]))
    v[4] = max(0, min(127, v[4]))
    v[9] = max(0, min(127, v[9]))
    state = (v[0] / 10000.0, v[1] / 10000.0, v[2] / 10000.0, v[3] / 10000.0, v[4],
             v[5] / 10000.0, v[6] / 10000.0, v[7] / 10000.0, v[8] / 10000.0, v[9])
    if len(v) == 16:
        for i in range(10, 16):
            v[i] = max(-10000, min(10000, v[i]))
        aim = (v[13] / 10000.0, v[14] / 10000.0, v[15] / 10000.0)   # right hand (the pointer)
    else:
        aim = (0.0, 0.0, 0.0)
    return state, aim


def bits_name(mask):
    names = [n for b, n in ((BIT_A, "A"), (BIT_B, "B"), (BIT_X, "X"), (BIT_Y, "Y"),
                            (BIT_MENU, "menu"), (BIT_L3, "L3"), (BIT_R3, "R3"))
             if mask & b]
    return " ".join(names)


def deadzone(v, dz):
    """Rescale [-1,1] with a centre hole, so a resting stick reads exactly zero."""
    if abs(v) < dz:
        return 0.0
    return (v - (dz if v > 0 else -dz)) / (1.0 - dz)


class PrintBackend:
    name = "print"

    def __init__(self):
        self.prev = None

    def update(self, s, aim=(0.0, 0.0, 0.0)):
        if s == self.prev:
            return
        self.prev = s
        lx, ly, lt, lg, lb, rx, ry, rt, rg, rb = s
        print("L  stick %+.2f %+.2f  trig %.2f  grip %.2f  %-10s | "
              "R  stick %+.2f %+.2f  trig %.2f  grip %.2f  %s"
              % (lx, ly, lt, lg, bits_name(lb), rx, ry, rt, rg, bits_name(rb)), flush=True)

    def close(self):
        pass


class _XIGAMEPAD(ctypes.Structure):
    _fields_ = [("wButtons", ctypes.c_ushort), ("bLeftTrigger", ctypes.c_ubyte),
                ("bRightTrigger", ctypes.c_ubyte), ("sThumbLX", ctypes.c_short),
                ("sThumbLY", ctypes.c_short), ("sThumbRX", ctypes.c_short),
                ("sThumbRY", ctypes.c_short)]


class _XISTATE(ctypes.Structure):
    _fields_ = [("dwPacketNumber", ctypes.c_ulong), ("Gamepad", _XIGAMEPAD)]


def xinput_pads():
    """{slot: (buttons, lt, rt, lx, ly, rx, ry)} for each XInput pad; {} if unavailable."""
    try:
        dll = ctypes.WinDLL("xinput1_4.dll", use_last_error=True)
        dll.XInputGetState.argtypes = [ctypes.c_ulong, ctypes.POINTER(_XISTATE)]
        dll.XInputGetState.restype = ctypes.c_ulong
    except (OSError, AttributeError):
        return {}
    out = {}
    for i in range(4):
        st = _XISTATE()
        if dll.XInputGetState(i, ctypes.byref(st)) == 0:
            g = st.Gamepad
            out[i] = (g.wButtons, g.bLeftTrigger, g.bRightTrigger, g.sThumbLX,
                      g.sThumbLY, g.sThumbRX, g.sThumbRY)
    return out


class PadBackend:
    """A virtual Xbox 360 controller.  Needs the ViGEmBus driver (already installed on
    Windows machines that run ViGEm clients) and the vgamepad module."""
    name = "pad"

    def __init__(self, deadzone_value):
        import vgamepad
        self.dz = deadzone_value
        self.pad = vgamepad.VX360Gamepad()
        self.pad.reset()
        self.pad.update()
        # A FRESH ViGEm PAD LIES ABOUT ITS STICKS.  Until it gets a report that differs
        # from all zeros, XInput reads stale axes (-3356, -1869, -3255, -848) and an
        # all-zero update does not change that.  Measured with XInputGetState on this
        # machine: after one non-zero update, zeros read back as true zeros.
        #
        # AND ONE NUDGE IS NOT ENOUGH: while the driver is still bringing the device up
        # it drops the first reports, and about one start in three was left at the stale
        # values again (the self-test caught it).  So nudge, zero, and ask XInput where
        # that pad actually is -- the nudge value identifies our slot among any real
        # pads -- until the pad reads back at rest, or give up after two seconds.
        self.pad.left_joystick(x_value=1, y_value=1)
        self.pad.right_joystick(x_value=1, y_value=1)
        for _ in range(40):
            self.pad.left_joystick(x_value=1, y_value=1)
            self.pad.right_joystick(x_value=1, y_value=1)
            self.pad.update()
            time.sleep(0.02)
            slot = None
            for i, v in xinput_pads().items():
                if v[3:] == (1, 1, 1, 1):
                    slot = i
            self.pad.left_joystick(x_value=0, y_value=0)
            self.pad.right_joystick(x_value=0, y_value=0)
            self.pad.update()
            time.sleep(0.03)
            if slot is not None and xinput_pads().get(slot) == (0, 0, 0, 0, 0, 0, 0):
                break
        print("virtual Xbox 360 controller plugged in, resting at zero", flush=True)
        B = vgamepad.XUSB_BUTTON
        # (bit in the combined mask, XInput button)
        self.buttons = [
            (BIT_A, B.XUSB_GAMEPAD_A),
            (BIT_B, B.XUSB_GAMEPAD_B),
            (BIT_X, B.XUSB_GAMEPAD_X),
            (BIT_Y, B.XUSB_GAMEPAD_Y),
            (BIT_MENU, B.XUSB_GAMEPAD_START),
            (BIT_L3, B.XUSB_GAMEPAD_LEFT_THUMB),
            (BIT_R3, B.XUSB_GAMEPAD_RIGHT_THUMB),
        ]
        self.LB = B.XUSB_GAMEPAD_LEFT_SHOULDER
        self.RB = B.XUSB_GAMEPAD_RIGHT_SHOULDER

    def update(self, s, aim=(0.0, 0.0, 0.0)):
        lx, ly, lt, lg, lb, rx, ry, rt, rg, rb = s
        p = self.pad
        # OpenXR reports +y forward/up and XInput's Y axis is positive up, so the sign
        # carries straight across; the same is true of the two thumbsticks.
        p.left_joystick(x_value=int(deadzone(lx, self.dz) * 32767),
                        y_value=int(deadzone(ly, self.dz) * 32767))
        p.right_joystick(x_value=int(deadzone(rx, self.dz) * 32767),
                         y_value=int(deadzone(ry, self.dz) * 32767))
        p.left_trigger(value=int(max(0.0, min(1.0, lt)) * 255 + 0.5))
        p.right_trigger(value=int(max(0.0, min(1.0, rt)) * 255 + 0.5))
        # The grips are analog on the headset but the Xbox pad's bumpers are switches.
        for val, btn in ((lg, self.LB), (rg, self.RB)):
            if val >= 0.5:
                p.press_button(button=btn)
            else:
                p.release_button(button=btn)
        mask = lb | rb
        for bit, btn in self.buttons:
            if mask & bit:
                p.press_button(button=btn)
            else:
                p.release_button(button=btn)
        p.update()

    def close(self):
        self.pad.reset()
        self.pad.update()


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", ctypes.c_ushort), ("wScan", ctypes.c_ushort),
                ("dwFlags", ctypes.c_ulong), ("time", ctypes.c_ulong),
                ("dwExtraInfo", ctypes.c_void_p)]


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", ctypes.c_long), ("dy", ctypes.c_long),
                ("mouseData", ctypes.c_ulong), ("dwFlags", ctypes.c_ulong),
                ("time", ctypes.c_ulong), ("dwExtraInfo", ctypes.c_void_p)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("ki", _KEYBDINPUT), ("mi", _MOUSEINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", ctypes.c_ulong), ("u", _INPUTUNION)]


class _WinSend:
    """SendInput keys and mouse buttons; shared by the keys and wii back-ends."""
    INPUT_KEYBOARD, INPUT_MOUSE = 1, 0
    KEYEVENTF_KEYUP, KEYEVENTF_SCANCODE = 0x0002, 0x0008
    MOUSEEVENTF_MOVE = 0x0001
    MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP = 0x0002, 0x0004
    MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP = 0x0008, 0x0010
    MOUSEEVENTF_WHEEL = 0x0800

    def _init_win(self):
        if sys.platform != "win32":
            raise RuntimeError("this mode uses Windows SendInput")
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        # On 64-bit the layout must be 40 bytes (DWORD type, 4 bytes alignment, one
        # 32-byte member), the size the Windows headers give; anything else and SendInput
        # rejects every event with ERROR_INVALID_PARAMETER.
        if ctypes.sizeof(_INPUT) != (40 if sys.maxsize > 2 ** 32 else 28):
            raise RuntimeError("SendInput structure has the wrong size: %d"
                               % ctypes.sizeof(_INPUT))
        self.keys_down = set()
        self.mouse_prev = 0

    def _send(self, inp):
        self.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))

    def _key(self, vk, up):
        scan = self.user32.MapVirtualKeyW(vk, 0)
        flags = self.KEYEVENTF_SCANCODE | (self.KEYEVENTF_KEYUP if up else 0)
        ki = _KEYBDINPUT(wVk=0, wScan=scan, dwFlags=flags, time=0, dwExtraInfo=None)
        self._send(_INPUT(type=self.INPUT_KEYBOARD, u=_INPUTUNION(ki=ki)))

    def _mouse(self, flags, dx=0, dy=0, data=0):
        # mouseData carries the wheel delta for MOUSEEVENTF_WHEEL.  Masked to 32 bits
        # because the field is a DWORD: a negative delta is a two's-complement value.
        mi = _MOUSEINPUT(dx=dx, dy=dy, mouseData=data & 0xFFFFFFFF, dwFlags=flags, time=0,
                         dwExtraInfo=None)
        self._send(_INPUT(type=self.INPUT_MOUSE, u=_INPUTUNION(mi=mi)))

    def _apply_keys(self, want):
        """Hold the keys in `want` and release the rest: down/up edges against keys_down."""
        for name in want - self.keys_down:
            self._key(self.VK[name], False)
        for name in self.keys_down - want:
            self._key(self.VK[name], True)
        self.keys_down = want

    def _set_buttons(self, want):
        """Send the left/right mouse button down/up events for a wanted-button mask."""
        for down, up in ((self.MOUSEEVENTF_LEFTDOWN, self.MOUSEEVENTF_LEFTUP),
                         (self.MOUSEEVENTF_RIGHTDOWN, self.MOUSEEVENTF_RIGHTUP)):
            held = bool(want & down)
            was = bool(self.mouse_prev & down)
            if held and not was:
                self._mouse(down)
            elif was and not held:
                self._mouse(up)
        self.mouse_prev = want

    def _release(self):
        for name in list(self.keys_down):
            self._key(self.VK[name], True)
        self.keys_down = set()
        for down, up in ((self.MOUSEEVENTF_LEFTDOWN, self.MOUSEEVENTF_LEFTUP),
                         (self.MOUSEEVENTF_RIGHTDOWN, self.MOUSEEVENTF_RIGHTUP)):
            if self.mouse_prev & down:
                self._mouse(up)
        self.mouse_prev = 0


class KeysBackend(_WinSend):
    """Keyboard and mouse through SendInput.  No driver, works in a normal desktop game."""
    name = "keys"

    VK = {"W": 0x57, "S": 0x53, "A": 0x41, "D": 0x44, "SPACE": 0x20, "LCTRL": 0xA2,
          "R": 0x52, "E": 0x45, "Q": 0x51, "F": 0x46, "ESC": 0x1B, "LSHIFT": 0xA0,
          "C": 0x43}

    def __init__(self, deadzone_value):
        self._init_win()
        self.dz = deadzone_value

    def update(self, s, aim=(0.0, 0.0, 0.0)):
        lx, ly, lt, lg, lb, rx, ry, rt, rg, rb = s
        dz = self.dz
        want = set()
        if ly > dz:
            want.add("W")
        if ly < -dz:
            want.add("S")
        if lx < -dz:
            want.add("A")
        if lx > dz:
            want.add("D")
        mask = lb | rb
        for bit, name in ((BIT_A, "SPACE"), (BIT_B, "LCTRL"), (BIT_X, "R"), (BIT_Y, "E"),
                          (BIT_MENU, "ESC"), (BIT_L3, "LSHIFT"), (BIT_R3, "C")):
            if mask & bit:
                want.add(name)
        if lg >= 0.5:
            want.add("Q")
        if rg >= 0.5:
            want.add("F")
        self._apply_keys(want)

        buttons = 0
        if rt >= 0.5:
            buttons |= self.MOUSEEVENTF_LEFTDOWN
        if lt >= 0.5:
            buttons |= self.MOUSEEVENTF_RIGHTDOWN
        self._set_buttons(buttons)

        # Right stick moves the mouse, at about 1400 pixels a second at full tilt.
        dx = int(deadzone(rx, dz) * 12)
        dy = int(-deadzone(ry, dz) * 12)
        if dx or dy:
            self._mouse(self.MOUSEEVENTF_MOVE, dx, dy)

    def close(self):
        self._release()


class WiiBackend(_WinSend):
    """Wii-style pointer: point the right controller at the screen and the Windows
    cursor goes where it points.

    The "screen" is a virtual rectangle centred on the first direction the right hand
    points when its pose starts arriving -- the role the Wii's sensor bar plays.  That
    first tracked pose puts the cursor at the middle of the screen, whatever way the
    headset itself happens to face.  From there, turning the hand 22 degrees either
    side sweeps the cursor from one edge of the desktop to the other; up and down
    follows, scaled so the rectangle has the desktop's shape.  A right stick click
    (R3) re-centres the pointer on the direction held at that moment, the equivalent
    of holding the Wii remote at the middle of the TV again.  A new headset stream
    (app restarted, cable replugged) starts again from its first tracked pose.

    Buttons: A or the right trigger = left click, the left trigger = right click;
    right stick up/down = mouse wheel (pushed further scrolls faster), right stick
    click (R3) = recentre; left stick = W A S D, left grip = Shift, Y = E, X = R,
    menu = Escape.
    """
    name = "wii"
    HALF_ANGLE = math.radians(22.0)
    VK = {"W": 0x57, "A": 0x41, "S": 0x53, "D": 0x44, "LSHIFT": 0xA0,
          "E": 0x45, "R": 0x52, "ESC": 0x1B}

    def __init__(self, deadzone_value):
        self._init_win()
        self.dz = deadzone_value
        self.centred = False     # False until a tracked pose (or R3) sets the centre
        self.cyaw = 0.0
        self.cpitch = 0.0
        self.sx = None
        self.sy = None
        self.r3_was = False
        self.wheel_next = 0.0   # monotonic time when the next wheel notch may go out
        self._measure()

    def reset(self):
        """Forget the centre: the next tracked pose of the next stream becomes it.

        The stream loop calls this when the headset disconnects or goes quiet.  A
        fresh app session can hold the controller in a quite different direction from
        the last one, and the first direction it is seen pointing is where the middle
        of the screen should be -- not a centre remembered from an earlier sitting.
        """
        self.centred = False

    # The whole virtual desktop, so the pointer can reach a second monitor too.  Read
    # again on every sample: a game can switch resolution or go fullscreen while the
    # bridge is running, and a cached rectangle would then cover only part of the screen.
    SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN = 76, 77
    SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN = 78, 79

    def _measure(self):
        u = self.user32
        self.vx = u.GetSystemMetrics(self.SM_XVIRTUALSCREEN)
        self.vy = u.GetSystemMetrics(self.SM_YVIRTUALSCREEN)
        self.w = max(1, u.GetSystemMetrics(self.SM_CXVIRTUALSCREEN))
        self.h = max(1, u.GetSystemMetrics(self.SM_CYVIRTUALSCREEN))

    WHEEL_DELTA = 120       # one notch of a mouse wheel, as Windows counts it
    # Wheel notches per second: 3 at the edge of the deadzone, 12 at full tilt.  A
    # notch is about three lines, so full tilt scrolls a page quickly without being
    # a blur, and a light push moves a few lines at a time.
    WHEEL_MIN, WHEEL_MAX = 3.0, 12.0

    def _wheel(self, ry, r3_held):
        """Right stick up/down -> mouse wheel notches, faster the further it is pushed.

        RY is +1 with the stick pushed up, and Windows counts a positive wheel delta as
        scroll up (the view moves toward the top of the page) -- the same way the stick
        points.  Notches are always whole 120s, because some programs drop anything
        else, and the rate carries the stick's deflection instead.  The first notch
        goes out as soon as the stick leaves the deadzone; releasing the stick sets
        wheel_next back to zero so the next push scrolls at once instead of waiting
        out the old interval.  Releasing the stick sends nothing: the wheel has no
        "button up", each notch is a complete event.  While the right stick is being
        clicked (R3, recentre) it is pushed off centre by the click itself, so the
        wheel stays quiet and no notch leaks into the page behind the click.
        """
        if r3_held:
            self.wheel_next = 0.0
            return
        amount = deadzone(ry, self.dz)
        if amount == 0.0:
            self.wheel_next = 0.0
            return
        now = time.monotonic()
        if now < self.wheel_next:
            return
        rate = self.WHEEL_MIN + (self.WHEEL_MAX - self.WHEEL_MIN) * abs(amount)
        self.wheel_next = now + 1.0 / rate
        self._mouse(self.MOUSEEVENTF_WHEEL,
                    data=self.WHEEL_DELTA if amount > 0 else -self.WHEEL_DELTA)

    def _pointer(self, ax, ay, az, recenter):
        if ax == 0.0 and ay == 0.0 and az == 0.0:
            # No tracked pose this sample: hold the cursor where it is and make the
            # next tracked sample start fresh instead of smoothing in from far away.
            # A right stick click that ended or began while the hand was out of sight
            # must count as a new click when tracking returns, so the button edge is
            # forgotten here too.
            self.sx = None
            self.sy = None
            self.r3_was = False
            return
        yaw = math.atan2(ax, -az)
        pitch = math.asin(max(-1.0, min(1.0, ay)))
        if not self.centred or (recenter and not self.r3_was):
            # First tracked pose of this stream, or a right stick click: the direction
            # held right now becomes the middle of the screen.  The pose is several
            # samples old to the hand but it is the first one the PC can see, so this
            # is the practical "point at the middle of the TV once" of the Wii.
            # A pose straight up or down (or with no sideways part at all) says
            # nothing about which way round the hand is: atan2(0, -0) would answer
            # 180 degrees, so the vanishing axis keeps the centre it had.
            if ax * ax + az * az > 1e-4:
                self.cyaw = yaw
            if abs(ay) < 0.999:
                self.cpitch = pitch
            self.centred = True
        self.r3_was = recenter
        # Shortest way round, so walking past the centre does not flip the cursor to
        # the far edge as if the hand had turned almost a full circle.
        dyaw = math.atan2(math.sin(yaw - self.cyaw), math.cos(yaw - self.cyaw))
        dpitch = pitch - self.cpitch
        # A flat screen seen from its centre: position = tan(angle) / tan(half angle),
        # the same projection a real monitor has -- the edges move faster than the middle.
        th = math.tan(self.HALF_ANGLE)
        tv = th * self.h / self.w
        nx = 0.5 + 0.5 * math.tan(max(-1.2, min(1.2, dyaw))) / th
        ny = 0.5 - 0.5 * math.tan(max(-1.2, min(1.2, dpitch))) / tv
        nx = max(0.0, min(1.0, nx))
        ny = max(0.0, min(1.0, ny))
        # Light smoothing: aim samples at 120 Hz carry hand tremor that would otherwise
        # show as a cursor shaking by a pixel or two all the time.
        if self.sx is None:
            self.sx, self.sy = nx, ny
        else:
            self.sx += (nx - self.sx) * 0.6
            self.sy += (ny - self.sy) * 0.6
        self._measure()
        self.user32.SetCursorPos(self.vx + int(round(self.sx * (self.w - 1))),
                                 self.vy + int(round(self.sy * (self.h - 1))))

    def update(self, s, aim=(0.0, 0.0, 0.0)):
        lx, ly, lt, lg, lb, rx, ry, rt, rg, rb = s
        self._pointer(aim[0], aim[1], aim[2], bool(rb & BIT_R3))
        self._wheel(ry, bool(rb & BIT_R3))

        want = 0
        if rt >= 0.5 or (rb & BIT_A):
            want |= self.MOUSEEVENTF_LEFTDOWN
        if lt >= 0.5:
            want |= self.MOUSEEVENTF_RIGHTDOWN
        self._set_buttons(want)

        dz = self.dz
        want_keys = set()
        if ly > dz:
            want_keys.add("W")
        if ly < -dz:
            want_keys.add("S")
        if lx < -dz:
            want_keys.add("A")
        if lx > dz:
            want_keys.add("D")
        if lg >= 0.5:
            want_keys.add("LSHIFT")
        for bit, name in ((BIT_Y, "E"), (BIT_X, "R"), (BIT_MENU, "ESC")):
            if lb & bit:
                want_keys.add(name)
        self._apply_keys(want_keys)

    def close(self):
        self._release()


def make_backend(mode, deadzone_value):
    if mode == "auto":
        try:
            return PadBackend(deadzone_value)
        except Exception as e:  # vgamepad missing, or ViGEmBus not installed
            print("pad mode unavailable (%s); printing states instead" % e, flush=True)
            return PrintBackend()
    if mode == "pad":
        return PadBackend(deadzone_value)
    if mode == "keys":
        return KeysBackend(deadzone_value)
    if mode == "wii":
        return WiiBackend(deadzone_value)
    return PrintBackend()


def serve(port, backend, idle_release=0.75, verbose=False):
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    # Loopback only: the only thing meant to connect is adb reverse's half of the tunnel.
    srv.bind(("127.0.0.1", port))
    srv.listen(1)
    srv.setblocking(False)
    print("listening on 127.0.0.1:%d, %s mode" % (port, backend.name), flush=True)
    print("if the headset does not connect: adb reverse tcp:47800 tcp:%d" % port, flush=True)

    conn = None
    buf = b""
    last = time.monotonic()
    engaged = False
    # Only wii mode has a reset (forget its centre); the other back-ends keep no
    # state that outlives a stream.
    reset = getattr(backend, "reset", None)
    while True:
        if conn is None:
            try:
                conn, addr = srv.accept()
                conn.setblocking(False)
                buf = b""
                last = time.monotonic()
                print("headset connected, output %s" % (backend.name,), flush=True)
                prev_state = None
            except BlockingIOError:
                time.sleep(0.02)
                continue

        try:
            ready, _, _ = select.select([conn], [], [], 0.02)
        except (OSError, ValueError):
            ready = []
        if ready:
            try:
                chunk = conn.recv(4096)
            except BlockingIOError:
                chunk = None
            except OSError:
                chunk = b""
            if chunk == b"":
                print("headset disconnected", flush=True)
                try:
                    conn.close()
                except OSError:
                    pass
                conn = None
                if engaged:
                    backend.update(NEUTRAL)
                    engaged = False
                if reset:
                    reset()
                continue
            if chunk:
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    parsed = parse_line(line)
                    if parsed is None:
                        continue
                    state, aim = parsed
                    # Compare the buttons and sticks only: the aim jitters on every
                    # sample and comparing it turned every frame into a printed line.
                    if verbose and state != prev_state:
                        prev_state = state
                        # Every change: one live capture then shows exactly what the
                        # headset sent while a button was pressed, and when it released.
                        print("state: %s" % line.decode("ascii", "replace"), flush=True)
                    backend.update(state, aim)
                    last = time.monotonic()
                    engaged = True

        # Silence means the headset stopped publishing (asleep, app closed, cable out):
        # release everything once, rather than leaving the last held button down.
        if engaged and time.monotonic() - last > idle_release:
            backend.update(NEUTRAL)
            engaged = False
            if reset:
                reset()


def undo_wii(port):
    """Let the headset sleep again when a start-wii.bat receiver ends.

    start-wii.bat sets TOUCHBRIDGE_WII_UNDO=1 and TOUCHBRIDGE_ADB to the adb it found.
    cmd.exe asks "Terminate batch job (Y/N)?" after Ctrl-C and before the batch file's
    next line, so the undo cannot sit after the receiver call: answering Y ends the
    batch on the spot.  Doing it here, in the receiver's own exit path, means the
    prox_close override is turned off before that prompt can end anything.  It is the
    same undo as adb_undo_wii in common.sh: automation_disable, stop the app, drop the
    reverse rule.  Best effort -- the cable may already be out.
    """
    # A second Ctrl-C must not cut the undo short; start-wii.sh ignores INT during its
    # undo for the same reason.  Ignored for good: the process is on its way out.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    adb = os.environ.get("TOUCHBRIDGE_ADB") or "adb"

    def run(*args):
        try:
            return subprocess.run([adb] + list(args), capture_output=True, text=True,
                                  timeout=15)
        except (OSError, subprocess.SubprocessError):
            return None

    r = run("shell", "am", "broadcast", "-a", "com.oculus.vrpowermanager.automation_disable")
    if r is not None and "Broadcast completed: result=0" in r.stdout:
        print("automation_disable ok: the headset can sleep again", flush=True)
    else:
        why = "adb could not be run" if r is None else (r.stdout + r.stderr).strip()
        print("warning: could not turn off prox_close: %s" % why, flush=True)
        print("warning: the headset stays awake until this works or it reboots:", flush=True)
        print("warning: adb shell am broadcast -a com.oculus.vrpowermanager.automation_disable",
              flush=True)
    run("shell", "am", "force-stop", "org.touchbridge")
    run("reverse", "--remove", "tcp:%d" % port)


def main():
    ap = argparse.ArgumentParser(description="TouchBridge PC receiver")
    ap.add_argument("--mode", choices=("auto", "pad", "wii", "keys", "print"), default="auto")
    ap.add_argument("--port", type=int, default=47800)
    ap.add_argument("--deadzone", type=float, default=0.15)
    ap.add_argument("--verbose", action="store_true",
                    help="print every state change the headset sends")
    args = ap.parse_args()

    backend = None
    try:
        # make_backend inside the try: a failure there still reaches the finally below,
        # so start-wii.bat's undo runs just as it does after a normal stop.
        backend = make_backend(args.mode, args.deadzone)
        serve(args.port, backend, verbose=args.verbose)
    except KeyboardInterrupt:
        pass
    finally:
        if backend is not None:
            backend.close()
            print("stopped", flush=True)
        # start-wii.bat asks for this in its environment: undo prox_close here, in the
        # receiver's exit path, because cmd.exe's "Terminate batch job (Y/N)?" prompt
        # comes before any later line of the batch file could do it.  See undo_wii.
        if os.environ.get("TOUCHBRIDGE_WII_UNDO") == "1" and args.mode == "wii":
            undo_wii(args.port)


if __name__ == "__main__":
    main()
