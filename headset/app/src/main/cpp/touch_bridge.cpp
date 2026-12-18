// TouchBridge, headset half: read the Touch controllers and stream them to the PC.
//
// WHY A BRIDGE AND NOT A PAIRING UTILITY.  A Quest 3 Touch controller cannot pair with
// a PC.  It pairs with the headset over the headset's own radio link and speaks the
// headset's protocol; a PC Bluetooth stack never sees it as a HID gamepad.  The only
// device that can read the controllers is the headset, so "driving them on the PC" has
// to be two programs: this OpenXR app reads the controllers through the OpenXR action
// system and streams their state over TCP, and pc/touch_bridge.py turns that stream
// into a virtual Xbox 360 controller through ViGEmBus.
//
// TRANSPORT.  The app connects to 127.0.0.1:47800.  With the headset on USB,
//     adb reverse tcp:47800 tcp:47800
// makes that loopback port on the headset land on the PC's own 47800, so there is no
// IP address to type and no Wi-Fi dependency.  On the PC, touch-bridge/start-wii.sh
// runs that, the prox_close broadcast, the PC receiver and this app's launch in one go;
// touch-bridge/stop-wii.sh, or Ctrl-C in the start window, sends automation_disable
// when Wii mode stops so the headset can sleep again.
//
// PROTOCOL.  One ASCII line per sample, about 120 a second:
//     T lx ly lt lg lbits rx ry rt rg rbits lax lay laz rax ray raz\n
//   sticks             -10000..10000, +y is forward/up (OpenXR's own sign)
//   trigger, squeeze   0..10000
//   bits               1 A, 2 B, 4 X, 8 Y, 16 menu, 32 L3, 64 R3
//   aim rays           the direction each hand points, x,y,z times 10000 in the
//                      session's reference space; all zeros = no pose tracked
// ASCII because "adb logcat" then shows the link live if needed, and the two sides
// never have to agree on a struct layout.
//
// WHY THE RAYS ARE HERE.  A Wii-style pointer needs the direction the controller
// points, not only its buttons.  The aim pose is the runtime's own "where this
// controller is pointing" ray, so the PC can turn it into a cursor position without
// the headset doing any screen maths.  The rays ride in the same line as the buttons
// so a click and the direction it was made at are the same sample.
//
// WHAT THE HEADSET SHOWS.  Nothing but a flat panel: dark grey while no PC is
// listening, dark green while the link is up.  A session must submit a layer to keep
// receiving frames -- with no layer the runtime takes the headset back to its own
// boundary -- and the colour is the only status display this app needs.

#include <android_native_app_glue.h>
#include <android/log.h>
#include <EGL/egl.h>
#include <GLES3/gl3.h>

#include <openxr/openxr.h>
#include <openxr/openxr_platform.h>

#include <arpa/inet.h>
#include <netinet/in.h>
#include <sys/socket.h>
#include <unistd.h>

#include <atomic>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <mutex>
#include <thread>

#define LOG_TAG "touchbridge"
#define LOGI(...) __android_log_print(ANDROID_LOG_INFO, LOG_TAG, __VA_ARGS__)
#define LOGE(...) __android_log_print(ANDROID_LOG_ERROR, LOG_TAG, __VA_ARGS__)

#define BRIDGE_PORT 47800

// Button bits, the same numbers the PC script decodes.
enum { BIT_A = 1, BIT_B = 2, BIT_X = 4, BIT_Y = 8, BIT_MENU = 16, BIT_L3 = 32, BIT_R3 = 64 };

struct App {
    android_app* android;
    XrInstance instance;
    XrSystemId system;
    XrSession session;
    XrSpace space;
    XrSessionState state;
    bool sessionRunning;
    bool quit;

    EGLDisplay eglDisplay;
    EGLConfig eglConfig;
    EGLContext eglContext;
    EGLSurface eglSurface;

    XrActionSet actionSet;
    XrPath hands[2];
    XrAction triggerAction;
    XrAction squeezeAction;
    XrAction stickAction;
    XrAction clickA;
    XrAction clickB;
    XrAction clickX;
    XrAction clickY;
    XrAction clickMenu;
    XrAction clickStick;
    XrAction aimAction;             // pose: the ray each hand points along
    XrSpace handSpace[2];           // one action space per hand, for the aim pose

    XrSwapchain swapchain;
    uint32_t swWidth, swHeight;
    XrSwapchainImageOpenGLESKHR swImages[8];
    uint32_t swImageCount;
    GLuint fbo;
};

// ---------------------------------------------------------------------------------------
// The link to the PC
//
// The XR frame loop is the producer and a plain thread is the sender, because a TCP
// write must never sit inside xrBeginFrame/xrEndFrame: when the PC is not listening the
// connect can block for seconds, and a stalled frame is a stalled headset.  The frame
// loop publishes the newest line under a mutex and the thread sends whatever is newest
// every 8 ms -- a sample the PC missed is simply replaced by the next one, which is
// what a gamepad state wants.
// ---------------------------------------------------------------------------------------
static std::mutex g_mtx;
static char g_line[200] = "T 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0\n";
static std::atomic<int> g_connected(0);

static int to_signed(float v)
{
    if (v > 1.0f) v = 1.0f;
    if (v < -1.0f) v = -1.0f;
    return (int)lroundf(v * 10000.0f);
}

