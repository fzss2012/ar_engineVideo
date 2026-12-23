// Copyright (c) 2026. Licensed under the Apache License, Version 2.0.
#pragma once

#include "capture_types.h"
#include "capture_geometry.h"
#include "coverage_policy.h"
#include <algorithm>
#include <cmath>

namespace ARCapture {

// Advance the sampling reference only upon successful queue admission.
// Coverage is independently derived from the writer's committed frames.
class CaptureGate {
public:
    enum class Decision {
        kCandidate, kSkip, kDiscontinuity, kMove, kDistance, kElevation, kCellFull, kRepeat, kShake
    };

    Decision Observe(const FrameMeta &frame, const ModeConfig &mode)
    {
        const int64_t now = frame.frameTimestampNs;
        if (now <= 0 || (lastObservation_ && now < lastObservation_)) {
            return Decision::kDiscontinuity;
        }
        if (now == lastObservation_) {
            return Decision::kSkip; // UPDATE_MODE_LATEST may return the previous frame.
        }
        if (lastObservation_ && mode.requiresAnchor) {
            const float elapsed = static_cast<float>(now - lastObservation_) * 1e-9f;
            // Treat a physically implausible discontinuity as a segment boundary.
            if (Distance(frame.pose, previous_) > 0.15f + elapsed * 2.0f ||
                Angle(frame.pose, previous_) > 35.0f + elapsed * 240.0f) {
                return Decision::kDiscontinuity;
            }
        }
        previous_ = frame.pose;
        lastObservation_ = now;
        if (++stableFrames_ < 4) {
            return Decision::kSkip;
        }
        if (lastAccepted_ == 0) {
            return Decision::kCandidate;
        }
        if (now - lastAccepted_ < mode.minIntervalMs * 1000000LL) {
            return Decision::kSkip;
        }
        const float displacement = Distance(frame.pose, accepted_);
        if (mode.requiresAnchor && displacement < 0.008f) {
            return Decision::kMove; // Do not spend the orbit budget on pure rotation.
        }
        // Detail phase requires real translation: pure rotation must not fill
        // close-up coverage cells. Legacy modes keep the OR rule.
        const bool movedEnough = displacement >= mode.keyframeTranslationM;
        const bool turnedEnough =
            !mode.requireTranslation && Angle(frame.pose, accepted_) >= mode.keyframeRotationDeg;
        return movedEnough || turnedEnough ? Decision::kCandidate : Decision::kMove;
    }

    Decision CheckView(const FrameMeta &frame, const ModeConfig &mode, const CoverageStats &committed) const
    {
        // Distance, elevation and angular spacing are checked before copying pixels.
        if (mode.requiresAnchor && !(frame.distanceM >= mode.distanceBandMinM &&
                                     frame.distanceM <= mode.distanceBandMaxM)) {
            return Decision::kDistance;
        }
        if (mode.mode != CaptureMode::kObject) {
            return Decision::kCandidate;
        }
        const int layer = frame.elevationLayer;
        const int sector = frame.azimuthSector;
            if (layer < 0 || layer >= mode.elevationLayers || sector < 0 || sector >= mode.sectorCount) {
                return Decision::kElevation;
            }
        // Reserve at least one complete low, middle and high orbit. Prefer
        // observations distributed across the bin over a burst at one edge.
        const Cell &cell = cells_[layer][sector];
            const int limit = committed.cellsHit < CoverageCells(mode) ? mode.cellReserveFrames : mode.cellMaxFrames;
            if (cell.count >= limit) {
                return Decision::kCellFull;
            }
            for (int i = 0; i < cell.count; ++i) {
                if (CircularAzimuthDifferenceDeg(cell.azimuths[i], frame.azimuthDeg) < mode.repeatAzimuthDeg) {
                    return Decision::kRepeat;
                }
        }
        return Decision::kCandidate;
    }

    void Accept(const FrameMeta &frame)
    {
        AcceptWithGrid(frame, 3, 12, 4);
    }

    void Accept(const FrameMeta &frame, const ModeConfig &mode)
    {
        AcceptWithGrid(frame, mode.elevationLayers, mode.sectorCount, mode.cellMaxFrames);
    }

private:
    void AcceptWithGrid(const FrameMeta &frame, int32_t layers, int32_t sectors, int32_t cellCap)
    {
        lastAccepted_ = frame.frameTimestampNs;
        accepted_ = frame.pose;
        if (frame.elevationLayer >= 0 && frame.elevationLayer < layers && frame.elevationLayer < 3 &&
            frame.azimuthSector >= 0 && frame.azimuthSector < sectors && frame.azimuthSector < 12) {
            Cell &cell = cells_[frame.elevationLayer][frame.azimuthSector];
            const int32_t limit = std::max(1, std::min(4, cellCap));
            if (cell.count < limit) {
                cell.azimuths[cell.count++] = frame.azimuthDeg;
            }
        }
    }
    static float Distance(const FramePose &a, const FramePose &b)
    {
        return std::hypot(a.t[0] - b.t[0], a.t[1] - b.t[1], a.t[2] - b.t[2]);
    }
    static float Angle(const FramePose &a, const FramePose &b)
    {
        const float dot = a.q[0]*b.q[0] + a.q[1]*b.q[1] + a.q[2]*b.q[2] + a.q[3]*b.q[3];
        return 2.0f * std::acos(std::min(1.0f, std::abs(dot))) * 57.2957795f;
    }

    struct Cell {
        int count = 0;
        float azimuths[4] = {};
    };
    Cell cells_[3][12] = {};
    int64_t lastObservation_ = 0;
    int64_t lastAccepted_ = 0;
    int32_t stableFrames_ = 0;
    FramePose previous_;
    FramePose accepted_;
};

} // namespace ARCapture
