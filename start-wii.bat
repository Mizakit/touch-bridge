@echo off
rem Start TouchBridge Wii mode in one go: connect the PC port to the headset, keep the
rem headset tracking while it is set down, launch the headset app and run the PC
rem receiver.  When the receiver stops, Wii mode undoes itself so the headset can sleep
rem again.
rem
rem   start-wii.bat [extra receiver flags, e.g. --verbose]
rem
rem WHY A .BAT.  The same steps and checks as start-wii.sh, for cmd.exe and for a
rem double-click in Explorer without Git Bash.  One thing differs: the undo of
rem prox_close is done by touch_bridge.py itself when the receiver exits
rem (TOUCHBRIDGE_WII_UNDO=1 below).  cmd.exe asks "Terminate batch job (Y/N)?" after
rem Ctrl-C and before a batch file can run its next line, so a cleanup placed after
rem the receiver call would be skipped whenever that prompt is answered Y.  In the
rem receiver's own exit path the undo happens before the prompt appears.
setlocal EnableExtensions EnableDelayedExpansion
set "HERE=%~dp0"
set "PKG=org.touchbridge"
set "RC=1"
set "PROX_SENT="
rem A double-click, or "cmd /c", must keep the window open at the end so the last
rem messages can be read; an interactive cmd window is left as it is.
set "PAUSE_AT_END="
echo !CMDCMDLINE! | findstr /i /c:"/c" >nul && set "PAUSE_AT_END=1"

rem --port N or --port=N: the receiver flag must drive adb reverse, the busy check,
rem the cleanup and the undo alike, as in start-wii.sh.  A bare --port keeps the
rem default here (the receiver itself reports the missing value).
set "PORT=47800"
:args
if "%~1"=="" goto :args_done
set "ARG=%~1"
if /i "%ARG%"=="--port" goto :arg_port
if /i "%ARG:~0,7%"=="--port=" set "PORT=%ARG:~7%"
shift
goto :args
:arg_port
if not "%~2"=="" set "PORT=%~2"
shift
shift
goto :args
:args_done

rem adb: from ADB=..., PATH, or the Android SDK location.
if defined ADB goto :have_adb
for %%D in (adb.exe) do if not defined ADB set "ADB=%%~$PATH:D"
if not defined ADB if exist "%ANDROID_SDK_ROOT%\platform-tools\adb.exe" set "ADB=%ANDROID_SDK_ROOT%\platform-tools\adb.exe"
if not defined ADB if exist "%ANDROID_HOME%\platform-tools\adb.exe" set "ADB=%ANDROID_HOME%\platform-tools\adb.exe"
if not defined ADB if exist "%LOCALAPPDATA%\Android\Sdk\platform-tools\adb.exe" set "ADB=%LOCALAPPDATA%\Android\Sdk\platform-tools\adb.exe"
if defined ADB goto :have_adb
echo adb not found: put platform-tools on PATH or set ADB=/path/to/adb
goto :end
:have_adb

rem Python: the Windows launcher first, then python on PATH.
set "PY="
where py >nul 2>&1 && set "PY=py -3"
if not defined PY (
    where python >nul 2>&1 && set "PY=python"
)
if defined PY goto :have_python
echo no Python 3 found ^(tried py -3, python^)
goto :end
:have_python

rem The headset must be on USB and awake for the adb commands to reach it.
"%ADB%" get-state 2>&1 | findstr /b /c:"device" >nul
if errorlevel 1 goto :no_headset
goto :headset_ok
:no_headset
echo the headset is not ready on adb %ADB%
echo connect the USB cable, wake the headset and accept the debugging prompt;
echo with several devices attached, pick one with ANDROID_SERIAL=^<serial^>
"%ADB%" devices
goto :end
:headset_ok

rem 1. Refuse to start a second receiver on the same port, before anything is changed
rem    on the headset.  The socket table is the honest check: a listening row on this
rem    port means a receiver is up, while a TIME_WAIT row does not.
netstat -ano -p tcp | findstr /c:"127.0.0.1:%PORT% " | findstr /c:"0.0.0.0:0 " | findstr /c:"LISTENING" >nul
if errorlevel 1 goto :port_free
echo port %PORT% already has a receiver: close the other touch_bridge window first
goto :end
:port_free

rem 2. The lock screen blocks VR launches and nothing sent over adb clears it: the
rem    Quest 3S sensor lock waits for the physical power button.  Look before touching
rem    anything; a sleeping headset wakes into this screen when prox_close arrives, and
rem    the wait after the launch catches that case.
call :top_activity
if not defined TOP goto :not_locked
echo !TOP! | findstr /i /c:"vrlockscreen" >nul
if errorlevel 1 goto :not_locked
echo the headset is showing its lock screen ^(sensor lock^): press its power button,
echo or put it on for a moment, then run this again
goto :end
:not_locked

rem 3. The headset app dials 127.0.0.1:47800; this makes that port on the headset land
rem    on this PC.  It does not survive a USB replug or an adb server restart.
"%ADB%" reverse tcp:%PORT% tcp:%PORT% >nul
if errorlevel 1 goto :reverse_failed
echo reverse tcp:%PORT% ok
goto :prox
:reverse_failed
echo adb reverse failed; is the headset still connected?
goto :end
:prox

