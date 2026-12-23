// Copyright (c) 2026. Licensed under the Apache License, Version 2.0.
#pragma once

#include "capture_geometry.h"
#include <array>

namespace ARCapture {

// Estimate the stationary point under the crosshair during a short side step.
// The caller freezes the result on the first true return. This estimates the
// aim point, which need not be the physical centre of an asymmetric object.
class OrbitCenter {
public:
    struct Config {
        int minPositions = 6;
        float minBaselineM = 0.085f;
        float minSpreadDeg = 7.0f;
        float maxResidualM = 0.010f;
        float minDepthM = 0.15f;
        float maxDepthM = 1.2f;
        float maxRayErrorM = 0.018f;
    };

    OrbitCenter() = default;
    explicit OrbitCenter(const Config &config) { Configure(config); }

    // Clears the fit while keeping the active phase thresholds.
    void Reset()
    {
        rays_ = {};
        count_ = 0;
        last_ = {};
        lastTime_ = 0;
        baseline_ = spread_ = residual_ = 0;
        center_[0] = center_[1] = center_[2] = 0;
    }

    // Applies phase-specific thresholds and clears the accumulated fit.
    // Overall object mode keeps the v1.2 defaults; detail mode uses closer-range values.
    void Configure(const Config &config)
    {
        config_ = config;
        Reset();
    }

    int Count() const { return count_; }
    float BaselineM() const { return baseline_; }
    float SpreadDeg() const { return spread_; }
    float ResidualM() const { return residual_; }
    const float *Center() const { return center_; }

    bool Observe(const FramePose &pose, int64_t timestampNs)
    {
        if (timestampNs <= 0 || timestampNs < lastTime_ || !ValidPose(pose)) {
            Reset();
            return false;
        }
        if (timestampNs == lastTime_) {
            return false;
        }
        const auto &m = pose.matrix;
        Ray ray{{pose.t[0], pose.t[1], pose.t[2]}, {-m[2], -m[6], -m[10]}};
        ray.d = ray.d * (1.0 / ray.d.Length());
        if (lastTime_) {
            const double dt = (timestampNs - lastTime_) * 1e-9;
            if (dt > 1.5 || (ray.o - last_.o).Length() > std::min(0.25, 0.06 + 1.5 * dt) ||
                ray.d.Dot(last_.d) < 0.7071) {
                Reset(); // never combine measurements across a tracking discontinuity
                return false;
            }
        }
        lastTime_ = timestampNs;
        last_ = ray;
        for (int i = 0; i < count_; ++i) {
            if ((ray.o - rays_[i].o).Length() < 0.01) {
                return false;
            }
        }
        if (count_ == kCapacity) {
            std::move(rays_.begin() + 1, rays_.end(), rays_.begin());
            --count_;
        }
        rays_[count_++] = ray;
        residual_ = 0;
        if (!EnoughMotion(UINT32_MAX)) {
            return false;
        }

        // At most 496 ray pairs. Deterministic consensus avoids letting a few
        // mis-aimed frames bias the initial range along a weakly observed axis.
        Fit best;
        for (int i = 0; i < count_; ++i) {
            const Ray &a = rays_[i];
            for (int j = i + 1; j < count_; ++j) {
                const Ray &b = rays_[j];
                const double dot = a.d.Dot(b.d);
                if (std::abs(dot) > 0.9986) { // nearly parallel (<3 degrees)
                    continue;
                }
                const Vec delta = b.o - a.o;
                const double u = delta.Dot(a.d), v = delta.Dot(b.d);
                const double s = (u - dot * v) / (1 - dot * dot);
                const double t = (dot * u - v) / (1 - dot * dot);
                if (s <= 0 || t <= 0) {
                    continue;
                }
                const Fit fit = Score((a.o + a.d * s + b.o + b.d * t) * 0.5);
                if (fit.n > best.n || (fit.n == best.n && fit.error < best.error)) {
                    best = fit;
                }
            }
        }
        Vec point{};
        for (int pass = 0; pass < 2; ++pass) {
            if (!Supported(best) || !Solve(best.mask, point)) {
                return false;
            }
            best = Score(point);
        }
        if (!Supported(best) || !(best.mask & Bit(count_ - 1)) || !EnoughMotion(best.mask)) {
            return false;
        }
        residual_ = static_cast<float>(std::sqrt(best.error / best.n));
        if (residual_ > config_.maxResidualM) {
            return false;
        }
        for (int i = 0; i < 3; ++i) {
            center_[i] = static_cast<float>(point.v[i]);
        }
        return true;
    }

private:
    static constexpr int kCapacity = 32;
    static uint32_t Bit(int i) { return uint32_t{1} << i; }

