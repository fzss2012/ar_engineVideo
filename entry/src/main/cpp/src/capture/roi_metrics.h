// Copyright (c) 2026. Licensed under the Apache License, Version 2.0.
#pragma once

#include "capture_types.h"

#include <algorithm>
#include <cmath>
#include <cstdint>

namespace ARCapture {

// Project the object anchor (world metres) into the encoded image using the
// frame's camera-to-world GL pose and fitted intrinsics. Returns false when the
// anchor is behind the camera or projects far outside the image. The returned
// pixel radius is clamped to [6%, 30%] of the shorter image side so the ROI
// stays a useful, bounded region even though the anchor radius is an estimate.
inline bool ProjectAnchorToImage(const FramePose &pose, const CameraIntrinsics &k, const float anchor[3],
                                 float radiusM, int32_t width, int32_t height,
                                 float &u, float &v, float &radiusPx)
{
    if (width <= 0 || height <= 0 || !(k.fx > 0.0f) || !(k.fy > 0.0f) || !(radiusM > 0.0f)) {
        return false;
    }
    const float dx = anchor[0] - pose.t[0];
    const float dy = anchor[1] - pose.t[1];
    const float dz = anchor[2] - pose.t[2];
    const float *m = pose.matrix;
    // Camera-space coordinates: R^T (anchor - t); the GL camera looks along -Z.
    const float xc = m[0] * dx + m[4] * dy + m[8] * dz;
    const float yc = m[1] * dx + m[5] * dy + m[9] * dz;
    const float zc = m[2] * dx + m[6] * dy + m[10] * dz;
    const float depth = -zc;
    if (!std::isfinite(depth) || depth <= 0.05f) {
        return false;
    }
    const float pu = k.cx + k.fx * (xc / depth);
    const float pv = k.cy - k.fy * (yc / depth);
    if (!std::isfinite(pu) || !std::isfinite(pv) ||
        pu < -0.25f * width || pu > 1.25f * width || pv < -0.25f * height || pv > 1.25f * height) {
        return false;
    }
    const float shortSide = static_cast<float>(std::min(width, height));
    const float projected = k.fx * radiusM / depth;
    u = pu;
    v = pv;
    radiusPx = std::clamp(projected, 0.06f * shortSide, 0.30f * shortSide);
    return true;
}

// Aggregate the per-tile sharpness / luma grid over the square ROI centred at
// (u, v) with half-size radiusPx. A tile contributes when at least 25% of its
// area overlaps the ROI; weights are the overlap area. roiTiles == 0 means the
// ROI misses every tile (the caller keeps the full-frame metrics).
inline void ComputeRoiMetrics(FrameQuality &quality, int32_t width, int32_t height,
                              float u, float v, float radiusPx)
{
    quality.roiSharpness = 0.0f;
    quality.roiLuma = 0.0f;
    quality.roiTiles = 0;
    constexpr int32_t grid = FrameQuality::kTileGrid;
    if (width <= 0 || height <= 0 || radiusPx <= 0.0f) {
        return;
    }
    const float left = std::max(0.0f, u - radiusPx);
    const float right = std::min(static_cast<float>(width), u + radiusPx);
    const float top = std::max(0.0f, v - radiusPx);
    const float bottom = std::min(static_cast<float>(height), v + radiusPx);
    if (right <= left || bottom <= top) {
        return;
    }
    const float tileW = static_cast<float>(width) / grid;
    const float tileH = static_cast<float>(height) / grid;
    const float tileArea = tileW * tileH;
    double sharpSum = 0.0;
    double lumaSum = 0.0;
    double weightSum = 0.0;
    int32_t tiles = 0;
    for (int32_t row = 0; row < grid; ++row) {
        const float y0 = row * tileH;
        const float y1 = y0 + tileH;
        const float oy = std::min(bottom, y1) - std::max(top, y0);
        if (oy <= 0.0f) {
            continue;
        }
        for (int32_t col = 0; col < grid; ++col) {
            const float x0 = col * tileW;
            const float x1 = x0 + tileW;
            const float ox = std::min(right, x1) - std::max(left, x0);
            if (ox <= 0.0f) {
                continue;
            }
            const float overlap = ox * oy;
            if (overlap < 0.25f * tileArea) {
                continue;
            }
            const int32_t index = row * grid + col;
            sharpSum += overlap * quality.tileSharpness[index];
            lumaSum += overlap * quality.tileLuma[index];
            weightSum += overlap;
            ++tiles;
        }
    }
    if (tiles == 0 || weightSum <= 0.0) {
        return;
    }
    quality.roiSharpness = static_cast<float>(sharpSum / weightSum);
    quality.roiLuma = static_cast<float>(lumaSum / weightSum);
    quality.roiTiles = tiles;
}

} // namespace ARCapture
