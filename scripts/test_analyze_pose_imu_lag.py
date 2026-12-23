#!/usr/bin/env python3
"""Unit tests for scripts/analyze_pose_imu_lag.py (standard library only)."""

from __future__ import annotations

import math
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import analyze_pose_imu_lag as analysis  # noqa: E402


def yaw_quat(angle_rad: float) -> list[float]:
    return [0.0, math.sin(angle_rad / 2.0), 0.0, math.cos(angle_rad / 2.0)]


def omega_profile(t: float) -> float:
    return 0.6 + 0.5 * math.sin(2.0 * math.pi * t / 1.5)


def yaw_at(t: float) -> float:
    # Integral of omega_profile from 0 to t (radians).
    return 0.6 * t - 0.5 * (1.5 / (2.0 * math.pi)) * (math.cos(2.0 * math.pi * t / 1.5) - 1.0)


class WindowTests(unittest.TestCase):
    def test_window_stats_bounds(self):
        times = [i * 10_000_000 for i in range(0, 101)]  # 0 .. 1.0 s at 100 Hz
        mags = [0.25] * len(times)
        stats = analysis.window_stats(times, mags, 100_000_000, 130_000_000)
        self.assertEqual(stats["count"], 4)  # 100, 110, 120, 130 ms inclusive
        self.assertAlmostEqual(stats["mean"], 0.25, places=6)
        self.assertAlmostEqual(stats["peak"], 0.25, places=6)

    def test_window_peak_uses_largest_sample(self):
        times = [0, 10_000_000, 20_000_000]
        mags = [0.1, 0.9, 0.2]
        stats = analysis.window_stats(times, mags, 0, 20_000_000)
        self.assertEqual(stats["count"], 3)
        self.assertAlmostEqual(stats["peak"], 0.9, places=6)
        self.assertAlmostEqual(stats["mean"], 0.4, places=6)

    def test_integrate_constant_signal(self):
        times = [i * 10_000_000 for i in range(0, 101)]
        mags = [0.5] * len(times)
        integral = analysis.integrate_window(times, mags, 0, 1_000_000_000)
        self.assertAlmostEqual(integral, 0.5, places=6)
        partial = analysis.integrate_window(times, mags, 200_000_000, 600_000_000)
        self.assertAlmostEqual(partial, 0.2, places=6)

    def test_quat_angle(self):
        q0 = yaw_quat(0.0)
        self.assertAlmostEqual(analysis.quat_angle_deg(q0, yaw_quat(math.radians(30))), 30.0, places=3)
        self.assertAlmostEqual(analysis.quat_angle_deg(q0, yaw_quat(math.radians(90))), 90.0, places=3)
        # q and -q describe the same rotation
        self.assertAlmostEqual(analysis.quat_angle_deg(q0, [-v for v in yaw_quat(math.radians(30))]), 30.0, places=3)


class ClockOffsetTests(unittest.TestCase):
    def build_series(self, offset_ms: float):
        frames = []
        for index in range(0, 36):
            t = 1.0 + index * 0.35
            frames.append({
                "frame_id": index,
                "timestamp_ns": int(round(t * 1e9)),
                "pose_c2w_gl": {"q_xyzw": yaw_quat(yaw_at(t))},
            })
        gyro_times = []
        gyro_mags = []
        for index in range(0, 1400):
            physical = index * 0.01  # 0 .. 14 s
            gyro_times.append(int(round((physical + offset_ms / 1000.0) * 1e9)))
            gyro_mags.append(omega_profile(physical))
        return frames, gyro_times, gyro_mags

    def test_recovers_injected_clock_offset(self):
        frames, gyro_times, gyro_mags = self.build_series(offset_ms=33.0)
        pairs = analysis.pose_pairs(frames)
        result = analysis.estimate_clock_offset(pairs, gyro_times, gyro_mags, step_ms=3.0)
        self.assertIsNotNone(result["best_offset_ms"])
        self.assertLessEqual(abs(result["best_offset_ms"] - 33.0), 6.0, result)
        self.assertLess(result["rms_deg_at_best"], result["rms_deg_at_zero"])
        self.assertGreater(result["correlation"], 0.95)

    def test_zero_offset_is_recovered(self):
        frames, gyro_times, gyro_mags = self.build_series(offset_ms=0.0)
        pairs = analysis.pose_pairs(frames)
        result = analysis.estimate_clock_offset(pairs, gyro_times, gyro_mags, step_ms=3.0)
        self.assertLessEqual(abs(result["best_offset_ms"]), 6.0, result)
        self.assertLess(result["rms_deg_at_best"], 0.5)

    def test_no_gyro_returns_empty_clock(self):
        frames, _, _ = self.build_series(offset_ms=0.0)
        pairs = analysis.pose_pairs(frames)
        result = analysis.estimate_clock_offset(pairs, [], [])
        self.assertIsNone(result["best_offset_ms"])


