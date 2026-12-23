#!/usr/bin/env python3
"""Offline capture KPI audit for the capture-quality issue (section 4).

Recomputes the KPI table from the raw bundle (manifest.json, frames.jsonl,
imu.csv) and from an optional reconstruction-side report, then derives
``training_ready``: true only when every MUST KPI passes.  The app's own
quality summary is never trusted as the verdict.

Status values:
  pass    - the measured value meets the target
  fail    - the measured value misses the target, or the bundle declares a
            capability that is required and absent (e.g. no camera_meta)
  unknown - the bundle / report carries no data for this KPI (cannot verify)

Pure standard library; Pillow is not required.  Exit code 0 when
training_ready is true, 1 otherwise, 2 for usage errors.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any

try:
    from . import analyze_pose_imu_lag as imu_analysis
except ImportError:  # executed as a script
    import analyze_pose_imu_lag as imu_analysis

CAMERA_META_KEYS = (
    "exposure_time_ns", "iso", "wb_gains_rggb", "focus_distance_diopter", "zoom_ratio", "lens_id",
)
PASS, FAIL, UNKNOWN = "pass", "fail", "unknown"
MUST, SHOULD, RESULT = "MUST", "SHOULD", "RESULT"


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    position = fraction * (len(ordered) - 1)
    lower = int(math.floor(position))
    upper = min(len(ordered) - 1, lower + 1)
    weight = position - lower
    return ordered[lower] * (1 - weight) + ordered[upper] * weight


def _kpi(identifier: str, title: str, level: str, status: str, value: Any, target: str, detail: str = "") -> dict[str, Any]:
    return {"id": identifier, "title": title, "level": level, "status": status,
            "value": value, "target": target, "detail": detail}


def _quality(frame: dict[str, Any]) -> dict[str, Any]:
    value = frame.get("quality")
    return value if isinstance(value, dict) else {}


def _external(external: dict[str, Any] | None, key: str) -> float | None:
    if not isinstance(external, dict):
        return None
    return _num(external.get(key))


def _frame_luma(frame: dict[str, Any]) -> float | None:
    quality = _quality(frame)
    for key in ("roi_mean_luma", "mean_luma"):
        value = _num(quality.get(key))
        if value is not None:
            return value
    return None


def _frame_sharpness(frame: dict[str, Any]) -> tuple[float | None, str]:
    quality = _quality(frame)
    roi = _num(quality.get("roi_sharpness"))
    if roi is not None and roi > 0:
        return roi, "roi_sharpness"
    full = _num(quality.get("sharpness"))
    if full is not None:
        return full, "sharpness"
    return None, ""


def audit_bundle(bundle: Path, external: dict[str, Any] | None = None) -> dict[str, Any]:
    bundle = Path(bundle)
    manifest: dict[str, Any] = {}
    manifest_path = bundle / "manifest.json"
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            manifest = {}
    frames = imu_analysis.read_frames(bundle / "frames.jsonl") if (bundle / "frames.jsonl").is_file() else []
    frame_count = len(frames)
    image_spec = manifest.get("image_spec") if isinstance(manifest.get("image_spec"), dict) else {}
    camera_controls = manifest.get("camera_controls") if isinstance(manifest.get("camera_controls"), dict) else {}
    depth_spec = manifest.get("depth_spec") if isinstance(manifest.get("depth_spec"), dict) else {}
    imu_spec = manifest.get("imu_spec") if isinstance(manifest.get("imu_spec"), dict) else {}
    kpis: list[dict[str, Any]] = []

    # 1. AE / AWB / AF lock -------------------------------------------------
    locks = {key: camera_controls.get(key) for key in ("ae_locked", "awb_locked", "af_locked")}
    if all(value is None for value in locks.values()):
        kpis.append(_kpi("camera_lock", "AE/AWB/AF 锁定", MUST, UNKNOWN, locks, "全部 true",
                         "manifest.camera_controls 缺失"))
    elif all(value is True for value in locks.values()):
        kpis.append(_kpi("camera_lock", "AE/AWB/AF 锁定", MUST, PASS, locks, "全部 true"))
    else:
        kpis.append(_kpi("camera_lock", "AE/AWB/AF 锁定", MUST, FAIL, locks, "全部 true",
                         "未锁定曝光/白平衡/对焦；AR Engine 无锁定接口时需改用稳定性门控 KPI"))

    # 2. Per-frame camera_meta completeness ----------------------------------
    if frame_count == 0:
        kpis.append(_kpi("camera_meta_complete", "逐帧 camera_meta 完整率", MUST, UNKNOWN, None, "100%"))
    else:
        complete = 0
        for frame in frames:
            meta = frame.get("camera_meta")
            if isinstance(meta, dict) and all(meta.get(key) is not None for key in CAMERA_META_KEYS):
                complete += 1
        rate = complete / frame_count
        kpis.append(_kpi("camera_meta_complete", "逐帧 camera_meta 完整率", MUST,
                         PASS if complete == frame_count else FAIL, round(rate, 4), "100%",
                         f"{complete}/{frame_count} 帧含 {len(CAMERA_META_KEYS)} 个字段"))

    # 3. Adjacent ROI luma jump ---------------------------------------------
    lumas = [value for value in (_frame_luma(frame) for frame in frames) if value is not None]
    if len(lumas) < 2:
        kpis.append(_kpi("luma_jump_p90", "物体亮度相邻跳变 p90", MUST, UNKNOWN, None, "< 3%（最大 < 6%）"))
    else:
        jumps = [abs(b - a) / max(1e-6, 0.5 * (a + b)) * 100.0 for a, b in zip(lumas, lumas[1:])]
        p90 = _percentile(jumps, 0.9)
        peak = max(jumps)
        status = PASS if p90 < 3.0 and peak < 6.0 else FAIL
        kpis.append(_kpi("luma_jump_p90", "物体亮度相邻跳变 p90", MUST, status,
                         {"p90_pct": round(p90, 2), "max_pct": round(peak, 2)}, "< 3%（最大 < 6%）",
                         f"{sum(1 for jump in jumps if jump > 5.0)}/{len(jumps)} 个相邻跳变 > 5%"))

    # 4. IMU angular speed gate (peak in the +/-30 ms window) ----------------
    peak_values: list[float] = []
    mean_values: list[float] = []
    source = "none"
    for frame in frames:
        quality = _quality(frame)
        peak = _num(quality.get("imu_angular_speed_max_rad_s"))
        mean = _num(quality.get("imu_angular_speed_rad_s"))
        if peak is not None:
            peak_values.append(peak)
            source = "frames.quality"
        if mean is not None:
            mean_values.append(mean)
    if not peak_values and (bundle / "imu.csv").is_file() and frame_count:
        analysis = imu_analysis.analyze(bundle, offset_ms=None)
        per_frame = analysis.get("per_frame", [])
        peak_values = [item["gyro_peak_rad_s"] for item in per_frame if item.get("gyro_window_count", 0) > 0]
        mean_values = [item["gyro_mean_rad_s"] for item in per_frame if item.get("gyro_window_count", 0) > 0]
        source = "imu.csv recomputed"
    if not peak_values:
        kpis.append(_kpi("imu_omega_peak_p90", "曝光窗口角速度峰值 p90", MUST, UNKNOWN, None, "≤ 0.10 rad/s（最大 ≤ 0.15）"))
    else:
        p90 = _percentile(peak_values, 0.9)
        peak = max(peak_values)
        status = PASS if p90 <= 0.10 and peak <= 0.15 else FAIL
        value: dict[str, Any] = {"p90_rad_s": round(p90, 3), "max_rad_s": round(peak, 3),
                                 "frames_with_imu": len(peak_values), "source": source}
        if mean_values:
            value["mean_p90_rad_s"] = round(_percentile(mean_values, 0.9), 3)
        kpis.append(_kpi("imu_omega_peak_p90", "曝光窗口角速度峰值 p90", MUST, status, value,
                         "≤ 0.10 rad/s（最大 ≤ 0.15）"))

    # 5. Low object-ROI sharpness frames -------------------------------------
    external_low = _external(external, "obj_lap_low_frames")
    if external_low is not None:
        kpis.append(_kpi("roi_sharpness_low_frames", "物体 ROI 清晰度低帧数", MUST,
                         PASS if external_low == 0 else FAIL, int(external_low), "0", "来源：重建侧审计报告"))
    else:
        samples: list[tuple[float, str]] = []
        basis = ""
        for frame in frames:
            value, kind = _frame_sharpness(frame)
            if value is not None:
                samples.append((value, kind))
                basis = kind or basis
        if len(samples) < 2:
            kpis.append(_kpi("roi_sharpness_low_frames", "物体 ROI 清晰度低帧数", MUST, UNKNOWN, None, "0"))
        else:
            values = [item[0] for item in samples]
            median = _percentile(values, 0.5)
            low = sum(1 for value in values if value < 0.5 * median)
            kpis.append(_kpi("roi_sharpness_low_frames", "物体 ROI 清晰度低帧数", MUST,
                             PASS if low == 0 else FAIL,
                             {"low_frames": low, "median": round(median, 2), "basis": basis},
                             "0", f"依据 quality.{basis}；无主体掩码时以帧内清晰度代替，重建侧应复核"))

    # 6. Image resolution -----------------------------------------------------
    sizes = []
    for frame in frames:
        wh = frame.get("image_wh")
        if isinstance(wh, list) and len(wh) == 2 and all(isinstance(v, int) for v in wh):
            sizes.append((wh[0], wh[1]))
    if not sizes:
        kpis.append(_kpi("resolution", "图像分辨率", MUST, UNKNOWN, None, "≥ 2048×1536"))
    else:
        ok = all(max(w, h) >= 2048 and min(w, h) >= 1536 for w, h in sizes)
        kpis.append(_kpi("resolution", "图像分辨率", MUST, PASS if ok else FAIL,
                         {"min": [min(w for w, _ in sizes), min(h for _, h in sizes)]}, "≥ 2048×1536"))

    # 7. Object area fraction -------------------------------------------------
    external_area = _external(external, "object_area_fraction_median")
    area_values = [value for value in (_num(_quality(frame).get("object_area_fraction")) for frame in frames)
                   if value is not None]
    if external_area is not None:
        kpis.append(_kpi("object_area_median", "物体面积占比中位数", MUST,
                         PASS if external_area >= 0.20 else FAIL, round(external_area, 4), "≥ 20%", "来源：外部报告"))
    elif area_values:
        median = _percentile(area_values, 0.5)
        kpis.append(_kpi("object_area_median", "物体面积占比中位数", MUST,
                         PASS if median >= 0.20 else FAIL, round(median, 4), "≥ 20%"))
    else:
        kpis.append(_kpi("object_area_median", "物体面积占比中位数", MUST, UNKNOWN, None, "≥ 20%",
                         "bundle 无物体掩码/面积字段，需重建侧审计报告"))

    # 8/9. BA intrinsics deviation -------------------------------------------
    focal = _external(external, "ba_focal_delta_pct")
    kpis.append(_kpi("ba_focal_delta_pct", "BA 焦距相对 manifest 偏差", MUST,
                     UNKNOWN if focal is None else (PASS if focal < 1.0 else FAIL),
                     None if focal is None else round(focal, 3), "< 1%", "" if focal is not None else "需重建侧 BA 报告"))
    principal = _external(external, "ba_principal_point_px")
    kpis.append(_kpi("ba_principal_point_px", "BA 主点偏差", MUST,
                     UNKNOWN if principal is None else (PASS if principal < 3.0 else FAIL),
                     None if principal is None else round(principal, 3), "< 3 px",
                     "" if principal is not None else "需重建侧 BA 报告"))

    # 10. Calibration verified / explicit orientation (P0-5) -------------------
    calibration_verified = image_spec.get("calibration_verified")
    calibration_source = image_spec.get("calibration_source")
    calibration_id = image_spec.get("calibration_id")
    calibration_ok = calibration_verified is True and bool(calibration_source) and bool(calibration_id)
    kpis.append(_kpi("calibration_verified", "内参/畸变标定可信", MUST,
                     PASS if calibration_ok else FAIL,
                     {"calibration_verified": calibration_verified, "calibration_source": calibration_source,
                      "calibration_id": calibration_id}, "true + 标定来源与 ID"))
    orientation = image_spec.get("orientation_source")
    explicit_pose_to_image = bool(image_spec.get("pose_to_image_rotation_deg") is not None or
                                  image_spec.get("pose_to_image_matrix") is not None)
    orientation_ok = bool(orientation) and orientation != "grid_assumption" and explicit_pose_to_image
    kpis.append(_kpi("orientation_explicit", "位姿-图像变换显式声明", MUST,
                     PASS if orientation_ok else FAIL,
                     {"orientation_source": orientation, "pose_to_image_explicit": explicit_pose_to_image},
                     "orientation_source != grid_assumption 且给出显式变换"))

    # 11. Clock alignment (P0-2) ------------------------------------------------
    declared_clock = imu_spec.get("clock_aligned")
    offset_ms = None
    if (bundle / "imu.csv").is_file() and frames:
        clock = imu_analysis.estimate_clock_offset(
            imu_analysis.pose_pairs(frames), *imu_analysis.read_gyro(bundle / "imu.csv")[:2])
        offset_ms = clock.get("best_offset_ms")
    if declared_clock is True and (offset_ms is None or abs(offset_ms) <= 10.0):
        clock_status = PASS
    elif declared_clock is False or (offset_ms is not None and abs(offset_ms) > 20.0):
        clock_status = FAIL
    else:
        clock_status = UNKNOWN
    kpis.append(_kpi("clock_aligned", "IMU 与图像同一单调时钟", MUST, clock_status,
                     {"declared": declared_clock, "fitted_offset_ms": offset_ms},
                     "clock_aligned=true 且拟合偏移 ≤ 10 ms"))

    # 12. Depth validity (SHOULD) -----------------------------------------------
    depth_supported = depth_spec.get("supported")
    depth_frames = _num(depth_spec.get("frames"))
    if depth_frames is None:
        depth_frames = _num(manifest.get("capture_stats", {}).get("depth_frames") if isinstance(manifest.get("capture_stats"), dict) else None)
    if depth_supported is False:
        kpis.append(_kpi("depth_valid_rate", "深度帧有效率", SHOULD, PASS,
                         {"supported": False}, "≥ 95% 或声明不支持", "manifest 声明不支持深度"))
    elif frame_count and depth_frames is not None:
        rate = depth_frames / frame_count
        kpis.append(_kpi("depth_valid_rate", "深度帧有效率", SHOULD,
                         PASS if rate >= 0.95 else FAIL, round(rate, 4), "≥ 95% 或声明不支持"))
    else:
        kpis.append(_kpi("depth_valid_rate", "深度帧有效率", SHOULD, UNKNOWN, None, "≥ 95% 或声明不支持"))

    # 13-17. Reconstruction-side SHOULD KPIs ------------------------------------
    for identifier, title, key, limit, target in (
        ("vio_ba_center_p90_mm", "VIO 与 BA 中心残差 p90", "vio_ba_center_p90_mm", 5.0, "≤ 5 mm"),
        ("vio_ba_rotation_mean_deg", "VIO 与 BA 旋转残差平均", "vio_ba_rotation_mean_deg", 0.2, "≤ 0.2°"),
        ("table_plane_residual_mm", "桌面平面拟合残差", "table_plane_residual_mm", 0.5, "< 0.5 mm"),
    ):
        value = _external(external, key)
        kpis.append(_kpi(identifier, title, SHOULD,
                         UNKNOWN if value is None else (PASS if value <= limit else FAIL),
                         None if value is None else round(value, 3), target,
                         "" if value is not None else "需重建侧审计报告"))

    # 18. Ground truth dimensions ------------------------------------------------
    ground_truth = manifest.get("ground_truth")
    declared_dims = ground_truth.get("dimensions_mm") if isinstance(ground_truth, dict) else None
    error_mm = _external(external, "ground_truth_max_error_mm")
    error_pct = _external(external, "ground_truth_max_error_pct")
    if not declared_dims:
        kpis.append(_kpi("ground_truth_error", "尺寸真值误差", SHOULD, FAIL, None, "≤ 1 mm 或 ≤ 1%",
                         "bundle 未声明 ground_truth.dimensions_mm"))
    elif error_mm is None and error_pct is None:
        kpis.append(_kpi("ground_truth_error", "尺寸真值误差", SHOULD, UNKNOWN, None, "≤ 1 mm 或 ≤ 1%",
                         "需重建侧实测尺寸"))
    else:
        ok = (error_mm is not None and error_mm <= 1.0) or (error_pct is not None and error_pct <= 1.0)
        kpis.append(_kpi("ground_truth_error", "尺寸真值误差", SHOULD, PASS if ok else FAIL,
                         {"max_error_mm": error_mm, "max_error_pct": error_pct}, "≤ 1 mm 或 ≤ 1%"))

    # 19. Loop closure / max gap (P1-2, P1-3 SHOULD) ------------------------------
    quality_summary = manifest.get("quality_summary") if isinstance(manifest.get("quality_summary"), dict) else {}
    coverage = quality_summary.get("coverage") if isinstance(quality_summary.get("coverage"), dict) else {}
    loop_closed = coverage.get("loop_closed", manifest.get("loop_closed"))
    kpis.append(_kpi("loop_closed", "回环收尾", SHOULD, PASS if loop_closed is True else FAIL,
                     loop_closed, "true"))
    timestamps = [int(frame["timestamp_ns"]) for frame in frames if isinstance(frame.get("timestamp_ns"), int)]
    if len(timestamps) >= 2:
        gaps_ms = [(b - a) / 1e6 for a, b in zip(timestamps, timestamps[1:])]
        max_gap = max(gaps_ms)
        kpis.append(_kpi("max_frame_gap_ms", "最大帧间隔", SHOULD, PASS if max_gap <= 5000 else FAIL,
                         round(max_gap, 1), "≤ 5000 ms"))
    else:
        kpis.append(_kpi("max_frame_gap_ms", "最大帧间隔", SHOULD, UNKNOWN, None, "≤ 5000 ms"))

    # 20-22. Result indicators ------------------------------------------------------
    usable = _external(external, "usable_frame_rate")
    if usable is None and frame_count:
        usable_count = 0
        for frame in frames:
            quality = _quality(frame)
            if quality.get("blur") is True or quality.get("low_light") is True:
                continue
            mean = _num(quality.get("imu_angular_speed_rad_s"))
            if mean is not None and mean > 0.10:
                continue
            usable_count += 1
        usable = usable_count / frame_count
    kpis.append(_kpi("usable_frame_rate", "重建可用帧率", RESULT,
                     UNKNOWN if usable is None else (PASS if usable >= 0.98 else FAIL),
                     None if usable is None else round(usable, 4), "≥ 98%"))
    for identifier, title, key, limit, target in (
        ("mask_iou_median", "掩码 vs 视觉外壳 IoU 中位数", "mask_iou_median", 0.975, "≥ 0.975"),
        ("psnr_holdout_db", "留出集 FG PSNR", "psnr_holdout_db", 27.0, "≥ 27 dB"),
    ):
        value = _external(external, key)
        kpis.append(_kpi(identifier, title, RESULT,
                         UNKNOWN if value is None else (PASS if value >= limit else FAIL),
                         None if value is None else round(value, 3), target,
                         "" if value is not None else "需重建侧审计报告"))

    must = [item for item in kpis if item["level"] == MUST]
    must_fail = [item for item in must if item["status"] == FAIL]
    must_unknown = [item for item in must if item["status"] == UNKNOWN]
    training_ready = bool(must) and not must_fail and not must_unknown
    reasons: list[str] = []
    if not frame_count:
        reasons.append("bundle 没有可用帧")
    for item in must_fail:
        reasons.append(f"MUST 未通过: {item['id']}")
    for item in must_unknown:
        reasons.append(f"MUST 未验证: {item['id']}")

    return {
        "audit_version": 1,
        "bundle": str(bundle),
        "schema_version": manifest.get("schema_version"),
        "frames": frame_count,
        "training_ready": training_ready,
        "summary": {
            "must_pass": sum(1 for item in must if item["status"] == PASS),
            "must_fail": len(must_fail),
            "must_unknown": len(must_unknown),
            "should_pass": sum(1 for item in kpis if item["level"] == SHOULD and item["status"] == PASS),
            "should_fail": sum(1 for item in kpis if item["level"] == SHOULD and item["status"] == FAIL),
            "should_unknown": sum(1 for item in kpis if item["level"] == SHOULD and item["status"] == UNKNOWN),
        },
        "reasons": reasons,
        "kpis": kpis,
    }


def format_report(report: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append(f"bundle: {report['bundle']}")
    lines.append(f"schema: {report['schema_version']} frames={report['frames']}")
    for item in report["kpis"]:
        tag = item["status"].upper().ljust(7)
        value = "" if item["value"] is None else f" value={json.dumps(item['value'], ensure_ascii=False)}"
        detail = f"  # {item['detail']}" if item["detail"] else ""
        lines.append(f"{tag} [{item['level']}] {item['id']}: target {item['target']}{value}{detail}")
    summary = report["summary"]
    lines.append(
        f"MUST pass={summary['must_pass']} fail={summary['must_fail']} unknown={summary['must_unknown']} | "
        f"SHOULD pass={summary['should_pass']} fail={summary['should_fail']} unknown={summary['should_unknown']}"
    )
    lines.append(f"training_ready={str(report['training_ready']).lower()}")
    for reason in report["reasons"]:
        lines.append(f"  - {reason}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Audit a capture bundle against the capture-quality KPIs")
    parser.add_argument("bundle", type=Path)
    parser.add_argument("--external", type=Path, default=None, help="reconstruction-side report JSON")
    parser.add_argument("--json", type=Path, default=None, help="write the audit result JSON")
    args = parser.parse_args(argv)
    bundle = args.bundle.resolve()
    if not bundle.is_dir():
        print(f"error: bundle directory not found: {bundle}", file=sys.stderr)
        return 2
    external = None
    if args.external is not None:
        try:
            external = json.loads(args.external.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"error: cannot read external report: {exc}", file=sys.stderr)
            return 2
    report = audit_bundle(bundle, external)
    print(format_report(report))
    if args.json is not None:
        args.json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"wrote {args.json}")
    return 0 if report["training_ready"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
