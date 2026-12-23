/*
 * Copyright (c) 2026
 * Licensed under the Apache License, Version 2.0.
 */

#ifndef AR_CAPTURE_WRITER_H
#define AR_CAPTURE_WRITER_H

#include "capture_types.h"

#include <cstdint>
#include <condition_variable>
#include <deque>
#include <fstream>
#include <mutex>
#include <string>
#include <thread>

namespace ARCapture {

// Everything the writer needs to create the bundle and to describe the
// session in manifest.json. Filled by CaptureApp at StartCapture time.
struct CaptureConfig {
    std::string baseDir;       // app files directory
    std::string objectName;    // user supplied name, sanitised before use
    CaptureMode mode = CaptureMode::kObject;
    ModeConfig modeConfig;
    // Detail profile used only when a detail frame (CapturePhase::kDetail)
    // arrives; v1.2 captures never read it.
    ModeConfig detailConfig;

    int32_t requestedPhotoWidth = 0;
    int32_t requestedPhotoHeight = 0;
    int32_t previewWidth = 0;
    int32_t previewHeight = 0;
    int32_t displayWidth = 0;
    int32_t displayHeight = 0;

    int32_t imageRotationDeg = 0;  // counter-clockwise, intrinsics <-> image
    int32_t poseRotationDeg = 0;   // 0 => unmodified AR camera pose
    std::string orientationSource = "config"; // "config" | "probe" | "manual" | "grid_assumption"
    std::string focusMode = "UNKNOWN";

    std::string deviceModel = "unknown";
    std::string osVersion = "HarmonyOS";
    std::string arEngineVersion = "unknown";
    std::string minOsVersion = "6.1.0(23)";

    std::string photoSource = "arengine_camera_image_capi";
    bool photoStreamMode = false;
    std::string photoFallbackReason = "camera_image_baseline";
    int32_t photoStreamError = 0;

    bool depthSupported = false;
    bool depthEnabled = false;
    int32_t depthCheckStatus = 0;

    // Issue P0-2 / P0-3 quality gates recorded in the manifest. The IMU gate
    // limit is 0 when disabled; the ROI gate switches the blur basis from the
    // full-frame centre ROI to quality.roi_sharpness.
    float imuGateRadS = 0.0f;
    bool roiSharpnessGate = false;

    int32_t jpegQuality = 95;
    int32_t writerQueueCapacity = 3;
};

// Asynchronous bundle writer (spec v1.2 P0-2 / P1-5).
//
// Raw frame jobs go through a bounded queue. The single consumer decodes,
// stages payloads and appends one journal line per committed observation.
// IsFinished reports thread completion. Callers must also check HasFailed.
class CaptureWriter {
public:
    CaptureWriter();
    ~CaptureWriter();

    CaptureWriter(const CaptureWriter &) = delete;
    CaptureWriter &operator=(const CaptureWriter &) = delete;

    // Creates <baseDir>/capture_<name>_<timestamp>/, the images/depth/
    // confidence directories, frames.jsonl and the initial manifest, then
    // starts the writer thread.
    bool Start(const CaptureConfig &config);

    // Non-blocking. Takes ownership of the frame. Returns false when the queue
    // is full or the writer is finishing; the caller records the drop.
    bool EnqueueFrame(FrameJob &&job);

    // Asynchronous finish: drains the queue, writes the
    // final manifest, then marks the writer finished.
    void RequestFinish(const CaptureRuntimeInfo &runtime);

    // Synchronous best-effort finish without waiting for queued frames. Used
    // by the destructor and by error paths.
    void Abort();

    // Blocks until the writer thread has finished (or the timeout expires).
    void WaitFinished(int64_t timeoutMs = -1);

    bool IsStarted() const;
    bool IsFinished() const;
    bool HasFailed() const;
    std::string LastError() const;
    const std::string &Path() const;