class AnalyzeBundleTests(unittest.TestCase):
    def write_bundle(self, root: Path, omega: float, offset_ms: float, varying: bool = False) -> None:
        frames = []
        for index in range(0, 14):
            t = 1.0 + index * 0.3
            yaw = yaw_at(t) if varying else omega * t
            frames.append({
                "frame_id": index,
                "timestamp_ns": int(round(t * 1e9)),
                "pose_c2w_gl": {"q_xyzw": yaw_quat(yaw)},
            })
        (root / "frames.jsonl").write_text("\n".join(__import__("json").dumps(f) for f in frames) + "\n", encoding="utf-8")
        rows = ["timestamp_ns,sensor,x,y,z"]
        for index in range(0, 1600):
            physical = index * 0.01
            stamp = int(round((physical + offset_ms / 1000.0) * 1e9))
            rate = omega_profile(physical) if varying else omega
            rows.append(f"{stamp},gyro,{rate},0.0,0.0")
            rows.append(f"{stamp + 5_000_000},accel,0.0,9.8,0.0")
        (root / "imu.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")
        (root / "manifest.json").write_text(__import__("json").dumps({"duration_ms": 6000, "num_frames": 14}), encoding="utf-8")

    def test_gate_counts_and_duration(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_bundle(root, omega=0.12, offset_ms=0.0)
            result = analysis.analyze(root, thresholds=(0.10, 0.15), offset_ms=0.0)
            self.assertEqual(result["frames"], 14)
            self.assertEqual(result["gate"]["0.10"]["mean_pass"], 0)
            self.assertEqual(result["gate"]["0.15"]["mean_pass"], 14)
            self.assertEqual(result["gate"]["0.15"]["peak_pass"], 14)
            self.assertAlmostEqual(result["angular_speed"]["window_mean_rad_s"]["p50"], 0.12, places=3)
            self.assertEqual(result["duration"]["frame_span_ms"], 3900.0)
            self.assertEqual(result["duration"]["manifest_duration_ms"], 6000)

    def test_auto_offset_applied_to_windows(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            # Gyro clock 40 ms ahead: the varying rate identifies the offset and
            # windows must use it, otherwise edge frames would report zero samples.
            self.write_bundle(root, omega=0.0, offset_ms=40.0, varying=True)
            result = analysis.analyze(root, thresholds=(0.15,))
            self.assertEqual(result["clock"]["best_offset_ms"], 40.0)
            self.assertEqual(result["applied_offset_ms"], 40.0)
            self.assertEqual(result["angular_speed"]["frames_with_gyro"], 14)

    def test_constant_rate_cannot_identify_offset(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_bundle(root, omega=0.12, offset_ms=40.0)
            result = analysis.analyze(root, thresholds=(0.15,), offset_ms=0.0)
            self.assertEqual(result["clock"]["best_offset_ms"], 0.0)


if __name__ == "__main__":
    unittest.main()
