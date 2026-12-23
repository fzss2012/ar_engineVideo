// Deterministic host input for CaptureApp. This is not an emulator of the driver.
#pragma once
#include <atomic>
#include <cmath>
#include <cstdint>
#include <cstring>
#include <vector>

using AREngine_ARStatus = int;
using AREngine_ARPoseType = int;
using AREngine_ARFocusMode = int;
using AREngine_ARTrackingState = int;
using AREngine_ARTrackingStateReason = int;
using AREngine_ARImageFormat = int;
struct AREngine_ARSession {};
struct AREngine_ARCamera {};
struct AREngine_ARCameraIntrinsics {};
struct AREngine_ARFrame {};
struct AREngine_ARPose {};
struct AREngine_ARConfig {};
struct AREngine_ARImage {};

constexpr int ARENGINE_SUCCESS = 0, ARENGINE_TRACKING_STATE_TRACKING = 0, ARENGINE_TRACKING_STATE_PAUSED = 1,
              ARENGINE_TRACKING_STATE_STOPPED = 2, ARENGINE_TRACKING_STATE_REASON_NONE = 0,
              ARENGINE_POSE_TYPE_IDENTITY = 0, ARENGINE_POSE_RAW_SIZE = 7, ARENGINE_FEATURE_TYPE_DEPTH = 1,
              ARENGINE_DEPTH_MODE_AUTOMATIC = 1, ARENGINE_IMAGE_STREAM_MODE_PREVIEW = 1,
              ARENGINE_UPDATE_MODE_LATEST = 1, ARENGINE_FOCUS_MODE_AUTO = 1, ARENGINE_FOCUS_MODE_FIXED = 0,
              ARENGINE_IMAGE_UNKNOWN = 0, ARENGINE_IMAGE_YUV_420_888 = 2, ARENGINE_ERROR_FATAL = 1009200001,
              ARENGINE_PLANE_FINDING_MODE_DISABLED = 0;