static int to_unit(float v)
{
    if (v > 1.0f) v = 1.0f;
    if (v < 0.0f) v = 0.0f;
    return (int)lroundf(v * 10000.0f);
}

static void publish(float lx, float ly, float lt, float lg, int lbits,
                    float rx, float ry, float rt, float rg, int rbits,
                    float laX, float laY, float laZ, float raX, float raY, float raZ)
{
    char line[200];
    // SIXTEEN numbers after the T, no more: an extra %d reads a garbage register, the
    // line grows to 18 tokens and the PC's parser drops every sample.
    snprintf(line, sizeof line,
             "T %d %d %d %d %d %d %d %d %d %d %d %d %d %d %d %d\n",
             to_signed(lx), to_signed(ly), to_unit(lt), to_unit(lg), lbits,
             to_signed(rx), to_signed(ry), to_unit(rt), to_unit(rg), rbits,
             to_signed(laX), to_signed(laY), to_signed(laZ),
             to_signed(raX), to_signed(raY), to_signed(raZ));
    std::lock_guard<std::mutex> lock(g_mtx);
    // Only the string is defined; copying the whole buffer copied uninitialised stack
    // into the shared line.
    const size_t n = strlen(line) + 1;
    if (n <= sizeof g_line) memcpy(g_line, line, n);
}

// No buttons, no sticks, no tracked rays: what is sent when no frame is rendered.
static void publish_neutral(void)
{
    publish(0.0f, 0.0f, 0.0f, 0.0f, 0, 0.0f, 0.0f, 0.0f, 0.0f, 0,
            0.0f, 0.0f, 0.0f, 0.0f, 0.0f, 0.0f);
}

static void net_thread(void)
{
    // Every send carries MSG_NOSIGNAL, so a closed PC socket cannot kill the app with SIGPIPE.
    for (;;) {
        const int fd = socket(AF_INET, SOCK_STREAM, 0);
        if (fd < 0) { usleep(500000); continue; }
        sockaddr_in sa;
        memset(&sa, 0, sizeof sa);
        sa.sin_family = AF_INET;
        sa.sin_port = htons(BRIDGE_PORT);
        inet_pton(AF_INET, "127.0.0.1", &sa.sin_addr);
        if (connect(fd, (sockaddr*)&sa, sizeof sa) == 0) {
            g_connected = 1;
            LOGI("PC connected on 127.0.0.1:%d", BRIDGE_PORT);
            char buf[200];
            bool ok = true;
            while (ok) {
                usleep(8000);
                {
                    std::lock_guard<std::mutex> lock(g_mtx);
                    memcpy(buf, g_line, sizeof buf);
                }
                const size_t n = strlen(buf);
                size_t sent = 0;
                while (sent < n) {
                    const ssize_t w = send(fd, buf + sent, n - sent, MSG_NOSIGNAL);
                    if (w <= 0) { ok = false; break; }
                    sent += (size_t)w;
                }
            }
            g_connected = 0;
            LOGI("PC connection closed");
        }
        close(fd);
        // Poll slowly while nobody is listening: a reconnect loop at full speed would
        // keep a core warm for the whole session.
        usleep(400000);
    }
}

// ---------------------------------------------------------------------------------------
// OpenXR bring-up (the same shape as the game's host: loader init, GLES extension,
// Android create-instance extension, session on EGL, action set attached)
// ---------------------------------------------------------------------------------------
static bool instance_extensions(XrExtensionProperties** out, uint32_t* count)
{
    uint32_t cap = 64;
    for (int attempt = 0; attempt < 8; attempt++) {
        XrExtensionProperties* props =
            (XrExtensionProperties*)calloc(cap, sizeof(XrExtensionProperties));
        if (!props) return false;
        for (uint32_t i = 0; i < cap; i++) props[i].type = XR_TYPE_EXTENSION_PROPERTIES;
        uint32_t got = 0;
        const XrResult r = xrEnumerateInstanceExtensionProperties(NULL, cap, &got, props);
        if (XR_SUCCEEDED(r)) { *out = props; *count = got; return true; }
        free(props);
        if (r != XR_ERROR_SIZE_INSUFFICIENT) return false;
        cap = got;
    }
    return false;
}

