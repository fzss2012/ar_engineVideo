// Copyright (c) 2026. Licensed under the Apache License, Version 2.0.
#pragma once

#include "capture_types.h"
#include <algorithm>
#include <cmath>

namespace ARCapture {

// Coverage is a property of committed observations. The bins are wider than
// the requested orbit centres to allow ordinary hand-held variation.
inline int32_t ElevationLayer(const ModeConfig &mode, float degrees)
{
    if (!std::isfinite(degrees) || mode.mode == CaptureMode::kRoom) {
        return -1;
    }
    if (mode.mode == CaptureMode::kPortrait) {
        return degrees < 10.0f ? 0 : 1;
    }
    if (mode.mode == CaptureMode::kFree) {
        return degrees < 22.0f ? 0 : (degrees < 52.0f ? 1 : 2);
    }
    if (degrees < mode.minElevationDeg || degrees > mode.maxElevationDeg) {
        return -1;
    }
    if (mode.elevationLayers <= 1) {
        return 0;
    }
    if (degrees < mode.elevationCut1Deg) {
        return 0;
    }
    if (mode.elevationLayers == 2) {
        return 1;
    }
    return degrees < mode.elevationCut2Deg ? 1 : 2;
}

inline int32_t CoverageCells(const ModeConfig &mode)
{
    return mode.sectorCount * (mode.mode == CaptureMode::kRoom ? 1 : mode.elevationLayers);
}

inline void AccumulateCoverage(CoverageStats &c, const FrameMeta &frame, const ModeConfig &mode)
{
    c.sectorsTotal = mode.sectorCount;
    c.layersTotal = mode.elevationLayers;
    const int layer = mode.mode == CaptureMode::kRoom ? 0 : frame.elevationLayer;
    const int sector = frame.azimuthSector;
    if (sector < 0 || sector >= mode.sectorCount || sector >= 32 ||
        layer < 0 || layer >= mode.elevationLayers || layer >= 3) {
        return;
    }
    const uint32_t bit = 1u << sector;
    if (c.layerMasks[layer] & bit) {
        return;
    }
    if (((c.layerMasks[0] | c.layerMasks[1] | c.layerMasks[2]) & bit) == 0) {
        ++c.sectorsHit;
    }
    if (!c.layerMasks[layer] && mode.mode != CaptureMode::kRoom) {
        ++c.layersHit;
    }
    c.layerMasks[layer] |= bit;
    ++c.cellsHit;
    c.azimuthCoverageDeg = mode.coverageAzimuthSpanDeg * c.sectorsHit / mode.sectorCount;
}

inline bool CoverageReady(const CoverageStats &c, const ModeConfig &mode, int32_t frames)
{
    if (frames < mode.minFramesForReport || frames > mode.maxFrames) {
        return false;
    }
    if (mode.mode == CaptureMode::kFree) {
        return true;
    }
    if (mode.mode == CaptureMode::kRoom) {
        return c.loopClosed && c.sectorsHit * 5 >= mode.sectorCount * 4;
    }
    return c.cellsHit == CoverageCells(mode);
}

inline const char *CaptureGrade(const CoverageStats &c, const ModeConfig &mode, int32_t frames,
                                float passRate, bool trackingOk)
{
    if (!trackingOk || !CoverageReady(c, mode, frames) || !(passRate >= 0.8f)) {
        return "C";
    }
    return passRate >= 0.9f ? "A" : "B";
}

} // namespace ARCapture
