/*
 * Copyright (c) 2026
 * Licensed under the Apache License, Version 2.0.
 */

#include "capture_app.h"

#include "app_util.h"
#include "image_utils.h"
#include "capture_geometry.h"
#include "utils/log.h"

#include <ace/xcomponent/native_interface_xcomponent.h>

#include <algorithm>
#include <cmath>
#include <cstring>
#include <chrono>
#include <iomanip>
#include <sstream>

namespace ARCapture {
namespace {

constexpr float kPi = 3.14159265358979323846f;
constexpr int32_t kPreviewWidth = 1440;
constexpr int32_t kPreviewHeight = 1080;
constexpr float kDefaultAnchorDistanceM = 0.45f;
constexpr float kDefaultAnchorRadiusM = 0.12f;
constexpr int32_t kWriterQueueCapacity = 3;
constexpr float kQualityRoiFraction = 0.5f;
constexpr int32_t kRoomSectorCount = 8;
constexpr float kRoomWallDistanceM = 0.8f;
constexpr float kRoomLoopDistanceM = 1.5f;
constexpr float kRoomReturnDistanceM = 0.6f;
constexpr int32_t kUpdateStatsCapacity = 240;
constexpr int32_t kPreviewFpsCapacity = 120;
// Issue P0-2: gyroscope window around a frame timestamp and the minimum number
// of samples required before the optional stillness gate rejects a frame.
constexpr int64_t kImuWindowNs = 30000000LL;
constexpr int32_t kImuGateMinSamples = 3;

constexpr const char *kImageSource = "arengine_camera_image_capi";
constexpr const char *kSourcePolicy = "camera_image_baseline";

int64_t MonotonicNs()
{
    using namespace std::chrono;
    return duration_cast<nanoseconds>(steady_clock::now().time_since_epoch()).count();
}

std::string JsonEscape(const std::string &value)
{
    std::string out;
    out.reserve(value.size() + 8);
    for (char c : value) {
        switch (c) {
            case '"':
                out += "\\\"";
                break;
            case '\\':
                out += "\\\\";
                break;
            case '\n':
                out += "\\n";
                break;
            case '\r':
                out += "\\r";
                break;
            case '\t':
                out += "\\t";
                break;
            default:
                out += c;
                break;
        }
    }
    return out;
}

std::string Num2(double value)
{
    if (!std::isfinite(value)) {
        return "0.00";
    }
    std::ostringstream out;
    out << std::fixed << std::setprecision(2) << value;
    return out.str();
}

std::string Num2f(float value)
{
    return Num2(static_cast<double>(value));
}

const char *TrackingStateLabel(int32_t state)
{
    switch (state) {
        case 0:
            return "TRACKING";
        case 1:
            return "PAUSED";
        case 2:
            return "STOPPED";
        default:
            return "UNKNOWN";
    }
}

const char *CaptureStateLabel(CaptureState state)
{
    switch (state) {
        case CaptureState::kIdle:
            return "idle";
        case CaptureState::kRecording:
            return "recording";
        case CaptureState::kDraining:
            return "draining";
        case CaptureState::kFailed:
            return "failed";
        case CaptureState::kFinishing:
            return "finishing";
        case CaptureState::kFinished:
            return "finished";
        default:
            return "idle";
    }
}

ModeConfig MakeModeConfig(CaptureMode mode)
{
    ModeConfig config;
    config.mode = mode;
    switch (mode) {
        case CaptureMode::kPortrait:
            config.name = "portrait";
            config.targetFrames = 90;
            config.maxFrames = 120;
            config.minFramesForReport = 60;
            config.minIntervalMs = 300;
            config.keyframeTranslationM = 0.03f;
            config.keyframeRotationDeg = 3.0f;
            config.distanceBandMinM = 1.0f;
            config.distanceBandMaxM = 1.5f;
            config.coverageAzimuthDeg = 300.0f;
            config.sectorCount = 12;
            config.elevationLayers = 2;
            config.allowFixedFocus = false;
            config.enableDepth = false;
            config.requiresLoopClosure = false;
            config.requiresAnchor = true;
            config.sharpnessThreshold = 55.0f;
            config.lumaMin = 35.0f;
            config.lumaMax = 235.0f;
            break;
        case CaptureMode::kRoom:
            config.name = "room";
            config.targetFrames = 240;
            config.maxFrames = 400;
            config.minFramesForReport = 150;
            config.minIntervalMs = 300;
            config.keyframeTranslationM = 0.10f;
            config.keyframeRotationDeg = 8.0f;
            config.distanceBandMinM = 0.8f;
            config.distanceBandMaxM = 1.5f;
            config.coverageAzimuthDeg = 288.0f;
            config.sectorCount = 8;
            config.elevationLayers = 2;
            config.allowFixedFocus = false;
            config.enableDepth = true;
            config.requiresLoopClosure = true;
            config.requiresAnchor = false;
            config.sharpnessThreshold = 50.0f;
            config.lumaMin = 35.0f;
            config.lumaMax = 235.0f;
            break;
        case CaptureMode::kFree:
            config.name = "free";
            config.targetFrames = 120;
            config.maxFrames = 300;
            config.minFramesForReport = 40;
            config.minIntervalMs = 250;
            config.keyframeTranslationM = 0.03f;
            config.keyframeRotationDeg = 5.0f;
            config.distanceBandMinM = 0.30f;
            config.distanceBandMaxM = 2.00f;
            config.coverageAzimuthDeg = 300.0f;
            config.sectorCount = 12;
            config.elevationLayers = 3;
            config.allowFixedFocus = true;
            config.enableDepth = false;
            config.requiresLoopClosure = false;
            config.requiresAnchor = false;
            config.sharpnessThreshold = 50.0f;
            config.lumaMin = 35.0f;
            config.lumaMax = 235.0f;
            break;
        case CaptureMode::kObject:
        default:
            config.name = "object";
            config.targetFrames = 90;
            config.maxFrames = 120;
            config.minFramesForReport = 60;
            config.minIntervalMs = 250;
            config.keyframeTranslationM = 0.02f;
            config.keyframeRotationDeg = 3.0f;
            config.distanceBandMinM = 0.40f;
            config.distanceBandMaxM = 0.60f;
            config.coverageAzimuthDeg = 330.0f;
            config.sectorCount = 12;
            config.elevationLayers = 3;
            config.allowFixedFocus = false;
            config.enableDepth = false;
            config.requiresLoopClosure = false;
            config.requiresAnchor = true;
            config.sharpnessThreshold = 55.0f;
            config.lumaMin = 35.0f;
            config.lumaMax = 235.0f;
            break;
    }
    return config;
}

} // namespace

const char *CaptureModeName(CaptureMode mode)
{
    switch (mode) {
        case CaptureMode::kPortrait:
            return "portrait";
        case CaptureMode::kRoom:
            return "room";
        case CaptureMode::kFree:
            return "free";
        case CaptureMode::kObject:
        default:
            return "object";
    }
}

bool ParseCaptureMode(const std::string &name, CaptureMode *out)
{
    if (out == nullptr) {
        return false;
    }
    if (name == "object") {
        *out = CaptureMode::kObject;
    } else if (name == "portrait") {
        *out = CaptureMode::kPortrait;
    } else if (name == "room") {
        *out = CaptureMode::kRoom;
    } else if (name == "free") {
        *out = CaptureMode::kFree;
    } else {
        return false;
    }
    return true;
}

const ModeConfig &ModeConfigFor(CaptureMode mode)
{
    static const ModeConfig kObjectMode = MakeModeConfig(CaptureMode::kObject);
    static const ModeConfig kPortraitMode = MakeModeConfig(CaptureMode::kPortrait);
    static const ModeConfig kRoomMode = MakeModeConfig(CaptureMode::kRoom);
    static const ModeConfig kFreeMode = MakeModeConfig(CaptureMode::kFree);
    switch (mode) {
        case CaptureMode::kPortrait:
            return kPortraitMode;
        case CaptureMode::kRoom:
            return kRoomMode;
        case CaptureMode::kFree:
            return kFreeMode;
        case CaptureMode::kObject:
        default:
            return kObjectMode;
    }
}

namespace {
OrbitCenter::Config OrbitConfigFor(const ModeConfig &mode)
{
    OrbitCenter::Config config;
    config.minPositions = mode.anchorMinPositions;
    config.minBaselineM = mode.anchorMinBaselineM;
    config.minSpreadDeg = mode.anchorMinSpreadDeg;
    config.maxResidualM = mode.anchorMaxResidualM;
    config.minDepthM = mode.anchorMinDepthM;
    config.maxDepthM = mode.anchorMaxDepthM;
    config.maxRayErrorM = mode.anchorMaxRayErrorM;
    return config;
}
} // namespace

CaptureApp::CaptureApp(std::string &id) : AppNapi(id), taskQueue_(32), modeConfig_(ModeConfigFor(CaptureMode::kObject))
{
    taskQueue_.Start();
}

CaptureApp::~CaptureApp()
{
    OnStop();
    taskQueue_.Stop();
    if (writer_) {
        writer_->WaitFinished();
    }
}

void CaptureApp::OnStart(const ConfigParams &params)
{
    paused_ = false;
    taskQueue_.Push([this, params] {
        rotation_ = params.rotation;
        displayRotation_ = ArEngineRotateType(params.rotation);
        appliedRotation_ = -1;
        CreateSession();
        TryInitializeRender();
    });
}

void CaptureApp::OnStop()
{
    paused_ = true;
    StopCapture();
    {
        std::lock_guard<std::mutex> lock(mutex_);
        sessionReady_ = false;
    }
    taskQueue_.Push([this] {
        render_.Release();
        ReleaseSession();
    });
}

void CaptureApp::OnPause()
{
    paused_ = true;
    StopCapture();
    {
        std::lock_guard<std::mutex> lock(mutex_);
        sessionReady_ = false;
        trackingState_ = ARENGINE_TRACKING_STATE_STOPPED;
    }
    taskQueue_.Push([this] {
        if (session_ && sessionResumed_) {
            HMS_AREngine_ARSession_Pause(session_);
            sessionResumed_ = false;
        }
    });
}

void CaptureApp::OnResume()
{
    paused_ = false;
    taskQueue_.Push([this] {
        if (session_ && !sessionResumed_) {
            if (HMS_AREngine_ARSession_Resume(session_) != ARENGINE_SUCCESS) {
                SetSessionError("AR 会话恢复失败");
                return;
            }
            sessionResumed_ = true;
        }
    });
}

void CaptureApp::SetSessionError(const std::string &message)
{
    std::lock_guard<std::mutex> lock(mutex_);
    sessionReady_ = false;
    lastError_ = message;
    LOGE("%{public}s", message.c_str());
}

bool CaptureApp::ConfigureSession(bool withDepth)
{
    AREngine_ARConfig *config = nullptr;
    if (HMS_AREngine_ARConfig_Create(session_, &config) != ARENGINE_SUCCESS || !config) {
        return false;
    }
    // Keep the physical image source constant for the lifetime of the session.
    // Photo callbacks have no request token, so never use them as a fallback.
    bool ok = HMS_AREngine_ARConfig_SetPreviewSize(session_, config, kPreviewWidth, kPreviewHeight) == ARENGINE_SUCCESS &&
              HMS_AREngine_ARConfig_SetUpdateMode(session_, config, ARENGINE_UPDATE_MODE_LATEST) == ARENGINE_SUCCESS &&
              HMS_AREngine_ARConfig_SetImageStreamMode(session_, config, ARENGINE_IMAGE_STREAM_MODE_PREVIEW) ==
                  ARENGINE_SUCCESS;
    // The capture pipeline never consumes planes (the centre is fitted from aim
    // rays, not from plane hits). Turning plane finding off matches the
    // official ARDepth sample configuration and leaves depth estimation as the
    // only scene-understanding consumer. A rejection is reported but does not
    // fail the session.
    const auto planeStatus =
        HMS_AREngine_ARConfig_SetPlaneFindingMode(session_, config, ARENGINE_PLANE_FINDING_MODE_DISABLED);
    if (planeStatus != ARENGINE_SUCCESS) {
        LOGW("plane finding disable rejected: %{public}d", static_cast<int32_t>(planeStatus));
    }
    if (withDepth) {
        ok = ok && HMS_AREngine_ARConfig_SetDepthMode(session_, config, ARENGINE_DEPTH_MODE_AUTOMATIC) ==
                       ARENGINE_SUCCESS;
    }
    const auto focusStatus = HMS_AREngine_ARConfig_SetFocusMode(session_, config, ARENGINE_FOCUS_MODE_AUTO);
    if (focusStatus != ARENGINE_SUCCESS) {
        LOGW("AUTO focus request rejected: %{public}d", static_cast<int>(focusStatus));
    }
    ok = ok && HMS_AREngine_ARSession_Configure(session_, config) == ARENGINE_SUCCESS;
    AREngine_ARFocusMode focus = ARENGINE_FOCUS_MODE_FIXED;
    std::string observed = "UNKNOWN";
    if (ok && HMS_AREngine_ARConfig_GetFocusMode(session_, config, &focus) == ARENGINE_SUCCESS) {
        observed = focus == ARENGINE_FOCUS_MODE_AUTO ? "AUTO" :
                   focus == ARENGINE_FOCUS_MODE_FIXED ? "FIXED" : "UNKNOWN";
    }
    HMS_AREngine_ARConfig_Destroy(config);
    std::lock_guard<std::mutex> lock(mutex_);
    focusMode_ = observed;
    depthSupported_ = ok && withDepth;
    return ok;
}

void CaptureApp::CreateSession()
{
    if (session_) {
        return;
    }
    if (HMS_AREngine_ARSession_Create(nullptr, nullptr, &session_) != ARENGINE_SUCCESS || !session_) {
        SetSessionError("AR 会话创建失败");
        return;
    }
    const auto status = HMS_AREngine_CheckSupported(ARENGINE_FEATURE_TYPE_DEPTH);
    {
        std::lock_guard<std::mutex> lock(mutex_);
        depthCheckStatus_ = static_cast<int32_t>(status);
    }
    // Retry with a fresh, RGB-only config if the device rejects the depth combination.
    if (!(status == ARENGINE_SUCCESS && ConfigureSession(true)) && !ConfigureSession(false)) {
        ReleaseSession();
        SetSessionError("AR 配置失败，请检查 1440×1080 预览支持");
        return;
    }
    if (HMS_AREngine_ARFrame_Create(session_, &frame_) != ARENGINE_SUCCESS || !frame_) {
        ReleaseSession();
        SetSessionError("AR 帧创建失败");
        return;
    }
    UpdateDisplayGeometryIfNeeded(session_);
    if (!paused_) {
        if (HMS_AREngine_ARSession_Resume(session_) != ARENGINE_SUCCESS) {
            ReleaseSession();
            SetSessionError("AR 会话启动失败");
            return;
        }
        sessionResumed_ = true;
    }
}

void CaptureApp::ReleaseSession()
{
    if (frame_ != nullptr) {
        HMS_AREngine_ARFrame_Destroy(frame_);
        frame_ = nullptr;
    }
    if (session_ != nullptr) {
        HMS_AREngine_ARSession_Stop(session_);
        HMS_AREngine_ARSession_Destroy(session_);
        session_ = nullptr;
        sessionResumed_ = false;
    }
    std::lock_guard<std::mutex> lock(mutex_);
    sessionReady_ = false;
    trackingState_ = ARENGINE_TRACKING_STATE_STOPPED;
    appliedSurfaceWidth_ = 0;
    appliedSurfaceHeight_ = 0;
    appliedRotation_ = -1;
}

void CaptureApp::TryInitializeRender()
{
    void *window = surfaceWindow_.load();
    if (window == nullptr || session_ == nullptr || render_.IsInitialized()) {
        return;
    }
    render_.Initialize(window, session_);
}

void CaptureApp::OnSurfaceCreated(OH_NativeXComponent *component, void *window)
{
    uint64_t width = 1080;
    uint64_t height = 1920;
    OH_NativeXComponent_GetXComponentSize(component, window, &width, &height);
    LOGI("OnSurfaceCreated %{public}llux%{public}llu", static_cast<unsigned long long>(width),
         static_cast<unsigned long long>(height));
    surfaceWindow_ = window;
    surfaceWidth_ = width;
    surfaceHeight_ = height;
    taskQueue_.Push([this] { TryInitializeRender(); });
}

void CaptureApp::OnSurfaceChanged(OH_NativeXComponent *component, void *window)
{
    uint64_t width = 1080;
    uint64_t height = 1920;
    OH_NativeXComponent_GetXComponentSize(component, window, &width, &height);
    LOGI("OnSurfaceChanged %{public}llux%{public}llu", static_cast<unsigned long long>(width),
         static_cast<unsigned long long>(height));
    surfaceWindow_ = window;
    surfaceWidth_ = width;
    surfaceHeight_ = height;
    taskQueue_.Push([this] { appliedSurfaceWidth_ = -1; TryInitializeRender(); });
}

void CaptureApp::OnSurfaceDestroyed(OH_NativeXComponent *component, void *window)
{
    LOGI("OnSurfaceDestroyed");
    surfaceWindow_ = nullptr;
    taskQueue_.Push([this] { appliedSurfaceWidth_ = -1; render_.Release(); });
}

void CaptureApp::UpdateDisplayGeometryIfNeeded(AREngine_ARSession *session)
{
    const int32_t width = static_cast<int32_t>(surfaceWidth_.load());
    const int32_t height = static_cast<int32_t>(surfaceHeight_.load());
    if (width == appliedSurfaceWidth_ && height == appliedSurfaceHeight_ && rotation_ == appliedRotation_) {
        return;
    }
    HMS_AREngine_ARSession_SetDisplayGeometry(session, displayRotation_, width, height);
    appliedSurfaceWidth_ = width;
    appliedSurfaceHeight_ = height;
    appliedRotation_ = rotation_;
}

void CaptureApp::OnUpdate()
{
    if (paused_) {
        return;
    }
    // P0-2: latest-only updates. If the previous frame is still being processed
    // (update + draw + enqueue), drop this timer tick instead of queueing it.
    if (updateInFlight_.exchange(true)) {
        std::lock_guard<std::mutex> lock(mutex_);
        updateSkips_++;
        return;
    }
    const bool pushed = taskQueue_.Push([this] {
        const int64_t startNs = MonotonicNs();
        if (!paused_ && session_ && sessionResumed_ && frame_ && render_.IsInitialized()) {
            UpdateDisplayGeometryIfNeeded(session_);
            const AREngine_ARStatus status = HMS_AREngine_ARSession_Update(session_, frame_);
            if (status == ARENGINE_SUCCESS) {
                {
                    std::lock_guard<std::mutex> lock(mutex_);
                    sessionReady_ = !paused_;
                    consecutiveUpdateErrors_ = 0;
                }
                UpdateTrackingState();
                ProbeDepthAvailability();
                render_.Draw(session_, frame_, static_cast<int32_t>(surfaceWidth_.load()),
                             static_cast<int32_t>(surfaceHeight_.load()));
                ProcessFrame();
            } else {
                std::lock_guard<std::mutex> lock(mutex_);
                updateErrors_++;
                if (++consecutiveUpdateErrors_ >= 15) {
                    sessionReady_ = false;
                    DrainLocked("连续 AR 更新失败");
                }
                lastError_ = "ARSession_Update failed: " + std::to_string(static_cast<int32_t>(status));
            }
        }
        RecordUpdateDuration(MonotonicNs() - startNs);
        updateInFlight_ = false;
    });
    if (!pushed) {
        updateInFlight_ = false;
    }
}

bool CaptureApp::ReadReferenceIntrinsics(AREngine_ARCamera *camera, CameraIntrinsics &out)
{
    AREngine_ARCameraIntrinsics *model = nullptr;
    if (HMS_AREngine_ARCameraIntrinsics_Create(session_, &model) != ARENGINE_SUCCESS || !model) {
        return false;
    }
    const bool ok =
        HMS_AREngine_ARCamera_GetImageIntrinsics(session_, camera, model) == ARENGINE_SUCCESS &&
        HMS_AREngine_ARCameraIntrinsics_GetFocalLength(session_, model, &out.fx, &out.fy) == ARENGINE_SUCCESS &&
        HMS_AREngine_ARCameraIntrinsics_GetPrincipalPoint(session_, model, &out.cx, &out.cy) == ARENGINE_SUCCESS &&
        HMS_AREngine_ARCameraIntrinsics_GetImageDimensions(session_, model, &out.referenceWidth,
                                                          &out.referenceHeight) == ARENGINE_SUCCESS;
    float d[5] = {};
    if (ok && HMS_AREngine_ARCameraIntrinsics_GetDistortion(session_, model, d, 5) == ARENGINE_SUCCESS) {
        std::copy_n(d, 5, out.distortion);
        out.distortionAvailable = true;
    }
    HMS_AREngine_ARCameraIntrinsics_Destroy(model);
    return ok && ValidIntrinsics(out);
}

void CaptureApp::UpdateTrackingTransition(int32_t state, int32_t reason)
{
    std::lock_guard<std::mutex> lock(mutex_);
    if (state_ == CaptureState::kRecording && trackingState_ == 0 && state != 0) {
        if (framesEnqueued_ > 0) {
            ++trackingPauses_;
            // A resumed tracker may have a different world origin. Never join it silently.
            stopTrackingReason_ = reason;
            const char *message = reason == 1 ? "移动过快导致失跟，请慢速重新采集" :
                                  reason == 2 ? "可跟踪的纹理不足，请换个背景重新采集" :
                                                "跟踪中断，本段已停止，请重新采集";
            DrainLocked(message);
        } else {
            ++generation_;
            gate_ = CaptureGate{};
            orbitCenter_.Reset();
            anchorMethod_ = "none";
            currentDistanceM_ = 0;
            anchorPending_ = anchorEstimated_ = anchorLocked_ = hasAnchor_ = false;
        }
    }
    if (state_ == CaptureState::kRecording && framesEnqueued_ > 0 && trackingState_ != 0 && state == 0) {
        ++relocalizations_;
    }
    trackingState_ = state;
    trackingReason_ = reason;
}

void CaptureApp::UpdateTrackingState()
{
    AREngine_ARCamera *camera = nullptr;
    if (HMS_AREngine_ARFrame_AcquireCamera(session_, frame_, &camera) != ARENGINE_SUCCESS || !camera) {
        UpdateTrackingTransition(ARENGINE_TRACKING_STATE_PAUSED, -1);
        return;
    }
    AREngine_ARTrackingState state = ARENGINE_TRACKING_STATE_STOPPED;
    AREngine_ARTrackingStateReason reason = ARENGINE_TRACKING_STATE_REASON_NONE;
    const bool valid = HMS_AREngine_ARCamera_GetTrackingState(session_, camera, &state) == ARENGINE_SUCCESS;
    const bool hasReason = HMS_AREngine_ARCamera_GetTrackingStateReason(session_, camera, &reason) == ARENGINE_SUCCESS;
    HMS_AREngine_ARCamera_Release(camera);
    UpdateTrackingTransition(valid ? state : ARENGINE_TRACKING_STATE_PAUSED, hasReason ? int32_t(reason) : -1);
}

void CaptureApp::ProbeDepthAvailability()
{
    {
        std::lock_guard<std::mutex> lock(mutex_);
        // During a capture the candidate frames already request depth; probing
        // on top of that would only add acquire/release pairs to the same
        // ARFrame. The idle probe is what tells the HUD and hilog whether the
        // depth pipeline is producing frames at all.
        if (!depthSupported_ || state_ == CaptureState::kRecording || state_ == CaptureState::kDraining ||
            state_ == CaptureState::kFinishing) {
            return;
        }
    }
    if (session_ == nullptr || frame_ == nullptr) {
        return;
    }
    const int64_t nowNs = MonotonicNs();
    if (depthProbeLastNs_ != 0 && nowNs - depthProbeLastNs_ < 500000000LL) {
        return;
    }
    depthProbeLastNs_ = nowNs;

    AREngine_ARImage *image = nullptr;
    const AREngine_ARStatus status = HMS_AREngine_ARFrame_AcquireDepthImage16Bits(session_, frame_, &image);
    const bool available = (status == ARENGINE_SUCCESS && image != nullptr);
    int32_t width = 0;
    int32_t height = 0;
    if (available) {
        HMS_AREngine_ARImage_GetWidth(session_, image, &width);
        HMS_AREngine_ARImage_GetHeight(session_, image, &height);
    }
    if (image != nullptr) {
        HMS_AREngine_ARImage_Release(image);
    }
    const int32_t probeStatus = available ? 0 : static_cast<int32_t>(status);
    bool changed = false;
    {
        std::lock_guard<std::mutex> lock(mutex_);
        changed = (available != depthProbeAvailable_) || (probeStatus != depthProbeStatus_);
        depthProbeAvailable_ = available;
        depthProbeStatus_ = probeStatus;
        if (available) {
            depthProbeWidth_ = width;
            depthProbeHeight_ = height;
            depthEverAvailable_ = true;
        }
    }
    if (changed) {
        if (available) {
            LOGI("depth probe: available %{public}dx%{public}d", width, height);
        } else {
            LOGI("depth probe: unavailable status=%{public}d", probeStatus);
        }
    }
}

bool CaptureApp::ReadFrameCore(AREngine_ARCamera *camera, FrameMeta &meta)
{
    if (HMS_AREngine_ARFrame_GetTimestamp(session_, frame_, &meta.frameTimestampNs) != ARENGINE_SUCCESS ||
        meta.frameTimestampNs <= 0) {
        return false;
    }
    AREngine_ARPose *pose = nullptr;
    if (HMS_AREngine_ARPose_Create(session_, nullptr, 0, &pose) != ARENGINE_SUCCESS || pose == nullptr) {
        return false;
    }
    bool poseOk = false;
    if (HMS_AREngine_ARCamera_GetPose(session_, camera, pose) == ARENGINE_SUCCESS) {
        float raw[ARENGINE_POSE_RAW_SIZE] = {0.0f};
        float columnMajor[16] = {0.0f};
        if (HMS_AREngine_ARPose_GetPoseRaw(session_, pose, raw, ARENGINE_POSE_RAW_SIZE) == ARENGINE_SUCCESS &&
            HMS_AREngine_ARPose_GetMatrix(session_, pose, columnMajor, 16) == ARENGINE_SUCCESS) {
            for (int i = 0; i < 4; ++i) {
                meta.pose.q[i] = raw[i];
            }
            for (int i = 0; i < 3; ++i) {
                meta.pose.t[i] = raw[4 + i];
            }
            for (int row = 0; row < 4; ++row) {
                for (int col = 0; col < 4; ++col) {
                    meta.pose.matrix[row * 4 + col] = columnMajor[col * 4 + row];
                }
            }
            poseOk = true;
        }
    }
    HMS_AREngine_ARPose_Destroy(pose);
    if (!poseOk || !ValidPose(meta.pose)) {
        return false;
    }

    meta.rawPose = meta.pose;
    return true;
}

// Depth is optional. A failed or unmodelled frame must never poison RGB geometry.
void CaptureApp::ReadDepthAndConfidence(FrameJob &job, int32_t &depthError)
{
    FrameMeta &meta = job.meta;
    AREngine_ARImage *image = nullptr;
    auto status = HMS_AREngine_ARFrame_AcquireDepthImage16Bits(session_, frame_, &image);
    if (status != ARENGINE_SUCCESS || !image) {
        depthError = status == ARENGINE_SUCCESS ? -1 : static_cast<int32_t>(status);
        meta.depthSdkStatus = static_cast<int32_t>(status);
        meta.depthRejectReason = static_cast<int32_t>(DepthReject::kAcquireFailed);
        LOGW("depth image unavailable: status=%{public}d", depthError);
        return;
    }
    std::string error;
    int32_t rejectReason = static_cast<int32_t>(DepthReject::kNone);
    const bool copied = ReadDepthImage(session_, image, job.depth, meta.depthWidth, meta.depthHeight,
                                       meta.depthTimestampNs, error, &rejectReason);
    HMS_AREngine_ARImage_Release(image);
    meta.depthIntrinsics = meta.referenceIntrinsics;
    // AR Engine depth images are lower resolution and often square (256x256)
    // while the RGB reference grid is 1080x1440. Fit with independent x/y
    // scaling instead of rejecting the depth frame for its aspect ratio. The
    // result is flagged uniformScale=false and stays alignment_verified=false.
    // A missing SDK timestamp is kept as zero so the writer emits null; the
    // depth pixels themselves remain useful.
    if (copied && !FitDepthIntrinsics(meta.depthIntrinsics, meta.imageRotationDeg,
                                      meta.depthWidth, meta.depthHeight)) {
        rejectReason = static_cast<int32_t>(DepthReject::kIntrinsicsFit);
    }
    if (!copied || rejectReason != static_cast<int32_t>(DepthReject::kNone)) {
        job.depth.clear();
        meta.depthTimestampNs = 0;
        meta.depthWidth = meta.depthHeight = 0;
        meta.depthSdkStatus = static_cast<int32_t>(status);
        meta.depthRejectReason = rejectReason;
        depthError = -2;
        LOGW("depth image rejected: copied=%{public}d reason=%{public}d %{public}s", copied ? 1 : 0,
             rejectReason, error.c_str());
        return;
    }
    meta.depthSdkStatus = static_cast<int32_t>(status);
    meta.depthRejectReason = static_cast<int32_t>(DepthReject::kNone);
    meta.hasDepth = true;
    image = nullptr;
    if (HMS_AREngine_ARFrame_AcquireDepthConfidenceImage(session_, frame_, &image) == ARENGINE_SUCCESS && image) {
        int32_t width = 0, height = 0;
        meta.hasConfidence = ReadConfidenceImage(session_, image, job.confidence, width, height, error) &&
                             width == meta.depthWidth && height == meta.depthHeight;
        if (!meta.hasConfidence) {
            job.confidence.clear();
        }
        HMS_AREngine_ARImage_Release(image);
    }
}

void CaptureApp::RejectFrame(uint64_t generation, const std::string &reason, bool fatal)
{
    std::lock_guard<std::mutex> lock(mutex_);
    if (generation != generation_ || state_ != CaptureState::kRecording) {
        return;
    }
    ++invalidFrames_;
    lastError_ = reason;
    if (++consecutiveInvalid_ >= 15 || fatal) {
        DrainLocked(reason);
    }
}

void CaptureApp::ProcessFrame()
{
    uint64_t generation;
    ModeConfig config;
    FrameJob job;
    FrameMeta &meta = job.meta;
    bool resolveAnchor, depth, resolveGrid;
    int32_t poseRotation;
    {
        std::lock_guard<std::mutex> lock(mutex_);
        ExpireAnchorLocked();
        if (state_ != CaptureState::kRecording || trackingState_ != 0 || paused_) {
            return;
        }
        if (writer_->HasFailed()) {
            DrainLocked(writer_->LastError());
            return;
        }
        resolveAnchor = anchorPending_;
        if (!resolveAnchor && (waitingForImu_ || (ActiveConfigLocked().requiresAnchor && !anchorLocked_))) {
            return;
        }
        generation = generation_;
        config = ActiveConfigLocked();
        depth = depthEnabled_;
        poseRotation = poseRotationDeg_;
        meta.imageRotationDeg = imageRotationDeg_;
        resolveGrid = autoImageRotation_ && !framesEnqueued_;
        meta.tracking = {trackingState_, trackingReason_};
    }

    AREngine_ARCamera *camera = nullptr;
    if (HMS_AREngine_ARFrame_AcquireCamera(session_, frame_, &camera) != ARENGINE_SUCCESS || !camera) {
        RejectFrame(generation, "无法取得当前相机", false);
        return;
    }
    std::unique_ptr<AREngine_ARCamera, decltype(&HMS_AREngine_ARCamera_Release)>
        cameraHandle(camera, HMS_AREngine_ARCamera_Release);
    if (!ReadFrameCore(camera, meta)) {
        RejectFrame(generation, "相机位姿或帧时间无效", false);
        return;
    }
    if (resolveAnchor) {
        ResolveAnchor(generation, meta.rawPose, meta.frameTimestampNs);
        return;
    }
    RotatePoseZ(meta.pose, poseRotation);
    meta.poseFrame = poseRotation ? "image" : "sensor";
    {
        std::lock_guard<std::mutex> lock(mutex_);
        if (generation != generation_ || state_ != CaptureState::kRecording) {
            return;
        }
        const auto decision = gate_.Observe(meta, config);
        if (decision == CaptureGate::Decision::kDiscontinuity) {
            DrainLocked("轨迹或时间发生跳变，请另起一段");
            return;
        }
        PrepareCoverageLocked(meta);
        using Decision = CaptureGate::Decision;
        if (decision == Decision::kSkip) {
            return; // Repeated timestamp, warm-up or minimum interval.
        }
        const CoverageStats &activeCoverage = phase_ == CapturePhase::kDetail ? committedDetailCoverage_ : committedCoverage_;
        const auto view = gate_.CheckView(meta, config, activeCoverage);
        selection_ = view == Decision::kCandidate ? decision : view;
        switch (selection_) {
            case Decision::kMove: ++samplingStats_.skipMotion; return;
            case Decision::kDistance: ++samplingStats_.skipDistance; return;
            case Decision::kElevation: ++samplingStats_.skipElevation; return;
            case Decision::kCellFull: ++samplingStats_.skipCellFull; return;
            case Decision::kRepeat: ++samplingStats_.skipRepeat; return;
            case Decision::kCandidate: break;
            default: return;
        }
    }
    if (!ReadReferenceIntrinsics(camera, meta.referenceIntrinsics)) {
        RejectFrame(generation, "参考内参缺失或无效", false);
        return;
    }
    cameraHandle.reset();
    // Depth is requested from the current ARFrame before the RGB camera image
    // is acquired. The AR Engine depth guide states no ordering requirement,
    // but the earlier profile that produced 256x256 depth frames on this
    // device read depth first, so that is the primary order. The first frame
    // still resolves the grid rotation from the RGB size, so only that frame
    // reads depth after the image.
    int32_t depthError = 0;
    bool depthAttempted = false;
    if (depth && !resolveGrid) {
        ReadDepthAndConfidence(job, depthError);
        depthAttempted = true;
    }
    AREngine_ARImage *image = nullptr;
    const auto status = HMS_AREngine_ARFrame_AcquireCameraImage(session_, frame_, &image);
    if (status != ARENGINE_SUCCESS || !image) {
        RejectFrame(generation, "CameraImage 获取失败 " + std::to_string(status), false);
        return;
    }
    std::string error;
    const bool copied = CopyARImage(session_, image, job.image, error);
    HMS_AREngine_ARImage_Release(image);
    if (!copied) {
        RejectFrame(generation, "图像拷贝失败 " + error, false);
        return;
    }
    meta.imageWidth = job.image.width;
    meta.imageHeight = job.image.height;
    meta.rgbTimestampNs = job.image.timestampNs;
    meta.photoSource = job.image.source;
    meta.intrinsics = meta.referenceIntrinsics;
    if (resolveGrid) {
        meta.imageRotationDeg = GridRotationHypothesis(meta.intrinsics, meta.imageWidth, meta.imageHeight);
    }
    if (std::max(meta.imageWidth, meta.imageHeight) < 1440 || std::min(meta.imageWidth, meta.imageHeight) < 1080 ||
        !FitIntrinsicsToImage(meta.intrinsics, meta.imageRotationDeg, meta.imageWidth, meta.imageHeight)) {
        RejectFrame(generation, "图像尺寸或内参不匹配，参考 " +
            std::to_string(meta.referenceIntrinsics.referenceWidth) + "×" +
            std::to_string(meta.referenceIntrinsics.referenceHeight) + "，图像 " +
            std::to_string(meta.imageWidth) + "×" + std::to_string(meta.imageHeight), true);
        return;
    }
    if (depth && resolveGrid) {
        // The first accepted view determines the grid rotation from the RGB
        // size, so its depth frame is read once that rotation is known.
        ReadDepthAndConfidence(job, depthError);
        depthAttempted = true;
    } else if (depth && depthAttempted && !meta.hasDepth &&
               depthError == static_cast<int32_t>(ARENGINE_ERROR_FATAL)) {
        // One retry after the RGB copy: if AR Engine only serves depth after
        // the camera image was acquired, this catches it and the log records
        // which position worked.
        int32_t retryError = 0;
        ReadDepthAndConfidence(job, retryError);
        if (meta.hasDepth) {
            LOGI("depth image available only after RGB acquisition (retry succeeded)");
        } else {
            depthError = retryError;
        }
    }
    if (!MeasureImageQuality(job.image, kQualityRoiFraction, meta.quality)) {
        RejectFrame(generation, "无法测量图像清晰度", false);
        return;
    }
    meta.quality.blur = meta.quality.sharpness < config.sharpnessThreshold;
    meta.quality.lowLight = meta.quality.meanLuma < config.lumaMin || meta.quality.meanLuma > config.lumaMax;
    const ImuWindowStats imuStats = imuWindow_.Query(meta.frameTimestampNs, kImuWindowNs, kImuWindowNs);

    std::lock_guard<std::mutex> lock(mutex_);
    if (generation != generation_ || state_ != CaptureState::kRecording || paused_) {
        return;
    }
    // Object-ROI sharpness (issue P0-3): aggregate the 4x4 tile grid inside the
    // projected anchor circle. With the ROI gate enabled the blur decision uses
    // this value and falls back to the full-frame metric when no ROI exists.
    if (hasAnchor_) {
        float roiU = 0.0f;
        float roiV = 0.0f;
        float roiRadius = 0.0f;
        if (ProjectAnchorToImage(meta.pose, meta.intrinsics, anchor_, anchorRadius_,
                                 meta.imageWidth, meta.imageHeight, roiU, roiV, roiRadius)) {
            ComputeRoiMetrics(meta.quality, meta.imageWidth, meta.imageHeight, roiU, roiV, roiRadius);
        }
    }
    if (config.roiSharpnessGate && meta.quality.roiTiles > 0) {
        meta.quality.blur = meta.quality.roiSharpness < config.sharpnessThreshold;
    }
    // Per-frame gyroscope window metadata (issue P0-2). Zero means "no IMU
    // samples"; the writer emits null instead of a fabricated zero.
    meta.quality.imuAngularSpeedRadS = imuStats.count > 0 ? imuStats.meanRadS : 0.0f;
    meta.quality.imuAngularSpeedMaxRadS = imuStats.count > 0 ? imuStats.peakRadS : 0.0f;
    meta.quality.imuSampleCount = imuStats.count;
    lastImuMeanRadS_ = meta.quality.imuAngularSpeedRadS;
    lastImuPeakRadS_ = meta.quality.imuAngularSpeedMaxRadS;
    lastImuSamples_ = imuStats.count;
    if (depth && depthAttempted) {
        ++depthAttempts_;
        if (!meta.hasDepth) {
            ++depthErrors_;
            depthLastErrorCode_ = depthError;
            depthLastSdkStatus_ = meta.depthSdkStatus;
            depthLastRejectReason_ = meta.depthRejectReason;
            LOGW("depth attempt failed: frame=%{public}u code=%{public}d sdk=%{public}d reason=%{public}d errors=%{public}d",
                 static_cast<unsigned>(framesEnqueued_), depthError, meta.depthSdkStatus,
                 meta.depthRejectReason, depthErrors_);
        } else if (!depthSuccessLogged_) {
            depthSuccessLogged_ = true;
            LOGI("depth image acquired: %{public}dx%{public}d frame=%{public}u", meta.depthWidth, meta.depthHeight,
                 static_cast<unsigned>(framesEnqueued_));
        }
    }
    consecutiveInvalid_ = 0;
    lastError_.clear();
    lastSharpness_ = meta.quality.sharpness;
    lastMeanLuma_ = meta.quality.meanLuma;
    lastFrameSharp_ = !meta.quality.blur;
    ++qualitySamples_;
    lumaSum_ += lastMeanLuma_;
    if (meta.quality.blur) {
        ++blurRejects_;
        return;
    }
    ++sharpFrames_;
    if (meta.quality.lowLight) {
        ++samplingStats_.lightRejects;
        return;
    }
    if (imuAngularSpeedLimitRadS_ > 0.0f && imuStats.count >= kImuGateMinSamples &&
        meta.quality.imuAngularSpeedRadS > imuAngularSpeedLimitRadS_) {
        // Issue P0-2 stillness gate: mean |omega| inside the +/-30 ms window
        // exceeds the configured limit. Peak stays in the metadata only.
        ++samplingStats_.imuRejects;
        selection_ = CaptureGate::Decision::kShake;
        return;
    }
    if ((lastRgbNs_ > 0 && meta.rgbTimestampNs > 0 && meta.rgbTimestampNs <= lastRgbNs_) ||
        (framesEnqueued_ && (photoWidth_ != meta.imageWidth || photoHeight_ != meta.imageHeight ||
                             format_ != job.image.format))) {
        DrainLocked("相机格式变化或图像时间不递增，已停止本段");
        return;
    }
    job.meta.frameId = static_cast<uint32_t>(framesEnqueued_);
    const CapturePhase activePhase = phase_;
    const int32_t phaseIndex = activePhase == CapturePhase::kDetail ? 1 : 0;
    job.meta.capturePhase = activePhase;
    job.meta.phaseFrameId = phaseFramesEnqueued_[phaseIndex];
    job.enqueuedNs = MonotonicNs();
    const auto format = job.image.format;
    const FrameMeta accepted = meta;
    if (!writer_->EnqueueFrame(std::move(job))) {
        if (writer_->HasFailed()) {
            DrainLocked(writer_->LastError());
        } else {
            lastError_ = "写入队列已满，请放慢移动";
        }
        return;
    }
    lastAdmissionNs_ = MonotonicNs();
    imageRotationDeg_ = accepted.imageRotationDeg;
    gate_.Accept(accepted, config);
    if (config.mode == CaptureMode::kRoom) {
        const float radius = std::hypot(accepted.pose.t[0] - homePose_[0], accepted.pose.t[2] - homePose_[2]);
        homeMaxRadius_ = std::max(homeMaxRadius_, radius);
        loopClosed_ = loopClosed_ || (homeMaxRadius_ >= kRoomLoopDistanceM && radius <= kRoomReturnDistanceM);
    }
    format_ = format;
    photoWidth_ = accepted.imageWidth;
    photoHeight_ = accepted.imageHeight;
    if (accepted.rgbTimestampNs > 0) {
        lastRgbNs_ = accepted.rgbTimestampNs;
    }
    if (framesEnqueued_++ == 0) {
        frameStartNs_ = accepted.frameTimestampNs;
    }
    ++phaseFramesEnqueued_[phaseIndex];
    if (phaseFramesEnqueued_[phaseIndex] >= config.maxFrames) {
        DrainLocked("");
    }
}

bool CaptureApp::BusyLocked() const
{
    return state_ == CaptureState::kRecording || state_ == CaptureState::kDraining ||
           state_ == CaptureState::kFinishing;
}

void CaptureApp::ResetCaptureStateLocked(CaptureMode mode)
{
    ++generation_;
    mode_ = mode;
    modeConfig_ = ModeConfigFor(mode);
    detailConfig_ = DetailModeConfig();
    modeConfig_.roiSharpnessGate = roiSharpnessGate_;
    detailConfig_.roiSharpnessGate = roiSharpnessGate_;
    phase_ = CapturePhase::kOverall;
    detailStarted_ = false;
    detailReferenceAzimuthDeg_ = 0.0f;
    overallAnchorsFrozen_ = false;
    overallAnchorsSnapshot_ = SceneAnchors{};
    phaseFramesEnqueued_[0] = phaseFramesEnqueued_[1] = 0;
    detailBaseline_ = ProducerCounters{};
    gate_ = CaptureGate{};
    samplingStats_ = CaptureStats{};
    lastAdmissionNs_ = 0;
    selection_ = CaptureGate::Decision::kSkip;
    if (autoImageRotation_) {
        imageRotationDeg_ = 0;
    }
    waitingForImu_ = true;
    imuStartNs_ = lastRgbNs_ = 0;
    format_ = ImageFormat::kUnknown;
    invalidFrames_ = consecutiveInvalid_ = consecutiveUpdateErrors_ = 0;
    photoWidth_ = photoHeight_ = 0;
    terminalError_.clear();
    lastError_.clear();
    bundlePath_.clear();
    framesEnqueued_ = 0;
    lastFrameCount_ = 0;
    blurRejects_ = 0;
    sharpFrames_ = 0;
    qualitySamples_ = 0;
    lastSharpness_ = 0.0f;
    lastMeanLuma_ = 0.0f;
    lastFrameSharp_ = false;
    lumaSum_ = 0.0f;
    committedFps_ = 0;
    frameStartNs_ = 0;
    depthAttempts_ = 0;
    depthErrors_ = 0;
    depthLastErrorCode_ = 0;
    depthFrames_ = 0;
    depthSuccessLogged_ = false;
    depthLastSdkStatus_ = 0;
    depthLastRejectReason_ = 0;
    imuWindow_.Reset();
    lastImuMeanRadS_ = 0.0f;
    lastImuPeakRadS_ = 0.0f;
    lastImuSamples_ = 0;
    // Depth follows the per-capture preference when set, otherwise the mode
    // default (spec v1.2 section 6.2).
    depthEnabled_ = depthSupported_ && (depthRequest_ >= 0 ? (depthRequest_ == 1) : modeConfig_.enableDepth);
    depthRequest_ = -1;
    trackingPauses_ = 0;
    relocalizations_ = 0;
    updateErrors_ = 0;
    updateSkips_ = 0;
    updateDurationCount_ = 0;
    updateDurationHead_ = 0;
    previewTimestampCount_ = 0;
    previewTimestampHead_ = 0;
    committedCoverage_ = CoverageStats{};
    committedCoverage_.sectorsTotal = modeConfig_.sectorCount;
    committedCoverage_.layersTotal = modeConfig_.elevationLayers;
    committedDetailCoverage_ = CoverageStats{};
    committedDetailCoverage_.sectorsTotal = detailConfig_.sectorCount;
    committedDetailCoverage_.layersTotal = detailConfig_.elevationLayers;
    committedOverallFrames_ = 0;
    committedDetailFrames_ = 0;
    committedSharpness_ = 0;
    orbitCenter_.Configure(OrbitConfigFor(modeConfig_));
    anchorMethod_ = "none";
    stopTrackingReason_ = -1;
    assume45cm_ = false;
    anchorPending_ = anchorEstimated_ = false;
    anchorDeadlineNs_ = 0;
    anchorLocked_ = false;
    hasAnchor_ = false;
    anchor_[0] = 0.0f;
    anchor_[1] = 0.0f;
    anchor_[2] = 0.0f;
    anchorRadius_ = kDefaultAnchorRadiusM;
    hasHomePose_ = false;
    homePose_[0] = 0.0f;
    homePose_[1] = 0.0f;
    homePose_[2] = 0.0f;
    homeMaxRadius_ = 0.0f;
    loopClosed_ = false;
    currentAzimuthDeg_ = 0.0f;
    currentElevationDeg_ = 0.0f;
    currentDistanceM_ = 0.0f;
    lastSector_ = lastLayer_ = -1;
    captureStartedNs_ = MonotonicNs();
}

void CaptureApp::PrepareCoverageLocked(FrameMeta &meta)
{
    const ModeConfig &config = ActiveConfigLocked();
    if (config.mode == CaptureMode::kRoom) {
        if (!hasHomePose_) {
            hasHomePose_ = true;
            homePose_[0] = meta.pose.t[0];
            homePose_[1] = meta.pose.t[1];
            homePose_[2] = meta.pose.t[2];
        }
        const float dx = meta.pose.t[0] - homePose_[0];
        const float dy = meta.pose.t[1] - homePose_[1];
        const float dz = meta.pose.t[2] - homePose_[2];
        const float horizontal = std::sqrt(dx * dx + dz * dz);
        meta.azimuthDeg = NormalizeAzimuthDeg(std::atan2(dx, dz) * 180.0f / kPi);
        meta.elevationDeg = 0.0f;
        meta.distanceM = std::sqrt(dx * dx + dy * dy + dz * dz);
        const int32_t sectors = std::max(1, std::min(kRoomSectorCount, config.sectorCount));
        int32_t sector = static_cast<int32_t>(meta.azimuthDeg / (360.0f / static_cast<float>(sectors)));
        sector = std::max(0, std::min(sectors - 1, sector));
        meta.azimuthSector = (horizontal >= kRoomWallDistanceM) ? sector : -1;
        meta.elevationLayer = -1;
        lastSector_ = meta.azimuthSector;
        currentAzimuthDeg_ = meta.azimuthDeg;
        currentElevationDeg_ = meta.elevationDeg;
        currentDistanceM_ = meta.distanceM;
        return;
    }

    if (!hasAnchor_) {
        if (phase_ == CapturePhase::kDetail) {
            return; // never fall back to the 0.45 m assumption for detail
        }
        // No user anchor yet: estimate the object centre 0.45 m along the
        // camera forward axis so coverage guidance still works.
        const float *m = meta.pose.matrix;
        anchor_[0] = meta.pose.t[0] - m[2] * kDefaultAnchorDistanceM;
        anchor_[1] = meta.pose.t[1] - m[6] * kDefaultAnchorDistanceM;
        anchor_[2] = meta.pose.t[2] - m[10] * kDefaultAnchorDistanceM;
        hasAnchor_ = anchorEstimated_ = true;
        anchorRadius_ = kDefaultAnchorRadiusM;
    }
    const float dx = meta.pose.t[0] - anchor_[0];
    const float dy = meta.pose.t[1] - anchor_[1];
    const float dz = meta.pose.t[2] - anchor_[2];
    const float radius = std::sqrt(dx * dx + dy * dy + dz * dz);
    if (radius < 1e-4f) {
        return;
    }
    meta.azimuthDeg = NormalizeAzimuthDeg(std::atan2(dx, dz) * 180.0f / kPi);
    meta.elevationDeg = std::asin(std::max(-1.0f, std::min(1.0f, dy / radius))) * 180.0f / kPi;
    meta.distanceM = radius;
    const int32_t sectors = std::max(1, std::min(12, config.sectorCount));
    int32_t sector = -1;
    if (phase_ == CapturePhase::kDetail) {
        // Detail coverage is a 180-degree front-facing fan around the view
        // direction that locked the surface anchor; positions behind the
        // anchor tangent plane are rejected rather than wrapped around.
        const float relative = RelativeAzimuthDeg(meta.azimuthDeg, detailReferenceAzimuthDeg_);
        sector = SectorForFanAzimuth(relative, sectors, config.coverageAzimuthSpanDeg);
    } else {
        sector = static_cast<int32_t>(meta.azimuthDeg / (360.0f / static_cast<float>(sectors)));
        sector = std::max(0, std::min(sectors - 1, sector));
    }
    meta.azimuthSector = sector;
    meta.elevationLayer = ElevationLayer(config, meta.elevationDeg);
    lastSector_ = sector;
    lastLayer_ = meta.elevationLayer;
    currentAzimuthDeg_ = meta.azimuthDeg;
    currentElevationDeg_ = meta.elevationDeg;
    currentDistanceM_ = meta.distanceM;
}

void CaptureApp::RefreshCoverageLocked()
{
    if (writer_) {
        const CaptureStats overall = writer_->SnapshotPhaseStats(CapturePhase::kOverall, &committedCoverage_);
        const CaptureStats detail = writer_->SnapshotPhaseStats(CapturePhase::kDetail, &committedDetailCoverage_);
        committedOverallFrames_ = overall.framesWritten;
        committedDetailFrames_ = detail.framesWritten;
        lastFrameCount_ = committedOverallFrames_ + committedDetailFrames_;
        const CaptureStats total = writer_->SnapshotStats();
        committedFps_ = total.captureFps;
        depthFrames_ = total.depthFrames;
        committedSharpness_ = overall.sharpnessPassRate;
        committedCoverage_.loopClosed = loopClosed_ && lastFrameCount_ == framesEnqueued_;
        committedDetailCoverage_.loopClosed = false;
    }
}

bool CaptureApp::CoverageReadyLocked() const
{
    return state_ != CaptureState::kFailed && terminalError_.empty() &&
           CoverageReady(committedCoverage_, modeConfig_, committedOverallFrames_);
}

bool CaptureApp::DetailCoverageReadyLocked() const
{
    return state_ != CaptureState::kFailed && terminalError_.empty() && detailStarted_ &&
           CoverageReady(committedDetailCoverage_, detailConfig_, committedDetailFrames_);
}

float CaptureApp::CompletionRatioLocked() const
{
    const float frameRatio = std::min(1.0f, static_cast<float>(committedOverallFrames_) /
                                             std::max(1, modeConfig_.minFramesForReport));
    if (mode_ == CaptureMode::kFree) {
        return frameRatio;
    }
    if (mode_ == CaptureMode::kRoom) {
        const float sectors = std::min(1.0f, committedCoverage_.sectorsHit / 7.0f);
        return std::min(frameRatio, 0.8f * sectors + (committedCoverage_.loopClosed ? 0.2f : 0.0f));
    }
    return std::min(frameRatio, static_cast<float>(committedCoverage_.cellsHit) / CoverageCells(modeConfig_));
}

float CaptureApp::DetailCompletionRatioLocked() const
{
    const float frameRatio = std::min(1.0f, static_cast<float>(committedDetailFrames_) /
                                             std::max(1, detailConfig_.minFramesForReport));
    return std::min(frameRatio,
                    static_cast<float>(committedDetailCoverage_.cellsHit) / CoverageCells(detailConfig_));
}

void CaptureApp::UpdateHintLocked()
{
    using Decision = CaptureGate::Decision;
    const ModeConfig &config = ActiveConfigLocked();
    const bool detail = phase_ == CapturePhase::kDetail;
    const bool stalled = lastAdmissionNs_ > 0 && MonotonicNs() - lastAdmissionNs_ >= 1200000000LL;
    if (state_ == CaptureState::kFailed) {
        hint_ = lastError_.empty() ? "保存未完成，请查看错误" : lastError_;
    } else if (state_ == CaptureState::kFinishing || state_ == CaptureState::kDraining) {
        hint_ = terminalError_.empty() ? "正在保存采集数据…" : terminalError_;
    } else if (state_ == CaptureState::kFinished) {
        hint_ = "已保存，请检查采集帧数和覆盖情况";
    } else if (!sessionReady_ || trackingState_ != 0) {
        hint_ = lastError_.empty() ? "等待 AR 跟踪稳定" : lastError_;
    } else if (state_ != CaptureState::kRecording) {
        hint_ = "AR 已就绪，选择采集类型后开始";
    } else if (anchorPending_) {
        if (detail) {
            hint_ = "对准细节上的同一点，缓慢侧移约 5–8 厘米";
        } else {
            hint_ = mode_ == CaptureMode::kObject && !assume45cm_ ? "对准同一点，缓慢侧移约 15 厘米" : "保持准星对准主体";
        }
    } else if (config.requiresAnchor && !anchorLocked_) {
        hint_ = detail ? "细节锚点未锁定，请对准细节后点击重新定位" : "请对准主体后重新锁定中心";
    } else if (waitingForImu_) {
        hint_ = "等待传感器启动";
    } else if (config.requiresAnchor && currentDistanceM_ > 0 &&
               currentDistanceM_ < config.distanceBandMinM) {
        if (detail) {
            hint_ = "距离 " + Num2f(currentDistanceM_) + " m 小于细节距离带下限 " +
                    Num2f(config.distanceBandMinM) + " m，请稍微后退";
        } else {
            hint_ = "估算距离太近，请往后退一点，回到提示范围后继续采集";
        }
    } else if (config.requiresAnchor && currentDistanceM_ > config.distanceBandMaxM) {
        if (detail) {
            hint_ = "距离 " + Num2f(currentDistanceM_) + " m 超过细节距离带上限 " +
                    Num2f(config.distanceBandMaxM) + " m，请靠近细节";
        } else {
            hint_ = "估算距离太远，请靠近主体，回到提示范围后继续采集";
        }
    } else if (consecutiveInvalid_ > 0) {
        hint_ = lastError_;
    } else if (!detail && mode_ == CaptureMode::kObject && currentDistanceM_ > 0 && lastLayer_ < 0) {
        hint_ = "请从略高于主体的角度环绕，避免垂直俯拍";
    } else if (detail && DetailCoverageReadyLocked()) {
        hint_ = "细节覆盖已达标，可以结束采集";
    } else if (!detail && CoverageReadyLocked()) {
        hint_ = "采集覆盖达标，请回到起点后结束";
    } else if (selection_ == Decision::kShake) {
        hint_ = "手抖或移动过快，请停稳后再拍";
    } else if (stalled && selection_ == Decision::kCellFull) {
        if (detail) {
            hint_ = "当前细节格已收足，请换一侧或从上方斜视内壁补拍";
        } else if (mode_ == CaptureMode::kObject && committedCoverage_.layerMasks[0] != 0xfffu && lastLayer_ != 0) {
            hint_ = "当前格已收足，请降低手机，补拍低位 5–15°";
        } else if (mode_ == CaptureMode::kObject && committedCoverage_.layerMasks[1] != 0xfffu && lastLayer_ != 1) {
            hint_ = "当前格已收足，请移至中位 30–45° 补拍";
        } else if (mode_ == CaptureMode::kObject && committedCoverage_.layerMasks[2] != 0xfffu && lastLayer_ != 2) {
            hint_ = "当前格已收足，请抬高手机，补拍高位 60–75°";
        } else {
            hint_ = "当前格已收足，请移向未亮的扇区";
        }
    } else if (stalled && selection_ == Decision::kRepeat) {
        hint_ = detail ? "当前细节视角已拍过，请缓慢换一个角度" : "当前视角已拍过，请继续绕行，保持目标居中";
    } else if (stalled && selection_ == Decision::kMove) {
        hint_ = detail ? "细节阶段需要真实平移，请向侧面移动至少 1 厘米" : "位置变化太小，请向侧面移动几厘米";
    } else if (detail && selection_ == Decision::kElevation) {
        hint_ = "请回到细节锚点正前方 ±90° 扇形内，并保持仰角 0–85°";
    } else if (selection_ == Decision::kCandidate && qualitySamples_ && !lastFrameSharp_) {
        hint_ = "画面模糊，请放慢移动、对准细节或补光";
    } else if (selection_ == Decision::kCandidate && qualitySamples_ && lastMeanLuma_ < config.lumaMin) {
        hint_ = "光线不足，请补光";
    } else if (selection_ == Decision::kCandidate && qualitySamples_ && lastMeanLuma_ > config.lumaMax) {
        hint_ = "画面过亮，请减少反光";
    } else if (detail) {
        if (committedDetailCoverage_.layerMasks[0] != 0xffu) {
            hint_ = "请从水平或斜视角度补拍细节（0–35°）";
        } else if (committedDetailCoverage_.layerMasks[1] != 0xffu) {
            hint_ = "请从上方斜视内壁或细节（35–85°）补拍";
        } else {
            hint_ = "请换一个方位补拍细节";
        }
    } else if (mode_ == CaptureMode::kRoom) {
        hint_ = committedCoverage_.sectorsHit < 7 ? "请移动到未覆盖的方位，沿墙面扫拍" :
                (!committedCoverage_.loopClosed ? "请回到起点附近" : "请补拍更多不同位置");
    } else if (mode_ == CaptureMode::kObject) {
        const auto &masks = committedCoverage_.layerMasks;
        const char *orbit[] = {"低位 5–15°", "中位 30–45°", "高位 60–75°"};
        hint_ = "请补拍不同方位，达到最少帧数";
        for (int layer = 0; layer < 3; ++layer) {
            if (masks[layer] != 0xfffu) {
                hint_ = std::string(orbit[layer]) + "，补齐未亮扇区";
                break;
            }
        }
    } else {
        hint_ = "缓慢移动，补足未覆盖方向";
    }
}

bool CaptureApp::StartCapture(const std::string &baseDir, const std::string &objectName)
{
    std::string modeName;
    {
        std::lock_guard<std::mutex> lock(mutex_);
        modeName = CaptureModeName(mode_);
    }
    return StartCaptureWithMode(baseDir, objectName, modeName);
}

bool CaptureApp::StartCaptureWithMode(const std::string &baseDir, const std::string &objectName,
                                      const std::string &modeName)
{
    CaptureMode mode;
    {
        std::lock_guard<std::mutex> lock(mutex_);
        mode = mode_;
        if (!modeName.empty() && !ParseCaptureMode(modeName, &mode)) {
            lastError_ = "unknown capture mode: " + modeName;
            return false;
        }
    }

    std::lock_guard<std::mutex> lock(mutex_);
    if (BusyLocked() || !sessionReady_ || paused_ || trackingState_ != ARENGINE_TRACKING_STATE_TRACKING) {
        lastError_ = "请等待跟踪稳定和上次保存完成";
        return false;
    }
    ResetCaptureStateLocked(mode);
    state_ = CaptureState::kIdle;
    CaptureConfig config;
    config.baseDir = baseDir;
    config.objectName = objectName;
    config.mode = mode;
    config.modeConfig = modeConfig_;
    config.detailConfig = detailConfig_;
    config.previewWidth = kPreviewWidth;
    config.previewHeight = kPreviewHeight;
    config.displayWidth = static_cast<int32_t>(surfaceWidth_.load());
    config.displayHeight = static_cast<int32_t>(surfaceHeight_.load());
    config.imageRotationDeg = imageRotationDeg_;
    config.poseRotationDeg = poseRotationDeg_;
    config.orientationSource = autoImageRotation_ ? "grid_assumption" : "manual";
    config.focusMode = focusMode_;
    config.deviceModel = deviceModel_;
    config.osVersion = osVersion_;
    config.photoSource = kImageSource;
    config.photoStreamMode = false;
    config.photoFallbackReason = kSourcePolicy;
    config.depthSupported = depthSupported_;
    // depthEnabled_ already resolves the user preference against the mode default.
    config.depthEnabled = depthEnabled_;
    config.depthCheckStatus = depthCheckStatus_;
    config.imuGateRadS = imuAngularSpeedLimitRadS_;
    config.roiSharpnessGate = roiSharpnessGate_;
    config.minOsVersion = "6.1.1(24)";
    config.jpegQuality = 95;
    config.writerQueueCapacity = kWriterQueueCapacity;

    auto writer = std::make_unique<CaptureWriter>();
    if (!writer->Start(config)) {
        lastError_ = "无法创建采集包 " + writer->LastError();
        return false;
    }
    writer_ = std::move(writer);
    bundlePath_ = writer_->Path();
    state_ = CaptureState::kRecording;
    UpdateHintLocked();
    return true;
}

void CaptureApp::DrainLocked(const std::string &reason)
{
    if (state_ != CaptureState::kRecording) {
        return;
    }
    ++generation_;
    anchorPending_ = false;
    waitingForImu_ = false;
    terminalError_ = reason;
    lastError_ = reason;
    state_ = CaptureState::kDraining;
}

void CaptureApp::BeginDrain()
{
    std::lock_guard<std::mutex> lock(mutex_);
    DrainLocked("");
}

std::string CaptureApp::StopCapture()
{
    std::lock_guard<std::mutex> lock(mutex_);
    if (state_ == CaptureState::kRecording) {
        DrainLocked("");
    }
    if (state_ == CaptureState::kDraining && writer_) {
        RefreshCoverageLocked();
        if (writer_->HasFailed()) {
            terminalError_ = writer_->LastError();
        } else if (!framesEnqueued_ && terminalError_.empty()) {
            terminalError_ = "未采集到有效帧，请检查清晰度和相机配置";
        }
        state_ = CaptureState::kFinishing;
        writer_->RequestFinish(BuildRuntimeInfoLocked(terminalError_.empty()));
    }
    return bundlePath_;
}

std::string CaptureApp::GetStatus()
{
    std::lock_guard<std::mutex> lock(mutex_);
    ExpireAnchorLocked();
    if (writer_) {
        if (state_ == CaptureState::kRecording && writer_->HasFailed()) {
            DrainLocked(writer_->LastError());
        }
        RefreshCoverageLocked();
        if (state_ == CaptureState::kFinishing && writer_->IsFinished()) {
            RefreshCoverageLocked();
            if (writer_->HasFailed() || !terminalError_.empty() || !lastFrameCount_) {
                state_ = CaptureState::kFailed;
                lastError_ = !terminalError_.empty() ? terminalError_ : writer_->LastError();
                if (lastError_.empty()) {
                    lastError_ = "保存失败，数据不完整";
                }
            } else {
                lastError_.clear();
                state_ = CaptureState::kFinished;
            }
            writer_.reset();
        }
    }
    UpdateHintLocked();
    return BuildStatusJsonLocked();
}

int32_t CaptureApp::GetTrackingState()
{
    std::lock_guard<std::mutex> lock(mutex_);
    return trackingState_;
}

void CaptureApp::SetDeviceInfo(const std::string &model, const std::string &osVersion)
{
    std::lock_guard<std::mutex> lock(mutex_);
    if (!model.empty()) {
        deviceModel_ = model;
    }
    if (!osVersion.empty()) {
        osVersion_ = osVersion;
    }
}

bool CaptureApp::SetCaptureMode(const std::string &modeName)
{
    CaptureMode mode;
    if (!ParseCaptureMode(modeName, &mode)) {
        return false;
    }
    std::lock_guard<std::mutex> lock(mutex_);
    if (BusyLocked()) {
        lastError_ = "cannot change capture mode while capturing";
        return false;
    }
    mode_ = mode;
    modeConfig_ = ModeConfigFor(mode);
    UpdateHintLocked();
    return true;
}

bool CaptureApp::SetImageRotation(int32_t deg)
{
    if (deg % 90 != 0) {
        return false;
    }
    const int32_t normalized = ((deg % 360) + 360) % 360;
    std::lock_guard<std::mutex> lock(mutex_);
    if (BusyLocked()) { return false; }
    imageRotationDeg_ = normalized;
    autoImageRotation_ = false;
    LOGI("image rotation override: %{public}d deg", imageRotationDeg_);
    return true;
}

bool CaptureApp::SetPoseRotation(int32_t deg)
{
    if (deg % 90 != 0) {
        return false;
    }
    const int32_t normalized = ((deg % 360) + 360) % 360;
    std::lock_guard<std::mutex> lock(mutex_);
    if (BusyLocked()) { return false; }
    poseRotationDeg_ = normalized;
    LOGI("pose rotation override: %{public}d deg", poseRotationDeg_);
    return true;
}

void CaptureApp::SetImuStart(int64_t imuStartNs)
{
    std::lock_guard<std::mutex> lock(mutex_);
    if (state_ == CaptureState::kRecording || state_ == CaptureState::kDraining) {
        imuStartNs_ = std::max<int64_t>(0, imuStartNs);
        waitingForImu_ = false;
    }
}

bool CaptureApp::SetDepthEnabled(bool enabled)
{
    std::lock_guard<std::mutex> lock(mutex_);
    if (BusyLocked() || (enabled && !depthSupported_)) {
        return false;
    }
    depthRequest_ = enabled ? 1 : 0;
    return true;
}

void CaptureApp::PushImuSample(int64_t timestampNs, float gx, float gy, float gz)
{
    // Called from the ArkTS sensor callback thread; ImuWindow has its own lock
    // so this never blocks the AR worker's main mutex_.
    imuWindow_.Add(timestampNs, gx, gy, gz);
}

bool CaptureApp::SetImuGate(float limitRadS)
{
    if (!std::isfinite(limitRadS) || limitRadS < 0.0f || limitRadS > 5.0f) {
        return false;
    }
    std::lock_guard<std::mutex> lock(mutex_);
    if (BusyLocked()) {
        return false;
    }
    imuAngularSpeedLimitRadS_ = limitRadS;
    return true;
}

bool CaptureApp::SetRoiSharpnessGate(bool enabled)
{
    std::lock_guard<std::mutex> lock(mutex_);
    if (BusyLocked()) {
        return false;
    }
    roiSharpnessGate_ = enabled;
    return true;
}

const ModeConfig &CaptureApp::ActiveConfigLocked() const
{
    return phase_ == CapturePhase::kDetail ? detailConfig_ : modeConfig_;
}

bool CaptureApp::StartAnchorRequestLocked(bool detail, bool assume45cm)
{
    if (state_ != CaptureState::kRecording || paused_ || trackingState_ != 0) {
        return false;
    }
    if (detail) {
        if (phase_ != CapturePhase::kDetail || !detailConfig_.requiresAnchor || anchorPending_ ||
            anchorLocked_ || phaseFramesEnqueued_[1] > 0) {
            return false;
        }
    } else if (phase_ != CapturePhase::kOverall || !modeConfig_.requiresAnchor || framesEnqueued_ ||
               anchorPending_) {
        return false;
    }
    ++generation_;
    anchorPending_ = true;
    anchorLocked_ = anchorEstimated_ = hasAnchor_ = false;
    currentAzimuthDeg_ = 0.0f;
    currentElevationDeg_ = 0.0f;
    currentDistanceM_ = 0;
    lastSector_ = lastLayer_ = -1;
    orbitCenter_.Configure(OrbitConfigFor(detail ? detailConfig_ : modeConfig_));
    anchorMethod_ = "none";
    assume45cm_ = !detail && assume45cm && mode_ == CaptureMode::kObject;
    const bool needsMotion = mode_ == CaptureMode::kObject && !assume45cm_;
    anchorDeadlineNs_ = MonotonicNs() + (needsMotion ? 12000000000LL : 3000000000LL);
    lastError_.clear();
    gate_ = CaptureGate{};
    selection_ = CaptureGate::Decision::kSkip;
    lastAdmissionNs_ = 0;
    return true;
}

bool CaptureApp::LockAnchor(bool assume45cm)
{
    std::lock_guard<std::mutex> lock(mutex_);
    return StartAnchorRequestLocked(false, assume45cm);
}

bool CaptureApp::LockDetailAnchor()
{
    std::lock_guard<std::mutex> lock(mutex_);
    if (phase_ != CapturePhase::kDetail || !detailStarted_) {
        lastError_ = "尚未进入细节阶段";
        return false;
    }
    if (anchorPending_) {
        lastError_ = "正在定位细节锚点";
        return false;
    }
    if (anchorLocked_ || phaseFramesEnqueued_[1] > 0) {
        lastError_ = "细节锚点已锁定，不能重新定位";
        return false;
    }
    if (!StartAnchorRequestLocked(true, false)) {
        lastError_ = "当前无法重新定位细节锚点";
        return false;
    }
    UpdateHintLocked();
    return true;
}

bool CaptureApp::BeginDetailPhase()
{
    std::lock_guard<std::mutex> lock(mutex_);
    if (state_ != CaptureState::kRecording || paused_ || trackingState_ != 0) {
        lastError_ = "当前不在采集中，无法进入细节补拍";
        return false;
    }
    if (mode_ != CaptureMode::kObject || phase_ != CapturePhase::kOverall || detailStarted_) {
        lastError_ = "当前模式或阶段不支持细节补拍";
        return false;
    }
    if (anchorPending_ || !anchorLocked_) {
        lastError_ = "请先完成整体锚点定位";
        return false;
    }
    RefreshCoverageLocked();
    if (!CoverageReadyLocked()) {
        lastError_ = "整体阶段覆盖尚未达标，请先完成整体环绕";
        return false;
    }
    // Freeze the overall anchor and producer counters before switching phases.
    overallAnchorsSnapshot_ = CurrentAnchorsLocked();
    overallAnchorsFrozen_ = true;
    detailBaseline_ = SnapshotProducerCountersLocked();
    phase_ = CapturePhase::kDetail;
    detailStarted_ = true;
    committedDetailCoverage_ = CoverageStats{};
    committedDetailCoverage_.sectorsTotal = detailConfig_.sectorCount;
    committedDetailCoverage_.layersTotal = detailConfig_.elevationLayers;
    committedDetailFrames_ = 0;
    anchorPending_ = false;
    anchorLocked_ = anchorEstimated_ = hasAnchor_ = false;
    anchorMethod_ = "none";
    assume45cm_ = false;
    if (!StartAnchorRequestLocked(true, false)) {
        phase_ = CapturePhase::kOverall;
        detailStarted_ = false;
        overallAnchorsFrozen_ = false;
        detailBaseline_ = ProducerCounters{};
        anchorLocked_ = hasAnchor_ = true;
        anchorMethod_ = overallAnchorsSnapshot_.method;
        lastError_ = "无法开始细节锚点定位，请稍后重试";
        UpdateHintLocked();
        return false;
    }
    lastError_.clear();
    UpdateHintLocked();
    return true;
}

void CaptureApp::ExpireAnchorLocked()
{
    if (anchorPending_ && MonotonicNs() >= anchorDeadlineNs_) {
        anchorPending_ = false;
        ++generation_;
        if (phase_ == CapturePhase::kDetail) {
            lastError_ = "细节锚点定位未完成，请对准细节后点击重新定位";
        } else {
            lastError_ = mode_ == CaptureMode::kObject && !assume45cm_ ?
                "中心定位未完成，请点击重新定位，再对准同一点缓慢侧移" :
                "中心估算超时，请保持准星稳定后重试";
        }
    }
}

void CaptureApp::ResolveAnchor(uint64_t generation, const FramePose &pose, int64_t timestampNs)
{
    std::lock_guard<std::mutex> lock(mutex_);
    ExpireAnchorLocked();
    if (generation != generation_ || !anchorPending_ || state_ != CaptureState::kRecording) {
        return;
    }
    // A depth pixel locates the visible surface, not the centre of the orbit.
    // Freeze one common centre before admitting any observation to the writer.
    if (mode_ == CaptureMode::kObject && !assume45cm_) {
        if (!orbitCenter_.Observe(pose, timestampNs)) {
            return;
        }
        std::copy_n(orbitCenter_.Center(), 3, anchor_);
        anchorMethod_ = "aim_rays";
    } else {
        const bool portrait = mode_ == CaptureMode::kPortrait;
        const float distance = portrait ? 1.25f : kDefaultAnchorDistanceM;
        for (int i = 0; i < 3; ++i) {
            anchor_[i] = pose.t[i] - pose.matrix[4*i + 2] * distance;
        }
        anchorMethod_ = portrait ? "portrait_assumption" : "manual_45cm";
    }
    anchorEstimated_ = anchorLocked_ = hasAnchor_ = true;
    anchorPending_ = false;
    if (phase_ == CapturePhase::kDetail) {
        const float dx = pose.t[0] - anchor_[0];
        const float dz = pose.t[2] - anchor_[2];
        detailReferenceAzimuthDeg_ = NormalizeAzimuthDeg(std::atan2(dx, dz) * 180.0f / kPi);
    }
    FrameMeta initial;
    initial.pose = pose;
    PrepareCoverageLocked(initial);
    gate_ = CaptureGate{};
    consecutiveInvalid_ = 0;
    lastError_.clear();
}

SceneAnchors CaptureApp::CurrentAnchorsLocked() const
{
    SceneAnchors anchors;
    anchors.method = anchorMethod_;
    if (anchorMethod_ == "aim_rays") {
        anchors.rayCount = orbitCenter_.Count();
        anchors.baselineM = orbitCenter_.BaselineM();
        anchors.spreadDeg = orbitCenter_.SpreadDeg();
        anchors.residualM = orbitCenter_.ResidualM();
    }
    anchors.estimated = anchorEstimated_;
    anchors.hasObjectAnchor = hasAnchor_;
    std::copy_n(anchor_, 3, anchors.objectAnchor);
    anchors.approxObjectRadiusM = anchorRadius_;
    anchors.hasHomePose = hasHomePose_;
    std::copy_n(homePose_, 3, anchors.homePose);
    anchors.hasReferenceAzimuth = phase_ == CapturePhase::kDetail && anchorLocked_;
    anchors.referenceAzimuthDeg = detailReferenceAzimuthDeg_;
    return anchors;
}

SceneAnchors CaptureApp::OverallAnchorsLocked() const
{
    return overallAnchorsFrozen_ ? overallAnchorsSnapshot_ : CurrentAnchorsLocked();
}

CaptureApp::ProducerCounters CaptureApp::SnapshotProducerCountersLocked() const
{
    ProducerCounters counters;
    counters.blurRejects = blurRejects_;
    counters.sharpFrames = sharpFrames_;
    counters.qualitySamples = qualitySamples_;
    counters.lumaSum = lumaSum_;
    counters.depthAttempts = depthAttempts_;
    counters.depthErrors = depthErrors_;
    counters.sampling = samplingStats_;
    return counters;
}

CaptureStats CaptureApp::ProducerPhaseStatsLocked(CapturePhase phase) const
{
    const ProducerCounters current = SnapshotProducerCountersLocked();
    ProducerCounters values = current;
    if (detailStarted_) {
        if (phase == CapturePhase::kDetail) {
            values.blurRejects = current.blurRejects - detailBaseline_.blurRejects;
            values.sharpFrames = current.sharpFrames - detailBaseline_.sharpFrames;
            values.qualitySamples = current.qualitySamples - detailBaseline_.qualitySamples;
            values.lumaSum = current.lumaSum - detailBaseline_.lumaSum;
            values.depthAttempts = current.depthAttempts - detailBaseline_.depthAttempts;
            values.depthErrors = current.depthErrors - detailBaseline_.depthErrors;
            values.sampling.lightRejects = current.sampling.lightRejects - detailBaseline_.sampling.lightRejects;
            values.sampling.skipMotion = current.sampling.skipMotion - detailBaseline_.sampling.skipMotion;
            values.sampling.skipDistance = current.sampling.skipDistance - detailBaseline_.sampling.skipDistance;
            values.sampling.skipElevation = current.sampling.skipElevation - detailBaseline_.sampling.skipElevation;
            values.sampling.skipCellFull = current.sampling.skipCellFull - detailBaseline_.sampling.skipCellFull;
            values.sampling.skipRepeat = current.sampling.skipRepeat - detailBaseline_.sampling.skipRepeat;
            values.sampling.imuRejects = current.sampling.imuRejects - detailBaseline_.sampling.imuRejects;
        } else {
            values = detailBaseline_;
        }
    } else if (phase == CapturePhase::kDetail) {
        return CaptureStats{};
    }
    CaptureStats stats;
    stats.blurRejects = values.blurRejects;
    stats.qualitySamples = values.qualitySamples;
    stats.lightRejects = values.sampling.lightRejects;
    stats.skipMotion = values.sampling.skipMotion;
    stats.skipDistance = values.sampling.skipDistance;
    stats.skipElevation = values.sampling.skipElevation;
    stats.skipCellFull = values.sampling.skipCellFull;
    stats.skipRepeat = values.sampling.skipRepeat;
    stats.imuRejects = values.sampling.imuRejects;
    stats.depthAttempts = values.depthAttempts;
    stats.depthErrors = values.depthErrors;
    stats.sharpnessPassRate = values.qualitySamples > 0
        ? static_cast<float>(values.sharpFrames) / static_cast<float>(values.qualitySamples) : 0.0f;
    stats.meanLumaAvg = values.qualitySamples > 0 ? values.lumaSum / static_cast<float>(values.qualitySamples) : 0.0f;
    return stats;
}

CaptureStats CaptureApp::MergeStatsForPhaseLocked(CapturePhase phase) const
{
    CaptureStats stats;
    if (writer_ != nullptr) {
        stats = writer_->SnapshotPhaseStats(phase);
    }
    const CaptureStats producer = ProducerPhaseStatsLocked(phase);
    stats.blurRejects = producer.blurRejects;
    stats.qualitySamples = producer.qualitySamples;
    stats.lightRejects = producer.lightRejects;
    stats.skipMotion = producer.skipMotion;
    stats.skipDistance = producer.skipDistance;
    stats.skipElevation = producer.skipElevation;
    stats.skipCellFull = producer.skipCellFull;
    stats.skipRepeat = producer.skipRepeat;
    stats.depthAttempts = producer.depthAttempts;
    stats.depthErrors = producer.depthErrors;
    // Candidate sharpness pass rate; committed sharpness comes from the writer.
    stats.sharpnessPassRate = producer.sharpnessPassRate;
    stats.meanLumaAvg = producer.meanLumaAvg;
    return stats;
}

CaptureRuntimeInfo CaptureApp::BuildRuntimeInfoLocked(bool completed) const
{
    CaptureRuntimeInfo info;
    info.completed = completed;
    info.stopTrackingReason = stopTrackingReason_;
    info.probe.depthSupported = depthSupported_;
    info.probe.depthCheckStatus = depthCheckStatus_;
    info.probe.depthEnabled = depthEnabled_;
    info.probe.depthAttempts = depthAttempts_;
    info.probe.depthErrors = depthErrors_;
    info.probe.depthLastErrorCode = depthLastErrorCode_;
    info.probe.depthLastSdkStatus = depthLastSdkStatus_;
    info.probe.depthLastRejectReason = depthLastRejectReason_;
    info.error = terminalError_;
    info.probe.actualPhotoWidth = photoWidth_;
    info.probe.actualPhotoHeight = photoHeight_;
    info.probe.fallbackReason = kSourcePolicy;
    info.probe.updateErrors = updateErrors_;
    info.stats = MergeStatsLocked();
    info.coverage = committedCoverage_;
    info.coverage.loopClosed = loopClosed_;
    info.anchors = OverallAnchorsLocked();
    info.overallPhase.present = true;
    info.overallPhase.stats = ProducerPhaseStatsLocked(CapturePhase::kOverall);
    info.overallPhase.coverage = committedCoverage_;
    info.overallPhase.anchors = info.anchors;
    info.detailStarted = detailStarted_;
    if (detailStarted_) {
        info.detailPhase.present = true;
        info.detailPhase.stats = ProducerPhaseStatsLocked(CapturePhase::kDetail);
        info.detailPhase.coverage = committedDetailCoverage_;
        info.detailPhase.anchors = CurrentAnchorsLocked();
    }

    info.imuStartNs = imuStartNs_;
    info.frameStartNs = frameStartNs_;
    // Two different start events cannot establish a sensor clock mapping.
    info.clockAligned = false;
    return info;
}

CaptureStats CaptureApp::MergeStatsLocked() const
{
    CaptureStats stats;
    if (writer_ != nullptr) {
        stats = writer_->SnapshotStats();
    }
    stats.blurRejects = blurRejects_;
    stats.trackingPauses = trackingPauses_;
    stats.relocalizations = relocalizations_;
    stats.invalidFrames = invalidFrames_;
    stats.qualitySamples = qualitySamples_;
    stats.lightRejects = samplingStats_.lightRejects;
    stats.skipMotion = samplingStats_.skipMotion;
    stats.skipDistance = samplingStats_.skipDistance;
    stats.skipElevation = samplingStats_.skipElevation;
    stats.skipCellFull = samplingStats_.skipCellFull;
    stats.skipRepeat = samplingStats_.skipRepeat;
    stats.imuRejects = samplingStats_.imuRejects;
    stats.depthAttempts = depthAttempts_;
    stats.depthErrors = depthErrors_;
    stats.updateMsP50 = UpdatePercentileLocked(0.5f);
    stats.updateMsP95 = UpdatePercentileLocked(0.95f);
    stats.previewFpsAvg = PreviewFpsLocked();
    stats.sharpnessPassRate = SharpnessPassRateLocked();
    stats.meanLumaAvg = qualitySamples_ > 0 ? lumaSum_ / static_cast<float>(qualitySamples_) : 0.0f;
    if (stats.durationMs <= 0 && captureStartedNs_ > 0) {
        stats.durationMs = (MonotonicNs() - captureStartedNs_) / 1000000LL;
    }
    return stats;
}

const char *CaptureApp::ModeLabelLocked() const
{
    switch (modeConfig_.mode) {
        case CaptureMode::kPortrait:
            return "人像";
        case CaptureMode::kRoom:
            return "房间";
        case CaptureMode::kFree:
            return "自由";
        case CaptureMode::kObject:
        default:
            return "物体";
    }
}

float CaptureApp::SharpnessPassRateLocked() const
{
    if (qualitySamples_ <= 0) {
        return 0.0f;
    }
    return static_cast<float>(sharpFrames_) / static_cast<float>(qualitySamples_);
}

void CaptureApp::RecordUpdateDuration(int64_t durationNs)
{
    std::lock_guard<std::mutex> lock(mutex_);
    updateDurationsNs_[updateDurationHead_] = durationNs;
    updateDurationHead_ = (updateDurationHead_ + 1) % kUpdateStatsCapacity;
    if (updateDurationCount_ < kUpdateStatsCapacity) {
        updateDurationCount_++;
    }
    previewTimestampsNs_[previewTimestampHead_] = MonotonicNs();
    previewTimestampHead_ = (previewTimestampHead_ + 1) % kPreviewFpsCapacity;
    if (previewTimestampCount_ < kPreviewFpsCapacity) {
        previewTimestampCount_++;
    }
}

double CaptureApp::UpdatePercentileLocked(float percentile) const
{
    if (updateDurationCount_ <= 0) {
        return 0.0;
    }
    double values[kUpdateStatsCapacity];
    const int32_t count = std::min(updateDurationCount_, kUpdateStatsCapacity);
    for (int32_t i = 0; i < count; ++i) {
        values[i] = static_cast<double>(updateDurationsNs_[i]) / 1000000.0;
    }
    std::sort(values, values + count);
    int32_t index = static_cast<int32_t>(percentile * static_cast<float>(count - 1) + 0.5f);
    index = std::max(0, std::min(count - 1, index));
    return values[index];
}

double CaptureApp::PreviewFpsLocked() const
{
    if (previewTimestampCount_ < 2) {
        return 0.0;
    }
    const int32_t newest = (previewTimestampHead_ - 1 + kPreviewFpsCapacity) % kPreviewFpsCapacity;
    const int32_t oldest = (previewTimestampHead_ - previewTimestampCount_ + kPreviewFpsCapacity) % kPreviewFpsCapacity;
    const int64_t span = previewTimestampsNs_[newest] - previewTimestampsNs_[oldest];
    if (span <= 0) {
        return 0.0;
    }
    return static_cast<double>(previewTimestampCount_ - 1) * 1e9 / static_cast<double>(span);
}

std::string CaptureApp::BuildStatusJsonLocked()
{
    int32_t frames = lastFrameCount_;
    int32_t queueDepth = 0;
    int32_t queueDrops = 0;
    if (writer_ != nullptr) {
        queueDepth = writer_->FramesQueued();
        queueDrops = writer_->QueueDrops();
    }
    const bool coverageReady = CoverageReadyLocked();
    const bool detailCoverageReady = DetailCoverageReadyLocked();
    const bool trackingOk = !trackingPauses_ && !relocalizations_ && terminalError_.empty() &&
                            state_ != CaptureState::kFailed;
    const char *grade = CaptureGrade(committedCoverage_, modeConfig_, committedOverallFrames_, committedSharpness_, trackingOk);
    const ModeConfig &config = ActiveConfigLocked();
    const float bandMin = config.distanceBandMinM;
    const float bandMax = config.distanceBandMaxM;
    bool distanceOk = true;
    if (config.mode == CaptureMode::kObject || config.mode == CaptureMode::kPortrait) {
        distanceOk = currentDistanceM_ <= 0.0f || (currentDistanceM_ >= bandMin && currentDistanceM_ <= bandMax);
    }
    const int32_t sectorsTotal = std::max(1, modeConfig_.sectorCount);
    const float azimuthCoverage =
        360.0f * static_cast<float>(committedCoverage_.sectorsHit) / static_cast<float>(sectorsTotal);
    const int32_t layersTotal = std::max(1, modeConfig_.elevationLayers);
    const int32_t detailSectorsTotal = std::max(1, detailConfig_.sectorCount);
    const int32_t detailLayersTotal = std::max(1, detailConfig_.elevationLayers);
    const int32_t maxTotalFrames = mode_ == CaptureMode::kObject
        ? modeConfig_.maxFrames + detailConfig_.maxFrames : modeConfig_.maxFrames;

    std::ostringstream out;
    out << "{";
    out << "\"state\":\"" << CaptureStateLabel(state_) << "\",";
    out << "\"capturing\":" << (state_ == CaptureState::kRecording ? "true" : "false") << ",";
    out << "\"saving\":" << (state_ == CaptureState::kFinishing || state_ == CaptureState::kDraining ? "true" : "false") << ",";
    out << "\"session_ready\":" << (sessionReady_ && !paused_ ? "true" : "false") << ",";
    out << "\"waiting_for_imu\":" << (waitingForImu_ ? "true" : "false") << ",";
    out << "\"frames_enqueued\":" << framesEnqueued_ << ",";
    out << "\"invalid_frames\":" << invalidFrames_ << ",";
    out << "\"phase\":\"" << CapturePhaseName(phase_) << "\",";
    out << "\"detail_started\":" << (detailStarted_ ? "true" : "false") << ",";
    out << "\"active_layer\":" << lastLayer_ << ",";
    out << "\"active_sector\":" << lastSector_ << ",";
    out << "\"anchor_estimated\":" << (anchorEstimated_ ? "true" : "false") << ",";
    out << "\"anchor_method\":\"" << anchorMethod_ << "\",";
    out << "\"anchor_baseline_m\":" << Num2f(orbitCenter_.BaselineM()) << ",";
    out << "\"anchor_pending\":" << (anchorPending_ ? "true" : "false") << ",";
    out << "\"layer_masks\":[" << committedCoverage_.layerMasks[0] << "," << committedCoverage_.layerMasks[1]
        << "," << committedCoverage_.layerMasks[2] << "],";
    out << "\"cells_hit\":" << committedCoverage_.cellsHit << ",";
    out << "\"cells_total\":" << CoverageCells(modeConfig_) << ",";
    out << "\"frames\":" << frames << ",";
    out << "\"overall_frames\":" << committedOverallFrames_ << ",";
    out << "\"target_frames\":" << modeConfig_.targetFrames << ",";
    out << "\"max_frames\":" << modeConfig_.maxFrames << ",";
    out << "\"detail_frames\":" << committedDetailFrames_ << ",";
    out << "\"detail_frames_enqueued\":" << phaseFramesEnqueued_[1] << ",";
    out << "\"detail_min_frames\":" << detailConfig_.minFramesForReport << ",";
    out << "\"detail_target_frames\":" << detailConfig_.targetFrames << ",";
    out << "\"detail_max_frames\":" << detailConfig_.maxFrames << ",";
    out << "\"detail_cells_hit\":" << committedDetailCoverage_.cellsHit << ",";
    out << "\"detail_cells_total\":" << (detailConfig_.sectorCount * detailConfig_.elevationLayers) << ",";
    out << "\"detail_layer_masks\":[" << committedDetailCoverage_.layerMasks[0] << ","
        << committedDetailCoverage_.layerMasks[1] << "],";
    out << "\"detail_sectors_hit\":" << committedDetailCoverage_.sectorsHit << ",";
    out << "\"detail_sectors_total\":" << detailSectorsTotal << ",";
    out << "\"detail_layers_hit\":" << committedDetailCoverage_.layersHit << ",";
    out << "\"detail_layers_total\":" << detailLayersTotal << ",";
    out << "\"detail_completion_ratio\":" << Num2f(DetailCompletionRatioLocked()) << ",";
    out << "\"detail_coverage_ready\":" << (detailCoverageReady ? "true" : "false") << ",";
    out << "\"max_total_frames\":" << maxTotalFrames << ",";
    out << "\"capture_mode\":\"" << CaptureModeName(modeConfig_.mode) << "\",";
    out << "\"mode_label\":\"" << ModeLabelLocked() << "\",";
    out << "\"bundle_path\":\"" << JsonEscape(bundlePath_) << "\",";
    out << "\"last_error\":\"" << JsonEscape(lastError_) << "\",";
    out << "\"tracking_state\":" << trackingState_ << ",";
    out << "\"tracking_reason\":" << trackingReason_ << ",";
    out << "\"tracking_interrupted\":" << (trackingPauses_ > 0 ? "true" : "false") << ",";
    out << "\"tracking_state_label\":\"" << TrackingStateLabel(trackingState_) << "\",";
    out << "\"photo_stream_available\":false,\"photo_stream_ok\":false,\"photo_fallback\":true,";
    out << "\"photo_fallback_reason\":\"" << kSourcePolicy << "\",\"photo_requested_wh\":[0,0],";
    out << "\"photo_wh\":[" << photoWidth_ << "," << photoHeight_ << "],";
    out << "\"depth_supported\":" << (depthSupported_ ? "true" : "false") << ",";
    out << "\"depth_enabled\":" << (depthEnabled_ ? "true" : "false") << ",";
    out << "\"depth_frames\":" << depthFrames_ << ",";
    out << "\"depth_attempts\":" << depthAttempts_ << ",";
    out << "\"depth_errors\":" << depthErrors_ << ",";
    out << "\"depth_error_code\":" << depthLastErrorCode_ << ",";
    out << "\"depth_probe_available\":" << (depthProbeAvailable_ ? "true" : "false") << ",";
    out << "\"depth_probe_status\":" << depthProbeStatus_ << ",";
    out << "\"depth_probe_wh\":[" << depthProbeWidth_ << "," << depthProbeHeight_ << "],";
    out << "\"depth_ever_available\":" << (depthEverAvailable_ ? "true" : "false") << ",";
    out << "\"depth_sdk_status\":" << depthLastSdkStatus_ << ",";
    out << "\"depth_reject_reason\":" << depthLastRejectReason_ << ",";
    out << "\"imu_angular_speed_rad_s\":" << Num2f(lastImuMeanRadS_) << ",";
    out << "\"imu_angular_speed_max_rad_s\":" << Num2f(lastImuPeakRadS_) << ",";
    out << "\"imu_samples\":" << lastImuSamples_ << ",";
    out << "\"imu_gate_rad_s\":" << Num2f(imuAngularSpeedLimitRadS_) << ",";
    out << "\"imu_rejects\":" << samplingStats_.imuRejects << ",";
    out << "\"roi_sharpness_gate\":" << (roiSharpnessGate_ ? "true" : "false") << ",";
    out << "\"image_rotation_deg\":" << imageRotationDeg_ << ",";
    out << "\"pose_rotation_deg\":" << poseRotationDeg_ << ",";
    out << "\"focus_mode\":\"" << JsonEscape(focusMode_) << "\",";
    out << "\"sharpness\":" << Num2f(lastSharpness_) << ",";
    out << "\"mean_luma\":" << Num2f(lastMeanLuma_) << ",";
    out << "\"is_sharp\":" << (lastFrameSharp_ ? "true" : "false") << ",";
    out << "\"quality_candidates\":" << qualitySamples_ << ",";
    out << "\"light_rejects\":" << samplingStats_.lightRejects << ",";
    out << "\"blur_rejects\":" << blurRejects_ << ",";
    out << "\"distance_m\":" << Num2f(currentDistanceM_) << ",";
    out << "\"distance_ok\":" << (distanceOk ? "true" : "false") << ",";
    out << "\"distance_min_m\":" << Num2f(bandMin) << ",";
    out << "\"distance_max_m\":" << Num2f(bandMax) << ",";
    out << "\"azimuth_deg\":" << Num2f(currentAzimuthDeg_) << ",";
    out << "\"elevation_deg\":" << Num2f(currentElevationDeg_) << ",";
    out << "\"azimuth_coverage_deg\":" << Num2f(azimuthCoverage) << ",";
    out << "\"sectors_hit\":" << committedCoverage_.sectorsHit << ",";
    out << "\"sectors_total\":" << sectorsTotal << ",";
    out << "\"layers_hit\":" << committedCoverage_.layersHit << ",";
    out << "\"layers_total\":" << layersTotal << ",";
    out << "\"completion_ratio\":" << Num2f(CompletionRatioLocked()) << ",";
    out << "\"coverage_ready\":" << (coverageReady ? "true" : "false") << ",";
    out << "\"anchor_locked\":" << (anchorLocked_ ? "true" : "false") << ",";
    out << "\"loop_closed\":" << (committedCoverage_.loopClosed ? "true" : "false") << ",";
    out << "\"capture_fps\":" << Num2(committedFps_) << ",";
    out << "\"preview_fps\":" << Num2(PreviewFpsLocked()) << ",";
    out << "\"update_ms_p50\":" << Num2(UpdatePercentileLocked(0.5f)) << ",";
    out << "\"update_ms_p95\":" << Num2(UpdatePercentileLocked(0.95f)) << ",";
    out << "\"writer_queue_depth\":" << queueDepth << ",";
    out << "\"writer_queue_drops\":" << queueDrops << ",";
    out << "\"photo_timeouts\":" << 0 << ",";
    out << "\"quality_grade\":\"" << grade << "\",";
    out << "\"hint\":\"" << JsonEscape(hint_) << "\"";
    out << "}";
    return out.str();
}

} // namespace ARCapture
