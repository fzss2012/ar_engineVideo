/*
 * Copyright (c) 2026
 * Licensed under the Apache License, Version 2.0.
 */

#ifndef AR_CAPTURE_APP_H
#define AR_CAPTURE_APP_H

#include "app_napi.h"
#include "capture_render_manager.h"
#include "capture_types.h"
#include "capture_gate.h"
#include "imu_window.h"
#include "orbit_center.h"
#include "roi_metrics.h"
#include "capture_writer.h"
#include "task_queue.h"

#include <ar/ar_engine_core.h>

#include <atomic>
#include <cstdint>
#include <memory>
#include <mutex>
#include <string>
#include <vector>

namespace ARCapture {

// Draining stops the producer while ArkTS closes the independent IMU file.
// Finishing waits for the writer to commit the images, ledger and manifest.
enum class CaptureState : int32_t {
    kIdle = 0,
    kRecording = 1,
    kFinishing = 2,
    kFinished = 3,
    kDraining = 4,
    kFailed = 5,
};

class CaptureApp : public AppNapi {
public:
    explicit CaptureApp(std::string &id);
    ~CaptureApp() override;

    // AppNapi lifecycle.
    void OnStart(const ConfigParams &params) override;
    void OnUpdate() override;
    void OnPause() override;
    void OnResume() override;
    void OnStop() override;

    void OnSurfaceCreated(OH_NativeXComponent *component, void *window) override;
    void OnSurfaceChanged(OH_NativeXComponent *component, void *window) override;
    void OnSurfaceDestroyed(OH_NativeXComponent *component, void *window) override;

    // Capture control.
    bool StartCapture(const std::string &baseDir, const std::string &objectName) override;
    bool StartCaptureWithMode(const std::string &baseDir, const std::string &objectName,
                              const std::string &modeName) override;
    void BeginDrain() override;
    std::string StopCapture() override;
    std::string GetStatus() override;
    int32_t GetTrackingState() override;
    void SetDeviceInfo(const std::string &model, const std::string &osVersion) override;
    bool SetCaptureMode(const std::string &modeName) override;
    bool LockAnchor(bool assume45cm = false) override;
    bool BeginDetailPhase() override;
    bool LockDetailAnchor() override;
    bool SetImageRotation(int32_t deg) override;
    bool SetPoseRotation(int32_t deg) override;
    bool SetDepthEnabled(bool enabled) override;
    void SetImuStart(int64_t imuStartNs) override;
    // Issue P0-2 / P0-3: gyroscope samples forwarded from the ArkTS sensor
    // callback (rad/s, sensor ns) and optional quality gates.
    void PushImuSample(int64_t timestampNs, float gx, float gy, float gz) override;
    bool SetImuGate(float limitRadS) override;
    bool SetRoiSharpnessGate(bool enabled) override;

private:
    // Session / render.
    void CreateSession();
    void ReleaseSession();
    void TryInitializeRender();
    void UpdateDisplayGeometryIfNeeded(AREngine_ARSession *session);
    bool ConfigureSession(bool withDepth);
    void SetSessionError(const std::string &message);

    // The worker owns session_ and frame_. NAPI only reads locked snapshots.
    void ProcessFrame();
    void UpdateTrackingState();
    // Polls AcquireDepthImage16Bits while no capture is running so the HUD and
    // hilog can show whether the AR Engine depth pipeline is producing frames
    // (1009200001 is an API failure, not a per-frame "not ready" hint).
    void ProbeDepthAvailability();
    bool ReadFrameCore(AREngine_ARCamera *camera, FrameMeta &meta);
    void ReadDepthAndConfidence(FrameJob &job, int32_t &depthError);
    bool ReadReferenceIntrinsics(AREngine_ARCamera *camera, CameraIntrinsics &out);
    void RejectFrame(uint64_t generation, const std::string &reason, bool fatal);
    void DrainLocked(const std::string &reason);
    bool BusyLocked() const;
    void ResetCaptureStateLocked(CaptureMode mode);
    void UpdateTrackingTransition(int32_t state, int32_t reason);
    void ResolveAnchor(uint64_t generation, const FramePose &pose, int64_t timestampNs);
    void ExpireAnchorLocked();
    bool StartAnchorRequestLocked(bool detail, bool assume45cm);
    const ModeConfig &ActiveConfigLocked() const;
    SceneAnchors CurrentAnchorsLocked() const;
    SceneAnchors OverallAnchorsLocked() const;