static bool xr_instance(App* a)
{
    PFN_xrInitializeLoaderKHR initLoader = NULL;
    xrGetInstanceProcAddr(XR_NULL_HANDLE, "xrInitializeLoaderKHR",
                          (PFN_xrVoidFunction*)&initLoader);
    if (initLoader) {
        XrLoaderInitInfoAndroidKHR li = { XR_TYPE_LOADER_INIT_INFO_ANDROID_KHR };
        li.applicationVM = a->android->activity->vm;
        li.applicationContext = a->android->activity->clazz;
        const XrResult r = initLoader((const XrLoaderInitInfoBaseHeaderKHR*)&li);
        if (XR_FAILED(r)) { LOGE("xrInitializeLoaderKHR: %d", (int)r); return false; }
    }

    XrExtensionProperties* props = NULL;
    uint32_t n = 0;
    if (!instance_extensions(&props, &n)) { LOGE("cannot enumerate extensions"); return false; }
    bool haveGL = false, haveAndroid = false;
    for (uint32_t i = 0; i < n; i++) {
        if (!strcmp(props[i].extensionName, XR_KHR_OPENGL_ES_ENABLE_EXTENSION_NAME)) haveGL = true;
        if (!strcmp(props[i].extensionName, XR_KHR_ANDROID_CREATE_INSTANCE_EXTENSION_NAME)) haveAndroid = true;
    }
    free(props);
    if (!haveGL || !haveAndroid) {
        LOGE("runtime lacks the GLES or Android-create extension");
        return false;
    }

    const char* exts[] = { XR_KHR_OPENGL_ES_ENABLE_EXTENSION_NAME,
                           XR_KHR_ANDROID_CREATE_INSTANCE_EXTENSION_NAME };
    XrInstanceCreateInfoAndroidKHR aci = { XR_TYPE_INSTANCE_CREATE_INFO_ANDROID_KHR };
    aci.applicationVM = a->android->activity->vm;
    aci.applicationActivity = a->android->activity->clazz;

    XrInstanceCreateInfo ci = { XR_TYPE_INSTANCE_CREATE_INFO };
    ci.next = &aci;
    ci.enabledExtensionCount = 2;
    ci.enabledExtensionNames = exts;
    ci.applicationInfo.apiVersion = XR_CURRENT_API_VERSION;
    strcpy(ci.applicationInfo.applicationName, "TouchBridge");
    XrResult r = xrCreateInstance(&ci, &a->instance);
    if (XR_FAILED(r)) { LOGE("xrCreateInstance: %d", (int)r); return false; }

    XrSystemGetInfo si = { XR_TYPE_SYSTEM_GET_INFO };
    si.formFactor = XR_FORM_FACTOR_HEAD_MOUNTED_DISPLAY;
    r = xrGetSystem(a->instance, &si, &a->system);
    if (XR_FAILED(r)) { LOGE("xrGetSystem: %d", (int)r); return false; }

    PFN_xrGetOpenGLESGraphicsRequirementsKHR req = NULL;
    xrGetInstanceProcAddr(a->instance, "xrGetOpenGLESGraphicsRequirementsKHR",
                          (PFN_xrVoidFunction*)&req);
    XrGraphicsRequirementsOpenGLESKHR gr = { XR_TYPE_GRAPHICS_REQUIREMENTS_OPENGL_ES_KHR };
    if (req) {
        r = req(a->instance, a->system, &gr);
        if (XR_FAILED(r)) { LOGE("graphics requirements: %d", (int)r); return false; }
    }
    LOGI("OpenXR instance ready");
    return true;
}

static bool egl_up(App* a)
{
    a->eglDisplay = eglGetDisplay(EGL_DEFAULT_DISPLAY);
    if (a->eglDisplay == EGL_NO_DISPLAY) { LOGE("no EGL display"); return false; }
    if (!eglInitialize(a->eglDisplay, NULL, NULL)) { LOGE("eglInitialize failed"); return false; }
    EGLint cfgAttribs[] = { EGL_SURFACE_TYPE, EGL_PBUFFER_BIT,
                            EGL_RENDERABLE_TYPE, EGL_OPENGL_ES3_BIT,
                            EGL_RED_SIZE, 8, EGL_GREEN_SIZE, 8, EGL_BLUE_SIZE, 8,
                            EGL_ALPHA_SIZE, 8, EGL_DEPTH_SIZE, 24, EGL_NONE };
    EGLint nCfg = 0;
    if (!eglChooseConfig(a->eglDisplay, cfgAttribs, &a->eglConfig, 1, &nCfg) || nCfg < 1) {
        LOGE("no EGL config"); return false;
    }
    if (!eglBindAPI(EGL_OPENGL_ES_API)) { LOGE("eglBindAPI failed"); return false; }
    EGLint ctxAttribs[] = { EGL_CONTEXT_CLIENT_VERSION, 3, EGL_NONE };
    a->eglContext = eglCreateContext(a->eglDisplay, a->eglConfig, EGL_NO_CONTEXT, ctxAttribs);
    if (a->eglContext == EGL_NO_CONTEXT) { LOGE("no EGL context"); return false; }
    // The runtime owns the scanout surface; this pbuffer is only where GL is current.
    EGLint pb[] = { EGL_WIDTH, 16, EGL_HEIGHT, 16, EGL_NONE };
    a->eglSurface = eglCreatePbufferSurface(a->eglDisplay, a->eglConfig, pb);
    if (a->eglSurface == EGL_NO_SURFACE) { LOGE("no pbuffer"); return false; }
    if (!eglMakeCurrent(a->eglDisplay, a->eglSurface, a->eglSurface, a->eglContext)) {
        LOGE("eglMakeCurrent failed"); return false;
    }
    return true;
}

static XrAction make_action(App* a, XrActionType type, const char* name,
                            XrPath* subs, uint32_t nsubs)
{
    XrActionCreateInfo aci = { XR_TYPE_ACTION_CREATE_INFO };
    strcpy(aci.actionName, name);
    strcpy(aci.localizedActionName, name);
    aci.actionType = type;
    aci.countSubactionPaths = nsubs;
    aci.subactionPaths = subs;
    XrAction act = XR_NULL_HANDLE;
    const XrResult r = xrCreateAction(a->actionSet, &aci, &act);
    if (XR_FAILED(r)) LOGE("action %s: %d", name, (int)r);
    return act;
}

