#!/usr/bin/env python3
"""Unit tests for scripts/audit_capture_bundle.py (standard library only)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import audit_capture_bundle as audit  # noqa: E402


def passing_external() -> dict:
    return {
        "obj_lap_low_frames": 0,
        "ba_focal_delta_pct": 0.5,
        "ba_principal_point_px": 1.5,
        "vio_ba_center_p90_mm": 3.0,
        "vio_ba_rotation_mean_deg": 0.1,
        "table_plane_residual_mm": 0.3,
        "ground_truth_max_error_mm": 0.6,
        "ground_truth_max_error_pct": 0.4,
        "mask_iou_median": 0.98,
        "psnr_holdout_db": 27.5,
    }


def passing_manifest() -> dict:
    return {
        "schema_version": "gsplat_arengine_capture_v2.0",
        "camera_controls": {"ae_locked": True, "awb_locked": True, "af_locked": True},
        "image_spec": {
            "calibration_verified": True, "calibration_source": "charuco_table", "calibration_id": "mate70-main-4k",
            "orientation_source": "charuco_pnp", "pose_to_image_rotation_deg": 0,
        },
        "imu_spec": {"present": True, "clock_aligned": True},
        "depth_spec": {"supported": False},
        "ground_truth": {"dimensions_mm": {"height": 170.0, "diameter": 130.0}},
        "quality_summary": {"coverage": {"loop_closed": True}},
    }


def passing_frame(index: int) -> dict:
    return {
        "frame_id": index,
        "timestamp_ns": 1_000_000_000 + index * 1_000_000_000,
        "image_wh": [2048, 1536],
        "camera_meta": {
            "exposure_time_ns": 8_000_000, "iso": 100, "wb_gains_rggb": [2.0, 1.0, 1.0, 2.0],
            "focus_distance_diopter": 3.3, "zoom_ratio": 1.0, "lens_id": "main",
        },
        "quality": {
            "sharpness": 190.0, "mean_luma": 120.0, "blur": False, "low_light": False,
            "roi_sharpness": 180.0, "roi_mean_luma": 120.0,
            "imu_angular_speed_rad_s": 0.03, "imu_angular_speed_max_rad_s": 0.05,
            "object_area_fraction": 0.25,
        },
    }


def write_bundle(root: Path, manifest: dict, frames: list[dict], imu_csv: str | None = None) -> None:
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (root / "frames.jsonl").write_text("\n".join(json.dumps(frame) for frame in frames) + "\n", encoding="utf-8")
    if imu_csv is not None:
        (root / "imu.csv").write_text(imu_csv, encoding="utf-8")


class AuditTests(unittest.TestCase):
    def test_passing_bundle_is_training_ready(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            frames = [passing_frame(i) for i in range(6)]
            for i, frame in enumerate(frames):
                frame["quality"]["roi_mean_luma"] = 120.0 + (i % 2) * 0.5
            write_bundle(root, passing_manifest(), frames)
            report = audit.audit_bundle(root, passing_external())
            self.assertTrue(report["training_ready"], report["reasons"])
            self.assertEqual(report["summary"]["must_fail"], 0)
            self.assertEqual(report["summary"]["must_unknown"], 0)
            self.assertEqual(report["summary"]["should_unknown"], 0)

    def test_camera_lock_missing_blocks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = passing_manifest()
            manifest["camera_controls"]["awb_locked"] = False
            write_bundle(root, manifest, [passing_frame(i) for i in range(4)])
            report = audit.audit_bundle(root, passing_external())
            self.assertFalse(report["training_ready"])
            item = next(k for k in report["kpis"] if k["id"] == "camera_lock")
            self.assertEqual(item["status"], "fail")
            self.assertIn("MUST 未通过: camera_lock", report["reasons"])

    def test_missing_camera_meta_blocks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            frames = [passing_frame(i) for i in range(4)]
            for frame in frames:
                del frame["camera_meta"]
            write_bundle(root, passing_manifest(), frames)
            report = audit.audit_bundle(root, passing_external())
            item = next(k for k in report["kpis"] if k["id"] == "camera_meta_complete")
            self.assertEqual(item["status"], "fail")
            self.assertEqual(item["value"], 0.0)
            self.assertFalse(report["training_ready"])

    def test_unknown_must_blocks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            write_bundle(root, passing_manifest(), [passing_frame(i) for i in range(4)])
            external = passing_external()
            del external["ba_focal_delta_pct"]
            report = audit.audit_bundle(root, external)
            self.assertFalse(report["training_ready"])
            item = next(k for k in report["kpis"] if k["id"] == "ba_focal_delta_pct")
            self.assertEqual(item["status"], "unknown")
            self.assertIn("MUST 未验证: ba_focal_delta_pct", report["reasons"])

    def test_luma_jump_threshold(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            frames = [passing_frame(i) for i in range(4)]
            for frame, luma in zip(frames, (100.0, 106.0, 100.0, 100.0)):
                frame["quality"]["roi_mean_luma"] = luma
            write_bundle(root, passing_manifest(), frames)
            report = audit.audit_bundle(root, passing_external())
            item = next(k for k in report["kpis"] if k["id"] == "luma_jump_p90")
            self.assertEqual(item["status"], "fail")
            self.assertGreaterEqual(item["value"]["max_pct"], 5.6)

    def test_imu_peak_from_frames(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            frames = [passing_frame(i) for i in range(4)]
            frames[1]["quality"]["imu_angular_speed_max_rad_s"] = 0.20
            write_bundle(root, passing_manifest(), frames)
            report = audit.audit_bundle(root, passing_external())
            item = next(k for k in report["kpis"] if k["id"] == "imu_omega_peak_p90")
            self.assertEqual(item["status"], "fail")
            self.assertEqual(item["value"]["source"], "frames.quality")

    def test_imu_peak_recomputed_from_csv(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            frames = []
            for index in range(6):
                frame = passing_frame(index)
                del frame["quality"]["imu_angular_speed_max_rad_s"]
                del frame["quality"]["imu_angular_speed_rad_s"]
                frames.append(frame)
            rows = ["timestamp_ns,sensor,x,y,z"]
            for step in range(0, 900):
                stamp = 900_000_000 + step * 10_000_000
                rows.append(f"{stamp},gyro,0.30,0.0,0.0")
            manifest = passing_manifest()
            manifest["imu_spec"]["clock_aligned"] = True
            write_bundle(root, manifest, frames, "\n".join(rows) + "\n")
            report = audit.audit_bundle(root, passing_external())
            item = next(k for k in report["kpis"] if k["id"] == "imu_omega_peak_p90")
            self.assertEqual(item["status"], "fail")
            self.assertEqual(item["value"]["source"], "imu.csv recomputed")
            self.assertAlmostEqual(item["value"]["p90_rad_s"], 0.30, places=2)

    def test_legacy_bundle_is_not_training_ready(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = {
                "schema_version": "gsplat_arengine_capture_v1.2",
                "camera_controls": {"ae_locked": False, "awb_locked": False, "af_locked": False},
                "image_spec": {"calibration_verified": False, "orientation_source": "grid_assumption"},
                "imu_spec": {"present": True, "clock_aligned": False},
                "depth_spec": {"supported": True, "frames": 0},
                "quality_summary": {"coverage": {"loop_closed": False}},
            }
            frames = []
            for index in range(6):
                frames.append({
                    "frame_id": index,
                    "timestamp_ns": 1_000_000_000 + index * 1_000_000_000,
                    "image_wh": [1440, 1080],
                    "quality": {"sharpness": 190.0 if index != 2 else 60.0, "mean_luma": 120.0,
                                "blur": False, "low_light": False},
                })
            write_bundle(root, manifest, frames)
            report = audit.audit_bundle(root, None)
            self.assertFalse(report["training_ready"])
            statuses = {item["id"]: item["status"] for item in report["kpis"]}
            self.assertEqual(statuses["camera_lock"], "fail")
            self.assertEqual(statuses["camera_meta_complete"], "fail")
            self.assertEqual(statuses["resolution"], "fail")
            self.assertEqual(statuses["calibration_verified"], "fail")
            self.assertEqual(statuses["orientation_explicit"], "fail")
            self.assertEqual(statuses["roi_sharpness_low_frames"], "fail")
            self.assertEqual(statuses["object_area_median"], "unknown")
            self.assertEqual(statuses["depth_valid_rate"], "fail")

    def test_depth_declared_unsupported_passes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            write_bundle(root, passing_manifest(), [passing_frame(i) for i in range(4)])
            report = audit.audit_bundle(root, passing_external())
            item = next(k for k in report["kpis"] if k["id"] == "depth_valid_rate")
            self.assertEqual(item["status"], "pass")

    def test_ground_truth_required(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = passing_manifest()
            del manifest["ground_truth"]
            write_bundle(root, manifest, [passing_frame(i) for i in range(4)])
            report = audit.audit_bundle(root, passing_external())
            item = next(k for k in report["kpis"] if k["id"] == "ground_truth_error")
            self.assertEqual(item["status"], "fail")

    def test_cli_exit_codes(self):
        import contextlib
        import io
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "bundle"
            root.mkdir()
            write_bundle(root, passing_manifest(), [passing_frame(i) for i in range(4)])
            external_path = Path(directory) / "external.json"
            external_path.write_text(json.dumps(passing_external()), encoding="utf-8")
            output = Path(directory) / "audit.json"
            sink = io.StringIO()
            with contextlib.redirect_stdout(sink):
                self.assertEqual(audit.main([str(root), "--external", str(external_path), "--json", str(output)]), 0)
                self.assertEqual(audit.main([str(root)]), 1)
                self.assertEqual(audit.main([str(Path(directory) / "missing")]), 2)
            self.assertTrue(json.loads(output.read_text(encoding="utf-8"))["training_ready"])


if __name__ == "__main__":
    unittest.main()