    // Coverage is computed in the writer on the committed prefix.
    void PrepareCoverageLocked(FrameMeta &meta);
    void RefreshCoverageLocked();
    bool CoverageReadyLocked() const;
    bool DetailCoverageReadyLocked() const;
    float CompletionRatioLocked() const;
    float DetailCompletionRatioLocked() const;
    void UpdateHintLocked();

    // Status helpers.
    CaptureRuntimeInfo BuildRuntimeInfoLocked(bool completed) const;
    CaptureStats MergeStatsLocked() const;
    CaptureStats MergeStatsForPhaseLocked(CapturePhase phase) const;
    CaptureStats ProducerPhaseStatsLocked(CapturePhase phase) const;
    struct ProducerCounters {
        int32_t blurRejects = 0;
        int32_t sharpFrames = 0;
        int32_t qualitySamples = 0;
        float lumaSum = 0.0f;
        int32_t depthAttempts = 0;
        int32_t depthErrors = 0;
        CaptureStats sampling;
    };
    ProducerCounters SnapshotProducerCountersLocked() const;
    std::string BuildStatusJsonLocked();
    const char *ModeLabelLocked() const;
    void RecordUpdateDuration(int64_t durationNs);
    double UpdatePercentileLocked(float percentile) const;
    double PreviewFpsLocked() const;
    float SharpnessPassRateLocked() const;

    AREngine_ARSession *session_ = nullptr;
    AREngine_ARFrame *frame_ = nullptr;
    bool sessionResumed_ = false;
    CaptureRenderManager render_;
    TaskQueue taskQueue_;
    std::atomic<bool> paused_{false};
    std::atomic<bool> updateInFlight_{false};

    std::atomic<uint64_t> surfaceWidth_{1080};
    std::atomic<uint64_t> surfaceHeight_{1920};
    std::atomic<void *> surfaceWindow_{nullptr};
    int32_t rotation_ = 0;
    AREngine_ARPoseType displayRotation_ = ARENGINE_POSE_TYPE_IDENTITY;
    int32_t appliedSurfaceWidth_ = 0;
    int32_t appliedSurfaceHeight_ = 0;
    int32_t appliedRotation_ = -1;

    // Only synchronous CameraImage observations are admitted in this profile.
    bool sessionReady_ = false;
    int32_t photoWidth_ = 0;
    int32_t photoHeight_ = 0;
    ImageFormat format_ = ImageFormat::kUnknown;
    int64_t lastRgbNs_ = 0;
    std::string focusMode_ = "UNKNOWN";
    uint64_t generation_ = 0;
    bool waitingForImu_ = false;
    std::string terminalError_;
    int32_t invalidFrames_ = 0;
    int32_t consecutiveInvalid_ = 0;
    int32_t consecutiveUpdateErrors_ = 0;
    CaptureGate gate_;
    CaptureGate::Decision selection_ = CaptureGate::Decision::kSkip;
    CaptureStats samplingStats_;
    int64_t lastAdmissionNs_ = 0;

    // Depth capability (P1-2).
    bool depthSupported_ = false;
    int32_t depthCheckStatus_ = 0;
    bool depthEnabled_ = false;
    // -1 = follow the mode default, 0 = off, 1 = on (user toggle in the UI).
    int32_t depthRequest_ = -1;
    int32_t depthAttempts_ = 0;
    int32_t depthErrors_ = 0;
    int32_t depthLastErrorCode_ = 0;
    int32_t depthFrames_ = 0;
    bool depthProbeAvailable_ = false;
    bool depthEverAvailable_ = false;
    int32_t depthProbeStatus_ = 0;
    int32_t depthProbeWidth_ = 0;
    int32_t depthProbeHeight_ = 0;
    int64_t depthProbeLastNs_ = 0;
    bool depthSuccessLogged_ = false;