static bool xr_session(App* a)
{
    XrGraphicsBindingOpenGLESAndroidKHR gb = { XR_TYPE_GRAPHICS_BINDING_OPENGL_ES_ANDROID_KHR };
    gb.display = a->eglDisplay;
    gb.config = a->eglConfig;
    gb.context = a->eglContext;
    XrSessionCreateInfo si = { XR_TYPE_SESSION_CREATE_INFO };
    si.next = &gb;
    si.systemId = a->system;
    XrResult r = xrCreateSession(a->instance, &si, &a->session);
    if (XR_FAILED(r)) { LOGE("xrCreateSession: %d", (int)r); return false; }

    // LOCAL is enough here: the status panel follows the session origin, and the hand
    // aim poses are read in this same space.  Where the pointer centre sits is the PC's
    // business now -- it centres on the first pose it sees the hand make.
    XrReferenceSpaceCreateInfo rs = { XR_TYPE_REFERENCE_SPACE_CREATE_INFO };
    rs.referenceSpaceType = XR_REFERENCE_SPACE_TYPE_LOCAL;
    rs.poseInReferenceSpace.orientation.w = 1.0f;
    r = xrCreateReferenceSpace(a->session, &rs, &a->space);
    if (XR_FAILED(r)) { LOGE("reference space: %d", (int)r); return false; }

    XrActionSetCreateInfo asci = { XR_TYPE_ACTION_SET_CREATE_INFO };
    strcpy(asci.actionSetName, "bridge");
    strcpy(asci.localizedActionSetName, "Bridge");
    xrCreateActionSet(a->instance, &asci, &a->actionSet);

    xrStringToPath(a->instance, "/user/hand/left", &a->hands[0]);
    xrStringToPath(a->instance, "/user/hand/right", &a->hands[1]);

    // The per-hand values carry both subaction paths, so one queried action with the
    // left or right path reads either controller.  Single-hand buttons need no subpath.
    a->triggerAction = make_action(a, XR_ACTION_TYPE_FLOAT_INPUT, "trigger", a->hands, 2);
    a->squeezeAction = make_action(a, XR_ACTION_TYPE_FLOAT_INPUT, "squeeze", a->hands, 2);
    a->stickAction = make_action(a, XR_ACTION_TYPE_VECTOR2F_INPUT, "stick", a->hands, 2);
    a->clickStick = make_action(a, XR_ACTION_TYPE_BOOLEAN_INPUT, "stick_click", a->hands, 2);
    a->clickA = make_action(a, XR_ACTION_TYPE_BOOLEAN_INPUT, "a", NULL, 0);
    a->clickB = make_action(a, XR_ACTION_TYPE_BOOLEAN_INPUT, "b", NULL, 0);
    a->clickX = make_action(a, XR_ACTION_TYPE_BOOLEAN_INPUT, "x", NULL, 0);
    a->clickY = make_action(a, XR_ACTION_TYPE_BOOLEAN_INPUT, "y", NULL, 0);
    a->clickMenu = make_action(a, XR_ACTION_TYPE_BOOLEAN_INPUT, "menu", NULL, 0);
    // The aim pose: the runtime's own "where this controller points" ray per hand, the
    // basis of the Wii-style pointer on the PC.  A hand that is not tracked reports the
    // action inactive, so the PC never sees a stale last direction as a live one.
    a->aimAction = make_action(a, XR_ACTION_TYPE_POSE_INPUT, "aim", a->hands, 2);

    XrActionSuggestedBinding binds[15];
    int nb = 0;
    XrPath p;
    const struct { XrAction act; const char* path; } table[] = {
        { a->triggerAction, "/user/hand/left/input/trigger/value" },
        { a->triggerAction, "/user/hand/right/input/trigger/value" },
        { a->squeezeAction, "/user/hand/left/input/squeeze/value" },
        { a->squeezeAction, "/user/hand/right/input/squeeze/value" },
        { a->stickAction, "/user/hand/left/input/thumbstick" },
        { a->stickAction, "/user/hand/right/input/thumbstick" },
        { a->clickStick, "/user/hand/left/input/thumbstick/click" },
        { a->clickStick, "/user/hand/right/input/thumbstick/click" },
        { a->clickA, "/user/hand/right/input/a/click" },
        { a->clickB, "/user/hand/right/input/b/click" },
        { a->clickX, "/user/hand/left/input/x/click" },
        { a->clickY, "/user/hand/left/input/y/click" },
        { a->clickMenu, "/user/hand/left/input/menu/click" },
        { a->aimAction, "/user/hand/left/input/aim/pose" },
        { a->aimAction, "/user/hand/right/input/aim/pose" },
    };
    for (size_t i = 0; i < sizeof table / sizeof table[0]; i++) {
        xrStringToPath(a->instance, table[i].path, &p);
        binds[nb].action = table[i].act;
        binds[nb].binding = p;
        nb++;
    }

    XrPath profile;
    xrStringToPath(a->instance, "/interaction_profiles/oculus/touch_controller", &profile);
    XrInteractionProfileSuggestedBinding sbs = { XR_TYPE_INTERACTION_PROFILE_SUGGESTED_BINDING };
    sbs.interactionProfile = profile;
    sbs.countSuggestedBindings = (uint32_t)nb;
    sbs.suggestedBindings = binds;
    r = xrSuggestInteractionProfileBindings(a->instance, &sbs);
    // One bad path fails the whole list, so this line is the first thing to look at if
    // the panel turns green but no button ever arrives.
    if (XR_FAILED(r)) LOGE("suggested bindings refused: %d", (int)r);
    else LOGI("input bindings accepted (%d paths)", nb);

    XrSessionActionSetsAttachInfo attach = { XR_TYPE_SESSION_ACTION_SETS_ATTACH_INFO };
    attach.countActionSets = 1;
    attach.actionSets = &a->actionSet;
    r = xrAttachSessionActionSets(a->session, &attach);
    if (XR_FAILED(r)) LOGE("attach action sets: %d", (int)r);

    // One space per hand for the aim pose, located into the session's own space.
    XrActionSpaceCreateInfo asi = { XR_TYPE_ACTION_SPACE_CREATE_INFO };
    asi.action = a->aimAction;
    asi.poseInActionSpace.orientation.w = 1.0f;
    for (int i = 0; i < 2; i++) {
        asi.subactionPath = a->hands[i];
        r = xrCreateActionSpace(a->session, &asi, &a->handSpace[i]);
        if (XR_FAILED(r)) { LOGE("aim action space %d: %d", i, (int)r); return false; }
    }
    return true;
}

