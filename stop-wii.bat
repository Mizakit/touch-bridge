@echo off
rem Stop TouchBridge Wii mode and let the headset sleep again: undo the prox_close
rem override, stop the headset app and remove the port tunnel.
rem
rem   stop-wii.bat [--port N]
rem
rem WHY.  Ctrl-C in the start-wii.bat window already does all of this (the receiver
rem undoes it itself on exit).  This is for when that window is gone, or the receiver
rem was started by hand: prox_close keeps the headset awake until automation_disable
rem is sent or the headset reboots, so the battery drains with nothing using it.
rem Exit code 0 means the headset confirmed the broadcast.
setlocal EnableExtensions EnableDelayedExpansion
set "PKG=org.touchbridge"
set "RC=1"
set "PAUSE_AT_END="
echo !CMDCMDLINE! | findstr /i /c:"/c" >nul && set "PAUSE_AT_END=1"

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

set "RC=0"
"%ADB%" shell am broadcast -a com.oculus.vrpowermanager.automation_disable > "%TEMP%\touchbridge_out.tmp" 2>&1
findstr /c:"Broadcast completed: result=0" "%TEMP%\touchbridge_out.tmp" >nul
if errorlevel 1 goto :broadcast_failed
echo automation_disable ok: the headset can sleep again
goto :after_broadcast
:broadcast_failed
set "RC=1"
echo warning: could not turn off prox_close:
type "%TEMP%\touchbridge_out.tmp"
echo warning: the headset stays awake until this works or it reboots:
echo warning: adb shell am broadcast -a com.oculus.vrpowermanager.automation_disable
:after_broadcast
del "%TEMP%\touchbridge_out.tmp" >nul 2>&1
"%ADB%" shell am force-stop %PKG% >nul 2>&1
"%ADB%" reverse --remove tcp:%PORT% >nul 2>&1

rem The broadcast is what the headset needs; the PC receiver is a separate process this
rem script cannot see on every system.  Say so when one is still listening here.
netstat -ano -p tcp | findstr /c:"127.0.0.1:%PORT% " | findstr /c:"0.0.0.0:0 " | findstr /c:"LISTENING" >nul
if errorlevel 1 goto :end
echo note: a PC receiver is still listening on port %PORT%; close it with Ctrl-C in its window

:end
if defined PAUSE_AT_END pause
exit /b %RC%