    int32_t FramesWritten() const;
    int32_t FramesQueued() const;
    int32_t QueueDrops() const;
    // Optional coverage and frame counters refer to the same commit.
    CaptureStats SnapshotStats(CoverageStats *coverage = nullptr) const;
    // Committed counters and coverage for one phase; producer-side fields are
    // left at zero and filled by CaptureApp for status/manifest.
    CaptureStats SnapshotPhaseStats(CapturePhase phase, CoverageStats *coverage = nullptr) const;

private:
    void WorkerLoop();
    bool ProcessJob(const FrameJob &job);
    bool CommitFrame(const FrameJob &job, const RgbImage &rgb);
    bool Fail(const std::string &reason);
    bool WriteManifest(bool finished, const CaptureRuntimeInfo &runtime);
    std::string BuildManifest(bool finished, const CaptureRuntimeInfo &runtime) const;
    std::string BuildFrameJson(const FrameJob &job) const;
    std::string BuildPhaseJson(CapturePhase phase, bool finished, const CaptureRuntimeInfo &runtime) const;
    CaptureStats ManifestPhaseStats(CapturePhase phase, bool finished, const CaptureRuntimeInfo &runtime) const;
    const ModeConfig &ConfigForPhase(CapturePhase phase) const;
    void Finish(CaptureRuntimeInfo runtime);

    CaptureConfig config_;
    CaptureRuntimeInfo runtime_;
    std::string path_;
    std::string sessionId_;
    std::string createdAtUtc_;
    std::ofstream framesFile_;

    mutable std::mutex mutex_;
    std::condition_variable cv_;
    std::deque<FrameJob> queue_;
    std::thread worker_;
    bool started_ = false;
    bool stopRequested_ = false;
    bool finished_ = false;
    bool finalizing_ = false;
    std::string lastError_;
    CoverageStats coverage_;
    CoverageStats detailCoverage_;

    // Writer-thread-owned state (only touched inside WorkerLoop/ProcessJob).
    int32_t imageWidth_ = 0;
    int32_t imageHeight_ = 0;
    int32_t depthWidth_ = 0;
    int32_t depthHeight_ = 0;
    bool depthPresent_ = false;
    bool intrinsicsScaled_ = false;
    ImageFormat format_ = ImageFormat::kUnknown;
    std::string imageSource_;
    int32_t imageRotationDeg_ = 0;
    int32_t poseRotationDeg_ = 0;
    // AR Engine intrinsics reference size (pre rotation/scaling) and pose frame
    // of the frames that were actually encoded; captured from the first frame.
    int32_t referenceWidth_ = 0;
    int32_t referenceHeight_ = 0;
    std::string poseFrame_ = "sensor";
    int32_t depthFrames_ = 0;
    int32_t confidenceFrames_ = 0;
    int64_t photoLatencySumNs_ = 0;
    int32_t photoLatencyCount_ = 0;
    int64_t photoLatencyMaxNs_ = 0;
    int64_t startedAtMs_ = 0;
    int64_t firstFrameNs_ = 0;
    int64_t lastFrameNs_ = 0;
    float lumaSum_ = 0.0f;
    int32_t sharpFrames_ = 0;

    // Per-phase committed counters (guarded by mutex_ after each commit; also
    // read by the writer thread while finalising).
    struct PhaseCommitted {
        int32_t frames = 0;
        int32_t framesEnqueued = 0;
        int32_t sharpFrames = 0;
        int32_t depthFrames = 0;
        int32_t confidenceFrames = 0;
        float lumaSum = 0.0f;
        int64_t firstFrameNs = 0;
        int64_t lastFrameNs = 0;
    };
    PhaseCommitted phaseCommitted_[2];
    CapturePhase lastCommittedPhase_ = CapturePhase::kOverall;

    // Shared counters (guarded by mutex_).
    int32_t framesWritten_ = 0;
    int32_t queueDrops_ = 0;
    int32_t framesEnqueued_ = 0;
    std::uintmax_t journalSize_ = 0;
};

} // namespace ARCapture

#endif // AR_CAPTURE_WRITER_H