// The eye swapchain needs the session in READY, so it is created from the event, as in
// the game host: xrCreateSwapchain straight after xrCreateSession answers
// XR_ERROR_SESSION_NOT_READY.
static bool xr_swapchain(App* a)
{
    // THE FORMAT LIST IS NOT BOUNDED AT 64.  The Quest runtime lists 72 formats; a fixed
    // 64-slot array rejected the query with XR_ERROR_SIZE_INSUFFICIENT and the app quit
    // at READY with no picture.  Allocate from the probed count and retry if it grows.
    uint32_t fmtCount = 0;
    XrResult fr = xrEnumerateSwapchainFormats(a->session, 0, &fmtCount, NULL);
    LOGI("swapchain formats: probe r=%d count=%u", (int)fr, fmtCount);
    if (fmtCount == 0) { LOGE("no swapchain formats"); return false; }
    int64_t* formats = NULL;
    for (int attempt = 0; attempt < 8 && !formats; attempt++) {
        int64_t* buf = (int64_t*)calloc(fmtCount, sizeof(int64_t));
        if (!buf) return false;
        uint32_t got = fmtCount;
        fr = xrEnumerateSwapchainFormats(a->session, fmtCount, &got, buf);
        if (XR_SUCCEEDED(fr)) { formats = buf; fmtCount = got; }
        else {
            LOGE("xrEnumerateSwapchainFormats(cap %u): %d", fmtCount, (int)fr);
            free(buf);
            if (fr != XR_ERROR_SIZE_INSUFFICIENT || got == 0) return false;
            fmtCount = got;
        }
    }
    if (!formats) { LOGE("swapchain format count kept moving"); return false; }

    int64_t chosen = 0;
    for (uint32_t i = 0; i < fmtCount; i++)
        if (formats[i] == GL_SRGB8_ALPHA8 || formats[i] == GL_RGBA8) { chosen = formats[i]; break; }
    if (!chosen) chosen = formats[0];
    LOGI("swapchain format %lld chosen out of %u", (long long)chosen, fmtCount);
    free(formats);

    uint32_t vcount = 0;
    xrEnumerateViewConfigurationViews(a->instance, a->system,
                                      XR_VIEW_CONFIGURATION_TYPE_PRIMARY_STEREO, 0, &vcount, NULL);
    if (vcount < 2) { LOGE("stereo view configuration offers %u views", vcount); return false; }
    if (vcount > 4) vcount = 4;
    XrViewConfigurationView views[4];
    memset(views, 0, sizeof views);
    for (uint32_t i = 0; i < vcount; i++) views[i].type = XR_TYPE_VIEW_CONFIGURATION_VIEW;
    if (XR_FAILED(xrEnumerateViewConfigurationViews(a->instance, a->system,
                                                    XR_VIEW_CONFIGURATION_TYPE_PRIMARY_STEREO,
                                                    vcount, &vcount, views))) {
        LOGE("xrEnumerateViewConfigurationViews failed");
        return false;
    }
    a->swWidth = views[0].recommendedImageRectWidth;
    a->swHeight = views[0].recommendedImageRectHeight;

    XrSwapchainCreateInfo sci = { XR_TYPE_SWAPCHAIN_CREATE_INFO };
    sci.usageFlags = XR_SWAPCHAIN_USAGE_COLOR_ATTACHMENT_BIT;
    sci.format = chosen;
    sci.sampleCount = 1;
    sci.width = a->swWidth;
    sci.height = a->swHeight;
    sci.faceCount = 1;
    sci.arraySize = 2;
    sci.mipCount = 1;
    XrResult r = xrCreateSwapchain(a->session, &sci, &a->swapchain);
    if (XR_FAILED(r)) {
        LOGE("xrCreateSwapchain: %d (%ux%u)", (int)r, a->swWidth, a->swHeight);
        a->swapchain = XR_NULL_HANDLE;
        return false;
    }
    a->swImageCount = 0;
    xrEnumerateSwapchainImages(a->swapchain, 0, &a->swImageCount, NULL);
    if (a->swImageCount > 8) a->swImageCount = 8;
    for (uint32_t i = 0; i < a->swImageCount; i++)
        a->swImages[i].type = XR_TYPE_SWAPCHAIN_IMAGE_OPENGL_ES_KHR;
    xrEnumerateSwapchainImages(a->swapchain, a->swImageCount, &a->swImageCount,
                               (XrSwapchainImageBaseHeader*)a->swImages);

    glGenFramebuffers(1, &a->fbo);
    LOGI("swapchain %ux%u per eye, %u images", a->swWidth, a->swHeight, a->swImageCount);
    return true;
}

