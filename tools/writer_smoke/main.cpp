// Copyright (c) 2026. Licensed under the Apache License, Version 2.0.
// Host-only tests for the production writer, YUV decoder, JPEG and PNG encoders.
#include "capture_geometry.h"
#include "capture_writer.h"
#include "image_utils.h"

#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#include <windows.h>

#include <chrono>
#include <cmath>
#include <cstdio>
#include <filesystem>
#include <fstream>
#include <stdexcept>
#include <string>
#include <thread>

using namespace ARCapture;
namespace fs = std::filesystem;

namespace {
constexpr int64_t kStartNs = 1700000000000000LL;
constexpr int64_t kIntervalNs = 250000000;
constexpr int kDepthWidth = 320;
constexpr int kDepthHeight = 240;

struct Options {
    std::string baseDir;
    std::string fault = "none";
    bool orbit = false;
    bool detail = false;
    bool photo = false;
    bool depth = false;
    bool depthSquare = false;
    bool depthFailure = false;
    bool imu = false;
    bool freeMode = false;
    bool nv21 = false;
    int poseRotation = 0;
};

void Check(bool condition, const std::string &message)
{
    if (!condition) {
        throw std::runtime_error(message);
    }
}

CaptureConfig Config(const Options &o)
{
    CaptureConfig c;
    c.baseDir = o.baseDir;
    c.objectName = "host_" + o.fault;
    if (o.freeMode) {
        c.mode = c.modeConfig.mode = CaptureMode::kFree;
        c.modeConfig.name = "free";
        c.modeConfig.minFramesForReport = 40;
        c.modeConfig.targetFrames = 120;
        c.modeConfig.maxFrames = 300;
        c.modeConfig.keyframeTranslationM = 0.03f;
        c.modeConfig.keyframeRotationDeg = 5.0f;
        c.modeConfig.distanceBandMinM = 0.30f;
        c.modeConfig.distanceBandMaxM = 2.00f;
        c.modeConfig.coverageAzimuthDeg = 300.f;
        c.modeConfig.sharpnessThreshold = 50.f;
        c.modeConfig.requiresAnchor = false;
    }
    if (o.detail) {
        c.detailConfig = DetailModeConfig();
    }
    c.previewWidth = 1440;
    c.previewHeight = 1080;
    c.displayWidth = 1080;
    c.displayHeight = 1920;
    c.requestedPhotoWidth = o.photo ? 2048 : 0;
    c.requestedPhotoHeight = o.photo ? 1536 : 0;
    c.photoStreamMode = o.photo;
    c.photoSource = o.photo ? "arengine_photo_capi" : "arengine_camera_image_capi";
    c.photoFallbackReason = o.photo ? "" : "camera_image_baseline";
    c.depthSupported = c.depthEnabled = o.depth || o.depthFailure;
    c.imageRotationDeg = 90;
    c.poseRotationDeg = o.poseRotation;
    c.focusMode = "AUTO";
    c.deviceModel = "HOST-SMOKE";
    c.osVersion = "synthetic";
    return c;
}

CaptureRuntimeInfo Runtime(const Options &o, const CaptureConfig &c)
{
    CaptureRuntimeInfo r;
    r.completed = o.fault != "cancel";
    if (!r.completed) {
        r.error = "cancelled by producer";
    }
    r.probe.photoStreamSupported = r.probe.photoStreamOk = c.photoStreamMode;
    r.probe.fallbackReason = c.photoFallbackReason;
    r.probe.depthSupported = c.depthSupported;
    r.probe.depthEnabled = c.depthEnabled;
    r.probe.depthAttempts = c.depthEnabled ? 3 : 0;
    r.probe.depthErrors = o.depthFailure ? 3 : 0;
    r.probe.depthLastErrorCode = o.depthFailure ? 12345 : 0;
    r.stats.durationMs = o.detail ? 29750 : (o.orbit ? 18000 : 600);
    r.stats.qualitySamples = o.detail ? 121 : (o.orbit ? 73 : 4);
    r.stats.previewFpsAvg = 30;
    r.stats.updateMsP50 = 12;
    r.stats.updateMsP95 = 27;
    r.stats.blurRejects = 1;
    r.anchors.hasObjectAnchor = !o.freeMode;
    r.anchors.approxObjectRadiusM = 0.12f;
    r.imuStartNs = o.imu ? kStartNs : 0;
    // Deliberately wrong producer estimates must not replace committed data.
    r.coverage.cellsHit = 36;
    r.stats.sharpnessPassRate = 1.0f - 1.0f / r.stats.qualitySamples;
    r.stats.meanLumaAvg = 3.0f;
    r.stats.captureFps = 17;
    if (o.detail) {
        r.anchors.method = "aim_rays";
        r.anchors.estimated = true;
        r.anchors.hasObjectAnchor = true;
        r.anchors.rayCount = 6;
        r.anchors.baselineM = 0.10f;
        r.anchors.spreadDeg = 10.0f;
        r.anchors.residualM = 0.002f;
        r.anchors.approxObjectRadiusM = 0.12f;
        r.detailStarted = true;
        r.overallPhase.present = true;
        r.overallPhase.anchors = r.anchors;
        r.overallPhase.stats.qualitySamples = 73;
        r.overallPhase.stats.blurRejects = 1;
        r.overallPhase.stats.sharpnessPassRate = 72.0f / 73.0f;
        r.detailPhase.present = true;
        SceneAnchors &detail = r.detailPhase.anchors;
        detail.method = "aim_rays";
        detail.estimated = true;
        detail.hasObjectAnchor = true;
        detail.rayCount = 6;
        detail.baselineM = 0.06f;
        detail.spreadDeg = 12.0f;
        detail.residualM = 0.003f;
        detail.objectAnchor[0] = 0.0f;
        detail.objectAnchor[1] = 0.0f;
        detail.objectAnchor[2] = 0.12f;
        detail.approxObjectRadiusM = 0.12f;
        detail.hasReferenceAzimuth = true;
        detail.referenceAzimuthDeg = 30.0f;
        r.detailPhase.stats.qualitySamples = 48;
        r.detailPhase.stats.blurRejects = 0;
        r.detailPhase.stats.sharpnessPassRate = 1.0f;
    }
    return r;
}

FrameJob MakeJob(int index, const Options &o, const CaptureConfig &c)
{
    FrameJob job;
    FrameMeta &m = job.meta;
    const bool changeSize = index == 1 && o.fault == "size";
    const int width = changeSize ? 1280 : 1440;
    const int height = changeSize ? 960 : 1080;
    m.imageWidth = width;
    m.imageHeight = height;
    m.frameId = index;
    m.frameTimestampNs = kStartNs + index * kIntervalNs;
    m.rgbTimestampNs = o.photo ? 0 : m.frameTimestampNs;
    m.tracking.state = 0;
    m.photoSource = index == 1 && o.fault == "mixed" ? "arengine_camera_image_capi" : c.photoSource;
    if (m.photoSource == "arengine_photo_capi") {
        m.photoRequestNs = m.frameTimestampNs;
        m.photoCallbackLatencyNs = 40000000;
        m.photoCallbackNs = m.photoRequestNs + m.photoCallbackLatencyNs;
    }
    auto &k = m.referenceIntrinsics;
    k.referenceWidth = 1080;
    k.referenceHeight = 1440;
    k.fx = 1019.84f;
    k.fy = 1021.53f;
    k.cx = 539.09f;
    k.cy = 726.86f;
    k.distortionAvailable = true;
    k.distortion[0] = 0.0911f;
    k.distortion[1] = -0.182f;
    k.distortion[3] = 0.002f;
    k.distortion[4] = 0.001f;
    m.imageRotationDeg = c.imageRotationDeg;
    m.intrinsics = k;
    Check(FitIntrinsicsToImage(m.intrinsics, c.imageRotationDeg, width, height), "K fit");
    const bool detailFrame = o.detail && index >= 72;
    const bool orbitFrame = o.orbit || (o.detail && index < 72);
    constexpr double rad = 3.14159265358979323846 / 180;
    FramePose &p = m.rawPose;
    if (detailFrame) {
        const int k = index - 72;
        const int round = k / 16;
        const int pos = k % 16;
        const int layer = pos >= 8 ? 1 : 0;
        const int sector = layer == 0 ? pos : (15 - pos);
        const float offsets[3] = {-9.5f, 0.0f, 9.5f};
        const float referenceDeg = 30.0f;
        const float azimuthDeg = referenceDeg - 78.75f + 22.5f * sector + offsets[round];
        const float delta = azimuthDeg * static_cast<float>(rad);
        const float elevationDeg = layer == 0 ? 15.0f : 55.0f;
        const float el = elevationDeg * static_cast<float>(rad);
        const float R = 0.25f;
        const float tx = 0.0f, ty = 0.0f, tz = 0.12f;
        const float cx = tx + R * std::sin(delta) * std::cos(el);
        const float cy = ty + R * std::sin(el);
        const float cz = tz + R * std::cos(delta) * std::cos(el);
        float fx = tx - cx, fy = ty - cy, fz = tz - cz;
        const float len = std::sqrt(fx * fx + fy * fy + fz * fz);
        fx /= len; fy /= len; fz /= len;
        const double yaw = std::atan2(-fx, -fz);
        const double pitch = std::asin(std::max(-1.0f, std::min(1.0f, -fy)));
        const double x = std::sin(yaw), z = std::cos(yaw), y = std::sin(pitch), u = std::cos(pitch);
        p.q[0] = -std::sin(pitch / 2) * std::cos(yaw / 2);
        p.q[1] = std::cos(pitch / 2) * std::sin(yaw / 2);
        p.q[2] = std::sin(pitch / 2) * std::sin(yaw / 2);
        p.q[3] = std::cos(pitch / 2) * std::cos(yaw / 2);
        p.matrix[0] = static_cast<float>(z);
        p.matrix[1] = static_cast<float>(-x * y);
        p.matrix[2] = static_cast<float>(x * u);
        p.matrix[5] = static_cast<float>(u);
        p.matrix[6] = static_cast<float>(y);
        p.matrix[8] = static_cast<float>(-x);
        p.matrix[9] = static_cast<float>(-z * y);
        p.matrix[10] = static_cast<float>(z * u);
        p.matrix[3] = p.t[0] = cx;
        p.matrix[7] = p.t[1] = cy;
        p.matrix[11] = p.t[2] = cz;
        m.distanceM = R;
        m.elevationDeg = elevationDeg;
        m.elevationLayer = layer;
        m.azimuthDeg = static_cast<float>(std::atan2(cx - tx, cz - tz) / rad);
        if (m.azimuthDeg < 0.0f) m.azimuthDeg += 360.0f;
        m.azimuthSector = sector;
        m.capturePhase = CapturePhase::kDetail;
        m.phaseFrameId = k;
    } else {
        m.distanceM = 0.5f;
        constexpr float heights[] = {10.f, 35.f, 65.f};
        m.elevationLayer = orbitFrame ? index / 24 : 0;
        m.elevationDeg = heights[m.elevationLayer];
        m.azimuthDeg = orbitFrame ? 7.5f + 15.f * (index % 24) : 15.f + 30.f * index;
        m.azimuthSector = static_cast<int>(m.azimuthDeg / 30.f);
        const double az = m.azimuthDeg * rad;
        const double el = m.elevationDeg * rad;
        p.q[0] = -std::sin(el / 2) * std::cos(az / 2);
        p.q[1] = std::cos(el / 2) * std::sin(az / 2);
        p.q[2] = std::sin(el / 2) * std::sin(az / 2);
        p.q[3] = std::cos(el / 2) * std::cos(az / 2);
        p.matrix[0] = std::cos(az);
        p.matrix[1] = -std::sin(az) * std::sin(el);
        p.matrix[2] = std::sin(az) * std::cos(el);
        p.matrix[5] = std::cos(el);
        p.matrix[6] = std::sin(el);
        p.matrix[8] = -std::sin(az);
        p.matrix[9] = -std::cos(az) * std::sin(el);
        p.matrix[10] = std::cos(az) * std::cos(el);
        for (int i = 0; i < 3; ++i) {
            p.t[i] = p.matrix[i * 4 + 3] = m.distanceM * p.matrix[i * 4 + 2];
        }
        m.capturePhase = CapturePhase::kOverall;
        m.phaseFrameId = index;
    }
    m.pose = p;
    RotatePoseZ(m.pose, c.poseRotationDeg);
    m.poseFrame = c.poseRotationDeg ? "image" : "sensor";
    Check(ValidPose(m.pose), "pose fixture");
    if (o.depth) {
        const int depthWidth = o.depthSquare ? 256 : kDepthWidth;
        const int depthHeight = o.depthSquare ? 256 : kDepthHeight;
        m.hasDepth = m.hasConfidence = true;
        m.depthWidth = depthWidth;
        m.depthHeight = depthHeight;
        m.depthTimestampNs = m.frameTimestampNs;
        m.depthIntrinsics = k;
        Check(FitDepthIntrinsics(m.depthIntrinsics, c.imageRotationDeg, depthWidth, depthHeight), "depth K");
        Check(m.depthIntrinsics.uniformScale == !o.depthSquare, "depth K scale flag");
        job.depth.assign(depthWidth * depthHeight, 500);
        job.confidence.assign(depthWidth * depthHeight, 255);
    }

    auto &image = job.image;
    image.format = o.nv21 ? ImageFormat::kYuv420SemiPlanarNv21 : ImageFormat::kYuv420SemiPlanarNv12;
    image.source = m.photoSource;
    image.timestampNs = m.rgbTimestampNs;
    image.width = width;
    image.height = height;
    image.planes.resize(2);
    auto &y = image.planes[0];
    y.width = width;
    y.height = height;
    y.data.resize(width * height);
    for (int v = 0; v < height; ++v) {
        for (int u = 0; u < width; ++u) {
            const int tile = (u + index * 3) / 32 + (v + index) / 32;
            y.data[v * width + u] = ((tile % 2) ? 160 : 80) + index / 8;
        }
    }
    auto &uv = image.planes[1];
    uv.width = width / 2;
    uv.height = height / 2;
    uv.pixelStride = 2;
    uv.data.resize(width * height / 2);
    for (size_t i = 0; i < uv.data.size(); ++i) {
        uv.data[i] = ((i & 1u) == o.nv21) ? 90 : 180;
    }
    Check(MeasureImageQuality(image, 0.5f, m.quality), "production quality measurement");
    m.quality.blur = m.quality.sharpness <
        (detailFrame ? c.detailConfig.sharpnessThreshold : c.modeConfig.sharpnessThreshold);
    if (index == 1 && o.fault == "decode") {
        image.planes.clear();
    }
    if (index == 1 && o.fault == "format") {
        image.format = ImageFormat::kYuv420SemiPlanarNv21;
    }
    if (index == 1 && o.fault == "timestamp") {
        m.frameTimestampNs = kStartNs;
    }
    return job;
}

class FileLock {
public:
    void BlockJournalAppend(const fs::path &journal)
    {
        handle_ = CreateFileW(journal.c_str(), GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                              nullptr, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, nullptr);
        Check(handle_ != INVALID_HANDLE_VALUE, "cannot open journal to inject failure");
        OVERLAPPED region{};
        region.Offset = static_cast<DWORD>(fs::file_size(journal));
        Check(LockFileEx(handle_, LOCKFILE_EXCLUSIVE_LOCK | LOCKFILE_FAIL_IMMEDIATELY, 0, 65536, 0, &region),
              "cannot lock journal range");
    }
    ~FileLock()
    {
        if (handle_ != INVALID_HANDLE_VALUE) {
            CloseHandle(handle_);
        }
    }
private:
    HANDLE handle_ = INVALID_HANDLE_VALUE;
};

void Run(const Options &o)
{
    const CaptureConfig config = Config(o);
    FileLock lock;
    CaptureWriter writer;
    Check(writer.Start(config), "writer start");
    const fs::path bundle(writer.Path());
    std::printf("BUNDLE_PATH=%s\n", writer.Path().c_str());
    if (o.imu) {
        std::ofstream imu(bundle / "imu.csv");
        imu << "timestamp_ns,sensor,x,y,z\n";
        for (int i = 0; i <= 50; ++i) {
            imu << kStartNs + i * 10000000LL << ",accel,0,0,9.81\n"
                << kStartNs + i * 10000000LL + 1000 << ",gyro,0,0.2,0\n";
        }
        imu.close();
        Check(imu.good(), "IMU fixture");
    }
    if (o.fault == "jpeg") {
        fs::create_directory(bundle / "images/frame_000001.jpg.tmp");
    } else if (o.fault == "rename") {
        fs::create_directory(bundle / "confidence/frame_000001.png");
    } else if (o.fault == "manifest") {
        fs::create_directory(bundle / "manifest.json.tmp");
    }

    const int count = o.detail ? 120 : (o.orbit ? 72 : (o.fault == "empty" ? 0 : 3));
    for (int i = 0; i < count; ++i) {
        if (i == 1 && o.fault == "journal") {
            for (int n = 0; n < 5000 && writer.FramesWritten() < 1; ++n) {
                std::this_thread::sleep_for(std::chrono::milliseconds(1));
            }
            Check(writer.FramesWritten() == 1, "missing first journal entry");
            lock.BlockJournalAppend(bundle / "frames.jsonl");
        }
        if (o.orbit || o.detail) {
            for (int n = 0; n < 3000 && writer.FramesQueued() >= config.writerQueueCapacity; ++n) {
                std::this_thread::sleep_for(std::chrono::milliseconds(1));
            }
        }
        if (!writer.EnqueueFrame(MakeJob(i, o, config))) {
            Check(i == 2 && writer.HasFailed(), "unexpected rejected enqueue");
            break;
        }
    }
    writer.RequestFinish(Runtime(o, config));
    writer.WaitFinished(10000);
    Check(writer.IsFinished(), "writer completion timeout");
    const bool error = o.fault != "none";
    const int expected = !error || o.fault == "cancel" || o.fault == "manifest" ? count : (count ? 1 : 0);
    std::printf("COMMITTED=%d ERROR=%s\n", writer.FramesWritten(), writer.LastError().c_str());
    Check(writer.HasFailed() == error && !writer.LastError().empty() == error, "incorrect failure state");
    Check(writer.FramesWritten() == expected, "unexpected number of committed frames");
    CoverageStats committed;
    Check(writer.SnapshotStats(&committed).framesWritten == expected, "committed count mismatch");
    if (o.detail) {
        CoverageStats detailCoverage;
        Check(writer.SnapshotPhaseStats(CapturePhase::kDetail, &detailCoverage).framesWritten == 48,
              "detail committed count mismatch");
        Check(detailCoverage.cellsHit == 16, "detail coverage counted uncommitted cells");
        Check(committed.cellsHit == 36, "overall coverage counted uncommitted cells");
    } else {
        Check(committed.cellsHit == (o.orbit ? 36 : expected), "coverage counted uncommitted cells");
    }
    Check(!writer.EnqueueFrame(FrameJob{}), "accepted a post-terminal frame");
}
} // namespace

