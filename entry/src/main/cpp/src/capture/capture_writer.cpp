/*
 * Copyright (c) 2026
 * Licensed under the Apache License, Version 2.0.
 */

#include "capture_writer.h"

#include "capture_geometry.h"
#include "coverage_policy.h"
#include "image_utils.h"
#include "png_writer.h"
#include "utils/log.h"

#include <algorithm>
#include <cctype>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <ctime>
#include <filesystem>
#include <fstream>
#include <iomanip>
#include <mutex>
#include <sstream>
#include <string>
#include <system_error>
#include <thread>
#include <utility>

#include "stb_image_write.h"

namespace ARCapture {
namespace {

// Keep metric anchors precise enough to recompute coverage offline.
constexpr int32_t kManifestPrecision = 6;
constexpr int32_t kFramePrecision = 8;

double SafeDouble(double value)
{
    return std::isfinite(value) ? value : 0.0;
}

const char *JsonBool(bool value)
{
    return value ? "true" : "false";
}

std::string JsonEscape(const std::string &value)
{
    std::string out;
    out.reserve(value.size() + 8);
    for (unsigned char character : value) {
        switch (character) {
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
                if (character < 0x20) {
                    char buffer[8] = {0};
                    std::snprintf(buffer, sizeof(buffer), "\\u%04x", static_cast<unsigned>(character));
                    out += buffer;
                } else {
                    out += static_cast<char>(character);
                }
                break;
        }
    }
    return out;
}

std::string SanitizeObjectName(const std::string &name)
{
    std::string out;
    out.reserve(name.size());
    for (char character : name) {
        if (std::isalnum(static_cast<unsigned char>(character)) || character == '_' || character == '-') {
            out += character;
        } else {
            out += '_';
        }
        if (out.size() >= 40) {
            break;
        }
    }
    if (out.empty()) {
        out = "object";
    }
    return out;
}

std::string NowUtc()
{
    const std::time_t now = std::time(nullptr);
    std::tm tm{};
    gmtime_r(&now, &tm);
    char buffer[32] = {0};
    std::strftime(buffer, sizeof(buffer), "%Y-%m-%dT%H:%M:%SZ", &tm);
    return buffer;
}

std::string NowLocalCompact()
{
    const std::time_t now = std::time(nullptr);
    std::tm tm{};
    localtime_r(&now, &tm);
    char buffer[24] = {0};
    std::strftime(buffer, sizeof(buffer), "%Y%m%d_%H%M%S", &tm);
    return buffer;
}

int64_t NowMs()
{
    return std::chrono::duration_cast<std::chrono::milliseconds>(
               std::chrono::system_clock::now().time_since_epoch())
        .count();
}

const char *ModeName(CaptureMode mode)
{
    switch (mode) {
        case CaptureMode::kObject:
            return "object";
        case CaptureMode::kPortrait:
            return "portrait";
        case CaptureMode::kRoom:
            return "room";
        case CaptureMode::kFree:
            return "free";
        default:
            return "object";
    }
}

// image_rotation_deg is always one of 0/90/180/270 in the contract.
int32_t NormalizeRotation(int32_t degrees)
{
    int32_t value = degrees % 360;
    if (value < 0) {
        value += 360;
    }
    if (value % 90 != 0) {
        value = ((value + 45) / 90 * 90) % 360;
    }
    return value;
}

const char *TrackingStateName(int32_t state)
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

const char *TrackingReasonName(int32_t reason)
{
    switch (reason) {
        // AREngine_ARTrackingStateReason: NONE / EXCESSIVE_MOTION /
        // INSUFFICIENT_FEATURES. Kept numeric so this file does not need the
        // AR Engine headers beyond image_utils.h.
        case 0:
            return "NONE";
        case 1:
            return "EXCESSIVE_MOTION";
        case 2:
            return "INSUFFICIENT_FEATURES";
        default:
            return "UNKNOWN";
    }
}

void JsonNumber(std::ostringstream &out, double value, int32_t precision)
{
    out << std::fixed << std::setprecision(precision) << SafeDouble(value);
}

void JsonNumberArray(std::ostringstream &out, const float *values, size_t count, int32_t precision)
{
    out << "[";
    for (size_t index = 0; index < count; ++index) {
        if (index != 0) {
            out << ",";
        }
        JsonNumber(out, values[index], precision);
    }
    out << "]";
}

void JsonOptionalWh(std::ostringstream &out, int32_t width, int32_t height)
{
    if (width > 0 && height > 0) {
        out << "[" << width << "," << height << "]";
    } else {
        out << "null";
    }
}

void JsonOptionalInt(std::ostringstream &out, int32_t value)
{
    if (value >= 0) {
        out << value;
    } else {
        out << "null";
    }
}

// Nanoseconds since some monotonic epoch; 0 means "not available".
void JsonOptionalInt64(std::ostringstream &out, int64_t value)
{
    if (value > 0) {
        out << value;
    } else {
        out << "null";
    }
}

std::string FrameRelativePath(const char *directory, uint32_t frameId, const char *extension)
{
    std::ostringstream name;
    name << directory << "/frame_" << std::setw(6) << std::setfill('0') << frameId << extension;
    return name.str();
}

void WriteIntrinsicsJson(std::ostringstream &out, const CameraIntrinsics &intrinsics,
                         bool depthProjection = false)
{
    out << "{\"fx\":";
    JsonNumber(out, intrinsics.fx, kFramePrecision);
    out << ",\"fy\":";
    JsonNumber(out, intrinsics.fy, kFramePrecision);
    out << ",\"cx\":";
    JsonNumber(out, intrinsics.cx, kFramePrecision);
    out << ",\"cy\":";
    JsonNumber(out, intrinsics.cy, kFramePrecision);
    out << ",\"distortion_coeffs\":";
    JsonNumberArray(out, intrinsics.distortion, 5, kFramePrecision);
    out << ",\"distortion_available\":" << JsonBool(intrinsics.distortionAvailable);
    out << ",\"distortion_coeff_order\":\"k1,k2,k3,p1,p2\"";
    // reference_wh is the AR Engine reference size *before* rotation/scaling
    // (capture_types.h), so the transform stays reproducible:
    //   rotate(reference_wh, rotation_deg_applied) * scale == image_wh.
    out << ",\"reference_wh\":[" << intrinsics.referenceWidth << "," << intrinsics.referenceHeight << "]";
    out << ",\"rotation_deg_applied\":" << NormalizeRotation(intrinsics.rotationDegApplied);
    out << ",\"scaled\":" << JsonBool(intrinsics.scaled);
    out << ",\"camera_model\":\"OPENCV\"";
    if (depthProjection) {
        // Depth intrinsics are derived from the RGB reference grid and have
        // never been calibrated against the depth map. AR Engine's depth
        // image may be square while RGB is 4:3, so x/y can be scaled by
        // different factors; flag that hypothesis explicitly.
        out << ",\"uniform_scale\":" << JsonBool(intrinsics.uniformScale);
        out << ",\"alignment_verified\":false";
    }
    out << "}";
}

int32_t QueueCapacityOf(const CaptureConfig &config)
{
    if (config.writerQueueCapacity <= 0) {
        return 3;
    }
    return std::min(config.writerQueueCapacity, 32);
}

double ComputeCaptureFps(int32_t count, int64_t firstNs, int64_t lastNs)
{
    return count > 1 && lastNs > firstNs ? (count - 1) * 1.0e9 / static_cast<double>(lastNs - firstNs) : 0.0;
}

// Stage in the target directory. A failed rename must never delete the old
// manifest. For frame payloads the caller rolls back until the JSONL commit.
class StagedFile {
public:
    explicit StagedFile(const std::filesystem::path &path) : target_(path.string()), temporary_(target_ + ".tmp") {}
    ~StagedFile()
    {
        if (committed_) {
            return;
        }
        std::error_code ec;
        const auto &path = published_ ? target_ : temporary_;
        if (std::filesystem::is_regular_file(path, ec)) {
            std::filesystem::remove(path, ec);
        }
    }

    const std::string &Temporary() const { return temporary_; }

    bool Publish()
    {
        std::error_code ec;
        const auto length = std::filesystem::file_size(temporary_, ec);
        if (ec || !length) {
            return false;
        }
        std::filesystem::rename(temporary_, target_, ec);
        published_ = !ec;
        return published_;
    }

