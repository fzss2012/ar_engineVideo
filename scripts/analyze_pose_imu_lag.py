#!/usr/bin/env python3
"""Offline pose/IMU clock-offset and angular-speed gate analysis (issue E2/E8, P0-2).

Reads frames.jsonl + imu.csv from a capture bundle and answers two questions
without a device:

1. Clock alignment.  The rotation angle between consecutive AR poses is
   compared with the integral of |gyro| over the same interval while scanning
   a constant clock offset.  If the two sensors share one monotonic clock the
   best offset is ~0 ms; a systematic offset means frames.jsonl and imu.csv
   timestamps cannot be mixed directly.
2. Stillness gate.  For every frame the mean and peak |omega| of the gyro
   samples inside a +/-30 ms window (and a trailing exposure proxy window) are
   computed, and the number of frames that would pass candidate thresholds
   (0.10 / 0.15 / 0.20 / 0.35 rad/s) is reported.  This is the number the
   current continuous-motion protocol would keep if the P0-2 gate were enabled.

Pure standard library; usable on any bundle with poses and an imu.csv.
"""

from __future__ import annotations

import argparse
import bisect
import json
import math
import sys
from pathlib import Path
from typing import Any, Iterable

DEFAULT_WINDOW_MS = 30.0
DEFAULT_EXPOSURE_MS = 33.0
DEFAULT_THRESHOLDS = (0.10, 0.15, 0.20, 0.35)
NS_PER_MS = 1_000_000.0
NS_PER_S = 1_000_000_000.0


def read_frames(path: Path) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict):
                frames.append(value)
    return frames


def read_gyro(path: Path) -> tuple[list[int], list[float], int]:
    """Return sorted gyro timestamps (ns), |omega| (rad/s) and total data rows."""
    samples: list[tuple[int, float]] = []
    rows = 0
    with path.open("r", encoding="utf-8") as handle:
        header = handle.readline()
        if not header.strip():
            return [], [], 0
        for line in handle:
            parts = line.strip().split(",")
            if len(parts) != 5:
                continue
            rows += 1
            if parts[1] != "gyro":
                continue
            try:
                timestamp = int(parts[0])
                x, y, z = (float(parts[2]), float(parts[3]), float(parts[4]))
            except ValueError:
                continue
            if timestamp <= 0 or not all(math.isfinite(v) for v in (x, y, z)):
                continue
            samples.append((timestamp, math.sqrt(x * x + y * y + z * z)))
    samples.sort(key=lambda item: item[0])
    return [item[0] for item in samples], [item[1] for item in samples], rows


def window_stats(times: list[int], mags: list[float], lo_ns: float, hi_ns: float) -> dict[str, float]:
    """Count / mean / peak |omega| for samples inside [lo_ns, hi_ns]."""
    start = bisect.bisect_left(times, lo_ns)
    end = bisect.bisect_right(times, hi_ns)
    count = end - start
    if count <= 0:
        return {"count": 0, "mean": 0.0, "peak": 0.0}
    total = 0.0
    peak = 0.0
    for index in range(start, end):
        value = mags[index]
        total += value
        if value > peak:
            peak = value
    return {"count": count, "mean": total / count, "peak": peak}


def integrate_window(times: list[int], mags: list[float], lo_ns: float, hi_ns: float) -> float:
    """Integral of |omega| over [lo_ns, hi_ns] in radians (Voronoi cell weights)."""
    if hi_ns <= lo_ns or not times:
        return 0.0
    count = len(times)
    index = max(0, bisect.bisect_left(times, lo_ns) - 1)
    total = 0.0
    while index < count and times[index] <= hi_ns:
        left = times[index - 1] if index > 0 else times[index]
        right = times[index + 1] if index + 1 < count else times[index]
        a = max(lo_ns, 0.5 * (left + times[index]))
        b = min(hi_ns, 0.5 * (times[index] + right))
        if b > a:
            total += mags[index] * (b - a) / NS_PER_S
        index += 1
    return total


def quat_angle_deg(q1: Iterable[float], q2: Iterable[float]) -> float:
    a = list(q1)
    b = list(q2)
    if len(a) != 4 or len(b) != 4:
        return 0.0
    try:
        dot = abs(sum(float(x) * float(y) for x, y in zip(a, b)))
    except (TypeError, ValueError):
        return 0.0
    return math.degrees(2.0 * math.acos(max(0.0, min(1.0, dot))))