    struct Vec {
        double v[3];
        Vec operator+(Vec b) const { return {v[0]+b.v[0], v[1]+b.v[1], v[2]+b.v[2]}; }
        Vec operator-(Vec b) const { return {v[0]-b.v[0], v[1]-b.v[1], v[2]-b.v[2]}; }
        Vec operator*(double s) const { return {v[0]*s, v[1]*s, v[2]*s}; }
        double Dot(Vec b) const { return v[0]*b.v[0] + v[1]*b.v[1] + v[2]*b.v[2]; }
        double Length() const { return std::sqrt(Dot(*this)); }
        Vec Cross(Vec b) const
        {
            return {v[1]*b.v[2] - v[2]*b.v[1], v[2]*b.v[0] - v[0]*b.v[2], v[0]*b.v[1] - v[1]*b.v[0]};
        }
    };
    struct Ray { Vec o, d; };
    struct Fit { uint32_t mask = 0; int n = 0; double error = 0; };

    bool Supported(const Fit &fit) const { return fit.n >= config_.minPositions && 4 * fit.n >= 3 * count_; }

    bool EnoughMotion(uint32_t mask)
    {
        double minDot = 1, baseline = 0;
        for (int i = 0; i < count_; ++i) {
            if (!(mask & Bit(i))) continue;
            for (int j = i + 1; j < count_; ++j) {
                if (!(mask & Bit(j))) continue;
                const Ray &a = rays_[i], &b = rays_[j];
                const Vec mid = a.d + b.d;
                if (mid.Length() < 1e-6) continue;
                // Remove displacement along the viewing direction.
                baseline = std::max(baseline, (a.o - b.o).Cross(mid).Length() / mid.Length());
                minDot = std::min(minDot, a.d.Dot(b.d));
            }
        }
        baseline_ = static_cast<float>(baseline);
        spread_ = static_cast<float>(std::acos(std::clamp(minDot, -1., 1.)) * 57.295779513);
        return count_ >= config_.minPositions && baseline_ >= config_.minBaselineM &&
               spread_ >= config_.minSpreadDeg;
    }

    Fit Score(Vec point) const
    {
        Fit result;
        for (int i = 0; i < count_; ++i) {
            const Vec delta = point - rays_[i].o;
            const double depth = delta.Dot(rays_[i].d);
            const Vec miss = delta - rays_[i].d * depth;
            const double error = miss.Dot(miss);
            if (depth >= config_.minDepthM && depth <= config_.maxDepthM &&
                error <= config_.maxRayErrorM * config_.maxRayErrorM) {
                result.mask |= Bit(i);
                result.error += error;
                ++result.n;
            }
        }
        return result;
    }

    // Solve sum(I-dd^T) X = sum((I-dd^T) o) for the inlier rays in double precision.
    bool Solve(uint32_t mask, Vec &point) const
    {
        Vec rows[3]{}, rhs{};
        for (int i = 0; i < count_; ++i) {
            if (!(mask & Bit(i))) continue;
            const auto &[o, d] = rays_[i];
            rhs = rhs + (o - d * d.Dot(o));
            for (int r = 0; r < 3; ++r) {
                rows[r].v[r] += 1;
                rows[r] = rows[r] - d * d.v[r];
            }
        }
        const auto &[a, b, c] = rows;
        const double determinant = a.Dot(b.Cross(c));
        if (!(determinant > 1e-6)) return false;
        point = (b.Cross(c) * rhs.v[0] + c.Cross(a) * rhs.v[1] + a.Cross(b) * rhs.v[2]) * (1. / determinant);
        return true;
    }

    std::array<Ray, kCapacity> rays_{};
    int count_ = 0;
    Ray last_{};
    int64_t lastTime_ = 0;
    float baseline_ = 0, spread_ = 0, residual_ = 0;
    float center_[3]{};
    Config config_{};
};

} // namespace ARCapture
