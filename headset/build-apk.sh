#!/bin/sh
# Build the TouchBridge headset APK with the Gradle distribution already on this machine.
#
#   sh build-apk.sh            -> app/build/outputs/apk/debug/app-debug.apk
set -e
cd "$(dirname "$0")"
: "${ANDROID_SDK_ROOT:=$HOME/AppData/Local/Android/Sdk}"
export ANDROID_SDK_ROOT
[ -f local.properties ] || printf 'sdk.dir=%s\n' "$ANDROID_SDK_ROOT" > local.properties

# The OpenXR loader is committed under jniLibs, so a clone builds on its own.
[ -f app/src/main/jniLibs/arm64-v8a/libopenxr_loader.so ] ||
    { echo "missing app/src/main/jniLibs/arm64-v8a/libopenxr_loader.so" >&2; exit 1; }

# The HIGHEST cached distribution, by version (a directory listing sorts by hash).
GRADLE=$(ls -d "$HOME"/.gradle/wrapper/dists/gradle-*-bin/*/gradle-*/bin/gradle 2>/dev/null \
         | awk -F/ '{print $(NF-2)" "$0}' | sort -V | tail -1 | cut -d' ' -f2-)
[ -n "$GRADLE" ] || GRADLE=$(command -v gradle || true)
[ -n "$GRADLE" ] || { echo "no gradle on this machine" >&2; exit 1; }
exec "$GRADLE" --no-daemon :app:assembleDebug "$@"