def frame_pose(frame: dict[str, Any]) -> dict[str, Any]:
    pose = frame.get("pose_c2w_gl")
    return pose if isinstance(pose, dict) else {}


def pose_pairs(frames: list[dict[str, Any]]) -> list[dict[str, float]]:
    """Consecutive pose pairs with rotation angle, interval and local rate."""
    pairs: list[dict[str, float]] = []
    for index in range(len(frames) - 1):
        first, second = frames[index], frames[index + 1]
        try:
            t1, t2 = int(first["timestamp_ns"]), int(second["timestamp_ns"])
        except (KeyError, TypeError, ValueError):
            continue
        dt_ns = t2 - t1
        if dt_ns <= 0:
            continue
        angle = quat_angle_deg(frame_pose(first).get("q_xyzw", []), frame_pose(second).get("q_xyzw", []))
        pairs.append({
            "t1": float(t1), "t2": float(t2), "dt_ns": float(dt_ns), "angle_deg": angle,
            "omega_rad_s": math.radians(angle) / (dt_ns / NS_PER_S),
        })
    return pairs


def estimate_clock_offset(
    pairs: list[dict[str, float]],
    gyro_times: list[int],
    gyro_mags: list[float],
    *,
    max_offset_ms: float = 150.0,
    step_ms: float = 5.0,
    max_gap_s: float = 2.0,
) -> dict[str, Any]:
    """Scan a constant offset (gyro clock = pose clock + offset) and score it.

    For each candidate offset the gyro integral over [t1 + offset, t2 + offset]
    is compared with the measured pose rotation angle.  Only pose pairs shorter
    than max_gap_s and fully covered by the gyro log are used.
    """
    usable = [
        pair for pair in pairs
        if pair["dt_ns"] <= max_gap_s * NS_PER_S
    ]
    result: dict[str, Any] = {
        "best_offset_ms": None, "rms_deg_at_best": None, "rms_deg_at_zero": None,
        "pairs_used": 0, "correlation": None, "step_ms": step_ms,
    }
    if not usable or not gyro_times:
        return result
    coverage_lo = gyro_times[0] - 0.05 * NS_PER_S
    coverage_hi = gyro_times[-1] + 0.05 * NS_PER_S

    def score(offset_ms: float) -> tuple[float, int, list[float], list[float]] | None:
        offset_ns = offset_ms * NS_PER_MS
        measured: list[float] = []
        integrated: list[float] = []
        for pair in usable:
            lo = pair["t1"] + offset_ns
            hi = pair["t2"] + offset_ns
            if lo < coverage_lo or hi > coverage_hi:
                continue
            measured.append(pair["angle_deg"])
            integrated.append(math.degrees(integrate_window(gyro_times, gyro_mags, lo, hi)))
        if len(measured) < 4:
            return None
        rms = math.sqrt(sum((m - g) ** 2 for m, g in zip(measured, integrated)) / len(measured))
        return rms, len(measured), measured, integrated

    baseline = score(0.0)
    if baseline is None:
        return result
    result["rms_deg_at_zero"] = baseline[0]
    result["pairs_used"] = baseline[1]
    best: tuple[float, float, list[float], list[float]] | None = None
    steps = int(round(max_offset_ms / step_ms))
    for index in range(-steps, steps + 1):
        offset_ms = index * step_ms
        candidate = score(offset_ms)
        if candidate is None:
            continue
        # Equal scores (e.g. a constant angular rate) cannot identify an offset:
        # keep the candidate closest to zero instead of an arbitrary boundary.
        if best is None or candidate[0] < best[0] - 1e-9 or (
            abs(candidate[0] - best[0]) <= 1e-9 and abs(offset_ms) < abs(best[1])
        ):
            best = (candidate[0], offset_ms, candidate[2], candidate[3])
    if best is None:
        return result
    rms, offset_ms, measured, integrated = best
    result["best_offset_ms"] = offset_ms
    result["rms_deg_at_best"] = rms
    mean_m = sum(measured) / len(measured)
    mean_g = sum(integrated) / len(integrated)
    cov = sum((m - mean_m) * (g - mean_g) for m, g in zip(measured, integrated))
    var_m = sum((m - mean_m) ** 2 for m in measured)
    var_g = sum((g - mean_g) ** 2 for g in integrated)
    if var_m > 0 and var_g > 0:
        result["correlation"] = cov / math.sqrt(var_m * var_g)
    return result


def percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    position = fraction * (len(ordered) - 1)
    lower = int(math.floor(position))
    upper = min(len(ordered) - 1, lower + 1)
    weight = position - lower
    return ordered[lower] * (1 - weight) + ordered[upper] * weight


def summarize(values: list[float]) -> dict[str, float]:
    if not values:
        return {"p50": 0.0, "p90": 0.0, "max": 0.0}
    return {
        "p50": round(percentile(values, 0.5), 4),
        "p90": round(percentile(values, 0.9), 4),
        "max": round(max(values), 4),
    }


def analyze(
    bundle: Path,
    *,
    window_ms: float = DEFAULT_WINDOW_MS,
    exposure_ms: float = DEFAULT_EXPOSURE_MS,
    thresholds: Iterable[float] = DEFAULT_THRESHOLDS,
    offset_ms: float | None = None,
) -> dict[str, Any]:
    frames = read_frames(bundle / "frames.jsonl")
    gyro_times: list[int] = []
    gyro_mags: list[float] = []
    imu_rows = 0
    imu_path = bundle / "imu.csv"
    if imu_path.is_file():
        gyro_times, gyro_mags, imu_rows = read_gyro(imu_path)
    manifest: dict[str, Any] = {}
    manifest_path = bundle / "manifest.json"
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            manifest = {}

    pairs = pose_pairs(frames)
    clock = estimate_clock_offset(pairs, gyro_times, gyro_mags)

    applied_offset_ms = 0.0
    if offset_ms is None:
        best = clock.get("best_offset_ms")
        if best is not None and abs(best) >= clock["step_ms"]:
            applied_offset_ms = float(best)
    else:
        applied_offset_ms = float(offset_ms)
    applied_offset_ns = applied_offset_ms * NS_PER_MS

    per_frame: list[dict[str, Any]] = []
    window_values: list[float] = []
    peak_values: list[float] = []
    trailing_values: list[float] = []
    timestamps: list[int] = []
    for index, frame in enumerate(frames):
        try:
            timestamp = int(frame["timestamp_ns"])
        except (KeyError, TypeError, ValueError):
            continue
        timestamps.append(timestamp)
        t = timestamp + applied_offset_ns
        stats = window_stats(gyro_times, gyro_mags, t - window_ms * NS_PER_MS, t + window_ms * NS_PER_MS)
        trailing = window_stats(gyro_times, gyro_mags, t - exposure_ms * NS_PER_MS, t)
        local_rate = None
        if 0 < index < len(pairs) + 1:
            before = pairs[index - 1] if index - 1 < len(pairs) else None
            after = pairs[index] if index < len(pairs) else None
            pieces = [p for p in (before, after) if p and p["dt_ns"] <= 5.0 * NS_PER_S]
            if pieces:
                angle = sum(math.radians(p["angle_deg"]) for p in pieces)
                span = sum(p["dt_ns"] for p in pieces) / NS_PER_S
                local_rate = round(angle / span, 4) if span > 0 else None
        entry = {
            "frame_id": frame.get("frame_id", index),
            "timestamp_ns": timestamp,
            "gyro_window_count": int(stats["count"]),
            "gyro_mean_rad_s": round(stats["mean"], 4),
            "gyro_peak_rad_s": round(stats["peak"], 4),
            "gyro_trailing_mean_rad_s": round(trailing["mean"], 4),
            "pose_omega_rad_s": local_rate,
        }
        per_frame.append(entry)
        if stats["count"] > 0:
            window_values.append(stats["mean"])
            peak_values.append(stats["peak"])
        if trailing["count"] > 0:
            trailing_values.append(trailing["mean"])

    gate: dict[str, Any] = {}
    for threshold in thresholds:
        gate[f"{threshold:.2f}"] = {
            "mean_pass": sum(1 for value in window_values if value <= threshold),
            "peak_pass": sum(1 for value in peak_values if value <= threshold),
            "trailing_pass": sum(1 for value in trailing_values if value <= threshold),
            "total": len(per_frame),
        }

    frame_span_ms = (max(timestamps) - min(timestamps)) / NS_PER_MS if len(timestamps) >= 2 else 0.0
    gaps_ms = [(b - a) / NS_PER_MS for a, b in zip(timestamps, timestamps[1:])] if len(timestamps) >= 2 else []
    manifest_duration = manifest.get("duration_ms")
    return {
        "bundle": str(bundle),
        "frames": len(per_frame),
        "imu_rows": imu_rows,
        "gyro_samples": len(gyro_times),
        "duration": {
            "manifest_duration_ms": manifest_duration if isinstance(manifest_duration, (int, float)) else None,
            "frame_span_ms": round(frame_span_ms, 1),
            "max_gap_ms": round(max(gaps_ms), 1) if gaps_ms else 0.0,
            "gaps_over_5s": sum(1 for gap in gaps_ms if gap > 5000.0),
        },
        "clock": clock,
        "window_ms": window_ms,
        "exposure_ms": exposure_ms,
        "applied_offset_ms": applied_offset_ms,
        "angular_speed": {
            "window_mean_rad_s": summarize(window_values),
            "window_peak_rad_s": summarize(peak_values),
            "trailing_mean_rad_s": summarize(trailing_values),
            "frames_with_gyro": len(window_values),
        },
        "gate": gate,
        "per_frame": per_frame,
    }


