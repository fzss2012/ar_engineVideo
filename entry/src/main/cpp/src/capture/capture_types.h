/*
 * Copyright (c) 2026
 * Licensed under the Apache License, Version 2.0.
 */

#ifndef AR_CAPTURE_TYPES_H
#define AR_CAPTURE_TYPES_H

#include <cstdint>
#include <string>
#include <vector>

namespace ARCapture {

// ---------------------------------------------------------------------------
// Capture modes (spec v1.2 section 6.2).
// The mode is a capture protocol, not a UI skin: path guidance, keyframe
// thresholds, frame budget and coverage completion all depend on it.
// ---------------------------------------------------------------------------
enum class CaptureMode : int32_t {
    kObject = 0,   // orbit a single object, 0.4-0.6 m, 12 sectors x 3 layers
    kPortrait = 1, // orbit a person, 1.0-1.5 m, 12 sectors x 2 layers
    kRoom = 2,     // walk through a room: centre ring -> wall sweep -> details
    kFree = 3,     // experienced users: no hard completion, heat map only
};

const char *CaptureModeName(CaptureMode mode);
bool ParseCaptureMode(const std::string &name, CaptureMode *out);

// Two-phase capture (contract v1.3): object mode keeps its legacy overall
// protocol and may enter at most one detail phase in the same session/bundle.
enum class CapturePhase : int32_t {
    kOverall = 0,
    kDetail = 1,
};

inline const char *CapturePhaseName(CapturePhase phase)
{
    return phase == CapturePhase::kDetail ? "detail" : "overall";
}

// Static per-mode protocol parameters. Distances are metres, angles degrees,
// intervals milliseconds. Values are the v1.2 defaults and are recorded in
// manifest.mode_config so downstream consumers can reproduce the policy.
struct ModeConfig {
    CaptureMode mode = CaptureMode::kObject;
    const char *name = "object";
    int32_t targetFrames = 90;
    int32_t maxFrames = 120;
    int32_t minFramesForReport = 60;
    int32_t minIntervalMs = 250;
    float keyframeTranslationM = 0.02f;
    float keyframeRotationDeg = 3.0f;
    float distanceBandMinM = 0.40f;
    float distanceBandMaxM = 0.60f;
    float coverageAzimuthDeg = 330.0f;
    // Angular span of the full azimuth circle. Overall modes cover 360 deg;
    // the detail phase uses a 180 deg front-facing fan around the anchor.
    float coverageAzimuthSpanDeg = 360.0f;
    int32_t sectorCount = 12;
    int32_t elevationLayers = 3;
    bool allowFixedFocus = false;
    bool enableDepth = false;
    bool requiresLoopClosure = false;
    bool requiresAnchor = true;
    // Quality gates (initial defaults pending T1/T6 calibration).
    float sharpnessThreshold = 55.0f; // Laplacian variance of the centre ROI
    float lumaMin = 35.0f;
    float lumaMax = 235.0f;
    // Coverage grid and gate parameters (v1.3). Defaults preserve the v1.2
    // object/portrait/room/free behaviour; the detail profile overrides them.
    int32_t cellReserveFrames = 3;
    int32_t cellMaxFrames = 4;
    float repeatAzimuthDeg = 6.0f;
    float minElevationDeg = 0.0f;
    float maxElevationDeg = 85.0f;
    float elevationCut1Deg = 22.0f;
    float elevationCut2Deg = 52.0f;
    bool requireTranslation = false;
    // Object-ROI sharpness gate (issue P0-3). Off by default: when enabled the
    // blur decision uses quality.roi_sharpness (projected anchor ROI) instead
    // of the full-frame centre ROI, falling back to the full-frame value when
    // no ROI was available for a frame.
    bool roiSharpnessGate = false;
    // Detail anchor fit thresholds (only used when this profile estimates the
    // detail anchor; overall aim_rays keeps the original OrbitCenter defaults).
    int32_t anchorMinPositions = 6;
    float anchorMinBaselineM = 0.085f;
    float anchorMinSpreadDeg = 7.0f;
    float anchorMaxResidualM = 0.010f;
    float anchorMinDepthM = 0.15f;
    float anchorMaxDepthM = 1.2f;
    float anchorMaxRayErrorM = 0.018f;
};

const ModeConfig &ModeConfigFor(CaptureMode mode);
// Provisional detail-phase profile for object mode (contract v1.3 section 2.1).
inline ModeConfig DetailModeConfig()
{
    ModeConfig c;
    c.mode = CaptureMode::kObject;
    c.name = "object";
    c.targetFrames = 45;
    c.maxFrames = 64;
    c.minFramesForReport = 20;
    c.minIntervalMs = 300;
    c.keyframeTranslationM = 0.01f;
    c.keyframeRotationDeg = 3.0f;
    c.distanceBandMinM = 0.20f;
    c.distanceBandMaxM = 0.40f;
    c.coverageAzimuthDeg = 180.0f;
    c.coverageAzimuthSpanDeg = 180.0f;
    c.sectorCount = 8;
    c.elevationLayers = 2;
    c.allowFixedFocus = false;
    c.enableDepth = false;
    c.requiresLoopClosure = false;
    c.requiresAnchor = true;
    c.sharpnessThreshold = 60.0f;
    c.lumaMin = 35.0f;
    c.lumaMax = 235.0f;
    c.cellReserveFrames = 3;
    c.cellMaxFrames = 4;
    c.repeatAzimuthDeg = 6.0f;
    c.minElevationDeg = 0.0f;
    c.maxElevationDeg = 85.0f;
    c.elevationCut1Deg = 35.0f;
    c.elevationCut2Deg = 35.0f;
    c.requireTranslation = true;
    c.anchorMinPositions = 6;
    c.anchorMinBaselineM = 0.05f;
    c.anchorMinSpreadDeg = 8.0f;
    c.anchorMaxResidualM = 0.006f;
    c.anchorMinDepthM = 0.10f;
    c.anchorMaxDepthM = 0.60f;
    c.anchorMaxRayErrorM = 0.012f;
    return c;
}

// ---------------------------------------------------------------------------
// Camera model
// ---------------------------------------------------------------------------
struct CameraIntrinsics {
    float fx = 0.0f;
    float fy = 0.0f;
    float cx = 0.0f;
    float cy = 0.0f;
    bool distortionAvailable = false;
    float distortion[5] = {0.0f, 0.0f, 0.0f, 0.0f, 0.0f};
    // AR Engine reference size the intrinsics were reported for, before any
    // rotation/scaling. Kept verbatim so the transform is reproducible.
    int32_t referenceWidth = 0;
    int32_t referenceHeight = 0;
    // True when fx/fy/cx/cy were rotated and/or scaled to match the encoded
    // image size; false means they are the raw reference values.
    bool scaled = false;
    // False when the target image aspect differs from the rotated reference
    // grid and x/y were scaled independently (an unverified hypothesis, used
    // for AR Engine's low-resolution depth/confidence images).
    bool uniformScale = true;
    // Counter-clockwise rotation (0/90/180/270) applied to the reference
    // intrinsics so that they are expressed in the encoded image orientation.
    int32_t rotationDegApplied = 0;
};

struct FramePose {
    // Quaternion in xyzw order, as returned by ARPose_GetPoseRaw.
    float q[4] = {0.0f, 0.0f, 0.0f, 1.0f};
    float t[3] = {0.0f, 0.0f, 0.0f};
    // Row-major 4x4 camera-to-world matrix. AR Engine returns column-major;
    // the capture layer converts it before writing.
    float matrix[16] = {1.0f, 0.0f, 0.0f, 0.0f,
                        0.0f, 1.0f, 0.0f, 0.0f,
                        0.0f, 0.0f, 1.0f, 0.0f,
                        0.0f, 0.0f, 0.0f, 1.0f};
};

// ---------------------------------------------------------------------------
// Raw camera images copied off the AR Engine update thread.
// ---------------------------------------------------------------------------
enum class ImageFormat : int32_t {
    kUnknown = 0,
    kYuv420SemiPlanarNv12 = 1, // Y plane followed by interleaved U,V
    kYuv420SemiPlanarNv21 = 2, // Y plane followed by interleaved V,U
    kYuv420Planar = 3,         // Y, U, V planes
    kRgba8888 = 4,
    kRgbx8888 = 5,
    kBgra8888 = 6,
    kBgrx8888 = 7,
    kRgb8888 = 8,
};

const char *ImageFormatName(ImageFormat format);

// One image plane copied into a tightly packed buffer (rowStride == width of
// the plane in samples * pixelStride). The producer normalises whatever row
// stride/padding the camera used, so decoding is a pure memory operation.
struct ImagePlane {
    std::vector<uint8_t> data;
    int32_t width = 0;       // samples per row
    int32_t height = 0;      // rows
    int32_t pixelStride = 1; // bytes per sample (1 for 8-bit planes)
};

// A raw camera image with no AR Engine / native buffer handles left alive.
// Produced on the AR thread, decoded and encoded on the writer thread.
struct RawImage {
    ImageFormat format = ImageFormat::kUnknown;
    int32_t width = 0;
    int32_t height = 0;
    std::vector<ImagePlane> planes;
    int64_t timestampNs = 0;
    // "arengine_photo_capi" for AcquireCameraPhotoImage buffers,
    // "arengine_camera_image_capi" for AcquireCameraImage frames.
    std::string source;
};

struct RgbImage {
    int32_t width = 0;
    int32_t height = 0;
    std::vector<uint8_t> rgb; // tightly packed RGB888, width*height*3 bytes
};

// Per-frame quality metrics (spec v1.2 section 7.2).
struct FrameQuality {
    float sharpness = 0.0f;  // centre-ROI Laplacian variance, 8-bit units
    float meanLuma = 0.0f;   // 0..255
    bool blur = false;       // sharpness below the mode threshold
    bool lowLight = false;   // mean luma outside the mode band
    float imuAngularSpeedRadS = 0.0f; // mean |omega| in the +/-30 ms gyro window (0 = unavailable)
    // Issue P0-2 / P0-3 metadata. Zero values mean "not measured" and are
    // written as null in frames.jsonl.
    float imuAngularSpeedMaxRadS = 0.0f; // peak |omega| in the same window
    int32_t imuSampleCount = 0;          // gyro samples inside the window
    static constexpr int32_t kTileGrid = 4;
    static constexpr int32_t kTileCount = kTileGrid * kTileGrid;
    // 4x4 tile grid over the full frame (row-major): Laplacian variance and
    // mean luma per tile. Offline audit can select object tiles with a mask.
    float tileSharpness[kTileCount] = {};
    float tileLuma[kTileCount] = {};
    // Object-ROI metrics inside the projected anchor circle. roiTiles == 0
    // means no anchor/ROI was available for this frame.
    float roiSharpness = 0.0f;
    float roiLuma = 0.0f;
    int32_t roiTiles = 0;
};

struct TrackingInfo {
    int32_t state = 2;  // 0 TRACKING, 1 PAUSED, 2 STOPPED
    int32_t reason = 0; // AREngine_ARTrackingStateReason
};

// Why an acquired depth image was discarded (issue P1-1 diagnostics). Kept
// separate from the SDK status so the manifest can tell "the SDK failed" from
// "the app rejected a usable image".
enum class DepthReject : int32_t {
    kNone = 0,
    kAcquireFailed = 1,
    kMetadata = 2,
    kPlaneData = 3,
    kPlaneLayout = 4,
    kIntrinsicsFit = 5,
};

// Everything the writer needs about one frame. All AR Engine objects are
// already released when the frame reaches the writer thread.
struct FrameMeta {
    uint32_t frameId = 0;
    int64_t frameTimestampNs = 0;       // ARFrame_GetTimestamp
    int64_t rgbTimestampNs = 0;         // Native image domain, never substituted for frame time
    int64_t depthTimestampNs = 0;       // 0 when the frame has no depth
    int64_t photoRequestNs = 0;         // monotonic ns when the image was requested
    int64_t photoCallbackNs = 0;        // monotonic ns when the photo callback arrived
    int64_t photoCallbackLatencyNs = 0; // 0 for AcquireCameraImage frames
    TrackingInfo tracking;
    bool hasDepth = false;
    bool hasConfidence = false;
    // Depth failure diagnostics: SDK return code of AcquireDepthImage16Bits
    // (0 = success) and the app-side reject reason (DepthReject).
    int32_t depthSdkStatus = 0;
    int32_t depthRejectReason = 0;
    int32_t depthWidth = 0;
    int32_t depthHeight = 0;
    int32_t imageWidth = 0;  // decoded image size (== JPEG size)
    int32_t imageHeight = 0;
    CameraIntrinsics referenceIntrinsics;
    FramePose rawPose;
    CameraIntrinsics intrinsics;
    CameraIntrinsics depthIntrinsics;
    FramePose pose;
    // "sensor" or "image": whether the pose is already expressed in the
    // encoded image orientation (see spec section 7.2).
    std::string poseFrame = "sensor";
    // Counter-clockwise rotation between the AR Engine reference orientation
    // and the encoded image orientation (0/90/180/270).
    int32_t imageRotationDeg = 0;
    std::string photoSource = "arengine_photo_capi";
    FrameQuality quality;
    bool isKeyframe = true;
    // Phase ownership. Overall frames omit these fields from frames.jsonl;
    // detail frames write capture_phase/phase_frame_id.
    CapturePhase capturePhase = CapturePhase::kOverall;
    int32_t phaseFrameId = 0;
    // Object/portrait coverage (camera position relative to the anchor).
    float distanceM = 0.0f;
    float azimuthDeg = 0.0f;
    float elevationDeg = 0.0f;
    int32_t azimuthSector = -1;
    int32_t elevationLayer = -1;
};

// One captured frame handed from the AR thread to the writer thread.
struct FrameJob {
    FrameMeta meta;
    RawImage image;
    std::vector<uint16_t> depth;
    std::vector<uint8_t> confidence;
    int64_t enqueuedNs = 0;
};

// ---------------------------------------------------------------------------
// Capability probe and statistics (spec v1.2 section 7.1).
// ---------------------------------------------------------------------------
struct CapabilityProbe {
    bool depthSupported = false;
    int32_t depthCheckStatus = 0;
    bool depthEnabled = false;
    int32_t depthAttempts = 0;
    int32_t depthErrors = 0;
    int32_t depthLastErrorCode = 0;
    int32_t depthLastSdkStatus = 0;
    int32_t depthLastRejectReason = 0;
    bool photoStreamSupported = false; // SetImageStreamMode(PREVIEW_AND_PHOTO) ok
    bool photoStreamOk = false;        // SetPhotoStreamSize ok
    int32_t photoStreamModeStatus = 0;
    int32_t photoStreamSizeStatus = 0;
    int32_t requestedPhotoWidth = 0;
    int32_t requestedPhotoHeight = 0;
    int32_t actualPhotoWidth = 0;
    int32_t actualPhotoHeight = 0;
    // "" | "mode_rejected" | "size_rejected" | "callback_timeout" |
    // "photo_error" | "camera_image_unavailable"
    std::string fallbackReason;
    int32_t photoErrorCode = 0;
    int32_t photoTimeouts = 0;
    int32_t updateErrors = 0;
};

struct CaptureStats {
    int32_t framesWritten = 0;
    int32_t writerQueueDrops = 0;
    int32_t blurRejects = 0;
    int32_t invalidFrames = 0;
    int32_t qualitySamples = 0;
    int32_t lightRejects = 0;
    // Counts of distinct tracking observations, not lost image files.
    int32_t skipMotion = 0;
    int32_t skipDistance = 0;
    int32_t skipElevation = 0;
    int32_t skipCellFull = 0;
    int32_t skipRepeat = 0;
    int32_t imuRejects = 0;
    int32_t trackingPauses = 0;
    int32_t relocalizations = 0;
    int32_t photoTimeouts = 0;
    int32_t depthAttempts = 0;
    int32_t depthErrors = 0;
    double updateMsP50 = 0.0;
    double updateMsP95 = 0.0;
    double previewFpsAvg = 0.0;
    double captureFps = 0.0;
    float sharpnessPassRate = 0.0f;
    float meanLumaAvg = 0.0f;
    double photoLatencyMsAvg = 0.0;
    double photoLatencyMsMax = 0.0;
    int32_t depthFrames = 0;
    int32_t confidenceFrames = 0;
    int32_t pointCount = 0;
    int32_t pointSamplesRaw = 0;
    int64_t durationMs = 0;
};

// Live coverage state. Object/portrait modes use spherical sectors around the
// anchor; room mode uses wall sectors and loop closure around the home pose.
struct CoverageStats {
    float azimuthDeg = 0.0f;
    float elevationDeg = 0.0f;
    float azimuthCoverageDeg = 0.0f;
    uint32_t layerMasks[3] = {};
    int32_t cellsHit = 0;
    int32_t sectorsHit = 0;
    int32_t sectorsTotal = 12;
    int32_t layersHit = 0;
    int32_t layersTotal = 3;
    int32_t sectorMinFrames = 0;
    bool loopClosed = false;
    bool anchorLocked = false;
    float distanceM = 0.0f;
    float completionRatio = 0.0f;
};

struct SceneAnchors {
    std::string method = "none";
    int32_t rayCount = 0;
    float baselineM = 0.0f;
    float spreadDeg = 0.0f;
    float residualM = 0.0f;
    bool hasObjectAnchor = false;
    bool estimated = false;
    float objectAnchor[3] = {0.0f, 0.0f, 0.0f};
    float approxObjectRadiusM = 0.0f;
    bool hasHomePose = false;
    float homePose[3] = {0.0f, 0.0f, 0.0f};
    // Detail phase only: absolute azimuth of the anchor-locking view around
    // the detail anchor; detail sectors cover reference +/- 90 degrees.
    bool hasReferenceAzimuth = false;
    float referenceAzimuthDeg = 0.0f;
};

// Filled by CaptureApp when the capture is stopped; consumed by the writer
// thread when it finalises manifest.json.
struct CaptureRuntimeInfo {
    int32_t stopTrackingReason = -1;
    bool completed = true;
    std::string error;
    CapabilityProbe probe;
    CaptureStats stats;
    CoverageStats coverage;
    SceneAnchors anchors;
    int64_t imuStartNs = 0;
    int64_t frameStartNs = 0;
    int64_t clockOffsetNs = 0;
    bool clockAligned = false;
    int32_t imuSamples = 0;
    // v1.3 phase snapshots. `stats` in each phase carries producer-side
    // counters; committed counters/coverage are filled by the writer.
    bool detailStarted = false;
    struct PhaseRuntime {
        bool present = false;
        CaptureStats stats;
        CoverageStats coverage;
        SceneAnchors anchors;
    };
    PhaseRuntime overallPhase;
    PhaseRuntime detailPhase;
};

} // namespace ARCapture

#endif // AR_CAPTURE_TYPES_H