    void Commit() { committed_ = true; }

private:
    std::string target_;
    std::string temporary_;
    bool published_ = false;
    bool committed_ = false;
};

bool WriteManifestFile(const std::string &bundlePath, const std::string &content)
{
    StagedFile staged(std::filesystem::path(bundlePath) / "manifest.json");
    std::ofstream out(staged.Temporary(), std::ios::binary | std::ios::trunc);
    out << content;
    out.flush();
    out.close();
    if (!out || !staged.Publish()) {
        return false;
    }
    staged.Commit();
    return true;
}

} // namespace

CaptureWriter::CaptureWriter() = default;

CaptureWriter::~CaptureWriter()
{
    Abort();
}

bool CaptureWriter::Start(const CaptureConfig &config)
{
    std::lock_guard<std::mutex> lock(mutex_);
    if (started_ || !lastError_.empty()) {
        LOGW("capture writer already started");
        return false;
    }
    if (config.baseDir.empty()) {
        lastError_ = "capture base directory is empty";
        return false;
    }
    config_ = config;
    if (config_.jpegQuality < 1 || config_.jpegQuality > 100) {
        config_.jpegQuality = 95;
    }
    config_.writerQueueCapacity = QueueCapacityOf(config_);
    if (config_.roiSharpnessGate) {
        config_.modeConfig.roiSharpnessGate = true;
        config_.detailConfig.roiSharpnessGate = true;
    }
    if (config_.focusMode.empty()) {
        config_.focusMode = "UNKNOWN";
    }
    coverage_.sectorsTotal = config_.modeConfig.sectorCount;
    coverage_.layersTotal = config_.modeConfig.elevationLayers;
    detailCoverage_.sectorsTotal = config_.detailConfig.sectorCount;
    detailCoverage_.layersTotal = config_.detailConfig.elevationLayers;
    imageRotationDeg_ = NormalizeRotation(config_.imageRotationDeg);
    poseRotationDeg_ = NormalizeRotation(config_.poseRotationDeg);
    createdAtUtc_ = NowUtc();
    startedAtMs_ = NowMs();
    const std::string objectName = SanitizeObjectName(config_.objectName);
    const std::string timeSuffix = NowLocalCompact();
    std::error_code error;
    std::filesystem::create_directories(config_.baseDir, error);
    if (error) {
        lastError_ = "cannot create capture directory: " + error.message();
        return false;
    }
    std::filesystem::path bundle;
    // create_directory arbitrates collisions, including simultaneous sessions.
    for (int suffix = 1;; ++suffix) {
        sessionId_ = "capture_" + objectName + "_" + timeSuffix;
        if (suffix > 1) {
            sessionId_ += "_" + std::to_string(suffix);
        }
        bundle = std::filesystem::path(config_.baseDir) / sessionId_;
        if (std::filesystem::create_directory(bundle, error)) {
            break;
        }
        if (error || suffix == 1000) {
            lastError_ = "cannot reserve a unique bundle directory";
            return false;
        }
    }
    path_ = bundle.string();

    for (const char *subdirectory : {"images", "depth", "confidence"}) {
        std::filesystem::create_directories(bundle / subdirectory, error);
        if (error) {
            lastError_ = "cannot create bundle directory: " + error.message();
            return false;
        }
    }

    framesFile_.open((bundle / "frames.jsonl").string(), std::ios::binary | std::ios::trunc);
    if (!framesFile_) {
        lastError_ = "cannot create frames.jsonl";
        return false;
    }
    // Initial manifest: status=recording, no statistics yet.
    const CaptureRuntimeInfo initialRuntime;
    if (!WriteManifest(false, initialRuntime)) {
        lastError_ = "cannot write initial manifest";
        framesFile_.close();
        return false;
    }

    started_ = true;
    try {
        worker_ = std::thread(&CaptureWriter::WorkerLoop, this);
    } catch (const std::system_error &exception) {
        started_ = false;
        framesFile_.close();
        lastError_ = std::string("cannot start writer thread: ") + exception.what();
        CaptureRuntimeInfo stopped;
        stopped.completed = false;
        stopped.error = lastError_;
        WriteManifest(true, stopped);
        return false;
    }
    LOGI("capture bundle created: %{public}s", path_.c_str());
    return true;
}

bool CaptureWriter::EnqueueFrame(FrameJob &&job)
{
    std::lock_guard<std::mutex> lock(mutex_);
    if (!started_ || stopRequested_ || finished_) {
        return false;
    }
    const int32_t capacity = QueueCapacityOf(config_);
    if (static_cast<int32_t>(queue_.size()) >= capacity) {
        // The AR thread must never block: drop and let the counter report it.
        queueDrops_++;
        LOGD("capture writer queue full (capacity=%{public}d), frame %{public}d dropped", capacity,
             static_cast<int>(job.meta.frameId));
        return false;
    }
    queue_.push_back(std::move(job));
    framesEnqueued_++;
    const int phase = queue_.back().meta.capturePhase == CapturePhase::kDetail ? 1 : 0;
    phaseCommitted_[phase].framesEnqueued++;
    cv_.notify_one();
    return true;
}

void CaptureWriter::RequestFinish(const CaptureRuntimeInfo &runtime)
{
    {
        std::lock_guard<std::mutex> lock(mutex_);
        if (!started_ || stopRequested_) {
            return;
        }
        runtime_ = runtime;
        stopRequested_ = true;
    }
    cv_.notify_all();
}

void CaptureWriter::Abort()
{
    {
        std::lock_guard<std::mutex> lock(mutex_);
        if (started_ && !finalizing_ && !finished_) {
            runtime_.completed = false;
            stopRequested_ = true;
            queue_.clear();
        }
    }
    cv_.notify_all();
    if (worker_.joinable()) {
        worker_.join();
    }
}

bool CaptureWriter::Fail(const std::string &reason)
{
    std::lock_guard<std::mutex> lock(mutex_);
    if (lastError_.empty()) {
        lastError_ = reason;
        LOGE("capture writer failed: %{public}s", reason.c_str());
    }
    stopRequested_ = true;
    queue_.clear();
    return false;
}

bool CaptureWriter::HasFailed() const
{
    std::lock_guard<std::mutex> lock(mutex_);
    return !lastError_.empty();
}

std::string CaptureWriter::LastError() const
{
    std::lock_guard<std::mutex> lock(mutex_);
    return lastError_;
}

void CaptureWriter::WaitFinished(int64_t timeoutMs)
{
    std::unique_lock<std::mutex> lock(mutex_);
    if (!started_ || finished_) {
        return;
    }
    if (timeoutMs < 0) {
        cv_.wait(lock, [this] { return finished_; });
    } else {
        cv_.wait_for(lock, std::chrono::milliseconds(timeoutMs), [this] { return finished_; });
    }
}

bool CaptureWriter::IsStarted() const
{
    std::lock_guard<std::mutex> lock(mutex_);
    return started_;
}

bool CaptureWriter::IsFinished() const
{
    std::lock_guard<std::mutex> lock(mutex_);
    return finished_;
}

const std::string &CaptureWriter::Path() const
{
    // Set once in Start() before any other thread can read it.
    return path_;
}

int32_t CaptureWriter::FramesWritten() const
{
    std::lock_guard<std::mutex> lock(mutex_);
    return framesWritten_;
}

int32_t CaptureWriter::FramesQueued() const
{
    std::lock_guard<std::mutex> lock(mutex_);
    return static_cast<int32_t>(queue_.size());
}

int32_t CaptureWriter::QueueDrops() const
{
    std::lock_guard<std::mutex> lock(mutex_);
    return queueDrops_;
}

CaptureStats CaptureWriter::SnapshotStats(CoverageStats *coverage) const
{
    std::lock_guard<std::mutex> lock(mutex_);
    if (coverage) {
        *coverage = coverage_;
    }
    CaptureStats stats = runtime_.stats;
    // Writer-side counters are authoritative for the fields capture_app asks
    // the writer to fill; the remaining statistics come from CaptureApp.
    stats.framesWritten = framesWritten_;
    stats.writerQueueDrops = queueDrops_;
    stats.depthFrames = depthFrames_;
    stats.confidenceFrames = confidenceFrames_;
    stats.sharpnessPassRate = framesWritten_ ? static_cast<float>(sharpFrames_) / framesWritten_ : 0.0f;
    stats.meanLumaAvg = framesWritten_ ? lumaSum_ / framesWritten_ : 0.0f;
    stats.photoLatencyMsAvg = photoLatencyCount_ ? static_cast<double>(photoLatencySumNs_) / photoLatencyCount_ / 1e6 : 0.0;
    stats.photoLatencyMsMax = photoLatencyMaxNs_ / 1e6;
    stats.captureFps = ComputeCaptureFps(framesWritten_, firstFrameNs_, lastFrameNs_);
    if (stats.durationMs <= 0) {
        stats.durationMs = std::max<int64_t>(0, NowMs() - startedAtMs_);
    }
    return stats;
}

CaptureStats CaptureWriter::SnapshotPhaseStats(CapturePhase phase, CoverageStats *coverage) const
{
    std::lock_guard<std::mutex> lock(mutex_);
    const int index = phase == CapturePhase::kDetail ? 1 : 0;
    if (coverage) {
        *coverage = index ? detailCoverage_ : coverage_;
    }
    const PhaseCommitted &p = phaseCommitted_[index];
    CaptureStats stats;
    stats.framesWritten = p.frames;
    stats.writerQueueDrops = queueDrops_;
    stats.depthFrames = p.depthFrames;
    stats.confidenceFrames = p.confidenceFrames;
    stats.sharpnessPassRate = p.frames ? static_cast<float>(p.sharpFrames) / p.frames : 0.0f;
    stats.meanLumaAvg = p.frames ? p.lumaSum / p.frames : 0.0f;
    stats.captureFps = ComputeCaptureFps(p.frames, p.firstFrameNs, p.lastFrameNs);
    stats.durationMs = p.frames ? std::max<int64_t>(0, (p.lastFrameNs - p.firstFrameNs) / 1000000LL) : 0;
    return stats;
}

const ModeConfig &CaptureWriter::ConfigForPhase(CapturePhase phase) const
{
    return phase == CapturePhase::kDetail ? config_.detailConfig : config_.modeConfig;
}

void CaptureWriter::WorkerLoop()
{
    for (;;) {
        FrameJob job;
        {
            std::unique_lock<std::mutex> lock(mutex_);
            cv_.wait(lock, [this] { return !queue_.empty() || stopRequested_; });
            if (queue_.empty()) {
                break;
            }
            job = std::move(queue_.front());
            queue_.pop_front();
        }
        try {
            if (!ProcessJob(job)) {
                break; // A failed frame ends this bundle. Never skip its ID.
            }
        } catch (const std::exception &error) {
            Fail(std::string("frame processing failed: ") + error.what());
            break;
        }
    }

    CaptureRuntimeInfo runtime;
    {
        std::lock_guard<std::mutex> lock(mutex_);
        finalizing_ = true;
        runtime = runtime_;
        coverage_.loopClosed = config_.mode == CaptureMode::kRoom && runtime.coverage.loopClosed;
        runtime.coverage = coverage_;
    }
    try {
        Finish(std::move(runtime));
    } catch (const std::exception &error) {
        Fail(std::string("bundle finalisation failed: ") + error.what());
    }
    {
        std::lock_guard<std::mutex> lock(mutex_);
        finished_ = true;
    }
    cv_.notify_all();
}

bool CaptureWriter::ProcessJob(const FrameJob &job)
{
    const FrameMeta &meta = job.meta;
    const std::string prefix = "frame " + std::to_string(meta.frameId) + ": ";
    const bool detailFrame = meta.capturePhase == CapturePhase::kDetail;
    const CapturePhase phase = detailFrame ? CapturePhase::kDetail : CapturePhase::kOverall;
    const int phaseIndex = detailFrame ? 1 : 0;
    if (meta.capturePhase != CapturePhase::kOverall && meta.capturePhase != CapturePhase::kDetail) {
        return Fail(prefix + "invalid capture phase");
    }
    if (detailFrame && config_.mode != CaptureMode::kObject) {
        return Fail(prefix + "detail phase is only valid for object mode");
    }
    if (meta.frameId != static_cast<uint32_t>(framesWritten_) || meta.frameTimestampNs <= lastFrameNs_ ||
        meta.tracking.state != 0 || !meta.isKeyframe) {
        return Fail(prefix + "invalid sequence, timestamp or tracking");
    }
    if (static_cast<int32_t>(meta.capturePhase) < static_cast<int32_t>(lastCommittedPhase_)) {
        return Fail(prefix + "capture phase order regressed");
    }
    // Overall frames keep the v1.2 shape and do not need phase_frame_id;
    // detail frames must carry a contiguous per-phase id.
    if (detailFrame && meta.phaseFrameId != phaseCommitted_[phaseIndex].frames) {
        return Fail(prefix + "phase frame id is not contiguous");
    }
    const bool photo = meta.photoSource == "arengine_photo_capi";
    if ((!photo && meta.photoSource != "arengine_camera_image_capi") || meta.photoSource != job.image.source ||
        meta.photoSource != config_.photoSource ||
        (framesWritten_ && (imageSource_ != meta.photoSource || format_ != job.image.format))) {
        return Fail(prefix + "inconsistent image source");
    }
    RgbImage rgb;
    std::string error;
    if (!DecodeRawImage(job.image, rgb, error)) {
        return Fail(prefix + "image decode failed: " + error);
    }
    if (rgb.width <= 0 || rgb.height <= 0 || rgb.width != meta.imageWidth || rgb.height != meta.imageHeight ||
        rgb.rgb.size() != static_cast<size_t>(rgb.width) * rgb.height * 3 ||
        (framesWritten_ && (imageWidth_ != rgb.width || imageHeight_ != rgb.height))) {
        return Fail(prefix + "invalid or changing image dimensions");
    }
    const int32_t expectedRotation = !framesWritten_ && config_.orientationSource == "grid_assumption"
        ? GridRotationHypothesis(meta.referenceIntrinsics, rgb.width, rgb.height) : imageRotationDeg_;
    if (expectedRotation < 0 || !ValidIntrinsics(meta.referenceIntrinsics) || !ValidPose(meta.rawPose) || !ValidPose(meta.pose) ||
        meta.imageRotationDeg != expectedRotation || meta.intrinsics.rotationDegApplied != expectedRotation ||
        meta.poseFrame != (poseRotationDeg_ == 0 ? "sensor" : "image") ||
        (framesWritten_ && (referenceWidth_ != meta.intrinsics.referenceWidth ||
                            referenceHeight_ != meta.intrinsics.referenceHeight))) {
        return Fail(prefix + "inconsistent camera geometry");
    }
    const ModeConfig &phaseConfig = ConfigForPhase(phase);
    // The blur flag must agree with the gate basis the app used: the projected
    // object ROI when the ROI gate is on and an ROI was measured, otherwise the
    // full-frame centre ROI.
    const bool roiBasis = phaseConfig.roiSharpnessGate && meta.quality.roiTiles > 0;
    const float gateSharpness = roiBasis ? meta.quality.roiSharpness : meta.quality.sharpness;
    bool tilesValid = true;
    for (int32_t i = 0; i < FrameQuality::kTileCount; ++i) {
        if (!std::isfinite(meta.quality.tileSharpness[i]) || !std::isfinite(meta.quality.tileLuma[i]) ||
            meta.quality.tileSharpness[i] < 0.0f) {
            tilesValid = false;
            break;
        }
    }
    if (!std::isfinite(meta.quality.meanLuma) || !std::isfinite(meta.quality.sharpness) ||
        !std::isfinite(meta.quality.roiSharpness) || !std::isfinite(meta.quality.roiLuma) ||
        !std::isfinite(meta.quality.imuAngularSpeedRadS) || !std::isfinite(meta.quality.imuAngularSpeedMaxRadS) ||
        meta.quality.imuAngularSpeedRadS < 0.0f || meta.quality.imuAngularSpeedMaxRadS < 0.0f ||
        meta.quality.roiSharpness < 0.0f || meta.quality.roiLuma < 0.0f || !tilesValid ||
        meta.quality.blur != (gateSharpness < phaseConfig.sharpnessThreshold)) {
        return Fail(prefix + "invalid quality measurements");
    }
    const size_t pixels = static_cast<size_t>(meta.depthWidth) * meta.depthHeight;
    if ((meta.hasDepth && (meta.depthWidth <= 0 || meta.depthHeight <= 0 || job.depth.size() != pixels ||
                           (depthPresent_ && (depthWidth_ != meta.depthWidth || depthHeight_ != meta.depthHeight)))) ||
        (meta.hasConfidence && (!meta.hasDepth || job.confidence.size() != pixels))) {
        return Fail(prefix + "invalid depth or confidence plane");
    }
    if (!CommitFrame(job, rgb)) {
        return false;
    }

    // Only a successfully flushed journal line contributes to any counters.
    std::lock_guard<std::mutex> lock(mutex_);
    imageRotationDeg_ = expectedRotation;
    imageWidth_ = rgb.width;
    imageHeight_ = rgb.height;
    referenceWidth_ = meta.intrinsics.referenceWidth;
    referenceHeight_ = meta.intrinsics.referenceHeight;
    poseFrame_ = meta.poseFrame;
    imageSource_ = meta.photoSource;
    format_ = job.image.format;
    intrinsicsScaled_ = meta.intrinsics.scaled;
    if (meta.hasDepth) {
        depthWidth_ = meta.depthWidth;
        depthHeight_ = meta.depthHeight;
        depthPresent_ = true;
        ++depthFrames_;
        ++phaseCommitted_[phaseIndex].depthFrames;
    }
    if (meta.hasConfidence) {
        ++confidenceFrames_;
        ++phaseCommitted_[phaseIndex].confidenceFrames;
    }
    lumaSum_ += meta.quality.meanLuma;
    phaseCommitted_[phaseIndex].lumaSum += meta.quality.meanLuma;
    if (!meta.quality.blur) {
        ++sharpFrames_;
        ++phaseCommitted_[phaseIndex].sharpFrames;
    }
    if (photo && meta.photoCallbackLatencyNs > 0) {
        photoLatencySumNs_ += meta.photoCallbackLatencyNs;
        ++photoLatencyCount_;
        photoLatencyMaxNs_ = std::max(photoLatencyMaxNs_, meta.photoCallbackLatencyNs);
    }
    if (!framesWritten_) {
        firstFrameNs_ = meta.frameTimestampNs;
    }
    lastFrameNs_ = meta.frameTimestampNs;
    ++framesWritten_;
    PhaseCommitted &committed = phaseCommitted_[phaseIndex];
    if (!committed.firstFrameNs) {
        committed.firstFrameNs = meta.frameTimestampNs;
    }
    committed.lastFrameNs = meta.frameTimestampNs;
    ++committed.frames;
    lastCommittedPhase_ = phase;
    if (detailFrame) {
        AccumulateCoverage(detailCoverage_, meta, config_.detailConfig);
    } else {
        AccumulateCoverage(coverage_, meta, config_.modeConfig);
    }
    return true;
}

bool CaptureWriter::CommitFrame(const FrameJob &job, const RgbImage &rgb)
{
    const FrameMeta &meta = job.meta;
    const std::string prefix = "frame " + std::to_string(meta.frameId) + ": ";
    const auto bundle = std::filesystem::path(path_);
    const std::string record = BuildFrameJson(job) + '\n';
    StagedFile image(bundle / FrameRelativePath("images", meta.frameId, ".jpg"));
    StagedFile depth(bundle / FrameRelativePath("depth", meta.frameId, ".png"));
    StagedFile confidence(bundle / FrameRelativePath("confidence", meta.frameId, ".png"));

    // The bundled stb writer checks both fwrite and fclose in stdio mode.
    if (!stbi_write_jpg(image.Temporary().c_str(), rgb.width, rgb.height, 3, rgb.rgb.data(), config_.jpegQuality)) {
        return Fail(prefix + "JPEG write failed");
    }
    if (meta.hasDepth && !WritePngGray16(depth.Temporary(), job.depth.data(), meta.depthWidth,
                                         meta.depthHeight, meta.depthWidth * 2)) {
        return Fail(prefix + "depth PNG write failed");
    }
    if (meta.hasConfidence && !WritePngGray8(confidence.Temporary(), job.confidence.data(), meta.depthWidth,
                                             meta.depthHeight, meta.depthWidth)) {
        return Fail(prefix + "confidence PNG write failed");
    }
    if (!image.Publish() || (meta.hasDepth && !depth.Publish()) || (meta.hasConfidence && !confidence.Publish())) {
        return Fail(prefix + "cannot publish frame payloads");
    }

    framesFile_ << record;
    framesFile_.flush();
    if (!framesFile_) {
        framesFile_.close();
        std::error_code ec;
        std::filesystem::resize_file(bundle / "frames.jsonl", journalSize_, ec);
        return Fail(prefix + (ec ? "journal write and rollback failed" : "journal write failed"));
    }
    journalSize_ += record.size();
    image.Commit();
    depth.Commit();
    confidence.Commit();
    return true;
}

bool CaptureWriter::WriteManifest(bool finished, const CaptureRuntimeInfo &runtime)
{
    const std::string content = BuildManifest(finished, runtime);
    if (!WriteManifestFile(path_, content)) {
        LOGE("failed to write manifest for %{public}s", path_.c_str());
        return false;
    }
    return true;
}

void CaptureWriter::Finish(CaptureRuntimeInfo runtime)
{
    if (framesFile_.is_open()) {
        framesFile_.flush();
        framesFile_.close();
        std::error_code ec;
        const auto size = std::filesystem::file_size(std::filesystem::path(path_) / "frames.jsonl", ec);
        if (!framesFile_ || ec || size != journalSize_) {
            Fail("cannot finalise frames.jsonl");
        }
    }
    if (!runtime.completed || !runtime.error.empty()) {
        Fail(runtime.error.empty() ? "capture aborted" : runtime.error);
    }
    if (!framesWritten_) {
        Fail("no frames committed");
    }
    runtime.error = LastError();
    runtime.completed = runtime.error.empty();
    if (!WriteManifest(true, runtime)) {
        Fail("cannot publish final manifest");
        // A transient failure can still be reported as aborted. On a persistent
        // IO failure keep the original recording manifest, never a false success.
        runtime.completed = false;
        runtime.error = LastError();
        WriteManifest(true, runtime);
    }
}

std::string CaptureWriter::BuildManifest(bool finished, const CaptureRuntimeInfo &runtime) const
{
    const ModeConfig &modeConfig = config_.modeConfig;

    const int32_t frames = framesWritten_;
    const int32_t imageWidth = imageWidth_ > 0 ? imageWidth_ : 0;
    const int32_t imageHeight = imageHeight_ > 0 ? imageHeight_ : 0;
    const int32_t sessionRotation = imageRotationDeg_;
    const int32_t referenceWidth = referenceWidth_;
    const int32_t referenceHeight = referenceHeight_;
    const std::string fallbackReason = finished ? runtime.probe.fallbackReason : config_.photoFallbackReason;
    const std::string imageSource = imageSource_.empty() ? config_.photoSource : imageSource_;
    const bool photoStreamMode = imageSource == "arengine_photo_capi";
    const bool photoStreamSupported = runtime.probe.photoStreamSupported || config_.photoStreamMode;
    const bool photoStreamOk = frames > 0 && photoStreamMode && fallbackReason.empty();
    const int32_t requestedPhotoWidth = config_.requestedPhotoWidth;
    const int32_t requestedPhotoHeight = config_.requestedPhotoHeight;
    const int32_t actualPhotoWidth = photoStreamMode ? imageWidth : 0;
    const int32_t actualPhotoHeight = photoStreamMode ? imageHeight : 0;
    const int32_t photoTimeouts = std::max(runtime.stats.photoTimeouts, runtime.probe.photoTimeouts);
    const int32_t photoErrorCode =
        runtime.probe.photoErrorCode != 0 ? runtime.probe.photoErrorCode : config_.photoStreamError;

    const bool depthSupported = runtime.probe.depthSupported || config_.depthSupported;
    const bool depthEnabled = depthSupported && (runtime.probe.depthEnabled || config_.depthEnabled);
    const int32_t depthCheckStatus =
        runtime.probe.depthCheckStatus != 0 ? runtime.probe.depthCheckStatus : config_.depthCheckStatus;
    const int32_t depthAttempts =
        runtime.stats.depthAttempts > 0 ? runtime.stats.depthAttempts : runtime.probe.depthAttempts;
    const int32_t depthErrors = runtime.stats.depthErrors > 0 ? runtime.stats.depthErrors : runtime.probe.depthErrors;

    const int64_t durationMs =
        finished ? (runtime.stats.durationMs > 0 ? runtime.stats.durationMs
                                                 : std::max<int64_t>(0, NowMs() - startedAtMs_))
                 : 0;
    const int64_t frameSpanMs =
        frames > 1 && lastFrameNs_ > firstFrameNs_ ? (lastFrameNs_ - firstFrameNs_) / 1000000LL : 0;
    const bool photoLatencyKnown = photoLatencyCount_ > 0;
    const double photoLatencyAverageMs =
        photoLatencyKnown
            ? static_cast<double>(photoLatencySumNs_) / static_cast<double>(photoLatencyCount_) / 1.0e6
            : 0.0;
    const double photoLatencyMaximumMs =
        photoLatencyKnown ? static_cast<double>(photoLatencyMaxNs_) / 1.0e6 : 0.0;

    const bool detailed = runtime.detailStarted;
    const int32_t overallFrames = phaseCommitted_[0].frames;
    const float sharpnessPassRate = overallFrames ? static_cast<float>(phaseCommitted_[0].sharpFrames) / overallFrames : 0.0f;
    const float meanLumaAverage = overallFrames ? phaseCommitted_[0].lumaSum / overallFrames : 0.0f;
    const float totalSharpnessPassRate = frames ? static_cast<float>(sharpFrames_) / frames : 0.0f;
    const float totalMeanLumaAverage = frames ? lumaSum_ / frames : 0.0f;
    const double captureFps = ComputeCaptureFps(frames, firstFrameNs_, lastFrameNs_);
    const bool trackingOk = runtime.stats.trackingPauses == 0 && runtime.stats.relocalizations == 0;
    const bool framesBandOk = overallFrames >= modeConfig.minFramesForReport && overallFrames <= modeConfig.maxFrames;
    const bool coverageReady = CoverageReady(runtime.coverage, modeConfig, overallFrames);
    const char *grade = finished && runtime.completed
                            ? CaptureGrade(runtime.coverage, modeConfig, overallFrames, sharpnessPassRate, trackingOk)
                            : "C";
    const int32_t sectorsTotal = modeConfig.sectorCount;
    const int32_t layersTotal = modeConfig.elevationLayers;
    const bool loopClosed = config_.mode == CaptureMode::kRoom && runtime.coverage.loopClosed;

    // ArkTS publishes imu.csv by renaming its .part only after all samples
    // have been flushed. The first sensor and camera samples are not a sync pulse.
    std::ifstream imu(std::filesystem::path(path_) / "imu.csv");
    std::string header, sample;
    const bool imuPresent = finished && std::getline(imu, header) && std::getline(imu, sample) && !sample.empty();
    const int64_t imuStartNs = imuPresent ? runtime.imuStartNs : 0;

    const std::string status =
        finished ? (runtime.completed ? "completed" : "aborted") : "recording";

    std::ostringstream out;
    out << "{\n";
    out << "  \"schema_version\": \""
        << (detailed ? "gsplat_arengine_capture_v1.3" : "gsplat_arengine_capture_v1.2") << "\",\n";
    out << "  \"capture_profile\": \"single_source_v2\", \"training_ready\": false,\n";
    out << "  \"error\": ";
    if (runtime.error.empty()) {
        out << "null,\n";
    } else {
        out << "\"" << JsonEscape(runtime.error) << "\",\n";
    }
    out << "  \"session_id\": \"" << JsonEscape(sessionId_) << "\",\n";
    out << "  \"created_at_utc\": \"" << createdAtUtc_ << "\",\n";
    out << "  \"ended_at_utc\": ";
    if (finished) {
        out << "\"" << NowUtc() << "\"";
    } else {
        out << "null";
    }
    out << ",\n";
    out << "  \"duration_ms\": " << durationMs << ",\n";
    // duration_ms is wall-clock from capture start to stop (anchor lock, IMU
    // pre-roll and idle gaps included); frame_span_ms is last-first committed
    // frame timestamp (issue E8/P1-3).
    out << "  \"frame_span_ms\": " << frameSpanMs << ",\n";
    out << "  \"platform\": \"harmonyos\",\n";
    out << "  \"device\": {\"manufacturer\": \"HUAWEI\", \"model\": \"" << JsonEscape(config_.deviceModel)
        << "\", \"os_version\": \"" << JsonEscape(config_.osVersion)
        << "\", \"ar_engine_version\": \"" << JsonEscape(config_.arEngineVersion)
        << "\", \"camera_lens\": \"unknown\"},\n";
    out << "  \"units\": {\"pose_translation\": \"meter\", \"depth_image\": \"millimeter_uint16\", "
           "\"depth_type\": \"planar_z\"},\n";
    out << "  \"coordinate_system\": {\"world_frame\": \"ar_engine_right_handed_y_up\", "
           "\"camera_frame\": \"ar_engine_opengl_x_right_y_up_z_back\", \"pose_direction\": \"camera_to_world\", "
           "\"quaternion_order\": \"xyzw\", \"matrix_layout\": \"row_major\", "
           "\"notes\": \"Server converts GL c2w to OpenCV/COLMAP via c2w_cv = c2w_gl @ diag(1,-1,-1,1)\"},\n";
    out << "  \"capture_mode\": \"" << ModeName(config_.mode) << "\",\n";

    out << "  \"mode_config\": {\"min_frames_for_report\": " << modeConfig.minFramesForReport
        << ", \"target_frames\": " << modeConfig.targetFrames
        << ", \"max_frames\": " << modeConfig.maxFrames << ", \"min_interval_ms\": " << modeConfig.minIntervalMs
        << ", \"keyframe_translation_m\": ";
    JsonNumber(out, modeConfig.keyframeTranslationM, kManifestPrecision);
    out << ", \"keyframe_rotation_deg\": ";
    JsonNumber(out, modeConfig.keyframeRotationDeg, kManifestPrecision);
    out << ", \"distance_band_m\": [";
    JsonNumber(out, modeConfig.distanceBandMinM, kManifestPrecision);
    out << ", ";
    JsonNumber(out, modeConfig.distanceBandMaxM, kManifestPrecision);
    out << "], \"coverage_goal\": {\"azimuth_deg\": ";
    JsonNumber(out, modeConfig.coverageAzimuthDeg, kManifestPrecision);
    out << ", \"elevation_layers\": " << modeConfig.elevationLayers
        << ", \"sector_count\": " << modeConfig.sectorCount << "}, \"sharpness_threshold\": ";
    JsonNumber(out, modeConfig.sharpnessThreshold, kManifestPrecision);
    out << ", \"luma_band\": [";
    JsonNumber(out, modeConfig.lumaMin, kManifestPrecision);
    out << ", ";
    JsonNumber(out, modeConfig.lumaMax, kManifestPrecision);
    out << "]},\n";

    out << "  \"capability_probe\": {\"depth_supported\": " << JsonBool(depthSupported)
        << ", \"depth_check_status\": " << depthCheckStatus << ", \"depth_enabled\": " << JsonBool(depthEnabled)
        << ", \"photo_stream_supported\": " << JsonBool(photoStreamSupported)
        << ", \"photo_stream_ok\": " << JsonBool(photoStreamOk)
        << ", \"photo_stream_mode_status\": " << runtime.probe.photoStreamModeStatus
        << ", \"photo_stream_size_status\": " << runtime.probe.photoStreamSizeStatus
        << ", \"photo_stream_requested_wh\": ";
    JsonOptionalWh(out, requestedPhotoWidth, requestedPhotoHeight);
    out << ", \"photo_stream_actual_wh\": ";
    JsonOptionalWh(out, actualPhotoWidth, actualPhotoHeight);
    out << ", \"photo_stream_fallback_reason\": ";
    if (fallbackReason.empty()) {
        out << "null";
    } else {
        out << "\"" << JsonEscape(fallbackReason) << "\"";
    }
    out << ", \"photo_stream_error\": " << photoErrorCode << ", \"photo_timeouts\": " << photoTimeouts
        << ", \"update_errors\": " << runtime.probe.updateErrors << ", \"ar_engine_version\": \""
        << JsonEscape(config_.arEngineVersion) << "\", \"min_os_version\": \"" << JsonEscape(config_.minOsVersion)
        << "\", \"capability_check_min_os\": \"" << JsonEscape(config_.minOsVersion) << "\"},\n";

    const std::string orientationSource = config_.orientationSource.empty() ? "config" : config_.orientationSource;
    const std::string poseFrame = poseFrame_ == "image" ? "image" : "sensor";
    out << "  \"image_spec\": {\"format\": \"jpeg\", \"jpeg_quality\": " << config_.jpegQuality
        << ", \"width\": ";
    if (imageWidth > 0) {
        out << imageWidth;
    } else {
        out << "null";
    }
    out << ", \"height\": ";
    if (imageHeight > 0) {
        out << imageHeight;
    } else {
        out << "null";
    }
    out << ", \"calibration_verified\": false, \"color_space\": \"unknown\", \"is_undistorted\": false, \"distortion_model\": \"OPENCV\", "
           "\"distortion_coeff_order\": \"k1,k2,k3,p1,p2\", \"source\": \""
        << JsonEscape(imageSource) << "\", \"requested_wh\": ";
    JsonOptionalWh(out, requestedPhotoWidth, requestedPhotoHeight);
    out << ", \"actual_wh\": ";
    JsonOptionalWh(out, imageWidth, imageHeight);
    out << ", \"intrinsics_reference_wh\": ";
    JsonOptionalWh(out, referenceWidth, referenceHeight);
    out << ", \"image_rotation_deg\": " << sessionRotation << ", \"orientation_source\": \""
        << JsonEscape(orientationSource) << "\", \"pose_frame\": \"" << poseFrame
        << "\", \"pose_rotation_deg\": " << poseRotationDeg_ << "},\n";

    out << "  \"depth_spec\": {\"alignment_verified\": false, \"supported\": " << JsonBool(depthSupported)
        << ", \"enabled\": " << JsonBool(depthEnabled) << ", \"present\": " << JsonBool(depthPresent_)
        << ", \"width\": " << (depthWidth_ > 0 ? depthWidth_ : 0)
        << ", \"height\": " << (depthHeight_ > 0 ? depthHeight_ : 0)
        << ", \"unit\": \"millimeter_uint16\", \"min_valid_m\": ";
    JsonNumber(out, 0.0, kManifestPrecision);
    out << ", \"max_valid_m\": ";
    JsonNumber(out, 65.535, 3);
    out << ", \"confidence_encoding\": \"mapped_0_255\", \"source\": \"arengine_depth16\", \"attempts\": "
        << depthAttempts << ", \"errors\": " << depthErrors << ", \"error_code\": ";
    if (runtime.probe.depthLastErrorCode != 0) {
        out << runtime.probe.depthLastErrorCode;
    } else {
        // No depth is not an error: the contract forbids the fake "0 means
        // missing" encoding, so a missing error code is null.
        out << "null";
    }
    // Issue P1-1 diagnostics: the SDK return code and the app-side reject
    // reason are kept apart so "the SDK failed" is distinguishable from "the
    // app discarded a usable depth image".
    out << ", \"sdk_status\": " << runtime.probe.depthLastSdkStatus
        << ", \"last_reject_reason\": " << runtime.probe.depthLastRejectReason << "},\n";

    out << "  \"camera_controls\": {\"focus_mode\": \"" << JsonEscape(config_.focusMode)
        << "\", \"focus_mode_source\": \"ar_engine\", \"ae_locked\": false, \"awb_locked\": false, "
           "\"af_locked\": false},\n";

    out << "  \"scene_anchors\": {\"estimated\": " << JsonBool(runtime.anchors.estimated)
        << ", \"method\": \"" << JsonEscape(runtime.anchors.method) << "\", \"ray_fit\": ";
    if (runtime.anchors.method == "aim_rays") {
        out << "{\"rays\": " << runtime.anchors.rayCount << ", \"baseline_m\": ";
        JsonNumber(out, runtime.anchors.baselineM, kManifestPrecision);
        out << ", \"spread_deg\": ";
        JsonNumber(out, runtime.anchors.spreadDeg, kManifestPrecision);
        out << ", \"residual_m\": ";
        JsonNumber(out, runtime.anchors.residualM, kManifestPrecision);
        out << "}";
    } else {
        out << "null";
    }
    out << ", \"object_anchor_world_xyz\": ";
    if (runtime.anchors.hasObjectAnchor) {
        JsonNumberArray(out, runtime.anchors.objectAnchor, 3, kManifestPrecision);
    } else {
        out << "null";
    }
    out << ", \"approx_object_radius_m\": ";
    if (runtime.anchors.hasObjectAnchor && runtime.anchors.approxObjectRadiusM > 0.0f) {
        JsonNumber(out, runtime.anchors.approxObjectRadiusM, kManifestPrecision);
    } else {
        out << "null";
    }
    out << ", \"home_pose_world_xyz\": ";
    if (runtime.anchors.hasHomePose) {
        JsonNumberArray(out, runtime.anchors.homePose, 3, kManifestPrecision);
    } else {
        out << "null";
    }
    // AR Engine exposes no table plane height here; the horizontal plane normal
    // is a constant of the y-up world frame.
    out << ", \"table_plane_y_world\": null, \"table_plane_normal_world\": [0.00, 1.00, 0.00]},\n";

    out << "  \"capture_config\": {\"preview_wh\": [" << config_.previewWidth << "," << config_.previewHeight
        << "], \"display_wh\": [" << config_.displayWidth << "," << config_.displayHeight
        << "], \"requested_photo_wh\": ";
    JsonOptionalWh(out, requestedPhotoWidth, requestedPhotoHeight);
    out << ", \"actual_photo_wh\": ";
    JsonOptionalWh(out, imageWidth, imageHeight);
    out << ", \"photo_stream_mode\": " << JsonBool(photoStreamMode) << ", \"min_os_version\": \""
        << JsonEscape(config_.minOsVersion) << "\", \"intrinsics_scaled\": " << JsonBool(intrinsicsScaled_)
        << ", \"writer_queue_capacity\": " << QueueCapacityOf(config_) << ", \"imu_start_ns\": ";
    JsonOptionalInt64(out, imuStartNs);
    out << ", \"frame_start_ns\": ";
    JsonOptionalInt64(out, firstFrameNs_);
    out << ", \"imu_gate_rad_s\": ";
    JsonNumber(out, config_.imuGateRadS, kManifestPrecision);
    out << ", \"roi_sharpness_gate\": " << JsonBool(config_.roiSharpnessGate)
        << ", \"clock_offset_ns\": null, \"clock_aligned\": false},\n";

    // Preserve original depth for calibrated offline reprojection. Never
    // promote unverified RGB/depth correspondence to a coloured 3D prior.
    out << "  \"point_cloud\": {\"present\": false, \"path\": null, \"num_points\": 0, "
           "\"source\": \"disabled_unverified_alignment\", \"subsample\": null, "
           "\"min_depth_m\": null, \"max_depth_m\": null, \"voxel_size_m\": null, "
           "\"deduplicated\": false, \"samples_raw\": 0},\n";

    out << "  \"imu_spec\": {\"present\": " << JsonBool(imuPresent) << ", \"path\": ";
    if (imuPresent) {
        out << "\"imu.csv\"";
    } else {
        out << "null";
    }
    out << ", \"format\": \"timestamp_ns,sensor,x,y,z\", \"clock\": \"sensor_ns\", \"target_rate_hz\": 100"
        << ", \"start_ns\": ";
    JsonOptionalInt64(out, imuStartNs);
    out << ", \"clock_aligned\": false},\n";

    out << "  \"stop_tracking_reason\": ";
    if (runtime.stats.trackingPauses > 0) {
        out << "\"" << TrackingReasonName(runtime.stopTrackingReason) << "\"";
    } else {
        out << "null";
    }
    out << ",\n";
    out << "  \"capture_stats\": {\"frames\": " << frames
        << ", \"frames_enqueued\": " << framesEnqueued_
        << ", \"writer_discarded\": " << framesEnqueued_ - frames
        << ", \"invalid_frames\": " << runtime.stats.invalidFrames
        << ", \"selection_skips\": {\"motion\": " << runtime.stats.skipMotion
        << ", \"distance\": " << runtime.stats.skipDistance
        << ", \"elevation\": " << runtime.stats.skipElevation
        << ", \"cell_full\": " << runtime.stats.skipCellFull
        << ", \"repeat_angle\": " << runtime.stats.skipRepeat
        << ", \"imu_shake\": " << runtime.stats.imuRejects << "}"
        << ", \"light_rejects\": " << runtime.stats.lightRejects
        << ", \"imu_rejects\": " << runtime.stats.imuRejects
        << ", \"quality_candidates\": " << runtime.stats.qualitySamples
        << ", \"candidate_sharpness_pass_rate\": ";
    if (runtime.stats.qualitySamples > 0) {
        JsonNumber(out, runtime.stats.sharpnessPassRate, kManifestPrecision);
    } else {
        out << "null";
    }
    out << ", \"duration_ms\": " << durationMs
        << ", \"capture_fps\": ";
    JsonNumber(out, captureFps, kManifestPrecision);
    out << ", \"preview_fps_avg\": ";
    JsonNumber(out, runtime.stats.previewFpsAvg, kManifestPrecision);
    out << ", \"update_ms_p50\": ";
    JsonNumber(out, runtime.stats.updateMsP50, kManifestPrecision);
    out << ", \"update_ms_p95\": ";
    JsonNumber(out, runtime.stats.updateMsP95, kManifestPrecision);
    out << ", \"photo_latency_ms_avg\": ";
    if (photoLatencyKnown) {
        JsonNumber(out, photoLatencyAverageMs, kManifestPrecision);
    } else {
        // The AcquireCameraImage fallback has no photo callback at all.
        out << "null";
    }
    out << ", \"photo_latency_ms_max\": ";
    if (photoLatencyKnown) {
        JsonNumber(out, photoLatencyMaximumMs, kManifestPrecision);
    } else {
        out << "null";
    }
    out << ", \"photo_timeouts\": " << photoTimeouts << ", \"depth_attempts\": " << depthAttempts
        << ", \"depth_errors\": " << depthErrors << ", \"depth_frames\": " << depthFrames_
        << ", \"confidence_frames\": " << confidenceFrames_ << ", \"blur_rejects\": "
        << runtime.stats.blurRejects << ", \"tracking_pauses\": " << runtime.stats.trackingPauses
        << ", \"relocalizations\": " << runtime.stats.relocalizations
        << ", \"writer_queue_drops\": " << queueDrops_ << ", \"point_count\": 0, "
           "\"point_samples_raw\": 0, \"sharpness_pass_rate\": ";
    JsonNumber(out, totalSharpnessPassRate, kManifestPrecision);
    out << ", \"mean_luma_avg\": ";
    JsonNumber(out, totalMeanLumaAverage, kManifestPrecision);
    out << "},\n";

    out << "  \"quality_summary\": {\"grade\": \"" << grade << "\", \"coverage_ready\": "
        << JsonBool(coverageReady) << ", \"coverage\": {\"cells_hit\": " << runtime.coverage.cellsHit
        << ", \"layer_masks\": [" << runtime.coverage.layerMasks[0] << "," << runtime.coverage.layerMasks[1]
        << "," << runtime.coverage.layerMasks[2] << "], \"azimuth_deg\": ";
    // Coverage span across the session, not the instantaneous camera azimuth.
    JsonNumber(out, runtime.coverage.azimuthCoverageDeg, kManifestPrecision);
    out << ", \"sectors_hit\": " << runtime.coverage.sectorsHit << ", \"sectors_total\": " << sectorsTotal
        << ", \"layers_hit\": " << runtime.coverage.layersHit << ", \"layers_total\": " << layersTotal
        << ", \"loop_closed\": " << JsonBool(loopClosed) << "}, \"sharpness_pass_rate\": ";
    JsonNumber(out, sharpnessPassRate, kManifestPrecision);
    out << ", \"mean_luma_avg\": ";
    JsonNumber(out, meanLumaAverage, kManifestPrecision);
    out << ", \"frames_band_ok\": " << JsonBool(framesBandOk)
        << ", \"tracking_ok\": " << JsonBool(trackingOk) << "},\n";

    if (detailed) {
        out << "  \"max_total_frames\": " << (modeConfig.maxFrames + config_.detailConfig.maxFrames) << ",\n";
        out << "  \"capture_phases\": [" << BuildPhaseJson(CapturePhase::kOverall, finished, runtime) << ","
            << BuildPhaseJson(CapturePhase::kDetail, finished, runtime) << "],\n";
    }
    out << "  \"num_frames\": " << frames << ",\n";
    out << "  \"status\": \"" << status << "\"\n";
    out << "}\n";
    return out.str();
}

CaptureStats CaptureWriter::ManifestPhaseStats(CapturePhase phase, bool finished, const CaptureRuntimeInfo &runtime) const
{
    (void)finished;
    const bool detail = phase == CapturePhase::kDetail;
    const PhaseCommitted &p = phaseCommitted_[detail ? 1 : 0];
    CaptureStats stats = detail ? runtime.detailPhase.stats : runtime.overallPhase.stats;
    stats.framesWritten = p.frames;
    stats.depthFrames = p.depthFrames;
    stats.confidenceFrames = p.confidenceFrames;
    // Producer-side candidate pass rate is kept in sharpnessPassRate; committed
    // sharpness is derived from the committed phase frames where needed.
    stats.sharpnessPassRate = (detail ? runtime.detailPhase.stats : runtime.overallPhase.stats).sharpnessPassRate;
    stats.captureFps = ComputeCaptureFps(p.frames, p.firstFrameNs, p.lastFrameNs);
    stats.durationMs = p.frames ? std::max<int64_t>(0, (p.lastFrameNs - p.firstFrameNs) / 1000000LL) : 0;
    return stats;
}

std::string CaptureWriter::BuildPhaseJson(CapturePhase phase, bool finished, const CaptureRuntimeInfo &runtime) const
{
    const bool detail = phase == CapturePhase::kDetail;
    const int32_t index = detail ? 1 : 0;
    const ModeConfig &cfg = ConfigForPhase(phase);
    const PhaseCommitted &p = phaseCommitted_[index];
    const CoverageStats &coverage = detail ? detailCoverage_ : coverage_;
    const SceneAnchors &anchors = detail ? runtime.detailPhase.anchors : runtime.overallPhase.anchors;
    const CaptureStats stats = ManifestPhaseStats(phase, finished, runtime);
    const int32_t frameStart = detail ? phaseCommitted_[0].frames : 0;

    std::ostringstream out;
    out << "{\"phase\":\"" << CapturePhaseName(phase) << "\",\"index\":" << index << ",\"mode_config\":{";
    out << "\"min_frames_for_report\":" << cfg.minFramesForReport << ",\"target_frames\":" << cfg.targetFrames
        << ",\"max_frames\":" << cfg.maxFrames << ",\"min_interval_ms\":" << cfg.minIntervalMs
        << ",\"keyframe_translation_m\":";
    JsonNumber(out, cfg.keyframeTranslationM, kManifestPrecision);
    out << ",\"keyframe_rotation_deg\":";
    JsonNumber(out, cfg.keyframeRotationDeg, kManifestPrecision);
    out << ",\"distance_band_m\":[";
    JsonNumber(out, cfg.distanceBandMinM, kManifestPrecision);
    out << ",";
    JsonNumber(out, cfg.distanceBandMaxM, kManifestPrecision);
    out << "],\"coverage_goal\":{\"azimuth_deg\":";
    JsonNumber(out, cfg.coverageAzimuthDeg, kManifestPrecision);
    out << ",\"elevation_layers\":" << cfg.elevationLayers << ",\"sector_count\":" << cfg.sectorCount
        << "},\"sharpness_threshold\":";
    JsonNumber(out, cfg.sharpnessThreshold, kManifestPrecision);
    out << ",\"luma_band\":[";
    JsonNumber(out, cfg.lumaMin, kManifestPrecision);
    out << ",";
    JsonNumber(out, cfg.lumaMax, kManifestPrecision);
    out << "]},\"frames\":" << p.frames << ",\"frame_id_start\":";
    if (p.frames > 0) {
        out << frameStart;
    } else {
        out << "null";
    }
    out << ",\"frame_id_end\":";
    if (p.frames > 0) {
        out << (frameStart + p.frames - 1);
    } else {
        out << "null";
    }
    out << ",\"start_timestamp_ns\":";
    if (p.frames > 0) {
        out << p.firstFrameNs;
    } else {
        out << "null";
    }
    out << ",\"end_timestamp_ns\":";
    if (p.frames > 0) {
        out << p.lastFrameNs;
    } else {
        out << "null";
    }
    out << ",\"capture_stats\":{\"frames\":" << p.frames << ",\"quality_candidates\":" << stats.qualitySamples
        << ",\"blur_rejects\":" << stats.blurRejects << ",\"light_rejects\":" << stats.lightRejects
        << ",\"imu_rejects\":" << stats.imuRejects
        << ",\"candidate_sharpness_pass_rate\":";
    if (stats.qualitySamples > 0) {
        JsonNumber(out, stats.sharpnessPassRate, kManifestPrecision);
    } else {
        out << "null";
    }
    out << ",\"sharpness_pass_rate\":";
    JsonNumber(out, p.frames ? static_cast<float>(p.sharpFrames) / p.frames : 0.0f, kManifestPrecision);
    out << ",\"mean_luma_avg\":";
    JsonNumber(out, p.frames ? p.lumaSum / p.frames : 0.0f, kManifestPrecision);
    out << ",\"selection_skips\":{\"motion\":" << stats.skipMotion << ",\"distance\":" << stats.skipDistance
        << ",\"elevation\":" << stats.skipElevation << ",\"cell_full\":" << stats.skipCellFull
        << ",\"repeat_angle\":" << stats.skipRepeat << ",\"imu_shake\":" << stats.imuRejects
        << "},\"depth_frames\":" << p.depthFrames << "},";
    out << "\"coverage\":{\"cells_hit\":" << coverage.cellsHit << ",\"layer_masks\":[";
    const int32_t masks = std::max(1, std::min(3, cfg.elevationLayers));
    for (int32_t i = 0; i < masks; ++i) {
        if (i > 0) {
            out << ",";
        }
        out << coverage.layerMasks[i];
    }
    out << "],\"azimuth_deg\":";
    JsonNumber(out, coverage.azimuthCoverageDeg, kManifestPrecision);
    out << ",\"sectors_hit\":" << coverage.sectorsHit << ",\"sectors_total\":" << cfg.sectorCount
        << ",\"layers_hit\":" << coverage.layersHit << ",\"layers_total\":" << cfg.elevationLayers
        << ",\"loop_closed\":false},\"ready\":" << JsonBool(CoverageReady(coverage, cfg, p.frames))
        << ",\"anchor\":{\"method\":\"" << JsonEscape(anchors.method) << "\",\"estimated\":"
        << JsonBool(anchors.estimated) << ",\"object_anchor_world_xyz\":";
    if (anchors.hasObjectAnchor) {
        JsonNumberArray(out, anchors.objectAnchor, 3, kManifestPrecision);
    } else {
        out << "null";
    }
    out << ",\"reference_azimuth_deg\":";
    if (anchors.hasReferenceAzimuth) {
        JsonNumber(out, anchors.referenceAzimuthDeg, kFramePrecision);
    } else {
        out << "null";
    }
    out << ",\"ray_fit\":";
    if (anchors.method == "aim_rays") {
        out << "{\"rays\":" << anchors.rayCount << ",\"baseline_m\":";
        JsonNumber(out, anchors.baselineM, kManifestPrecision);
        out << ",\"spread_deg\":";
        JsonNumber(out, anchors.spreadDeg, kManifestPrecision);
        out << ",\"residual_m\":";
        JsonNumber(out, anchors.residualM, kManifestPrecision);
        out << "}";
    } else {
        out << "null";
    }
    out << "}}";
    return out.str();
}

std::string CaptureWriter::BuildFrameJson(const FrameJob &job) const
{
    const FrameMeta &meta = job.meta;
    const bool hasDepth = meta.hasDepth && meta.depthWidth > 0 && meta.depthHeight > 0;
    const bool hasConfidence = hasDepth && meta.hasConfidence;
    const std::string &source = meta.photoSource;
    const bool photoPath = source == "arengine_photo_capi";

    // photo_request_ns == 0 / photo_callback_ns == null / photo_latency_ns ==
    // null on the AcquireCameraImage fallback path: no fake callback latency.
    int64_t requestNs = 0;
    int64_t callbackNs = 0;
    int64_t latencyNs = 0;
    if (photoPath) {
        requestNs = meta.photoRequestNs > 0 ? meta.photoRequestNs : 0;
        latencyNs = meta.photoCallbackLatencyNs > 0 ? meta.photoCallbackLatencyNs : 0;
        callbackNs = meta.photoCallbackNs > 0 ? meta.photoCallbackNs : 0;
        if (callbackNs > 0 && requestNs > 0 && callbackNs > requestNs) {
            latencyNs = callbackNs - requestNs;
        } else if (latencyNs > 0 && requestNs > 0) {
            callbackNs = requestNs + latencyNs;
        } else {
            callbackNs = 0;
            latencyNs = 0;
        }
    }

    const int32_t imageRotation = NormalizeRotation(meta.imageRotationDeg);
    const std::string poseFrame = meta.poseFrame == "image" ? "image" : "sensor";
    const int32_t poseRotationApplied = poseFrame == "image" ? poseRotationDeg_ : 0;

    std::ostringstream out;
    out << "{\"frame_id\":" << meta.frameId;
    out << ",\"image_path\":\"" << JsonEscape(FrameRelativePath("images", meta.frameId, ".jpg")) << "\"";
    if (hasDepth) {
        out << ",\"depth_path\":\"" << JsonEscape(FrameRelativePath("depth", meta.frameId, ".png")) << "\"";
    } else {
        out << ",\"depth_path\":null";
    }
    if (hasConfidence) {
        out << ",\"confidence_path\":\"" << JsonEscape(FrameRelativePath("confidence", meta.frameId, ".png"))
            << "\"";
    } else {
        out << ",\"confidence_path\":null";
    }
    out << ",\"timestamp_ns\":" << meta.frameTimestampNs;
    out << ",\"raw_format\":" << static_cast<int32_t>(job.image.format);
    out << ",\"rgb_timestamp_ns\":";
    JsonOptionalInt64(out, meta.rgbTimestampNs);
    out << ",\"depth_timestamp_ns\":";
    if (hasDepth && meta.depthTimestampNs > 0) {
        out << meta.depthTimestampNs;
    } else {
        out << "null";
    }
    out << ",\"photo_request_ns\":" << requestNs;
    out << ",\"photo_callback_ns\":";
    if (callbackNs > 0) {
        out << callbackNs;
    } else {
        out << "null";
    }
    out << ",\"photo_latency_ns\":";
    if (photoPath && latencyNs > 0) {
        out << latencyNs;
    } else {
        out << "null";
    }
    out << ",\"photo_source\":\"" << JsonEscape(source) << "\"";
    out << ",\"image_wh\":[" << meta.imageWidth << "," << meta.imageHeight << "]";
    out << ",\"image_rotation_deg\":" << imageRotation;
    out << ",\"intrinsics_raw\":";
    WriteIntrinsicsJson(out, meta.referenceIntrinsics);
    out << ",\"intrinsics\":";
    WriteIntrinsicsJson(out, meta.intrinsics);
    if (hasDepth) {
        out << ",\"depth_wh\":[" << meta.depthWidth << "," << meta.depthHeight << "]";
        out << ",\"depth_intrinsics\":";
        WriteIntrinsicsJson(out, meta.depthIntrinsics, true);
    } else {
        out << ",\"depth_wh\":null,\"depth_intrinsics\":null";
    }
    out << ",\"pose\":{\"source\":\"ARPose\",\"frame\":\"" << poseFrame
        << "\",\"image_rotation_applied_deg\":" << poseRotationApplied << "}";
    out << ",\"pose_raw_c2w_gl\":{\"q_xyzw\":";
    JsonNumberArray(out, meta.rawPose.q, 4, kFramePrecision);
    out << ",\"t_xyz\":";
    JsonNumberArray(out, meta.rawPose.t, 3, kFramePrecision);
    out << "}";
    out << ",\"pose_c2w_gl\":{\"q_xyzw\":";
    JsonNumberArray(out, meta.pose.q, 4, kFramePrecision);
    out << ",\"t_xyz\":";
    JsonNumberArray(out, meta.pose.t, 3, kFramePrecision);
    out << ",\"matrix_4x4\":[";
    for (int32_t row = 0; row < 4; ++row) {
        if (row != 0) {
            out << ",";
        }
        out << "[";
        for (int32_t column = 0; column < 4; ++column) {
            if (column != 0) {
                out << ",";
            }
            JsonNumber(out, meta.pose.matrix[row * 4 + column], kFramePrecision);
        }
        out << "]";
    }
    out << "],\"matrix_layout\":\"row_major\"}";
    out << ",\"tracking\":{\"state\":\"" << TrackingStateName(meta.tracking.state) << "\",\"reason\":\""
        << TrackingReasonName(meta.tracking.reason) << "\"}";
    out << ",\"quality\":{\"sharpness\":";
    JsonNumber(out, meta.quality.sharpness, kFramePrecision);
    out << ",\"mean_luma\":";
    JsonNumber(out, meta.quality.meanLuma, kFramePrecision);
    out << ",\"blur\":" << JsonBool(meta.quality.blur) << ",\"low_light\":" << JsonBool(meta.quality.lowLight)
        << ",\"imu_angular_speed_rad_s\":";
    if (meta.quality.imuAngularSpeedRadS > 0.0f) {
        // Mean |omega| inside the +/-30 ms gyro window around the frame time.
        JsonNumber(out, meta.quality.imuAngularSpeedRadS, kFramePrecision);
    } else {
        out << "null";
    }
    out << ",\"imu_angular_speed_max_rad_s\":";
    if (meta.quality.imuAngularSpeedMaxRadS > 0.0f) {
        JsonNumber(out, meta.quality.imuAngularSpeedMaxRadS, kFramePrecision);
    } else {
        out << "null";
    }
    out << ",\"imu_sample_count\":" << meta.quality.imuSampleCount;
    out << ",\"roi_sharpness\":";
    if (meta.quality.roiTiles > 0) {
        JsonNumber(out, meta.quality.roiSharpness, 4);
    } else {
        out << "null";
    }
    out << ",\"roi_mean_luma\":";
    if (meta.quality.roiTiles > 0) {
        JsonNumber(out, meta.quality.roiLuma, 4);
    } else {
        out << "null";
    }
    out << ",\"roi_tiles\":" << meta.quality.roiTiles;
    out << ",\"sharpness_tiles\":";
    JsonNumberArray(out, meta.quality.tileSharpness, FrameQuality::kTileCount, 4);
    out << ",\"luma_tiles\":";
    JsonNumberArray(out, meta.quality.tileLuma, FrameQuality::kTileCount, 4);
    out << "},\"coverage\":{\"distance_m\":";
    JsonNumber(out, meta.distanceM, kFramePrecision);
    out << ",\"azimuth_deg\":";
    JsonNumber(out, meta.azimuthDeg, kFramePrecision);
    out << ",\"elevation_deg\":";
    JsonNumber(out, meta.elevationDeg, kFramePrecision);
    out << ",\"sector\":";
    JsonOptionalInt(out, meta.azimuthSector);
    out << ",\"layer\":";
    JsonOptionalInt(out, meta.elevationLayer);
    out << "}";
    if (meta.capturePhase == CapturePhase::kDetail) {
        out << ",\"capture_phase\":\"detail\",\"phase_frame_id\":" << meta.phaseFrameId;
    }
    out << ",\"motion_quality\":{\"is_keyframe\":" << JsonBool(meta.isKeyframe) << "}}";
    return out.str();
}

} // namespace ARCapture
