// Copyright (c) 2026. Licensed under the Apache License, Version 2.0.
#pragma once

#include "capture_types.h"

#include <algorithm>
#include <cmath>
#include <cstdint>

namespace ARCapture {

// ---------------------------------------------------------------------------
// Azimuth helpers (degrees, world +Y up). Absolute azimuth normalization
// keeps values in [0, 360); relative differences are normalized independently
// to (-180, 180] so a tiny negative delta near the reference azimuth stays
// negative instead of snapping to 0 (matches validator relative_azimuth_deg).
// ---------------------------------------------------------------------------
inline float NormalizeAzimuthDeg(float degrees)
{
    double value = std::fmod(static_cast<double>(degrees), 360.0);
    if (value < 0.0) {
        value += 360.0;
    }
    if (value >= 360.0) {
        value -= 360.0;
    }
    float result = static_cast<float>(value);
    if (result >= 360.0f || result < 0.0f) {
        result = 0.0f;
    }
    return result;
}

// Signed circular difference a - b in (-180, 180].
inline float RelativeAzimuthDeg(float azimuth, float reference)
{
    double value = std::fmod(static_cast<double>(azimuth) - static_cast<double>(reference), 360.0);
    if (value > 180.0) {
        value -= 360.0;
    }
    if (value <= -180.0) {
        value += 360.0;
    }
    return static_cast<float>(value);
}

inline float CircularAzimuthDifferenceDeg(float a, float b)
{
    return std::abs(RelativeAzimuthDeg(a, b));
}

// Map a signed relative azimuth into a fan of `spanDeg` split into `sectors`
// equal bins centred on the reference. Returns -1 outside the fan.
inline int32_t SectorForFanAzimuth(float relativeDeg, int32_t sectors, float spanDeg = 180.0f)
{
    if (sectors <= 0 || !(spanDeg > 0.0f)) {
        return -1;
    }
    const double half = static_cast<double>(spanDeg) * 0.5;
    const double delta = static_cast<double>(relativeDeg);
    if (!(delta >= -half && delta <= half)) {
        return -1;
    }
    const int32_t sector = static_cast<int32_t>((delta + half) * static_cast<double>(sectors) /
                                                static_cast<double>(spanDeg));
    return std::max(0, std::min(sectors - 1, sector));
}

inline bool ValidIntrinsics(const CameraIntrinsics &k)
{
    if (!std::isfinite(k.fx) || !std::isfinite(k.fy) || !(k.fx > 0 && k.fy > 0) ||
        !(k.cx >= 0 && k.cx < k.referenceWidth && k.cy >= 0 && k.cy < k.referenceHeight)) {
        return false;
    }
    for (float coefficient : k.distortion) {
        if (!std::isfinite(coefficient)) {
            return false;
        }
    }
    return true;
}

// Aspect ratio distinguishes a transposed grid only. It cannot establish
// a flip, the sign of a quarter turn, a crop or any rotation of the pose.
inline int32_t GridRotationHypothesis(const CameraIntrinsics &k, int32_t w, int32_t h)
{
    if (int64_t(w) * k.referenceHeight == int64_t(h) * k.referenceWidth) {
        return 0;
    }
    return int64_t(w) * k.referenceWidth == int64_t(h) * k.referenceHeight ? 90 : -1;
}

// A change of pixel axes is independent of a change of physical camera axes.
// Preserve the SDK grid and reject a crop or a second application of the fit.
// Pixel centres are integer coordinates, so resize maps x -> (x + .5) * s - .5.
//
// allowNonUniform is reserved for depth/confidence images: AR Engine returns
// them at a different (often square, e.g. 256x256) resolution than the RGB
// reference grid. In that case x and y are scaled independently and the result
// is flagged uniformScale=false so the manifest can mark the projection as
// unverified instead of silently discarding every depth frame.
inline bool FitIntrinsicsImpl(CameraIntrinsics &k, int32_t ccw, int32_t width, int32_t height,
                              bool allowNonUniform)
{
    if (ccw % 90 || width <= 0 || height <= 0 || k.scaled || !ValidIntrinsics(k)) {
        return false;
    }
    CameraIntrinsics fitted = k;
    int32_t w = k.referenceWidth;
    int32_t h = k.referenceHeight;
    const int32_t rotation = (ccw % 360 + 360) % 360;
    for (int32_t angle = 0; angle < rotation; angle += 90) {
        std::swap(fitted.fx, fitted.fy);
        float oldX = fitted.cx;
        fitted.cx = fitted.cy;
        fitted.cy = static_cast<float>(w - 1) - oldX;
        std::swap(w, h);
        // Brown model hypothesis: (x',y')=(y,-x), (p1',p2')=(-p2,p1).
        // The original five SDK values remain available separately for calibration.
        std::swap(fitted.distortion[3], fitted.distortion[4]);
        fitted.distortion[3] = -fitted.distortion[3];
    }
    const bool uniform = int64_t(width) * h == int64_t(height) * w;
    if (!uniform && !allowNonUniform) {
        return false;
    }
    const double scaleX = double(width) / w;
    const double scaleY = double(height) / h;
    fitted.fx = static_cast<float>(fitted.fx * scaleX);
    fitted.fy = static_cast<float>(fitted.fy * scaleY);
    fitted.cx = static_cast<float>((fitted.cx + 0.5) * scaleX - 0.5);
    fitted.cy = static_cast<float>((fitted.cy + 0.5) * scaleY - 0.5);
    if (!std::isfinite(fitted.fx) || !std::isfinite(fitted.fy) ||
        !(fitted.cx >= 0 && fitted.cx < width && fitted.cy >= 0 && fitted.cy < height)) {
        return false;
    }
    fitted.scaled = true;
    fitted.uniformScale = uniform;
    fitted.rotationDegApplied = rotation;
    k = fitted;
    return true;
}

inline bool FitIntrinsicsToImage(CameraIntrinsics &k, int32_t ccw, int32_t width, int32_t height)
{
    return FitIntrinsicsImpl(k, ccw, width, height, false);
}

inline bool FitDepthIntrinsics(CameraIntrinsics &k, int32_t ccw, int32_t width, int32_t height)
{
    return FitIntrinsicsImpl(k, ccw, width, height, true);
}

inline bool ValidPose(const FramePose &pose)
{
    for (float v : pose.matrix) {
        if (!std::isfinite(v)) {
            return false;
        }
    }
    const float *m = pose.matrix;
    constexpr float tolerance = 1e-4f;
    if (std::abs(m[12]) > tolerance || std::abs(m[13]) > tolerance ||
        std::abs(m[14]) > tolerance || std::abs(m[15] - 1) > tolerance) {
        return false;
    }
    const auto &[x, y, z, w] = pose.q;
    const float norm = x*x + y*y + z*z + w*w;
    if (!std::isfinite(norm) || std::abs(norm - 1) > tolerance) {
        return false;
    }
    const float r[9] = {
        1-2*(y*y+z*z), 2*(x*y-z*w), 2*(x*z+y*w),
        2*(x*y+z*w), 1-2*(x*x+z*z), 2*(y*z-x*w),
        2*(x*z-y*w), 2*(y*z+x*w), 1-2*(x*x+y*y)
    };
    for (int row = 0; row < 3; ++row) {
        if (!std::isfinite(pose.t[row]) || std::abs(pose.t[row] - m[4 * row + 3]) > tolerance) {
            return false;
        }
        for (int col = 0; col < 3; ++col) {
            if (std::abs(m[4 * row + col] - r[3 * row + col]) > tolerance) {
                return false;
            }
        }
    }
    return true;
}

inline void RotatePoseZ(FramePose &pose, int32_t deg)
{
    const int32_t rotation = ((deg % 360) + 360) % 360;
    if (rotation == 0) {
        return;
    }
    const double radians = static_cast<double>(rotation) * 3.14159265358979323846 / 180.0;
    const double halfAngle = radians * 0.5;
    const double sinHalf = std::sin(halfAngle);
    const double cosHalf = std::cos(halfAngle);

    // q' = q (x) qz with qz = (0, 0, sin(a/2), cos(a/2)) so that the rotation
    // matrix is R' = R * Rz(a), i.e. the same right-multiplication applied to
    // both representations (Hamilton product, xyzw order).
    const double x = pose.q[0];
    const double y = pose.q[1];
    const double z = pose.q[2];
    const double w = pose.q[3];
    double qx = x * cosHalf + y * sinHalf;
    double qy = -x * sinHalf + y * cosHalf;
    double qz = w * sinHalf + z * cosHalf;
    double qw = w * cosHalf - z * sinHalf;
    const double norm = std::sqrt(qx * qx + qy * qy + qz * qz + qw * qw);
    if (norm <= 1e-9) {
        return;
    }
    qx /= norm;
    qy /= norm;
    qz /= norm;
    qw /= norm;
    pose.q[0] = static_cast<float>(qx);
    pose.q[1] = static_cast<float>(qy);
    pose.q[2] = static_cast<float>(qz);
    pose.q[3] = static_cast<float>(qw);

    const double cosA = std::cos(radians);
    const double sinA = std::sin(radians);
    for (int32_t row = 0; row < 3; ++row) {
        const double m0 = pose.matrix[row * 4 + 0];
        const double m1 = pose.matrix[row * 4 + 1];
        // (R * Rz)[row][0] = m0*cos + m1*sin, [row][1] = -m0*sin + m1*cos.
        pose.matrix[row * 4 + 0] = static_cast<float>(m0 * cosA + m1 * sinA);
        pose.matrix[row * 4 + 1] = static_cast<float>(-m0 * sinA + m1 * cosA);
    }
}

} // namespace ARCapture
