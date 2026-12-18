# TouchBridge, headset side: one native library, no Java, NativeActivity + the glue.
#
# It links the OpenXR loader the same way the game host does (the Khronos AAR's arm64
# libopenxr_loader.so, staged into jniLibs by build-apk.sh) so the shipped loader and the
# linked one are the same file, and it borrows only the OpenXR headers from the game repo.
cmake_minimum_required(VERSION 3.22)
project(touchbridge C CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

# touch-bridge/headset/app/src/main/cpp -> the workspace root
set(WORKSPACE "${CMAKE_CURRENT_SOURCE_DIR}/../../../../../..")

add_library(native_app_glue STATIC
    "${ANDROID_NDK}/sources/android/native_app_glue/android_native_app_glue.c")
target_include_directories(native_app_glue PUBLIC
    "${ANDROID_NDK}/sources/android/native_app_glue")

add_library(touchbridge SHARED touch_bridge.cpp)
target_include_directories(touchbridge PRIVATE
    "${WORKSPACE}/opencnc3d/third_party/openxr/include")

# openxr_platform.h declares nothing without these: the Android loader-init struct, the
# GLES graphics binding and the swapchain image type all live behind them.
target_compile_definitions(touchbridge PRIVATE
    XR_USE_PLATFORM_ANDROID=1
    XR_USE_GRAPHICS_API_OPENGL_ES=1)

set(OPENXR_LOADER "${CMAKE_CURRENT_SOURCE_DIR}/../jniLibs/arm64-v8a/libopenxr_loader.so")
if (NOT EXISTS "${OPENXR_LOADER}")
    message(FATAL_ERROR "no OpenXR loader at ${OPENXR_LOADER}; run build-apk.sh, which stages it")
endif()

target_link_libraries(touchbridge
    native_app_glue
    android
    log
    EGL
    GLESv3
    "${OPENXR_LOADER}")

# native_app_glue is a static archive whose only external symbol is ANativeActivity_onCreate,
# the entry point Android looks up.  Nothing here calls it, so without this the member is
# never pulled in: the link succeeds, the APK builds, and the app dies on launch with
# "Unable to find native entry point".
target_link_options(touchbridge PRIVATE "-Wl,--undefined=ANativeActivity_onCreate")