int main(int argc, char **argv)
{
    try {
        Options o;
        for (int i = 1; i < argc; ++i) {
            const std::string arg = argv[i];
            if (arg == "--base-dir" && i + 1 < argc) o.baseDir = argv[++i];
            else if (arg == "--fault" && i + 1 < argc) o.fault = argv[++i];
            else if (arg == "--orbit") o.orbit = true;
            else if (arg == "--detail") o.detail = true;
            else if (arg == "--photo") o.photo = true;
            else if (arg == "--depth") o.depth = true;
            else if (arg == "--depth-square") { o.depth = true; o.depthSquare = true; }
            else if (arg == "--imu") o.imu = true;
            else if (arg == "--nv21") o.nv21 = true;
            else if (arg == "--pose-rotation" && i + 1 < argc) o.poseRotation = std::stoi(argv[++i]);
            else if (arg == "--free") o.freeMode = true;
            else if (arg == "--depth-probe-fail") o.depthFailure = true;
            else throw std::runtime_error("unknown option " + arg);
        }
        if (o.fault == "mixed") o.photo = true;
        if (o.fault == "rename") o.depth = true;
        Check(!o.baseDir.empty() && !(o.depthFailure && o.depth), "invalid fixture settings");
        Run(o);
        return 0;
    } catch (const std::exception &e) {
        std::fprintf(stderr, "FAIL: %s\n", e.what());
        return 1;
    }
}