def format_summary(result: dict[str, Any]) -> str:
    lines: list[str] = []
    duration = result["duration"]
    lines.append(
        f"frames={result['frames']} gyro_samples={result['gyro_samples']} "
        f"frame_span_ms={duration['frame_span_ms']} manifest_duration_ms={duration['manifest_duration_ms']} "
        f"max_gap_ms={duration['max_gap_ms']} gaps_over_5s={duration['gaps_over_5s']}"
    )
    clock = result["clock"]
    if clock["best_offset_ms"] is None:
        lines.append("clock: insufficient pose pairs or gyro coverage")
    else:
        lines.append(
            f"clock: best_offset_ms={clock['best_offset_ms']} "
            f"rms_deg@best={clock['rms_deg_at_best']:.3f} rms_deg@0={clock['rms_deg_at_zero']:.3f} "
            f"pairs={clock['pairs_used']} corr={clock['correlation'] if clock['correlation'] is None else round(clock['correlation'], 4)}"
        )
    speed = result["angular_speed"]
    lines.append(
        f"gyro window +/-{result['window_ms']:.0f} ms (offset applied {result['applied_offset_ms']:.0f} ms): "
        f"mean p50={speed['window_mean_rad_s']['p50']} p90={speed['window_mean_rad_s']['p90']} max={speed['window_mean_rad_s']['max']} | "
        f"peak p50={speed['window_peak_rad_s']['p50']} p90={speed['window_peak_rad_s']['p90']} max={speed['window_peak_rad_s']['max']} | "
        f"frames_with_gyro={speed['frames_with_gyro']}"
    )
    lines.append("gate simulation (pass / total):")
    for threshold, counts in result["gate"].items():
        lines.append(
            f"  <= {threshold} rad/s: mean={counts['mean_pass']}/{counts['total']} "
            f"peak={counts['peak_pass']}/{counts['total']} "
            f"trailing{result['exposure_ms']:.0f}ms={counts['trailing_pass']}/{counts['total']}"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Pose/IMU clock offset and stillness-gate analysis")
    parser.add_argument("bundle", type=Path, help="capture bundle directory with frames.jsonl and imu.csv")
    parser.add_argument("--window-ms", type=float, default=DEFAULT_WINDOW_MS)
    parser.add_argument("--exposure-ms", type=float, default=DEFAULT_EXPOSURE_MS)
    parser.add_argument("--offset-ms", type=float, default=None,
                        help="clock offset applied to frame timestamps before reading gyro (default: auto from best fit)")
    parser.add_argument("--json", type=Path, default=None, help="write the full result as JSON")
    args = parser.parse_args(argv)
    bundle = args.bundle.resolve()
    if not (bundle / "frames.jsonl").is_file():
        print(f"error: frames.jsonl not found in {bundle}", file=sys.stderr)
        return 2
    result = analyze(bundle, window_ms=args.window_ms, exposure_ms=args.exposure_ms, offset_ms=args.offset_ms)
    print(format_summary(result))
    if args.json is not None:
        args.json.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"wrote {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