rem 4. Keep the session and controller tracking alive while the headset is set down.
rem    From here on, every way out of the script must turn this off again
rem    (automation_disable); PROX_SENT makes the failure path below do it.
"%ADB%" shell am broadcast -a com.oculus.vrpowermanager.prox_close > "%TEMP%\touchbridge_out.tmp" 2>&1
set "PROX_SENT=1"
findstr /c:"Broadcast completed: result=0" "%TEMP%\touchbridge_out.tmp" >nul
if errorlevel 1 goto :prox_failed
echo prox_close ok ^(turned off again when this stops^)
goto :launch
:prox_failed
echo warning: prox_close was not accepted:
type "%TEMP%\touchbridge_out.tmp"
echo warning: the app will pause when the headset is not worn
:launch
del "%TEMP%\touchbridge_out.tmp" >nul 2>&1

rem 5. Launch the headset app.  Force-stop first so every start is a fresh session.
rem    "am start" is not proof of a launch: it also prints Error for a missing
rem    activity, and a system dialog blocks VR apps while the command looks fine.  So
rem    check the output for Error, then wait for the app to be the top activity.
"%ADB%" shell am force-stop %PKG% >nul 2>&1
"%ADB%" shell am start -n %PKG%/android.app.NativeActivity > "%TEMP%\touchbridge_out.tmp" 2>&1
findstr /i /c:"Error" /c:"Exception" "%TEMP%\touchbridge_out.tmp" >nul
if not errorlevel 1 goto :launch_error
goto :poll
:launch_error
echo could not start the headset app:
type "%TEMP%\touchbridge_out.tmp"
echo install it first: sh headset/build-apk.sh and adb install -r -t headset\app\build\outputs\apk\debug\app-debug.apk
del "%TEMP%\touchbridge_out.tmp" >nul 2>&1
goto :fail
:poll
del "%TEMP%\touchbridge_out.tmp" >nul 2>&1
set "UP="
for /L %%I in (1,1,8) do call :wait_app
if defined UP goto :started
echo the headset app did not come to the front
if defined TOP echo on top instead: !TOP!
echo !TOP! | findstr /i /c:"vrlockscreen" >nul
if errorlevel 1 goto :not_up_dialog
echo the headset woke into its lock screen ^(sensor lock^): press its power button,
echo or put it on for a moment, then run this again
goto :fail
:not_up_dialog
echo a dialog in the headset can block VR apps ^(the shutdown prompt did^); dismiss it and run again
goto :fail
:started
echo headset app started

rem 6. The receiver stays in this window so its log is visible and Ctrl-C stops it.
rem    TOUCHBRIDGE_WII_UNDO tells touch_bridge.py to undo prox_close itself when it
rem    exits (see undo_wii there); the app retries the connection every 0.4 s, so it
rem    finds the receiver as soon as the receiver is listening.
set "TOUCHBRIDGE_ADB=%ADB%"
set "TOUCHBRIDGE_WII_UNDO=1"
echo Wii mode: point at the screen; right stick scrolls, R3 recentres; Ctrl-C stops
%PY% "%HERE%pc\touch_bridge.py" --mode wii %*
set "RC=%ERRORLEVEL%"
rem The receiver undoes prox_close itself when it ends through its own code (RC 0).
rem Any other RC means it never got that far -- a bad flag makes argparse exit 2, a
rem crash or a killed process exits non-zero -- so undo here, or the headset stays
rem awake with the app running.  Same rule as the EXIT trap of start-wii.sh.
if not "%RC%"=="0" call :undo
goto :end

rem A failure after prox_close was sent: undo it, as the exit trap of start-wii.sh does.
:fail
if defined PROX_SENT call :undo
goto :end

rem undo: automation_disable, stop the app, drop the reverse rule.  Best effort.
:undo
echo stopping Wii mode
"%ADB%" shell am broadcast -a com.oculus.vrpowermanager.automation_disable > "%TEMP%\touchbridge_out.tmp" 2>&1
findstr /c:"Broadcast completed: result=0" "%TEMP%\touchbridge_out.tmp" >nul
if errorlevel 1 goto :undo_failed
echo automation_disable ok: the headset can sleep again
goto :undo_rest
:undo_failed
echo warning: could not turn off prox_close:
type "%TEMP%\touchbridge_out.tmp"
echo warning: the headset stays awake until this works or it reboots:
echo warning: adb shell am broadcast -a com.oculus.vrpowermanager.automation_disable
:undo_rest
del "%TEMP%\touchbridge_out.tmp" >nul 2>&1
"%ADB%" shell am force-stop %PKG% >nul 2>&1
"%ADB%" reverse --remove tcp:%PORT% >nul 2>&1
goto :eof

rem top_activity: the first topResumedActivity line the headset reports, in TOP.
:top_activity
set "TOP="
"%ADB%" shell "dumpsys activity activities | grep -m1 topResumedActivity" > "%TEMP%\touchbridge_top.tmp" 2>nul
set /p TOP=<"%TEMP%\touchbridge_top.tmp"
del "%TEMP%\touchbridge_top.tmp" >nul 2>&1
goto :eof

rem wait_app: one poll for the app being on top; a short sleep when it is not yet.
:wait_app
if defined UP goto :eof
call :top_activity
if not defined TOP goto :wait_app_pause
echo !TOP! | findstr /c:"%PKG%/" >nul
if not errorlevel 1 set "UP=1"
if defined UP goto :eof
:wait_app_pause
ping -n 2 -w 1000 127.0.0.1 >nul
goto :eof

:end
if defined PAUSE_AT_END pause
exit /b %RC%
