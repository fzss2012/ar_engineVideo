// Exercises the production controller and writer. Only AR, camera planes and rendering are simulated.
#include "capture_app.h"
#include "orbit_center_tests.h"
#include "capture_geometry.h"
#include "image_utils.h"

#include <algorithm>
#include <cassert>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <iterator>
#include <string>
#include <thread>
#include <vector>
using namespace ARCapture;
using namespace std::chrono_literals;

static std::string Wait(CaptureApp &app, const std::string &token)
{
    const auto deadline = std::chrono::steady_clock::now() + 5s;
    std::string result;
    do {
        result = app.GetStatus();
        if (result.find(token) != std::string::npos) return result;
        std::this_thread::sleep_for(2ms);
    } while (std::chrono::steady_clock::now() < deadline);
    std::cerr << "timeout waiting for " << token << '\n' << result << '\n';
    std::abort();
}

static void Tick(CaptureApp &app, int step)
{
    replay::input = step;
    int before = replay::updates;
    for (int i = 0; i < 2000 && replay::updates == before; ++i) {
        app.OnUpdate();
        std::this_thread::sleep_for(1ms);
    }
    assert(replay::updates > before);
}

// Parses the numeric value that follows `"key":` in a flat JSON line/section.
static double JsonNumberAfter(const std::string &text, const std::string &key)
{
    const size_t pos = text.find(key);
    assert(pos != std::string::npos);
    return std::stod(text.substr(pos + key.size()));
}

static bool JsonNullAfter(const std::string &text, const std::string &key)
{
    const size_t pos = text.find(key);
    if (pos == std::string::npos) {
        return false;
    }
    size_t i = pos + key.size();
    while (i < text.size() && text[i] == ' ') {
        ++i;
    }
    return text.compare(i, 4, "null") == 0;
}