namespace replay {
inline std::atomic<int> input{0};
inline std::atomic<bool> lost{false}, badDimensions{false}, shortChroma{false}, missingPlane{false}, sameGrid{false};
inline std::atomic<bool> depthCapable{false}, depthOk{true};
// Simulates AR Engine only serving depth after the RGB camera image of the
// same frame was acquired (exercises the post-RGB retry in CaptureApp).
inline std::atomic<bool> depthFailBeforeRgb{false}, rgbAcquiredThisFrame{false};
// Depth plane layout reported to the app (issue P1-1): 0 = pixelStride 2 with
// byte rowStride 2*w (compact), 1 = pixelStride 1 with byte rowStride 2*w,
// 2 = pixelStride 1 with sample rowStride w, 3 = invalid layout (rowStride 1)
// that must be rejected with DepthReject::kPlaneLayout.
inline std::atomic<int> depthStrideMode{0};
inline std::atomic<int> updates{0};
inline AREngine_ARSession session;
inline AREngine_ARFrame frame;
inline AREngine_ARConfig config;
inline AREngine_ARCamera camera;
inline AREngine_ARCameraIntrinsics intrinsics;
inline AREngine_ARImage image;
inline AREngine_ARImage depthImage;
inline AREngine_ARImage confidenceImage;
inline AREngine_ARPose pose;
inline int step = 0;
constexpr int width = 1440, height = 1080, row = width + 16;
constexpr int depthWidth = 256, depthHeight = 256;
inline std::vector<uint8_t> gray(row * height, 100), uv(row * height / 2, 128);
inline std::vector<uint16_t> depthPixels(depthWidth * depthHeight, 500);
inline std::vector<uint8_t> confidencePixels(depthWidth * depthHeight, 2);
inline int64_t Time() { return 1000000000000LL + 300000000LL * step; }

// A camera at radius 0.45 m facing the origin. The sensor's local +Z points out.
inline void LookAtPose(float camX, float camY, float camZ, float tx, float ty, float tz, float *q, float *m)
{
    float fx = tx - camX, fy = ty - camY, fz = tz - camZ;
    const float len = std::sqrt(fx * fx + fy * fy + fz * fz);
    fx /= len; fy /= len; fz /= len;
    const float yaw = std::atan2(-fx, -fz);
    const float pitch = std::asin(std::max(-1.0f, std::min(1.0f, -fy)));
    const float x = std::sin(yaw), z = std::cos(yaw), y = std::sin(pitch), u = std::cos(pitch);
    const float a = std::cos(yaw / 2), b = std::sin(yaw / 2), c = std::cos(pitch / 2), d = std::sin(pitch / 2);
    float raw[] = {-a * d, b * c, b * d, a * c, camX, camY, camZ};
    float matrix[] = {z, 0, -x, 0, -x * y, u, -z * y, 0, x * u, y, z * u, 0, camX, camY, camZ, 1};
    if (q) std::memcpy(q, raw, sizeof(raw));
    if (m) std::memcpy(m, matrix, sizeof(matrix));
}

inline void Pose(float *q, float *m)
{
    constexpr float rad = 0.01745329252f;
    // Detail anchor calibration: a sideways row ending at x=0.12 so the
    // lock view sees the anchor at a deterministic non-zero reference
    // azimuth (atan2(0.12, 0.24) = 26.565 deg).
    if (step >= 200 && step <= 207) {
        const float xs[] = {0.05f, 0.064f, 0.078f, 0.092f, 0.106f, 0.12f, 0.12f, 0.12f};
        LookAtPose(xs[step - 200], 0.0f, 0.36f, 0.0f, 0.0f, 0.12f, q, m);
        return;
    }
    // Detail frames: 4 round-robin passes over 8 relative azimuth sectors x 2
    // layers, generated around the same non-zero reference azimuth as the
    // lock view so the full 180 degree fan (16 cells) is covered.
    if (step >= 300) {
        const int k = step - 300;
        const int round = k / 16;
        const int pos = k % 16;
        // Sweep layer 0 ascending then layer 1 descending so consecutive
        // detail views stay close enough for the discontinuity gate.
        const int layer = pos >= 8 ? 1 : 0;
        const int sector = layer == 0 ? pos : (15 - pos);
        const float offsets[] = {-9.5f, -3.2f, 3.2f, 9.5f};
        const float reference = std::atan2(0.12f, 0.24f);
        const float azimuth = reference +
            (-78.75f + 22.5f * sector + offsets[round % 4]) * rad;
        const float el = (layer == 0 ? 15.0f : 55.0f) * rad;
        const float R = 0.25f;
        const float tx = 0.0f, ty = 0.0f, tz = 0.12f;
        LookAtPose(tx + R * std::sin(azimuth) * std::cos(el), ty + R * std::sin(el),
                   tz + R * std::cos(azimuth) * std::cos(el), tx, ty, tz, q, m);
        return;
    }
    const int i = step - 4;
    float yaw = step < 0 ? (step + 1) * 1.75f * rad :
                (i < 0 ? 0 : (i % 24 * 15 + 7.5f) * rad);
    float pitch = i < 0 ? 0 : (i < 24 ? 10 : (i < 48 ? 36 : 67)) * rad;
    float x = std::sin(yaw), z = std::cos(yaw), u = std::cos(pitch), y = std::sin(pitch);
    const float a = std::cos(yaw/2), b = std::sin(yaw/2), c = std::cos(pitch/2), d = std::sin(pitch/2);
    float raw[] = {-a*d, b*c, b*d, a*c, .45f*x*u, .45f*y, .45f*z*u};
    float matrix[] = {z,0,-x,0, -x*y,u,-z*y,0, x*u,y,z*u,0, raw[4],raw[5],raw[6],1};
    if (q) std::memcpy(q, raw, sizeof(raw));
    if (m) std::memcpy(m, matrix, sizeof(matrix));
}
} // namespace replay