    mutable std::mutex mutex_;
    std::unique_ptr<CaptureWriter> writer_;
    CaptureState state_ = CaptureState::kIdle;
    std::string lastError_;
    std::string bundlePath_;
    std::string deviceModel_ = "unknown";
    std::string osVersion_ = "HarmonyOS";

    CaptureMode mode_ = CaptureMode::kObject;
    ModeConfig modeConfig_ = ModeConfigFor(CaptureMode::kObject);
    ModeConfig detailConfig_ = DetailModeConfig();
    CapturePhase phase_ = CapturePhase::kOverall;
    bool detailStarted_ = false;
    SceneAnchors overallAnchorsSnapshot_;
    bool overallAnchorsFrozen_ = false;
    int32_t phaseFramesEnqueued_[2] = {0, 0};
    float detailReferenceAzimuthDeg_ = 0.0f;
    ProducerCounters detailBaseline_;
    int32_t imageRotationDeg_ = 0; // counter-clockwise, intrinsics vs image
    int32_t poseRotationDeg_ = 0;
    bool autoImageRotation_ = true;
    int64_t imuStartNs_ = 0;
    int64_t frameStartNs_ = 0;

    // Tracking.
    int32_t trackingState_ = 2;
    int32_t trackingReason_ = 0;
    int32_t trackingPauses_ = 0;
    int32_t relocalizations_ = 0;

    // Frame statistics.
    int32_t framesEnqueued_ = 0;
    int32_t lastFrameCount_ = 0;
    int32_t blurRejects_ = 0;
    int32_t sharpFrames_ = 0;
    int32_t qualitySamples_ = 0;
    float lastSharpness_ = 0.0f;
    float lastMeanLuma_ = 0.0f;
    bool lastFrameSharp_ = false;
    float lumaSum_ = 0.0f;
    double committedFps_ = 0;
    int64_t captureStartedNs_ = 0;
    int32_t updateErrors_ = 0;
    int32_t updateSkips_ = 0;
    int64_t updateDurationsNs_[240] = {0};
    int32_t updateDurationCount_ = 0;
    int32_t updateDurationHead_ = 0;
    int64_t previewTimestampsNs_[120] = {0};
    int32_t previewTimestampCount_ = 0;
    int32_t previewTimestampHead_ = 0;

    // Coverage (object/portrait: anchor sphere; room: wall sectors + loop).
    OrbitCenter orbitCenter_;
    bool assume45cm_ = false;
    std::string anchorMethod_ = "none";
    int32_t stopTrackingReason_ = -1;
    bool anchorLocked_ = false;
    bool anchorPending_ = false;
    bool anchorEstimated_ = false;
    int64_t anchorDeadlineNs_ = 0;
    bool hasAnchor_ = false;
    float anchor_[3] = {0.0f, 0.0f, 0.0f};
    float anchorRadius_ = 0.12f;
    bool hasHomePose_ = false;
    float homePose_[3] = {0.0f, 0.0f, 0.0f};
    float homeMaxRadius_ = 0.0f;
    bool loopClosed_ = false;
    float currentAzimuthDeg_ = 0.0f;
    float currentElevationDeg_ = 0.0f;
    float currentDistanceM_ = 0.0f;
    CoverageStats committedCoverage_;
    CoverageStats committedDetailCoverage_;
    int32_t committedOverallFrames_ = 0;
    int32_t committedDetailFrames_ = 0;
    int32_t lastSector_ = -1;
    int32_t lastLayer_ = -1;
    std::string hint_ = "等待 AR 跟踪";

    float committedSharpness_ = 0.0f;

    // Issue P0-2 / P0-3 / P1-1 state.
    ImuWindow imuWindow_;
    float imuAngularSpeedLimitRadS_ = 0.0f; // 0 disables the IMU stillness gate
    bool roiSharpnessGate_ = false;
    float lastImuMeanRadS_ = 0.0f;
    float lastImuPeakRadS_ = 0.0f;
    int32_t lastImuSamples_ = 0;
    int32_t depthLastSdkStatus_ = 0;
    int32_t depthLastRejectReason_ = 0;
};

} // namespace ARCapture

#endif // AR_CAPTURE_APP_H