static float get_float(App* a, XrAction act, XrPath hand)
{
    XrActionStateGetInfo gi = { XR_TYPE_ACTION_STATE_GET_INFO };
    gi.action = act;
    gi.subactionPath = hand;
    XrActionStateFloat st = { XR_TYPE_ACTION_STATE_FLOAT };
    if (XR_SUCCEEDED(xrGetActionStateFloat(a->session, &gi, &st)) && st.isActive)
        return st.currentState;
    return 0.0f;
}

static XrVector2f get_vec2(App* a, XrAction act, XrPath hand)
{
    XrVector2f v = { 0.0f, 0.0f };
    XrActionStateGetInfo gi = { XR_TYPE_ACTION_STATE_GET_INFO };
    gi.action = act;
    gi.subactionPath = hand;
    XrActionStateVector2f st = { XR_TYPE_ACTION_STATE_VECTOR2F };
    if (XR_SUCCEEDED(xrGetActionStateVector2f(a->session, &gi, &st)) && st.isActive)
        v = st.currentState;
    return v;
}

static bool get_bool(App* a, XrAction act, XrPath hand)
{
    XrActionStateGetInfo gi = { XR_TYPE_ACTION_STATE_GET_INFO };
    gi.action = act;
    gi.subactionPath = hand;
    XrActionStateBoolean st = { XR_TYPE_ACTION_STATE_BOOLEAN };
    if (XR_SUCCEEDED(xrGetActionStateBoolean(a->session, &gi, &st)) && st.isActive)
        return st.currentState != XR_FALSE;
    return false;
}

static void read_input(App* a, XrTime t)
{
    XrActiveActionSet active = { a->actionSet, XR_NULL_PATH };
    XrActionsSyncInfo sync = { XR_TYPE_ACTIONS_SYNC_INFO };
    sync.countActiveActionSets = 1;
    sync.activeActionSets = &active;
    xrSyncActions(a->session, &sync);

    const XrVector2f ls = get_vec2(a, a->stickAction, a->hands[0]);
    const XrVector2f rs = get_vec2(a, a->stickAction, a->hands[1]);

    int lbits = 0;
    if (get_bool(a, a->clickX, XR_NULL_PATH)) lbits |= BIT_X;
    if (get_bool(a, a->clickY, XR_NULL_PATH)) lbits |= BIT_Y;
    if (get_bool(a, a->clickMenu, XR_NULL_PATH)) lbits |= BIT_MENU;
    if (get_bool(a, a->clickStick, a->hands[0])) lbits |= BIT_L3;

    int rbits = 0;
    if (get_bool(a, a->clickA, XR_NULL_PATH)) rbits |= BIT_A;
    if (get_bool(a, a->clickB, XR_NULL_PATH)) rbits |= BIT_B;
    if (get_bool(a, a->clickStick, a->hands[1])) rbits |= BIT_R3;

    // THE RAYS.  xrLocateSpace answers in a->space (LOCAL), so the forward vector is the
    // pose's rotation applied to (0,0,-1).  The PC only needs the direction, and using
    // the same reference space the session uses saves it any origin transform.  All
    // zeros means no pose this frame -- the PC holds the cursor still rather than
    // treating (0,0,0) as a direction pointing at a corner of the screen.
    float aim[2][3] = { { 0.0f, 0.0f, 0.0f }, { 0.0f, 0.0f, 0.0f } };
    static int aimSeen[2] = { 0, 0 };
    for (int i = 0; i < 2; i++) {
        XrActionStateGetInfo gi = { XR_TYPE_ACTION_STATE_GET_INFO };
        gi.action = a->aimAction;
        gi.subactionPath = a->hands[i];
        XrActionStatePose ps = { XR_TYPE_ACTION_STATE_POSE };
        if (!XR_SUCCEEDED(xrGetActionStatePose(a->session, &gi, &ps)) || !ps.isActive)
            continue;
        XrSpaceLocation loc = { XR_TYPE_SPACE_LOCATION };
        if (XR_FAILED(xrLocateSpace(a->handSpace[i], a->space, t, &loc)))
            continue;
        if (!(loc.locationFlags & XR_SPACE_LOCATION_ORIENTATION_VALID_BIT))
            continue;
        const XrQuaternionf& q = loc.pose.orientation;
        const float x = q.x, y = q.y, z = q.z, w = q.w;
        aim[i][0] = -2.0f * (x * z + w * y);        // R * (0,0,-1): where the hand points
        aim[i][1] = -2.0f * (y * z - w * x);
        aim[i][2] = -(1.0f - 2.0f * (x * x + y * y));
        if (!aimSeen[i]) {
            aimSeen[i] = 1;
            LOGI("hand %d aim tracked: %.2f,%.2f,%.2f", i, aim[i][0], aim[i][1], aim[i][2]);
        }
    }

    publish(ls.x, ls.y,
            get_float(a, a->triggerAction, a->hands[0]),
            get_float(a, a->squeezeAction, a->hands[0]), lbits,
            rs.x, rs.y,
            get_float(a, a->triggerAction, a->hands[1]),
            get_float(a, a->squeezeAction, a->hands[1]), rbits,
            aim[0][0], aim[0][1], aim[0][2], aim[1][0], aim[1][1], aim[1][2]);

    // The first non-neutral sample, once per run: "the link works but no button is ever
    // pressed" and "the actions never go active" look identical from the PC side, and
    // only the headset can tell them apart.
    static int inputSeen = 0;
    if (!inputSeen && (ls.x != 0.0f || ls.y != 0.0f || rs.x != 0.0f || rs.y != 0.0f ||
                       lbits || rbits)) {
        inputSeen = 1;
        LOGI("first input: L stick %.2f %.2f bits %d, R stick %.2f %.2f bits %d",
             ls.x, ls.y, lbits, rs.x, rs.y, rbits);
    }
}