// Unit tests for the issue P0-2 / P0-3 / P1-1 helpers (IMU window, anchor ROI
// projection, tile aggregation and 16-bit depth plane layout resolution).
static void QualityTests()
{
    // --- ImuWindow: +/-30 ms inclusive window, mean and peak |omega|. ---
    {
        ImuWindow window;
        ImuWindowStats stats = window.Query(1000000000LL, 30000000LL, 30000000LL);
        assert(stats.count == 0 && stats.meanRadS == 0.0f && stats.peakRadS == 0.0f);
        window.Add(0, 1.0f, 0.0f, 0.0f);                 // invalid timestamp ignored
        window.Add(990000000LL, 0.03f, 0.04f, 0.0f);     // |omega| = 0.05
        window.Add(1000000000LL, 0.3f, 0.4f, 0.0f);      // |omega| = 0.50
        window.Add(1010000000LL, 0.0f, 0.0f, 0.0f);      // |omega| = 0.00
        window.Add(1040000000LL, 0.0f, 0.0f, 1.0f);      // outside [+-30 ms] of 1000 ms
        window.Add(1000000000LL, NAN, 0.0f, 0.0f);       // non-finite ignored
        assert(window.Count() == 4);
        stats = window.Query(1000000000LL, 30000000LL, 30000000LL);
        assert(stats.count == 3);
        assert(std::abs(stats.peakRadS - 0.5f) < 1e-5f);
        assert(std::abs(stats.meanRadS - (0.05f + 0.5f + 0.0f) / 3.0f) < 1e-5f);
        // 1030 ms +/- 30 ms = [1000 ms, 1060 ms]: includes 1000, 1010 and 1030 ms.
        stats = window.Query(1030000000LL, 30000000LL, 30000000LL);
        assert(stats.count == 3);
        assert(std::abs(stats.peakRadS - 1.0f) < 1e-5f);
        // Exact boundaries are inclusive.
        stats = window.Query(1020000000LL, 30000000LL, 30000000LL);
        assert(stats.count == 4);
        window.Reset();
        assert(window.Count() == 0);
        assert(window.Query(1000000000LL, 30000000LL, 30000000LL).count == 0);
    }

    // --- Anchor projection and ROI tile aggregation. ---
    {
        CameraIntrinsics k;
        k.fx = 1020; k.fy = 1020; k.cx = 720; k.cy = 540;
        FramePose pose; // identity: GL camera at the origin looking along -Z
        const float anchor[3] = {0.0f, 0.0f, -1.0f};
        float u = 0.0f, v = 0.0f, radius = 0.0f;
        assert(ProjectAnchorToImage(pose, k, anchor, 0.12f, 1440, 1080, u, v, radius));
        assert(std::abs(u - 720.0f) < 0.01f && std::abs(v - 540.0f) < 0.01f);
        assert(std::abs(radius - 1020.0f * 0.12f) < 0.1f);
        const float behind[3] = {0.0f, 0.0f, 1.0f};
        assert(!ProjectAnchorToImage(pose, k, behind, 0.12f, 1440, 1080, u, v, radius));
        const float outside[3] = {5.0f, 0.0f, -1.0f};
        assert(!ProjectAnchorToImage(pose, k, outside, 0.12f, 1440, 1080, u, v, radius));
        const float nearAnchor[3] = {0.0f, 0.0f, -0.2f};
        assert(ProjectAnchorToImage(pose, k, nearAnchor, 0.12f, 1440, 1080, u, v, radius));
        assert(std::abs(radius - 0.30f * 1080.0f) < 0.01f); // clamped to 30% of short side
        k.fx = 0.0f;
        assert(!ProjectAnchorToImage(pose, k, anchor, 0.12f, 1440, 1080, u, v, radius));
    }
    {
        FrameQuality quality;
        for (int i = 0; i < FrameQuality::kTileCount; ++i) {
            quality.tileSharpness[i] = static_cast<float>(i + 1);
            quality.tileLuma[i] = static_cast<float>(10 * i);
        }
        // 400x400 image, 100 px tiles; ROI [100,300]^2 covers tiles 5, 6, 9, 10.
        ComputeRoiMetrics(quality, 400, 400, 200.0f, 200.0f, 100.0f);
        assert(quality.roiTiles == 4);
        assert(std::abs(quality.roiSharpness - 8.5f) < 1e-4f);
        assert(std::abs(quality.roiLuma - 75.0f) < 1e-4f);
        // A tile with less than 25% overlap does not contribute.
        FrameQuality tiny;
        for (int i = 0; i < FrameQuality::kTileCount; ++i) {
            tiny.tileSharpness[i] = 1.0f;
            tiny.tileLuma[i] = 1.0f;
        }
        ComputeRoiMetrics(tiny, 400, 400, 90.0f, 90.0f, 15.0f); // [75,105]^2
        assert(tiny.roiTiles == 0); // tile 0 overlap 25x25 = 6.25% < 25%
        FrameQuality offImage;
        ComputeRoiMetrics(offImage, 400, 400, -500.0f, -500.0f, 10.0f);
        assert(offImage.roiTiles == 0);
    }

    // --- 16-bit depth plane layout (issue P1-1: pixelStride in samples). ---
    {
        const int32_t dw = 256, dh = 256;
        const int32_t compact = dw * dh * 2;
        int32_t rowBytes = 0;
        bool padded = false;
        assert(ResolveDepthLayout(dw, dh, 512, 2, compact, rowBytes, padded) && rowBytes == 512 && !padded);
        // pixelStride == 1 with a byte rowStride (>= 2w): previously rejected.
        assert(ResolveDepthLayout(dw, dh, 512, 1, compact, rowBytes, padded) && rowBytes == 512 && !padded);
        // pixelStride == 1 and rowStride in samples (w): previously rejected.
        assert(ResolveDepthLayout(dw, dh, 256, 1, compact, rowBytes, padded) && rowBytes == 512 && !padded);
        assert(!ResolveDepthLayout(dw, dh, 512, 1, compact - 1, rowBytes, padded));
        assert(!ResolveDepthLayout(dw, dh, 256, 1, compact - 2, rowBytes, padded));
        assert(!ResolveDepthLayout(dw, dh, 1, 1, compact, rowBytes, padded));
        assert(!ResolveDepthLayout(dw, dh, 512, 2, 512 * 255, rowBytes, padded));
        assert(ResolveDepthLayout(dw, dh, 520, 2, 520 * dh, rowBytes, padded) && rowBytes == 520 && !padded);
        assert(ResolveDepthLayout(64, 64, 260, 4, 260 * 64, rowBytes, padded) && padded && rowBytes == 260);
        assert(!ResolveDepthLayout(0, dh, 512, 2, compact, rowBytes, padded));
        assert(!ResolveDepthLayout(dw, dh, 0, 2, compact, rowBytes, padded));
    }

    // --- ReadDepthImage through the replay stub for every SDK stride mode. ---
    {
        const std::vector<uint16_t> savedDepth = replay::depthPixels;
        for (size_t i = 0; i < replay::depthPixels.size(); ++i) {
            replay::depthPixels[i] = static_cast<uint16_t>((i * 7 + 3) & 0xffff);
        }
        for (int mode : {0, 1, 2}) {
            replay::depthStrideMode = mode;
            std::vector<uint16_t> depth;
            int32_t w = 0, h = 0, reason = -1;
            int64_t timestampNs = 0;
            std::string error;
            assert(ReadDepthImage(&replay::session, &replay::depthImage, depth, w, h, timestampNs, error, &reason));
            assert(w == replay::depthWidth && h == replay::depthHeight);
            assert(reason == static_cast<int32_t>(DepthReject::kNone));
            assert(depth.size() == replay::depthPixels.size());
            for (size_t i = 0; i < depth.size(); ++i) {
                assert(depth[i] == replay::depthPixels[i]);
            }
        }
        replay::depthStrideMode = 3;
        {
            std::vector<uint16_t> depth;
            int32_t w = 0, h = 0, reason = -1;
            int64_t timestampNs = 0;
            std::string error;
            assert(!ReadDepthImage(&replay::session, &replay::depthImage, depth, w, h, timestampNs, error, &reason));
            assert(reason == static_cast<int32_t>(DepthReject::kPlaneLayout));
            assert(error.find("rowStride=1 pixelStride=1 length=131072") != std::string::npos);
        }
        replay::depthStrideMode = 0;
        replay::depthPixels = savedDepth;
    }
    std::cout << "PASS quality helpers: IMU window, anchor ROI projection, tile aggregation, depth layouts\n";
}

