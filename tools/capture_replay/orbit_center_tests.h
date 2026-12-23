// Copyright (c) 2026. Licensed under the Apache License, Version 2.0.
#pragma once

#include "orbit_center.h"
#include <cassert>
#include <iostream>

inline void OrbitCenterTests()
{
    using namespace ARCapture;
    constexpr int64_t step = 50000000;
    // Crosshair aims at (0.22, 0.32, -0.12) from a translated row of cameras.
    auto aim = [](float x, float range, float error = 0.f) {
        FramePose p;
        const float yaw = std::atan2(x, range) + error;
        p.q[1] = std::sin(yaw / 2);
        p.q[3] = std::cos(yaw / 2);
        p.matrix[0] = p.matrix[10] = std::cos(yaw);
        p.matrix[2] = std::sin(yaw);
        p.matrix[8] = -p.matrix[2];
        p.matrix[3] = p.t[0] = .22f + x;
        p.matrix[7] = p.t[1] = .32f;
        p.matrix[11] = p.t[2] = -.12f + range;
        return p;
    };
    OrbitCenter center;
    for (int i = 0; i < 6; ++i) {
        const auto pose = aim(.02f * i - .05f, .48f);
        assert(center.Observe(pose, (i + 1) * step) == (i == 5));
    }
    assert(center.Count() == 6 && center.BaselineM() > .099f && center.SpreadDeg() > 11);
    assert(center.ResidualM() < 1e-6f);
    assert(std::abs(center.Center()[0] - .22f) < 1e-5f);
    assert(std::abs(center.Center()[1] - .32f) < 1e-5f);
    assert(std::abs(center.Center()[2] + .12f) < 1e-5f);

    center.Reset();
    bool ready = false;
    for (int i = 0; i < 10; ++i) {
        const float noise = i == 2 ? .15f : (i == 5 ? -.19f : .002f * (i % 3 - 1));
        auto pose = aim(.016f * i - .072f, .55f, noise);
        RotatePoseZ(pose, 90); // roll must not change the optical axis
        ready = center.Observe(pose, (i + 1) * step);
    }
    assert(ready && center.ResidualM() < .002f && std::abs(center.Center()[2] + .12f) < .01f);
    assert(!center.Observe(aim(.1f, .55f), 10 * step) && center.Count() == 10);
    assert(!center.Observe(aim(.1f, .55f), 9 * step) && center.Count() == 0);
    assert(!center.Observe(aim(0, .55f), step));
    assert(!center.Observe(aim(.5f, .55f), 2 * step) && center.Count() == 0);
    for (int i = 0; i < 40; ++i) {
        assert(!center.Observe(aim(0, .55f, i * .01f), (i + 1) * step)); // pure rotation
    }
    assert(center.Count() == 1);
    center.Reset();
    for (int i = 0; i < 40; ++i) {
        const float x = i * .012f;
        assert(!center.Observe(aim(x, .55f, -std::atan2(x, .55f)), (i + 1) * step)); // parallel axes
    }
    assert(center.Count() == 32 && center.SpreadDeg() < .01f);
    for (float range : {.09f, 1.6f, -.45f}) {
        center.Reset();
        for (int i = 0; i < 11; ++i) {
            float x = (i - 5) * .024f;
            auto pose = aim(x, std::abs(range));
            if (range < 0) pose.matrix[3] = pose.t[0] = .22f - x; // diverging rays
            assert(!center.Observe(pose, (i + 1) * step));
        }
    }
    center.Reset();
    for (int i = 0; i < 12; ++i) {
        auto pose = aim(.02f * i - .11f, .55f, i % 2 ? -.11f : .11f);
        assert(!center.Observe(pose, (i + 1) * step)); // no consistent stationary target
    }
    std::cout << "PASS orbit centre, outliers, baseline, timestamps, tracking jumps and degenerate rays\n";
}