#define REPLAY_OK(name) inline int HMS_AREngine_##name(...) { return ARENGINE_SUCCESS; }
REPLAY_OK(ARSession_Stop)
REPLAY_OK(ARSession_Destroy)
REPLAY_OK(ARSession_Configure)
REPLAY_OK(ARSession_Resume)
REPLAY_OK(ARSession_Pause)
REPLAY_OK(ARSession_SetDisplayGeometry)
REPLAY_OK(ARConfig_SetFocusMode)
REPLAY_OK(ARConfig_SetPreviewSize)
REPLAY_OK(ARConfig_SetUpdateMode)
REPLAY_OK(ARConfig_SetImageStreamMode)
REPLAY_OK(ARConfig_SetDepthMode)
REPLAY_OK(ARConfig_SetPlaneFindingMode)
REPLAY_OK(ARConfig_Destroy)
REPLAY_OK(ARCamera_GetPose)
REPLAY_OK(ARCamera_GetImageIntrinsics)
REPLAY_OK(ARCameraIntrinsics_Destroy)
REPLAY_OK(ARFrame_Destroy)
REPLAY_OK(ARPose_Destroy)
REPLAY_OK(ARImage_Release)
#undef REPLAY_OK
inline int HMS_AREngine_CheckSupported(int) { return replay::depthCapable ? 0 : -1; }
inline int HMS_AREngine_ARFrame_AcquireDepthImage16Bits(void *, void *, AREngine_ARImage **p)
{
    if (!replay::depthCapable || !replay::depthOk) return -1;
    if (replay::depthFailBeforeRgb && !replay::rgbAcquiredThisFrame) return ARENGINE_ERROR_FATAL;
    *p = &replay::depthImage;
    return 0;
}
inline int HMS_AREngine_ARFrame_AcquireDepthConfidenceImage(void *, void *, AREngine_ARImage **p)
{
    if (!replay::depthCapable || !replay::depthOk) return -1;
    *p = &replay::confidenceImage;
    return 0;
}
inline void HMS_AREngine_ARCamera_Release(AREngine_ARCamera *) {}
inline int HMS_AREngine_ARSession_Create(void *, void *, AREngine_ARSession **p) { *p = &replay::session; return 0; }
inline int HMS_AREngine_ARSession_Update(void *, void *)
{
    replay::step = replay::input.load();
    replay::rgbAcquiredThisFrame = false;
    ++replay::updates;
    return 0;
}
inline int HMS_AREngine_ARConfig_Create(void *, AREngine_ARConfig **p) { *p = &replay::config; return 0; }
inline int HMS_AREngine_ARConfig_GetFocusMode(void *, void *, int *p) { *p = 1; return 0; }
inline int HMS_AREngine_ARFrame_Create(void *, AREngine_ARFrame **p) { *p = &replay::frame; return 0; }
inline int HMS_AREngine_ARFrame_AcquireCamera(void *, void *, AREngine_ARCamera **p) { *p = &replay::camera; return 0; }
inline int HMS_AREngine_ARFrame_GetTimestamp(void *, void *, int64_t *p) { *p = replay::Time(); return 0; }
inline int HMS_AREngine_ARCamera_GetTrackingState(void *, void *, int *p) { *p = replay::lost ? 1 : 0; return 0; }
inline int HMS_AREngine_ARCamera_GetTrackingStateReason(void *, void *, int *p) { *p = 0; return 0; }
inline int HMS_AREngine_ARPose_Create(void *, void *, int, AREngine_ARPose **p) { *p = &replay::pose; return 0; }
inline int HMS_AREngine_ARPose_GetPoseRaw(void *, void *, float *p, int) { replay::Pose(p, nullptr); return 0; }
inline int HMS_AREngine_ARPose_GetMatrix(void *, void *, float *m, int) { replay::Pose(nullptr, m); return 0; }
inline int HMS_AREngine_ARCameraIntrinsics_Create(void *, AREngine_ARCameraIntrinsics **p)
{
    *p = &replay::intrinsics;
    return 0;
}
inline int HMS_AREngine_ARCameraIntrinsics_GetFocalLength(void *, void *, float *x, float *y)
{
    *x = 1020; *y = 1022; return 0;
}
inline int HMS_AREngine_ARCameraIntrinsics_GetPrincipalPoint(void *, void *, float *x, float *y)
{
    *x = replay::sameGrid ? 726 : 539; *y = replay::sameGrid ? 539 : 726; return 0;
}
inline int HMS_AREngine_ARCameraIntrinsics_GetImageDimensions(void *, void *, int *w, int *h)
{
    *w = replay::sameGrid ? 1440 : 1080; *h = replay::sameGrid ? 1080 : (replay::badDimensions ? 1920 : 1440); return 0;
}
inline int HMS_AREngine_ARCameraIntrinsics_GetDistortion(void *, void *, float *p, int)
{
    p[3] = 0.0002f; p[4] = -0.0004f; return 0;
}
inline int HMS_AREngine_ARFrame_AcquireCameraImage(void *, void *, AREngine_ARImage **p)
{
    using namespace replay;
    rgbAcquiredThisFrame = true;
    for (int y = 0; y < height; ++y) {
        for (int x = 0; x < width; ++x) {
            gray[y*row+x] = 60 + 80*((x/16 + y/16) % 2) + (step % 72);
        }
    }
    *p = &image;
    return 0;
}
inline int HMS_AREngine_ARImage_GetWidth(const void *, const void *img, int *p)
{
    const bool depthLike = img == &replay::depthImage || img == &replay::confidenceImage;
    *p = depthLike ? replay::depthWidth : replay::width;
    return 0;
}
inline int HMS_AREngine_ARImage_GetHeight(const void *, const void *img, int *p)
{
    const bool depthLike = img == &replay::depthImage || img == &replay::confidenceImage;
    *p = depthLike ? replay::depthHeight : replay::height;
    return 0;
}
inline int HMS_AREngine_ARImage_GetFormat(const void *, const void *, int *p) { *p = ARENGINE_IMAGE_YUV_420_888; return 0; }
inline int HMS_AREngine_ARImage_GetPlaneCount(const void *, const void *img, int *p)
{
    const bool depthLike = img == &replay::depthImage || img == &replay::confidenceImage;
    *p = depthLike ? 1 : (replay::missingPlane ? 2 : 3);
    return 0;
}
inline int HMS_AREngine_ARImage_GetTimestamp(const void *, const void *img, int64_t *t)
{
    *t = img == &replay::depthImage || img == &replay::confidenceImage ? replay::Time() : replay::Time() + 10;
    return 0;
}
inline int HMS_AREngine_ARImage_GetPlaneRowStride(const void *, const void *img, int, int *p)
{
    if (img == &replay::depthImage) {
        const int mode = replay::depthStrideMode.load();
        *p = mode == 2 ? replay::depthWidth : (mode == 3 ? 1 : replay::depthWidth * 2);
        return 0;
    }
    if (img == &replay::confidenceImage) { *p = replay::depthWidth; return 0; }
    *p = replay::row;
    return 0;
}
inline int HMS_AREngine_ARImage_GetPlanePixelStride(const void *, const void *img, int i, int *p)
{
    if (img == &replay::depthImage) { *p = replay::depthStrideMode.load() == 0 ? 2 : 1; return 0; }
    if (img == &replay::confidenceImage) { *p = 1; return 0; }
    *p = i ? 2 : 1;
    return 0;
}
inline int HMS_AREngine_ARImage_GetPlaneData(const void *, const void *img, int i, const uint8_t **p, int *n)
{
    if (img == &replay::depthImage) {
        *p = reinterpret_cast<const uint8_t *>(replay::depthPixels.data());
        *n = int(replay::depthPixels.size() * sizeof(uint16_t));
        return 0;
    }
    if (img == &replay::confidenceImage) {
        *p = replay::confidencePixels.data();
        *n = int(replay::confidencePixels.size());
        return 0;
    }
    using namespace replay;
    *p = i ? uv.data() + (i - 1) : gray.data();
    *n = i ? int(uv.size()) - 17 - int(shortChroma) : int(gray.size()) - 16;
    return 0;
}