static void GeometryTests()
{
    CameraIntrinsics k;
    k.fx = 1020; k.fy = 1022; k.cx = 539; k.cy = 726;
    k.referenceWidth = 1080; k.referenceHeight = 1440;
    k.distortion[3] = .01f; k.distortion[4] = -.02f;
    for (int angle : {0,90,180,270}) {
        auto fitted = k;
        const bool swapped = angle % 180;
        assert(FitIntrinsicsToImage(fitted, angle, swapped ? 2880 : 2160, swapped ? 2160 : 2880));
        float u = k.cx, v = k.cy, d = k.distortion[3], e = k.distortion[4];
        int w = k.referenceWidth, h = k.referenceHeight;
        for (int i = 0; i < angle; i += 90) {
            float prev = u; u = v; v = w - 1 - prev;
            std::swap(w,h);
            float first = d; d = -e; e = first;
        }
        assert(fitted.cx == 2*u + .5f && fitted.cy == 2*v + .5f);
        assert(fitted.distortion[3] == d && fitted.distortion[4] == e);
        assert(!FitIntrinsicsToImage(fitted, angle, 1440,1080));
        FramePose p;
        RotatePoseZ(p, angle);
        assert(ValidPose(p));
    }
    assert(!FitIntrinsicsToImage(k,90,1920,1080) && !k.scaled);
    CameraIntrinsics depthK;
    depthK.fx = 1020; depthK.fy = 1022; depthK.cx = 539; depthK.cy = 726;
    depthK.referenceWidth = 1080; depthK.referenceHeight = 1440;
    assert(FitDepthIntrinsics(depthK, 90, 256, 256));
    assert(!depthK.uniformScale && depthK.scaled && depthK.rotationDegApplied == 90);
    assert(std::abs(depthK.fx - 1022.f * 256.f / 1440.f) < 0.01f);
    assert(std::abs(depthK.fy - 1020.f * 256.f / 1080.f) < 0.01f);
    CameraIntrinsics uniformDepth;
    uniformDepth.fx = 1020; uniformDepth.fy = 1022; uniformDepth.cx = 539; uniformDepth.cy = 726;
    uniformDepth.referenceWidth = 1080; uniformDepth.referenceHeight = 1440;
    assert(FitDepthIntrinsics(uniformDepth, 90, 320, 240) && uniformDepth.uniformScale);
    k.fx = NAN;
    assert(!FitIntrinsicsToImage(k,90,1440,1080));
    FramePose bad; bad.matrix[15] = 0;
    assert(!ValidPose(bad));
    auto mode = ModeConfigFor(CaptureMode::kObject);
    CoverageStats coverage;
    FrameMeta f;
    for (int i = 0; i < 11; ++i) {
        f.elevationLayer = i % 3; f.azimuthSector = i;
        AccumulateCoverage(coverage, f, mode);
    }
    assert(coverage.cellsHit == 11 && coverage.layersHit == 3 && coverage.sectorsHit == 11);
    assert(!CoverageReady(coverage,mode,90));
    CaptureGate gate;
    f.elevationLayer = 0;
    f.azimuthSector = 0;
    f.distanceM = 0.25f;
    assert(gate.CheckView(f, mode, coverage) == CaptureGate::Decision::kDistance);
    f.distanceM = 0.8f;
    assert(gate.CheckView(f, mode, coverage) == CaptureGate::Decision::kDistance);
    f.distanceM = 0.45f;
    assert(gate.CheckView(f, mode, coverage) == CaptureGate::Decision::kCandidate);
    CaptureGate slots;
    f.elevationLayer = -1;
    assert(slots.CheckView(f, mode, coverage) == CaptureGate::Decision::kElevation);
    f.elevationLayer = 0;
    for (float az : {1.f, 10.f, 20.f}) {
        f.azimuthDeg = az;
        slots.Accept(f);
        if (az < 20.f) assert(slots.CheckView(f, mode, coverage) == CaptureGate::Decision::kRepeat);
    }
    f.azimuthDeg = 28;
    assert(slots.CheckView(f, mode, coverage) == CaptureGate::Decision::kCellFull);
    f.azimuthDeg = 0;
    for (int i = 1; i <= 4; ++i) {
        f.frameTimestampNs = i * 300000000LL;
        const auto result = gate.Observe(f,mode);
        if (i == 4) assert(result == CaptureGate::Decision::kCandidate);
    }
    gate.Accept(f);
    f.frameTimestampNs += 300000000LL;
    RotatePoseZ(f.pose, 90);
    assert(gate.Observe(f, mode) == CaptureGate::Decision::kMove);
    f.frameTimestampNs -= 500000000LL;
    assert(gate.Observe(f,mode) == CaptureGate::Decision::kDiscontinuity);
    // Detail profile: 8 sectors x 2 layers, 0.20-0.40 m band and translation-only keyframes.
    auto detail = DetailModeConfig();
    CaptureGate detailGate;
    assert(detail.sectorCount == 8 && detail.elevationLayers == 2);
    assert(CoverageCells(detail) == 16);
    assert(ElevationLayer(detail, 20.0f) == 0 && ElevationLayer(detail, 45.0f) == 1);
    assert(ElevationLayer(detail, -1.0f) == -1 && ElevationLayer(detail, 86.0f) == -1);
    FrameMeta d;
    d.elevationLayer = 0; d.azimuthSector = 0; d.azimuthDeg = 0.0f; d.distanceM = 0.25f;
    CoverageStats detailCoverage;
    assert(detailGate.CheckView(d, detail, detailCoverage) == CaptureGate::Decision::kCandidate);
    d.distanceM = 0.45f;
    assert(detailGate.CheckView(d, detail, detailCoverage) == CaptureGate::Decision::kDistance);
    d.distanceM = 0.25f; d.azimuthSector = 8;
    assert(detailGate.CheckView(d, detail, detailCoverage) == CaptureGate::Decision::kElevation);
    d.azimuthSector = 0; d.elevationLayer = 1;
    for (float az : {0.f, 8.f}) {
        d.azimuthDeg = az;
        assert(detailGate.CheckView(d, detail, detailCoverage) == CaptureGate::Decision::kCandidate);
        detailGate.Accept(d, detail);
    }
    d.azimuthDeg = 10.f;
    assert(detailGate.CheckView(d, detail, detailCoverage) == CaptureGate::Decision::kRepeat);
    d.azimuthDeg = 24.f;
    assert(detailGate.CheckView(d, detail, detailCoverage) == CaptureGate::Decision::kCandidate);
    detailGate.Accept(d, detail);
    d.azimuthDeg = 32.f;
    assert(detailGate.CheckView(d, detail, detailCoverage) == CaptureGate::Decision::kCellFull);
    for (int i = 0; i < 4; ++i) {
        d.frameTimestampNs = (10 + i) * 300000000LL;
        d.pose = FramePose{};
        d.pose.t[0] = 0.03f * (i + 1);
        const auto r = detailGate.Observe(d, detail);
        if (i == 3) assert(r == CaptureGate::Decision::kCandidate);
    }
    d.frameTimestampNs += 300000000LL;
    d.pose = FramePose{};
    d.pose.t[0] = 0.03f;
    detailGate.Accept(d, detail);
    d.frameTimestampNs += 300000000LL;
    d.pose.t[0] = 0.039f; // 9 mm translation: enough for legacy OR rule, not for detail
    d.pose.q[1] = std::sin(2.0f * 0.01745329252f); d.pose.q[3] = std::cos(2.0f * 0.01745329252f);
    assert(detailGate.Observe(d, detail) == CaptureGate::Decision::kMove);
    // A tiny negative delta near the reference azimuth must stay negative and
    // map to sector 3 (the old 359.9995 -> 0 snap mapped it to sector 4 and
    // disagreed with the validator).
    const float tinyNegativeDelta = RelativeAzimuthDeg(9.9999f, 10.0f);
    assert(tinyNegativeDelta < 0.0f && std::abs(tinyNegativeDelta + 0.0001f) < 1e-6f);
    assert(SectorForFanAzimuth(tinyNegativeDelta, 8, 180.0f) == 3);
    assert(SectorForFanAzimuth(0.0f, 8, 180.0f) == 4);
    assert(SectorForFanAzimuth(-90.0f, 8, 180.0f) == 0);
    assert(SectorForFanAzimuth(90.0f, 8, 180.0f) == 7);
    assert(SectorForFanAzimuth(90.5f, 8, 180.0f) == -1);
    assert(SectorForFanAzimuth(-90.5f, 8, 180.0f) == -1);
    // In-cell repeat spacing is circular: 358 and 2 degrees differ by 4
    // degrees (kRepeat), while 358 and 10 differ by 12 (allowed).
    CaptureGate wrapGate;
    FrameMeta wrapFrame;
    wrapFrame.distanceM = 0.45f;
    wrapFrame.elevationLayer = 0;
    wrapFrame.azimuthSector = 0;
    wrapFrame.azimuthDeg = 358.0f;
    assert(wrapGate.CheckView(wrapFrame, mode, coverage) == CaptureGate::Decision::kCandidate);
    wrapGate.Accept(wrapFrame, mode);
    wrapFrame.azimuthDeg = 2.0f;
    assert(wrapGate.CheckView(wrapFrame, mode, coverage) == CaptureGate::Decision::kRepeat);
    wrapFrame.azimuthSector = 1;
    wrapFrame.azimuthDeg = 358.0f;
    assert(wrapGate.CheckView(wrapFrame, mode, coverage) == CaptureGate::Decision::kCandidate);
    wrapGate.Accept(wrapFrame, mode);
    wrapFrame.azimuthDeg = 10.0f;
    assert(wrapGate.CheckView(wrapFrame, mode, coverage) == CaptureGate::Decision::kCandidate);
    RawImage raw;
    std::string error;
    replay::missingPlane = true;
    assert(!CopyARImage(&replay::session, &replay::image, raw, error));
    assert(error.find("1440x1080 planes=2") != std::string::npos);
    replay::missingPlane = false;
    replay::shortChroma = true;
    assert(!CopyARImage(&replay::session, &replay::image, raw, error));
    replay::shortChroma = false;
    assert(CopyARImage(&replay::session, &replay::image, raw, error));
    std::cout << "PASS geometry, crop, timestamp, pure rotation, sparse coverage and padded YUV\n";
}

