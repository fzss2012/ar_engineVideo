// Copyright (c) 2026. Licensed under the Apache License, Version 2.0.
#pragma once

#include <algorithm>
#include <cmath>
#include <cstdint>
#include <mutex>

namespace ARCapture {

struct ImuWindowStats {
    int32_t count = 0;
    float meanRadS = 0.0f; // mean |omega| inside the window
    float peakRadS = 0.0f; // max |omega| inside the window
};

// Ring buffer of gyroscope samples (timestamp ns + angular rate magnitude in
// rad/s). Samples are pushed from the ArkTS sensor callback thread and queried
// on the AR worker thread for the +/-30 ms window around a frame timestamp
// (issue P0-2). A query over an empty buffer returns count = 0 so the writer
// can emit null instead of a fabricated zero.
class ImuWindow {
public:
    static constexpr int32_t kCapacity = 512; // ~5 s at 100 Hz

    void Reset()
    {
        std::lock_guard<std::mutex> lock(mutex_);
        count_ = 0;
        head_ = 0;
    }

    void Add(int64_t timestampNs, float gx, float gy, float gz)
    {
        if (timestampNs <= 0 || !std::isfinite(gx) || !std::isfinite(gy) || !std::isfinite(gz)) {
            return;
        }
        const float magnitude = std::sqrt(gx * gx + gy * gy + gz * gz);
        std::lock_guard<std::mutex> lock(mutex_);
        Sample &sample = samples_[head_];
        sample.timestampNs = timestampNs;
        sample.magnitude = magnitude;
        head_ = (head_ + 1) % kCapacity;
        if (count_ < kCapacity) {
            ++count_;
        }
    }

    ImuWindowStats Query(int64_t centerNs, int64_t beforeNs, int64_t afterNs) const
    {
        ImuWindowStats stats;
        if (centerNs <= 0 || beforeNs < 0 || afterNs < 0) {
            return stats;
        }
        const int64_t lo = centerNs - beforeNs;
        const int64_t hi = centerNs + afterNs;
        std::lock_guard<std::mutex> lock(mutex_);
        double sum = 0.0;
        for (int32_t i = 0; i < count_; ++i) {
            const Sample &sample = samples_[(head_ - 1 - i + kCapacity * 2) % kCapacity];
            if (sample.timestampNs < lo || sample.timestampNs > hi) {
                continue;
            }
            stats.peakRadS = std::max(stats.peakRadS, sample.magnitude);
            sum += sample.magnitude;
            ++stats.count;
        }
        if (stats.count > 0) {
            stats.meanRadS = static_cast<float>(sum / static_cast<double>(stats.count));
        }
        return stats;
    }

    int32_t Count() const
    {
        std::lock_guard<std::mutex> lock(mutex_);
        return count_;
    }

private:
    struct Sample {
        int64_t timestampNs = 0;
        float magnitude = 0.0f;
    };

    mutable std::mutex mutex_;
    Sample samples_[kCapacity] = {};
    int32_t head_ = 0;
    int32_t count_ = 0;
};

} // namespace ARCapture