static void render_frame(App* a)
{
    XrFrameWaitInfo wi = { XR_TYPE_FRAME_WAIT_INFO };
    XrFrameState fs = { XR_TYPE_FRAME_STATE };
    if (XR_FAILED(xrWaitFrame(a->session, &wi, &fs))) return;
    XrFrameBeginInfo bi = { XR_TYPE_FRAME_BEGIN_INFO };
    if (XR_FAILED(xrBeginFrame(a->session, &bi))) return;

    XrFrameEndInfo ei = { XR_TYPE_FRAME_END_INFO };
    ei.displayTime = fs.predictedDisplayTime;
    ei.environmentBlendMode = XR_ENVIRONMENT_BLEND_MODE_OPAQUE;
    ei.layerCount = 0;
    ei.layers = NULL;

    // THE LAYER STRUCTS MUST OUTLIVE xrEndFrame.  The first version declared them inside
    // the draw block; xrEndFrame then read a frame that had already gone out of scope and
    // answered XR_ERROR_LAYER_INVALID (-23) on every submission -- the swapchain was
    // drawn, nothing was presented, and the headset stayed dark.
    XrCompositionLayerProjectionView pv[2];
    XrCompositionLayerProjection layer = { XR_TYPE_COMPOSITION_LAYER_PROJECTION };
    const XrCompositionLayerBaseHeader* layers[1];

    if (fs.shouldRender) {
        read_input(a, fs.predictedDisplayTime);

        XrViewLocateInfo li = { XR_TYPE_VIEW_LOCATE_INFO };
        li.viewConfigurationType = XR_VIEW_CONFIGURATION_TYPE_PRIMARY_STEREO;
        li.displayTime = fs.predictedDisplayTime;
        li.space = a->space;
        XrViewState vs = { XR_TYPE_VIEW_STATE };
        uint32_t vc = 0;
        XrView views[2];
        memset(views, 0, sizeof views);
        views[0].type = views[1].type = XR_TYPE_VIEW;
        xrLocateViews(a->session, &li, &vs, 2, &vc, views);

        XrSwapchainImageAcquireInfo ai = { XR_TYPE_SWAPCHAIN_IMAGE_ACQUIRE_INFO };
        uint32_t idx = 0;
        if (vc == 2 && XR_SUCCEEDED(xrAcquireSwapchainImage(a->swapchain, &ai, &idx))) {
            XrSwapchainImageWaitInfo wai = { XR_TYPE_SWAPCHAIN_IMAGE_WAIT_INFO };
            wai.timeout = XR_INFINITE_DURATION;
            xrWaitSwapchainImage(a->swapchain, &wai);

            // The status panel: grey while no PC is listening, green while the link is up.
            if (g_connected) glClearColor(0.06f, 0.30f, 0.10f, 1.0f);
            else glClearColor(0.07f, 0.07f, 0.09f, 1.0f);
            // ONE SLICE PER EYE.  The swapchain has arraySize 2, so each image is a
            // texture ARRAY and the eye is the LAYER argument of glFramebufferTextureLayer.
            // glFramebufferTexture2D takes a mip LEVEL there: passing the eye index left
            // the right-eye slice unattached (never cleared) and cleared slice 0 twice.
            static int panelChecked = 0;
            for (int eye = 0; eye < 2; eye++) {
                glBindFramebuffer(GL_FRAMEBUFFER, a->fbo);
                glFramebufferTextureLayer(GL_FRAMEBUFFER, GL_COLOR_ATTACHMENT0,
                                          a->swImages[idx].image, 0, eye);
                glViewport(0, 0, (GLsizei)a->swWidth, (GLsizei)a->swHeight);
                glClear(GL_COLOR_BUFFER_BIT);
                // ONE PIXEL PER EYE, ON THE FIRST RENDERED FRAME.  Whether the panel
                // reached both eyes cannot be seen from outside the headset, and a slice
                // that was never cleared reads as black -- the same as a clear that never
                // happened.  The centre pixel says which it is: the clear colour proves
                // this slice was drawn, zero proves it was not.  Read while the slice is bound.
                if (!panelChecked) {
                    unsigned char px[4] = { 0, 0, 0, 0 };
                    glReadPixels((GLint)(a->swWidth / 2), (GLint)(a->swHeight / 2), 1, 1,
                                 GL_RGBA, GL_UNSIGNED_BYTE, px);
                    LOGI("panel eye %d: centre pixel %u,%u,%u,%u", eye, px[0], px[1], px[2], px[3]);
                }
            }
            panelChecked = 1;
            glFramebufferTextureLayer(GL_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, 0, 0, 0);
            glBindFramebuffer(GL_FRAMEBUFFER, 0);

            XrSwapchainImageReleaseInfo ri = { XR_TYPE_SWAPCHAIN_IMAGE_RELEASE_INFO };
            xrReleaseSwapchainImage(a->swapchain, &ri);

            for (int i = 0; i < 2; i++) {
                memset(&pv[i], 0, sizeof pv[i]);
                pv[i].type = XR_TYPE_COMPOSITION_LAYER_PROJECTION_VIEW;
                pv[i].pose = views[i].pose;
                pv[i].fov = views[i].fov;
                pv[i].subImage.swapchain = a->swapchain;
                pv[i].subImage.imageRect.extent.width = (int32_t)a->swWidth;
                pv[i].subImage.imageRect.extent.height = (int32_t)a->swHeight;
                pv[i].subImage.imageArrayIndex = (uint32_t)i;
            }
            layer.space = a->space;
            layer.viewCount = 2;
            layer.views = pv;
            layers[0] = (const XrCompositionLayerBaseHeader*)&layer;
            ei.layerCount = 1;
            ei.layers = layers;
        }
    } else {
        // NOT RENDERING MEANS NOBODY IS HOLDING THE CONTROLLERS.  With the headset off,
        // shouldRender is false and read_input stops; the sender thread would keep
        // repeating the last sample for ever, so a button held at that moment stayed
        // down on the virtual pad -- and the PC's 0.75 s idle release never fired,
        // because data kept arriving.  Neutral is the only honest state here.
        publish_neutral();
    }

    const XrResult er = xrEndFrame(a->session, &ei);
    if (XR_FAILED(er)) {
        static XrResult lastErr = XR_SUCCESS;
        if (er != lastErr) { lastErr = er; LOGE("xrEndFrame: %d", (int)er); }
    } else {
        static int presented = 0;
        if (!presented) { presented = 1; LOGI("first frame presented"); }
    }
}