int main(int argc, char **argv)
{
    assert(argc == 2);
    GeometryTests();
    QualityTests();
    OrbitCenterTests();
    std::string id = "replay";
    CaptureApp app(id);
    OH_NativeXComponent component;
    app.OnSurfaceCreated(&component, &component);
    app.OnStart({});
    Tick(app, 0);
    Wait(app, "\"session_ready\":true");
    auto locateFor = [&](CaptureApp &target) {
        assert(target.LockAnchor());
        Tick(target, -8);
        Wait(target, "\"anchor_pending\":true");
        Wait(target, "\"frames_enqueued\":0,");
        for (int i = -7; i <= -1; ++i) Tick(target, i);
        Wait(target, "\"anchor_locked\":true");
        Wait(target, "\"anchor_method\":\"aim_rays\"");
    };
    auto beginImu = [&](CaptureApp &target) {
        Wait(target, "\"waiting_for_imu\":true");
        target.SetImuStart(0);
        for (int i = 1; i <= 3; ++i) Tick(target, i);
    };
    auto start = [&](const char *name) {
        assert(app.StartCaptureWithMode(argv[1], name, "object"));
        assert(!app.SetPoseRotation(90) && !app.SetImageRotation(0) && !app.SetDepthEnabled(true));
        locateFor(app);
        beginImu(app);
    };
    start("orbit");
    // A warm-up failure invalidates the old anchor, but cannot break a
    // trajectory that has not yet accepted a frame.
    replay::lost = true;
    Tick(app, 3);
    Wait(app, "\"anchor_locked\":false");
    replay::lost = false;
    Tick(app, 0);
    Wait(app, "\"tracking_state\":0,");
    locateFor(app);
    for (int i = 1; i <= 3; ++i) Tick(app, i);
    for (int i = 4; i < 76; ++i) {
        Tick(app, i);
        Wait(app, "\"frames\":" + std::to_string(i-3) + ",");
    }
    assert(!app.LockAnchor());
    Wait(app,"\"layer_masks\":[4095,4095,4095]");
    Wait(app,"\"quality_grade\":\"A\"");
    app.BeginDrain();
    Tick(app, 76);
    Wait(app,"\"frames_enqueued\":72,");
    const std::string path = app.StopCapture();
    assert(app.StopCapture() == path);
    Wait(app,"\"state\":\"finished\"");
    std::cout << "PASS full orbit, 72 frames, 36 committed cells, idempotent stop\n";

    // Detail phase: overall coverage gate, close-range anchor and 64-frame auto stop.
    start("detail");
    for (int i = 4; i < 76; ++i) {
        if (i == 10) assert(!app.BeginDetailPhase()); // overall coverage is not ready yet
        Tick(app, i);
        Wait(app, "\"frames\":" + std::to_string(i-3) + ",");
    }
    Wait(app,"\"layer_masks\":[4095,4095,4095]");
    assert(app.BeginDetailPhase());
    Wait(app, "\"phase\":\"detail\"");
    Wait(app, "\"anchor_pending\":true");
    for (int i = 200; i <= 205; ++i) Tick(app, i);
    Wait(app, "\"anchor_locked\":true");
    Wait(app, "\"anchor_method\":\"aim_rays\"");
    assert(!app.LockDetailAnchor());
    for (int i = 300; i <= 366; ++i) {
        Tick(app, i);
        if (i >= 303) Wait(app, "\"detail_frames\":" + std::to_string(i - 302) + ",");
    }
    Wait(app, "\"detail_frames\":64,");
    Wait(app, "\"detail_coverage_ready\":true");
    const std::string detailPath = app.StopCapture();
    assert(app.StopCapture() == detailPath);
    Wait(app,"\"state\":\"finished\"");
    std::ifstream detailManifest(std::filesystem::path(detailPath) / "manifest.json");
    const std::string detailText((std::istreambuf_iterator<char>(detailManifest)), std::istreambuf_iterator<char>());
    assert(detailText.find("\"schema_version\": \"gsplat_arengine_capture_v1.3\"") != std::string::npos);
    assert(detailText.find("\"max_total_frames\": 184") != std::string::npos);
    assert(detailText.find("\"capture_phases\": [") != std::string::npos);
    assert(detailText.find("\"phase\":\"overall\"") != std::string::npos);
    assert(detailText.find("\"phase\":\"detail\"") != std::string::npos);
    // Overall phase reference azimuth stays null; detail phase reports the
    // non-zero lock-view azimuth atan2(0.12, 0.24) = 26.565 deg.
    const size_t phasesPos = detailText.find("\"capture_phases\":");
    const size_t overallPos = detailText.find("\"phase\":\"overall\"", phasesPos);
    const size_t detailPos = detailText.find("{\"phase\":\"detail\"", phasesPos);
    const size_t numFramesPos = detailPos == std::string::npos ? std::string::npos
                                                                : detailText.find("\"num_frames\"", detailPos);
    assert(phasesPos != std::string::npos && overallPos != std::string::npos &&
           detailPos != std::string::npos && overallPos < detailPos && numFramesPos != std::string::npos);
    const std::string overallPhase = detailText.substr(overallPos, detailPos - overallPos);
    assert(overallPhase.find("\"reference_azimuth_deg\":null") != std::string::npos);
    const std::string detailPhase = detailText.substr(detailPos, numFramesPos - detailPos);
    const std::string referenceKey = "\"reference_azimuth_deg\":";
    const size_t referencePos = detailPhase.find(referenceKey);
    assert(referencePos != std::string::npos);
    const size_t valuePos = referencePos + referenceKey.size();
    assert(detailPhase.compare(valuePos, 4, "null") != 0);
    const double referenceDeg = std::stod(detailPhase.substr(valuePos));
    const double expectedReferenceDeg = std::atan2(0.12, 0.24) * 180.0 / 3.14159265358979323846;
    assert(referenceDeg > 1.0 && referenceDeg < 359.0);
    assert(std::abs(referenceDeg - expectedReferenceDeg) < 0.1);
    std::ifstream detailFrames(std::filesystem::path(detailPath) / "frames.jsonl");
    std::vector<std::string> lines;
    for (std::string line; std::getline(detailFrames, line);) lines.push_back(line);
    assert(lines.size() == 136);
    assert(lines[0].find("capture_phase") == std::string::npos);
    assert(lines[71].find("capture_phase") == std::string::npos);
    assert(lines[72].find("\"capture_phase\":\"detail\",\"phase_frame_id\":0") != std::string::npos);
    assert(lines[135].find("\"capture_phase\":\"detail\",\"phase_frame_id\":63") != std::string::npos);
    std::cout << "PASS detail phase: overall 72 + detail 64 frames, v1.3 manifest and detail frame fields\n";

    // PLA-AL10 matched grids, as seen with AR Engine CameraImage.
    replay::sameGrid = true;
    start("samegrid");
    Tick(app,4);
    Wait(app,"\"frames\":1,");
    Wait(app,"\"image_rotation_deg\":0,");
    app.StopCapture();
    Wait(app,"\"state\":\"finished\"");
    replay::sameGrid = false;
    std::cout << "PASS same-grid reference and image keep K at 0 degrees\n";
    start("bad_grid");
    replay::badDimensions = true;
    Tick(app,4);
    Wait(app,"\"state\":\"draining\"");
    app.StopCapture();
    Wait(app,"\"state\":\"failed\"");
    replay::badDimensions = false;
    start("lost");
    Tick(app,4);
    Wait(app,"\"frames\":1,");
    replay::lost = true;
    Tick(app,5);
    Wait(app,"\"state\":\"draining\"");
    app.StopCapture();
    Wait(app,"\"state\":\"failed\"");
    replay::lost = false;
    Tick(app,0);
    Wait(app,"\"tracking_state\":0,");
    start("empty");
    app.StopCapture();
    Wait(app,"\"state\":\"failed\"");
    std::cout << "PASS bad calibration, lost tracking, zero frames, restart\n";
    assert(app.StartCaptureWithMode(argv[1], "expired", "object"));
    assert(app.LockAnchor(true));
    std::this_thread::sleep_for(3100ms);
    Wait(app,"\"anchor_pending\":false");
    Tick(app, 1);
    Wait(app,"\"anchor_locked\":false");
    assert(app.LockAnchor(true));
    Tick(app, 2);
    Wait(app,"\"anchor_method\":\"manual_45cm\"");
    Wait(app,"\"anchor_locked\":true");
    app.StopCapture();
    Wait(app,"\"state\":\"failed\"");
    std::cout << "PASS asynchronous anchor expiry and retry\n";

    // AR Engine returns 256x256 depth maps while the RGB reference grid is
    // 1080x1440. Depth must still be committed and flagged as unverified.
    replay::depthCapable = true;
    {
        std::string depthId = "replay_depth";
        CaptureApp depthApp(depthId);
        OH_NativeXComponent depthComponent;
        depthApp.OnSurfaceCreated(&depthComponent, &depthComponent);
        depthApp.OnStart({});
        Tick(depthApp, 0);
        Wait(depthApp, "\"session_ready\":true");
        Wait(depthApp, "\"depth_supported\":true");
        assert(depthApp.SetDepthEnabled(true));
        assert(depthApp.StartCaptureWithMode(argv[1], "depth", "object"));
        assert(depthApp.LockAnchor());
        Tick(depthApp, -8);
        Wait(depthApp, "\"anchor_pending\":true");
        Wait(depthApp, "\"frames_enqueued\":0,");
        for (int i = -7; i <= -1; ++i) Tick(depthApp, i);
        Wait(depthApp, "\"anchor_locked\":true");
        Wait(depthApp, "\"anchor_method\":\"aim_rays\"");
        Wait(depthApp, "\"waiting_for_imu\":true");
        depthApp.SetImuStart(0);
        for (int i = 1; i <= 4; ++i) Tick(depthApp, i);
        Wait(depthApp, "\"depth_enabled\":true");
        Wait(depthApp, "\"depth_frames\":1,");
        const std::string path = depthApp.StopCapture();
        Wait(depthApp, "\"state\":\"finished\"");
        std::ifstream manifest(std::filesystem::path(path) / "manifest.json");
        const std::string text((std::istreambuf_iterator<char>(manifest)), std::istreambuf_iterator<char>());
        assert(text.find("\"depth_spec\": {\"alignment_verified\": false, \"supported\": true, "
                         "\"enabled\": true, \"present\": true, \"width\": 256, \"height\": 256") !=
               std::string::npos);
        std::ifstream frames(std::filesystem::path(path) / "frames.jsonl");
        std::string line;
        assert(std::getline(frames, line));
        assert(line.find("\"depth_path\":\"depth/frame_000000.png\"") != std::string::npos);
        assert(line.find("\"uniform_scale\":false,\"alignment_verified\":false") != std::string::npos);
        std::cout << "PASS depth capture: 256x256 depth saved with unverified non-uniform intrinsics\n";
    }
    // Depth served only after the RGB image was acquired: the first frame reads
    // depth after RGB anyway (grid rotation), the second frame hits the FATAL
    // result before RGB and must succeed through the post-RGB retry.
    replay::depthFailBeforeRgb = true;
    {
        std::string retryId = "replay_depth_retry";
        CaptureApp retryApp(retryId);
        OH_NativeXComponent retryComponent;
        retryApp.OnSurfaceCreated(&retryComponent, &retryComponent);
        retryApp.OnStart({});
        Tick(retryApp, 0);
        Wait(retryApp, "\"session_ready\":true");
        Wait(retryApp, "\"depth_supported\":true");
        assert(retryApp.SetDepthEnabled(true));
        assert(retryApp.StartCaptureWithMode(argv[1], "depthretry", "object"));
        assert(retryApp.LockAnchor());
        Tick(retryApp, -8);
        Wait(retryApp, "\"anchor_pending\":true");
        Wait(retryApp, "\"frames_enqueued\":0,");
        for (int i = -7; i <= -1; ++i) Tick(retryApp, i);
        Wait(retryApp, "\"anchor_locked\":true");
        Wait(retryApp, "\"anchor_method\":\"aim_rays\"");
        Wait(retryApp, "\"waiting_for_imu\":true");
        retryApp.SetImuStart(0);
        for (int i = 1; i <= 6; ++i) Tick(retryApp, i);
        Wait(retryApp, "\"depth_frames\":2,");
        const std::string retryPath = retryApp.StopCapture();
        Wait(retryApp, "\"state\":\"finished\"");
        std::ifstream frames(std::filesystem::path(retryPath) / "frames.jsonl");
        std::string line;
        assert(std::getline(frames, line));
        assert(line.find("\"depth_path\":\"depth/frame_000000.png\"") != std::string::npos);
        assert(std::getline(frames, line));
        assert(line.find("\"depth_path\":\"depth/frame_000001.png\"") != std::string::npos);
        std::cout << "PASS depth retry after RGB acquisition\n";
    }
    replay::depthFailBeforeRgb = false;

    // Issue P0-2: gyroscope window metadata and stillness gate. Step 4 carries
    // |omega| = 0.5 rad/s inside its +/-30 ms window and is rejected; step 5
    // carries |omega| = 0.02 rad/s and is committed with gyro metadata.
    {
        std::string imuId = "replay_imu";
        CaptureApp imuApp(imuId);
        OH_NativeXComponent imuComponent;
        imuApp.OnSurfaceCreated(&imuComponent, &imuComponent);
        imuApp.OnStart({});
        Tick(imuApp, 0);
        Wait(imuApp, "\"session_ready\":true");
        assert(imuApp.SetImuGate(0.10f));
        assert(!imuApp.SetImuGate(-0.1f) && !imuApp.SetImuGate(9.0f));
        assert(imuApp.StartCaptureWithMode(argv[1], "imu", "object"));
        assert(!imuApp.SetImuGate(0.20f)); // cannot change gates while capturing
        locateFor(imuApp);
        beginImu(imuApp);
        const int64_t frame4 = 1000000000000LL + 300000000LL * 4;
        for (int64_t dt : {-10000000LL, 0LL, 10000000LL}) {
            imuApp.PushImuSample(frame4 + dt, 0.3f, 0.4f, 0.0f); // 0.5 rad/s
        }
        Tick(imuApp, 4);
        Wait(imuApp, "\"imu_rejects\":1,");
        Wait(imuApp, "\"imu_samples\":3,");
        Wait(imuApp, "\"frames\":0,");
        Wait(imuApp, "\"hint\":\"手抖或移动过快，请停稳后再拍\"");
        const int64_t frame5 = 1000000000000LL + 300000000LL * 5;
        for (int64_t dt : {-10000000LL, 0LL, 10000000LL}) {
            imuApp.PushImuSample(frame5 + dt, 0.012f, 0.016f, 0.0f); // 0.02 rad/s
        }
        Tick(imuApp, 5);
        Wait(imuApp, "\"frames\":1,");
        Wait(imuApp, "\"imu_samples\":3,");
        Wait(imuApp, "\"imu_angular_speed_rad_s\":0.02,");
        const std::string imuPath = imuApp.StopCapture();
        Wait(imuApp, "\"state\":\"finished\"");
        std::ifstream frames(std::filesystem::path(imuPath) / "frames.jsonl");
        std::vector<std::string> lines;
        for (std::string line; std::getline(frames, line);) lines.push_back(line);
        assert(lines.size() == 1);
        const std::string &line = lines[0];
        assert(line.find("\"timestamp_ns\":1001500000000") != std::string::npos);
        assert(JsonNumberAfter(line, "\"imu_sample_count\":") == 3);
        assert(std::abs(JsonNumberAfter(line, "\"imu_angular_speed_rad_s\":") - 0.02) < 1e-4);
        assert(std::abs(JsonNumberAfter(line, "\"imu_angular_speed_max_rad_s\":") - 0.02) < 1e-4);
        std::ifstream manifest(std::filesystem::path(imuPath) / "manifest.json");
        const std::string text((std::istreambuf_iterator<char>(manifest)), std::istreambuf_iterator<char>());
        assert(std::abs(JsonNumberAfter(text, "\"imu_gate_rad_s\":") - 0.1) < 1e-5);
        assert(JsonNumberAfter(text, "\"imu_rejects\":") == 1);
        assert(JsonNumberAfter(text, "\"imu_shake\":") == 1);
        assert(JsonNumberAfter(text, "\"frame_span_ms\":") == 0);
        std::cout << "PASS IMU gate: high-omega frame rejected, still frame keeps gyro metadata\n";
    }

    // Issue P0-3: 4x4 tile grid, anchor-projected ROI metrics and the ROI blur
    // gate; issue P1-3: frame_span_ms differs from wall-clock duration_ms.
    {
        std::string roiId = "replay_roi";
        CaptureApp roiApp(roiId);
        OH_NativeXComponent roiComponent;
        roiApp.OnSurfaceCreated(&roiComponent, &roiComponent);
        roiApp.OnStart({});
        Tick(roiApp, 0);
        Wait(roiApp, "\"session_ready\":true");
        assert(roiApp.SetRoiSharpnessGate(true));
        assert(roiApp.StartCaptureWithMode(argv[1], "roi", "object"));
        assert(!roiApp.SetRoiSharpnessGate(false)); // busy
        locateFor(roiApp);
        beginImu(roiApp);
        for (int i = 4; i <= 5; ++i) {
            Tick(roiApp, i);
            Wait(roiApp, "\"frames\":" + std::to_string(i - 3) + ",");
        }
        const std::string roiPath = roiApp.StopCapture();
        Wait(roiApp, "\"state\":\"finished\"");
        std::ifstream manifest(std::filesystem::path(roiPath) / "manifest.json");
        const std::string text((std::istreambuf_iterator<char>(manifest)), std::istreambuf_iterator<char>());
        assert(text.find("\"roi_sharpness_gate\": true") != std::string::npos);
        assert(JsonNumberAfter(text, "\"imu_gate_rad_s\":") == 0.0);
        assert(JsonNumberAfter(text, "\"frame_span_ms\":") == 300);
        std::ifstream frames(std::filesystem::path(roiPath) / "frames.jsonl");
        std::string line;
        assert(std::getline(frames, line));
        const double roiTiles = JsonNumberAfter(line, "\"roi_tiles\":");
        assert(roiTiles >= 1 && roiTiles <= 16);
        assert(!JsonNullAfter(line, "\"roi_sharpness\":"));
        assert(JsonNumberAfter(line, "\"roi_sharpness\":") >= 0.0);
        assert(JsonNumberAfter(line, "\"roi_mean_luma\":") > 0.0);
        assert(JsonNullAfter(line, "\"imu_angular_speed_rad_s\":"));
        assert(JsonNullAfter(line, "\"imu_angular_speed_max_rad_s\":"));
        assert(JsonNumberAfter(line, "\"imu_sample_count\":") == 0);
        for (const char *key : {"\"sharpness_tiles\":[", "\"luma_tiles\":["}) {
            const size_t pos = line.find(key);
            assert(pos != std::string::npos);
            const size_t end = line.find(']', pos);
            assert(end != std::string::npos);
            const std::string values = line.substr(pos, end - pos);
            assert(static_cast<int>(std::count(values.begin(), values.end(), ',')) == 15);
        }
        std::cout << "PASS ROI gate: tile grid, anchor ROI metrics, frame_span_ms and config gates\n";
    }

    // Issue P1-1: depth images are accepted when the SDK reports pixelStride in
    // samples (1) with a byte or sample row stride; an impossible layout is
    // rejected with the diagnostic reason instead of silently returning -2.
    replay::depthCapable = true;
    auto runDepthLayout = [&](const char *name, int strideMode, bool expectSaved) {
        replay::depthStrideMode = strideMode;
        std::string depthId = name;
        CaptureApp depthApp(depthId);
        OH_NativeXComponent depthComponent;
        depthApp.OnSurfaceCreated(&depthComponent, &depthComponent);
        depthApp.OnStart({});
        Tick(depthApp, 0);
        Wait(depthApp, "\"session_ready\":true");
        Wait(depthApp, "\"depth_supported\":true");
        assert(depthApp.SetDepthEnabled(true));
        assert(depthApp.StartCaptureWithMode(argv[1], name, "object"));
        locateFor(depthApp);
        beginImu(depthApp);
        Tick(depthApp, 4);
        if (expectSaved) {
            Wait(depthApp, "\"depth_frames\":1,");
            Wait(depthApp, "\"depth_sdk_status\":0,");
            Wait(depthApp, "\"depth_reject_reason\":0,");
        } else {
            Wait(depthApp, "\"depth_reject_reason\":4,");
            Wait(depthApp, "\"depth_sdk_status\":0,");
            Wait(depthApp, "\"depth_errors\":1,");
            Wait(depthApp, "\"depth_error_code\":-2,");
        }
        const std::string path = depthApp.StopCapture();
        Wait(depthApp, "\"state\":\"finished\"");
        std::ifstream manifest(std::filesystem::path(path) / "manifest.json");
        const std::string text((std::istreambuf_iterator<char>(manifest)), std::istreambuf_iterator<char>());
        assert(JsonNumberAfter(text, "\"sdk_status\":") == 0);
        assert(JsonNumberAfter(text, "\"last_reject_reason\":") == (expectSaved ? 0 : 4));
        std::ifstream frames(std::filesystem::path(path) / "frames.jsonl");
        std::string line;
        assert(std::getline(frames, line));
        if (expectSaved) {
            assert(line.find("\"depth_path\":\"depth/frame_000000.png\"") != std::string::npos);
            assert(std::filesystem::exists(std::filesystem::path(path) / "depth" / "frame_000000.png"));
        } else {
            assert(line.find("\"depth_path\":null") != std::string::npos);
            assert(text.find("\"error_code\": -2, \"sdk_status\": 0, \"last_reject_reason\": 4}") !=
                   std::string::npos);
        }
    };
    runDepthLayout("replay_depth_ps1_bytes", 1, true);
    runDepthLayout("replay_depth_ps1_samples", 2, true);
    runDepthLayout("replay_depth_bad_layout", 3, false);
    replay::depthStrideMode = 0;
    replay::depthCapable = false;
    std::cout << "PASS depth layout: pixelStride=1 byte/sample strides saved, invalid layout reported\n";
}