static void poll_events(App* a)
{
    for (;;) {
        int events = 0;
        android_poll_source* source = NULL;
        const int id = ALooper_pollOnce(0, NULL, &events, (void**)&source);
        if (id < 0) break;
        if (source) source->process(a->android, source);
        if (a->android->destroyRequested) { a->quit = true; return; }
        if (id == ALOOPER_POLL_CALLBACK) break;
    }

    // The XR queue is polled every iteration and never gated on Android traffic: ALooper's
    // timeout return is negative, so a nested loop breaks before xrPollEvent ever runs and
    // the session then sits in IDLE for ever with no log line to say why.
    XrEventDataBuffer ev;
    for (;;) {
        memset(&ev, 0, sizeof ev);
        ev.type = XR_TYPE_EVENT_DATA_BUFFER;
        const XrResult r = xrPollEvent(a->instance, &ev);
        if (r == XR_EVENT_UNAVAILABLE) break;
        if (XR_FAILED(r)) { LOGE("xrPollEvent: %d", (int)r); break; }
        if (ev.type == XR_TYPE_EVENT_DATA_SESSION_STATE_CHANGED) {
            const XrEventDataSessionStateChanged* sc =
                (const XrEventDataSessionStateChanged*)&ev;
            if (a->state != sc->state) LOGI("session state %d -> %d", (int)a->state, (int)sc->state);
            a->state = sc->state;
            if (sc->state == XR_SESSION_STATE_READY) {
                if (a->swapchain == XR_NULL_HANDLE && !xr_swapchain(a)) {
                    LOGE("no swapchain; stopping");
                    a->quit = true;
                    break;
                }
                XrSessionBeginInfo sbi = { XR_TYPE_SESSION_BEGIN_INFO };
                sbi.primaryViewConfigurationType = XR_VIEW_CONFIGURATION_TYPE_PRIMARY_STEREO;
                if (XR_SUCCEEDED(xrBeginSession(a->session, &sbi))) a->sessionRunning = true;
                else LOGE("xrBeginSession failed");
            } else if (sc->state == XR_SESSION_STATE_STOPPING) {
                a->sessionRunning = false;
                xrEndSession(a->session);
            } else if (sc->state == XR_SESSION_STATE_EXITING ||
                       sc->state == XR_SESSION_STATE_LOSS_PENDING) {
                a->quit = true;
            }
        } else if (ev.type == XR_TYPE_EVENT_DATA_INSTANCE_LOSS_PENDING) {
            a->quit = true;
        }
    }
}

extern "C" void android_main(android_app* app)
{
    static App a;
    memset(&a, 0, sizeof a);
    a.android = app;
    app->userData = &a;
    app->onAppCmd = NULL;

    if (!xr_instance(&a)) { LOGE("OpenXR instance failed"); return; }
    if (!egl_up(&a)) { LOGE("EGL failed"); return; }
    if (!xr_session(&a)) { LOGE("OpenXR session failed"); return; }

    std::thread(net_thread).detach();
    LOGI("touchbridge started; waiting for session, PC port %d", BRIDGE_PORT);

    while (!a.quit && !app->destroyRequested) {
        poll_events(&a);
        if (a.sessionRunning && a.swapchain != XR_NULL_HANDLE) {
            render_frame(&a);
        } else {
            // Session paused or stopped: no frames, so no fresh input; release everything.
            publish_neutral();
            usleep(5000);
        }
    }

    if (a.swapchain != XR_NULL_HANDLE) xrDestroySwapchain(a.swapchain);
    if (a.session) xrDestroySession(a.session);
    if (a.instance) xrDestroyInstance(a.instance);
    LOGI("touchbridge: exit");
}
