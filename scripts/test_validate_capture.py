#!/usr/bin/env python3
"""Self-test for scripts/validate_capture.py (requires Pillow).

Synthesises capture bundles in temporary directories:

* a valid v1.2 bundle without depth,
* a valid v1.2 bundle with 1x1 16-bit depth / 8-bit confidence PNGs and a
  1-vertex dense_points.ply,
* deliberately corrupted variants (intrinsics geometry, frame count, photo
  timestamp order, depth fields on a depth-less frame, mode/config mismatch,
  source mismatch, bad quality grade, bad tracking enum),
* the real v1.1 device bundle if it is present in the repository.

A single_source_v2 synthetic orbit exercises full-resolution JPEG decoding,
independent image/pose rotations, raw intrinsics, framing and coverage.

Run:
    python scripts/test_validate_capture.py

Exit code 0 means every assertion passed.
"""

from __future__ import annotations

import base64
import copy
import json
import math
import shutil
import struct
import subprocess
import sys
import tempfile
import zlib
from pathlib import Path

from PIL import Image, ImageDraw

SCRIPT_DIR = Path(__file__).resolve().parent
VALIDATOR = SCRIPT_DIR / "validate_capture.py"
REPO_ROOT = SCRIPT_DIR.parent
LEGACY_BUNDLE = REPO_ROOT / "captures" / "capture_object_20261211_205638"

# A real 8x8 baseline JPEG (quality 90, black/white checkerboard).
JPEG_8X8_B64 = (
    "/9j/4AAQSkZJRgABAQEAYABgAAD/2wBDAAQCAwMDAgQDAwMEBAQEBQkGBQUFBQsICAYJDQsNDQ0LDAwOEBQRDg8T"
    "DwwMEhgSExUWFxcXDhEZGxkWGhQWFxb/2wBDAQQEBAUFBQoGBgoWDwwPFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYW"
    "FhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhb/wAARCAAIAAgDASIAAhEBAxEB/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAEC"
    "AwQFBgcICQoL/8QAtRAAAgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS0fAkM2Jy"
    "ggkKFhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWW"
    "l5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx8vP09fb3+Pn6/8QAHwEA"
    "AwEBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgECBAQDBAcFBAQAAQJ3AAECAxEEBSExBhJBUQdhcRMi"
    "MoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5OkNERUZHSElKU1RVVldYWVpjZGVmZ2hpanN0dXZ3"
    "eHl6goOEhYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq"
    "8vP09fb3+Pn6/9oADAMBAAIRAxEAPwBP+Pv/AKevtX/bf7R5v/gR5vmfbv8Ap58z7d/y+/b/APipiiigD//Z"
)


# ---------------------------------------------------------------------------
# Synthetic payload builders
# ---------------------------------------------------------------------------


def make_png(width: int, height: int, bit_depth: int, rows: list[bytes]) -> bytes:
    """Build a non-interlaced grayscale PNG with filter type 0 rows."""
    raw = b"".join(b"\x00" + row for row in rows)

    def chunk(chunk_type: bytes, payload: bytes) -> bytes:
        return (
            struct.pack(">I", len(payload))
            + chunk_type
            + payload
            + struct.pack(">I", zlib.crc32(chunk_type + payload) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", width, height, bit_depth, 0, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


def make_ply(num_points: int) -> bytes:
    header = (
        "ply\n"
        "format binary_little_endian 1.0\n"
        f"element vertex {num_points}\n"
        "property float x\n"
        "property float y\n"
        "property float z\n"
        "property uchar red\n"
        "property uchar green\n"
        "property uchar blue\n"
        "property float confidence\n"
        "end_header\n"
    ).encode("ascii")
    body = bytearray()
    for index in range(num_points):
        body += struct.pack("<fffBBBf", 0.01 * index, 0.0, -0.5, 128, 64, 32, 0.9)
    return header + bytes(body)


def write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def write_frames(path: Path, frames: list[dict]) -> None:
    path.write_text(
        "".join(json.dumps(frame, ensure_ascii=False) + "\n" for frame in frames),
        encoding="utf-8",
    )


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def read_frames(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


# ---------------------------------------------------------------------------
# Bundle fixtures
# ---------------------------------------------------------------------------


def make_manifest() -> dict:
    return {
        "schema_version": "gsplat_arengine_capture_v1.2",
        "session_id": "capture_unit_20261211_000000",
        "created_at_utc": "2026-12-11T00:00:00Z",
        "ended_at_utc": "2026-12-11T00:00:01Z",
        "duration_ms": 1000,
        "platform": "harmonyos",
        "device": {
            "manufacturer": "HUAWEI",
            "model": "PLA-AL10",
            "os_version": "OpenHarmony-7.0.0.111",
            "ar_engine_version": "unknown",
            "camera_lens": "rear_wide_1x",
        },
        "units": {
            "pose_translation": "meter",
            "depth_image": "millimeter_uint16",
            "depth_type": "planar_z",
        },
        "coordinate_system": {
            "world_frame": "ar_engine_right_handed_y_up",
            "camera_frame": "ar_engine_opengl_x_right_y_up_z_back",
            "pose_direction": "camera_to_world",
            "quaternion_order": "xyzw",
            "matrix_layout": "row_major",
            "notes": "c2w_cv = c2w_gl @ diag(1,-1,-1,1)",
        },
        "capture_mode": "object",
        "mode_config": {
            "target_frames": 90,
            "max_frames": 120,
            "min_interval_ms": 250,
            "keyframe_translation_m": 0.02,
            "keyframe_rotation_deg": 3.0,
            "distance_band_m": [0.4, 0.6],
            "coverage_goal": {"azimuth_deg": 330, "elevation_layers": 3, "sector_count": 12},
            "sharpness_threshold": 55.0,
            "luma_band": [35.0, 235.0],
        },
        "capability_probe": {
            "depth_supported": False,
            "depth_check_status": 0,
            "depth_enabled": False,
            "photo_stream_supported": True,
            "photo_stream_ok": True,
            "photo_stream_mode_status": 0,
            "photo_stream_size_status": 0,
            "photo_stream_requested_wh": [2048, 1536],
            "photo_stream_actual_wh": [8, 8],
            "photo_stream_fallback_reason": "",
            "photo_stream_error": 0,
            "photo_timeouts": 0,
            "update_errors": 0,
            "ar_engine_version": "unknown",
            "min_os_version": "6.1.0(23)",
            "capability_check_min_os": "6.1.0(23)",
        },
        "image_spec": {
            "format": "jpeg",
            "jpeg_quality": 92,
            "width": 8,
            "height": 8,
            "color_space": "sRGB",
            "is_undistorted": False,
            "distortion_model": "OPENCV",
            "distortion_coeff_order": "k1,k2,k3,p1,p2",
            "source": "arengine_photo_capi",
            "requested_wh": [2048, 1536],
            "actual_wh": [8, 8],
            "intrinsics_reference_wh": [8, 8],
            "image_rotation_deg": 0,
            "orientation_source": "probe",
            "pose_frame": "sensor",
            "pose_rotation_deg": 0,
        },
        "depth_spec": {
            "supported": False,
            "enabled": False,
            "present": False,
            "width": 0,
            "height": 0,
            "unit": "millimeter_uint16",
            "min_valid_m": 0.0,
            "max_valid_m": 65.535,
            "confidence_encoding": "mapped_0_255",
            "source": "arengine_depth16",
            "attempts": 0,
            "errors": 0,
            "error_code": None,
        },
        "camera_controls": {
            "focus_mode": "AUTO",
            "focus_mode_source": "ar_engine",
            "ae_locked": False,
            "awb_locked": False,
            "af_locked": False,
        },
        "scene_anchors": {
            "object_anchor_world_xyz": [0.0, 0.0, -0.5],
            "approx_object_radius_m": 0.1,
            "home_pose_world_xyz": None,
            "table_plane_y_world": None,
            "table_plane_normal_world": [0.0, 1.0, 0.0],
        },
        "capture_config": {
            "preview_wh": [1440, 1080],
            "display_wh": [1316, 2598],
            "requested_photo_wh": [2048, 1536],
            "actual_photo_wh": [8, 8],
            "photo_stream_mode": True,
            "min_os_version": "6.1.0(23)",
            "intrinsics_scaled": True,
            "writer_queue_capacity": 3,
            "imu_start_ns": 1000,
            "frame_start_ns": 2000,
            "clock_offset_ns": 1000,
            "clock_aligned": True,
        },
        "point_cloud": {
            "present": False,
            "path": None,
            "num_points": 0,
            "source": "depth_backprojection",
            "subsample": 4,
            "min_depth_m": 0.15,
            "max_depth_m": 4.0,
            "voxel_size_m": 0.01,
            "deduplicated": True,
            "samples_raw": 0,
        },
        "imu_spec": {
            "present": True,
            "path": "imu.csv",
            "format": "timestamp_ns,sensor,x,y,z",
            "clock": "sensor_ns",
            "target_rate_hz": 100,
            "start_ns": 1000,
            "clock_aligned": True,
        },
        "capture_stats": {
            "frames": 1,
            "duration_ms": 1000,
            "capture_fps": 1.0,
            "preview_fps_avg": 30.0,
            "update_ms_p50": 10.0,
            "update_ms_p95": 20.0,
            "photo_latency_ms_avg": 0.001,
            "photo_latency_ms_max": 0.001,
            "photo_timeouts": 0,
            "depth_attempts": 0,
            "depth_errors": 0,
            "depth_frames": 0,
            "confidence_frames": 0,
            "blur_rejects": 0,
            "tracking_pauses": 0,
            "relocalizations": 0,
            "writer_queue_drops": 0,
            "point_count": 0,
            "point_samples_raw": 0,
            "sharpness_pass_rate": 1.0,
            "mean_luma_avg": 110.0,
        },
        "quality_summary": {
            "grade": "B",
            "coverage": {
                "azimuth_deg": 30.0,
                "sectors_hit": 1,
                "sectors_total": 12,
                "layers_hit": 1,
                "layers_total": 3,
                "loop_closed": False,
            },
            "sharpness_pass_rate": 1.0,
            "mean_luma_avg": 110.0,
            "frames_band_ok": False,
            "tracking_ok": True,
        },
        "num_frames": 1,
        "status": "completed",
    }


def make_frame() -> dict:
    return {
        "frame_id": 0,
        "image_path": "images/frame_000000.jpg",
        "depth_path": None,
        "confidence_path": None,
        "timestamp_ns": 5000,
        "depth_timestamp_ns": None,
        "photo_request_ns": 1000,
        "photo_callback_ns": 2000,
        "photo_latency_ns": 1000,
        "photo_source": "arengine_photo_capi",
        "image_wh": [8, 8],
        "image_rotation_deg": 0,
        "intrinsics": {
            "fx": 8.0,
            "fy": 8.0,
            "cx": 4.0,
            "cy": 4.0,
            "distortion_coeffs": [0.0, 0.0, 0.0, 0.0, 0.0],
            "distortion_coeff_order": "k1,k2,k3,p1,p2",
            "reference_wh": [8, 8],
            "rotation_deg_applied": 0,
            "scaled": True,
            "camera_model": "OPENCV",
        },
        "depth_wh": None,
        "depth_intrinsics": None,
        "pose": {"source": "ARPose", "frame": "sensor", "image_rotation_applied_deg": 0},
        "pose_c2w_gl": {
            "q_xyzw": [0.0, 0.0, 0.0, 1.0],
            "t_xyz": [0.0, 0.0, 0.0],
            "matrix_4x4": [
                [1.0, 0.0, 0.0, 0.0],
                [0.0, 1.0, 0.0, 0.0],
                [0.0, 0.0, 1.0, 0.0],
                [0.0, 0.0, 0.0, 1.0],
            ],
            "matrix_layout": "row_major",
        },
        "tracking": {"state": "TRACKING", "reason": "NONE"},
        "quality": {
            "sharpness": 100.0,
            "mean_luma": 110.0,
            "blur": False,
            "low_light": False,
            "imu_angular_speed_rad_s": None,
        },
        "coverage": {
            "distance_m": 0.48,
            "azimuth_deg": 12.0,
            "elevation_deg": 0.0,
            "sector": 0,
            "layer": 1,
        },
        "motion_quality": {"is_keyframe": True},
    }


def make_bundle(root: Path, with_depth: bool = False) -> Path:
    bundle = root / "capture_unit_20261211_000000"
    bundle.mkdir(parents=True)
    (bundle / "images").mkdir()

    manifest = make_manifest()
    frame = make_frame()
    jpeg_bytes = base64.b64decode(JPEG_8X8_B64)
    (bundle / "images" / "frame_000000.jpg").write_bytes(jpeg_bytes)

    if with_depth:
        (bundle / "depth").mkdir()
        (bundle / "confidence").mkdir()
        (bundle / "depth" / "frame_000000.png").write_bytes(
            make_png(1, 1, 16, [struct.pack(">H", 400)])
        )
        (bundle / "confidence" / "frame_000000.png").write_bytes(
            make_png(1, 1, 8, [bytes([128])])
        )
        (bundle / "dense_points.ply").write_bytes(make_ply(1))

        manifest["depth_spec"].update(
            {
                "supported": True,
                "enabled": True,
                "present": True,
                "width": 1,
                "height": 1,
                "attempts": 1,
                "errors": 0,
                "error_code": 0,
            }
        )
        manifest["capability_probe"].update(
            {"depth_supported": True, "depth_check_status": 0, "depth_enabled": True}
        )
        manifest["point_cloud"].update(
            {
                "present": True,
                "path": "dense_points.ply",
                "num_points": 1,
                "samples_raw": 2,
            }
        )
        manifest["capture_stats"].update(
            {
                "depth_attempts": 1,
                "depth_errors": 0,
                "depth_frames": 1,
                "confidence_frames": 1,
                "point_count": 1,
                "point_samples_raw": 2,
            }
        )
        frame.update(
            {
                "depth_path": "depth/frame_000000.png",
                "confidence_path": "confidence/frame_000000.png",
                "depth_timestamp_ns": 4500,
                "depth_wh": [1, 1],
                "depth_intrinsics": {
                    "fx": 1.0,
                    "fy": 1.0,
                    "cx": 0.5,
                    "cy": 0.5,
                    "distortion_coeffs": [0.0, 0.0, 0.0, 0.0, 0.0],
                    "distortion_coeff_order": "k1,k2,k3,p1,p2",
                    "reference_wh": [1, 1],
                    "rotation_deg_applied": 0,
                    "scaled": True,
                    "camera_model": "OPENCV",
                },
            }
        )

    (bundle / "imu.csv").write_text(
        "timestamp_ns,sensor,x,y,z\n"
        "1000,accel,0.0,0.0,9.8\n"
        "1100,gyro,0.01,0.02,0.03\n",
        encoding="utf-8",
    )
    write_json(bundle / "manifest.json", manifest)
    write_frames(bundle / "frames.jsonl", [frame])
    return bundle


# ---------------------------------------------------------------------------
# Test harness
# ---------------------------------------------------------------------------


class Failure(AssertionError):
    pass


def run_validator(bundle: Path, *extra_args: str) -> subprocess.CompletedProcess:
    result = subprocess.run(
        [sys.executable, "-B", str(VALIDATOR), str(bundle), *extra_args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    combined = (result.stdout or "") + (result.stderr or "")
    if "Traceback" in combined:
        raise Failure(f"validator crashed on {bundle}:\n{combined}")
    return result


def expect_ok(bundle: Path, label: str) -> None:
    result = run_validator(bundle)
    if result.returncode != 0:
        raise Failure(f"{label}: expected exit 0, got {result.returncode}\n{result.stdout}")
    if "OK" not in result.stdout:
        raise Failure(f"{label}: expected an OK line\n{result.stdout}")
    print(f"PASS  {label}: validator exit 0")


def expect_fail(bundle: Path, needle: str, label: str) -> None:
    result = run_validator(bundle)
    if result.returncode != 1:
        raise Failure(
            f"{label}: expected exit 1, got {result.returncode}\n{result.stdout}{result.stderr}"
        )
    if needle not in result.stdout:
        raise Failure(f"{label}: expected {needle!r} in validator output\n{result.stdout}")
    if "FAIL" not in result.stdout:
        raise Failure(f"{label}: expected a FAIL summary line\n{result.stdout}")
    print(f"PASS  {label}: rejected with {needle!r}")


def corrupt(source: Path, target: Path, mutator) -> Path:
    shutil.copytree(source, target)
    mutator(target)
    return target


def test_valid_bundles(work: Path) -> None:
    plain = make_bundle(work / "plain")
    expect_ok(plain, "valid v1.2 bundle (no depth)")

    with_depth = make_bundle(work / "depth", with_depth=True)
    expect_ok(with_depth, "valid v1.2 bundle (16-bit depth + 8-bit confidence + PLY)")


def test_depth_unverified_projection(work: Path) -> None:
    """AR Engine depth maps can be square (256x256) while RGB is 4:3."""
    base = make_bundle(work / "depth_unverified_base", with_depth=True)

    def non_uniform(bundle: Path) -> None:
        (bundle / "depth" / "frame_000000.png").write_bytes(
            make_png(2, 1, 16, [struct.pack(">HH", 400, 500)])
        )
        (bundle / "confidence" / "frame_000000.png").write_bytes(
            make_png(2, 1, 8, [bytes([128, 255])])
        )
        manifest = read_json(bundle / "manifest.json")
        manifest["depth_spec"].update({"width": 2, "height": 1})
        write_json(bundle / "manifest.json", manifest)
        frames = read_frames(bundle / "frames.jsonl")
        frames[0]["depth_wh"] = [2, 1]
        frames[0]["depth_intrinsics"] = {
            "fx": 2.0,
            "fy": 1.0,
            "cx": 1.5,
            "cy": 0.5,
            "distortion_coeffs": [0.0, 0.0, 0.0, 0.0, 0.0],
            "distortion_coeff_order": "k1,k2,k3,p1,p2",
            "reference_wh": [1, 1],
            "rotation_deg_applied": 0,
            "scaled": True,
            "camera_model": "OPENCV",
            "uniform_scale": False,
            "alignment_verified": False,
        }
        write_frames(bundle / "frames.jsonl", frames)

    good = corrupt(base, work / "depth_unverified_ok", non_uniform)
    expect_ok(good, "valid v1.2 bundle (non-uniform depth intrinsics marked unverified)")

    def unmarked_uniform(bundle: Path) -> None:
        frames = read_frames(bundle / "frames.jsonl")
        frames[0]["depth_intrinsics"].pop("uniform_scale")
        write_frames(bundle / "frames.jsonl", frames)

    expect_fail(
        corrupt(good, work / "depth_unverified_unmarked", unmarked_uniform),
        "cannot derive image_wh",
        "non-uniform depth intrinsics without uniform_scale flag",
    )

    def claims_verified(bundle: Path) -> None:
        frames = read_frames(bundle / "frames.jsonl")
        frames[0]["depth_intrinsics"]["alignment_verified"] = True
        write_frames(bundle / "frames.jsonl", frames)

    expect_fail(
        corrupt(good, work / "depth_verified_claim", claims_verified),
        "alignment_verified must be false",
        "depth intrinsics claiming verified alignment",
    )

    def missing_alignment_flag(bundle: Path) -> None:
        frames = read_frames(bundle / "frames.jsonl")
        frames[0]["depth_intrinsics"].pop("alignment_verified")
        write_frames(bundle / "frames.jsonl", frames)

    expect_fail(
        corrupt(good, work / "depth_alignment_missing", missing_alignment_flag),
        "uniform_scale=false requires alignment_verified=false",
        "non-uniform depth intrinsics without alignment flag",
    )
    print("PASS  depth intrinsics: non-uniform projection requires unverified flags")


def test_corruptions(work: Path) -> None:
    base = make_bundle(work / "base")

    def bad_intrinsics(bundle: Path) -> None:
        manifest = read_json(bundle / "manifest.json")
        manifest["image_spec"]["intrinsics_reference_wh"] = [16, 8]
        write_json(bundle / "manifest.json", manifest)
        frames = read_frames(bundle / "frames.jsonl")
        frames[0]["intrinsics"]["reference_wh"] = [16, 8]
        write_frames(bundle / "frames.jsonl", frames)

    expect_fail(
        corrupt(base, work / "bad_intrinsics", bad_intrinsics),
        "cannot derive image_wh",
        "corrupt intrinsics geometry",
    )

    def bad_num_frames(bundle: Path) -> None:
        manifest = read_json(bundle / "manifest.json")
        manifest["num_frames"] = 2
        write_json(bundle / "manifest.json", manifest)

    expect_fail(
        corrupt(base, work / "bad_num_frames", bad_num_frames),
        "manifest.num_frames=2",
        "corrupt num_frames",
    )

    def bad_photo_order(bundle: Path) -> None:
        frames = read_frames(bundle / "frames.jsonl")
        frames[0]["photo_callback_ns"] = 500
        write_frames(bundle / "frames.jsonl", frames)

    expect_fail(
        corrupt(base, work / "bad_photo_order", bad_photo_order),
        "photo_request_ns=1000 > photo_callback_ns=500",
        "reversed photo timestamps",
    )

    def bad_depth_null(bundle: Path) -> None:
        frames = read_frames(bundle / "frames.jsonl")
        frames[0]["depth_path"] = "depth/frame_000000.png"
        frames[0]["depth_timestamp_ns"] = 4500
        frames[0]["depth_wh"] = [1, 1]
        frames[0]["depth_intrinsics"] = dict(frames[0]["intrinsics"])
        write_frames(bundle / "frames.jsonl", frames)

    expect_fail(
        corrupt(base, work / "bad_depth_null", bad_depth_null),
        "depth_path must be null when depth_spec.present=false",
        "depth fields present without depth",
    )

    def bad_mode_config(bundle: Path) -> None:
        manifest = read_json(bundle / "manifest.json")
        manifest["capture_mode"] = "room"
        write_json(bundle / "manifest.json", manifest)

    expect_fail(
        corrupt(base, work / "bad_mode_config", bad_mode_config),
        "does not match the contract value",
        "capture_mode / mode_config mismatch",
    )

    def bad_source(bundle: Path) -> None:
        frames = read_frames(bundle / "frames.jsonl")
        frames[0]["photo_source"] = "arengine_camera_image_capi"
        frames[0]["photo_request_ns"] = 0
        frames[0]["photo_callback_ns"] = None
        frames[0]["photo_latency_ns"] = None
        write_frames(bundle / "frames.jsonl", frames)

    expect_fail(
        corrupt(base, work / "bad_source", bad_source),
        "photo_source='arengine_camera_image_capi' disagrees",
        "per-frame photo_source mismatch",
    )

    def bad_grade(bundle: Path) -> None:
        manifest = read_json(bundle / "manifest.json")
        manifest["quality_summary"]["grade"] = "S"
        write_json(bundle / "manifest.json", manifest)

    expect_fail(
        corrupt(base, work / "bad_grade", bad_grade),
        "quality_summary.grade must be one of",
        "bad quality grade enum",
    )

    def bad_tracking(bundle: Path) -> None:
        frames = read_frames(bundle / "frames.jsonl")
        frames[0]["tracking"]["state"] = "LOST"
        write_frames(bundle / "frames.jsonl", frames)

    expect_fail(
        corrupt(base, work / "bad_tracking", bad_tracking),
        "tracking.state='LOST'",
        "bad tracking state enum",
    )


def test_review_probes(work: Path) -> None:
    """Pin the nine original review probes and additional malformed-record cases."""
    cases = {
        "jpeg_header_only": "missing JPEG end marker",
        "png_header_only": "complete 16-bit grayscale PNG",
        "empty_fields": "intrinsics must be a non-empty object",
        "bad_last_row": "last row",
        "no_translation": "t_xyz must have",
        "duplicate_observation": "duplicate image_path",
        "summary_conflict": "tracking_ok disagrees",
        "depth_plus_1s": "depth_timestamp_ns is not within",
        "aborted": "incomplete capture",
        "nan": "non-finite JSON",
        "null_quaternion": "q_xyzw must have",
        "null_row": "expected a JSON object",
        "bad_imu": "non-finite sample",
        "orphan": "unreferenced file",
        "hash": "SHA-256 mismatch",
        "duplicate_imu_timestamp": "invalid or repeated sensor timestamp",
        "inconsistent_coverage": "sectors_hit disagrees",
        "orientation": "differs from image_spec.pose_rotation_deg",
        "timestamp": "strictly increasing",
        "duplicate_key": "duplicate JSON field",
        "recording": "incomplete capture",
    }
    for name, needle in cases.items():
        bundle = make_bundle(work / name, with_depth=name in ("png_header_only", "depth_plus_1s"))
        mp, fp = bundle / "manifest.json", bundle / "frames.jsonl"
        manifest, rows = read_json(mp), read_frames(fp)
        frame = rows[0]
        path = bundle / frame["image_path"]
        if name == "jpeg_header_only":
            path.write_bytes(path.read_bytes()[:180])
        elif name == "png_header_only":
            path = bundle / frame["depth_path"]
            path.write_bytes(path.read_bytes()[:33])
        elif name == "empty_fields":
            for key in ("intrinsics", "tracking", "pose", "quality", "motion_quality"):
                frame[key] = {}
        elif name == "bad_last_row":
            frame["pose_c2w_gl"]["matrix_4x4"][3] = [0, 0, 0, 0]
        elif name == "no_translation":
            del frame["pose_c2w_gl"]["t_xyz"]
        elif name in ("duplicate_observation", "timestamp"):
            rows.append(dict(frame, frame_id=1))
            if name == "timestamp":
                rows[-1]["image_path"] = "images/frame_000001.jpg"
                shutil.copyfile(path, bundle / rows[-1]["image_path"])
            manifest["num_frames"] = manifest["capture_stats"]["frames"] = 2
        elif name == "summary_conflict":
            manifest["capture_stats"].update(tracking_pauses=4, sharpness_pass_rate=0.0)
            manifest["quality_summary"]["coverage"]["azimuth_deg"] = 0.0
        elif name == "depth_plus_1s":
            frame["depth_timestamp_ns"] = frame["timestamp_ns"] + 1_000_000_000
        elif name in ("aborted", "recording"):
            manifest["status"] = name
        elif name == "nan":
            frame["pose_c2w_gl"]["matrix_4x4"][0][0] = float("nan")
        elif name == "null_quaternion":
            frame["pose_c2w_gl"]["q_xyzw"][0] = None
        elif name == "null_row":
            rows[0] = None
        elif name == "bad_imu":
            (bundle / "imu.csv").write_text("timestamp_ns,sensor,x,y,z\n1000,gyro,1,nan,0\n")
        elif name == "duplicate_imu_timestamp":
            with (bundle / "imu.csv").open("a") as stream:
                stream.write("1100,gyro,1,2,3\n")
        elif name == "orphan":
            shutil.copyfile(path, bundle / "images" / "uncommitted.jpg")
        elif name == "hash":
            frame["image_sha256"] = "0" * 64
        elif name == "inconsistent_coverage":
            manifest["quality_summary"]["coverage"]["sectors_hit"] = 12
        elif name == "orientation":
            manifest["image_spec"].update(pose_rotation_deg=270, pose_frame="image", image_rotation_deg=90)
            frame["image_rotation_deg"] = frame["intrinsics"]["rotation_deg_applied"] = 90
            frame["pose"].update(frame="image", image_rotation_applied_deg=90)
        write_json(mp, manifest)
        write_frames(fp, rows)
        if name == "duplicate_key":
            fp.write_text('{"frame_id":1,' + fp.read_text()[1:])
        result = run_validator(bundle, "--strict-v1-2")
        if result.returncode != 1 or needle not in result.stdout:
            raise Failure(f"{name}: expected rejection containing {needle!r}\n{result.stdout}")
        print(f"PASS  strict rejected {name}")


def make_orbit(root: Path) -> Path:
    """An artificial 3 x 24 view trajectory with 90-degree K and 270-degree pose rotations."""
    bundle = make_bundle(root)
    manifest = make_manifest()
    manifest.update(capture_profile="single_source_v2", training_ready=False, num_frames=72, error=None,
                    duration_ms=18000)
    manifest["device"].update(camera_lens="unknown")
    manifest["camera_controls"].update(focus_mode="UNKNOWN")
    manifest["mode_config"].update(min_frames_for_report=60)
    manifest["image_spec"].update(
        orientation_source="grid_assumption", width=1440, height=1080, actual_wh=[1440, 1080], requested_wh=None,
        intrinsics_reference_wh=[540, 720], image_rotation_deg=90, pose_frame="image", pose_rotation_deg=270,
        calibration_verified=False, source="arengine_camera_image_capi", jpeg_quality=95,
    )
    manifest["scene_anchors"].update(estimated=True, object_anchor_world_xyz=[0, 0, 0])
    manifest["capability_probe"].update(
        photo_stream_supported=False, photo_stream_ok=False, photo_stream_actual_wh=None,
        photo_stream_requested_wh=None, photo_stream_fallback_reason="camera_image_baseline",
    )
    manifest["capture_config"].update(
        requested_photo_wh=None, actual_photo_wh=[1440, 1080], photo_stream_mode=False,
        frame_start_ns=5000, clock_aligned=False, clock_offset_ns=None,
    )
    manifest["imu_spec"]["clock_aligned"] = False
    manifest["depth_spec"]["alignment_verified"] = False
    manifest["point_cloud"].update(source="disabled_unverified_alignment", subsample=None)
    manifest["capture_stats"].update(frames=72, frames_enqueued=72, writer_discarded=0, invalid_frames=0,
                                     quality_candidates=73, blur_rejects=1, candidate_sharpness_pass_rate=0.986301,
                                     duration_ms=18000, capture_fps=4.0, photo_latency_ms_avg=None,
                                     photo_latency_ms_max=None)
    manifest["quality_summary"].update(grade="A", coverage_ready=True, frames_band_ok=True)
    manifest["quality_summary"]["coverage"].update(
        cells_hit=36, layer_masks=[4095, 4095, 4095], sectors_hit=12, layers_hit=3, azimuth_deg=360.0,
    )
    rows = []
    for i in range(72):
        layer, step = divmod(i, 24)
        azimuth, elevation = 7.5 + step * 15, (10.0, 35.0, 65.0)[layer]
        az, el = map(math.radians, (azimuth, elevation))
        position = [0.5 * math.sin(az) * math.cos(el), 0.5 * math.sin(el), 0.5 * math.cos(az) * math.cos(el)]
        frame = make_frame()
        ts = 5000 + i * 250_000_000
        frame.update(frame_id=i, timestamp_ns=ts, rgb_timestamp_ns=ts, raw_format=1,
                     photo_request_ns=0, photo_callback_ns=None, photo_latency_ns=None,
                     photo_source="arengine_camera_image_capi", image_rotation_deg=90,
                     image_wh=[1440, 1080], image_path=f"images/frame_{i:06d}.jpg")
        frame["intrinsics"].update(fx=1020, fy=1010, cx=720.5, cy=538.5, reference_wh=[540, 720],
                                   rotation_deg_applied=90, distortion_available=True,
                                   distortion_coeffs=[0, 0, 0, -0.002, 0.001])
        frame["intrinsics_raw"] = dict(frame["intrinsics"], fx=505, fy=510, cx=270, cy=360,
                                       rotation_deg_applied=0, scaled=False,
                                       distortion_coeffs=[0, 0, 0, 0.001, 0.002])
        frame["coverage"].update(azimuth_deg=azimuth, elevation_deg=elevation, distance_m=0.5,
                                 sector=step // 2, layer=layer)
        frame["pose"].update(frame="image", image_rotation_applied_deg=270)
        # Camera local +Z points away from the subject. The extra local
        # 270-degree rotation is independent of the K grid rotation.
        sa, ca, se, ce = math.sin(az / 2), math.cos(az / 2), math.sin(el / 2), math.cos(el / 2)
        x, y, z, w = -ca * se, sa * ce, sa * se, ca * ce
        frame["pose_raw_c2w_gl"] = {"q_xyzw": [x, y, z, w], "t_xyz": position}
        s = math.sqrt(0.5)
        frame["pose_c2w_gl"].update(
            q_xyzw=[s * (x - y), s * (x + y), s * (z - w), s * (w + z)], t_xyz=position,
            matrix_4x4=[
                [math.sin(az) * math.sin(el), math.cos(az), 2 * position[0], position[0]],
                [-math.cos(el), 0, 2 * position[1], position[1]],
                [math.cos(az) * math.sin(el), -math.sin(az), 2 * position[2], position[2]],
                [0, 0, 0, 1],
            ],
        )
        rows.append(frame)
        image = Image.new("RGB", (1440, 1080), (80, 80, 80))
        draw = ImageDraw.Draw(image)
        for x in range(360 + i, 1050, 80):
            draw.rectangle((x, 270, x + 40, 810), fill=(160, 160, 160))
        image.save(bundle / frame["image_path"], quality=95)

    write_json(bundle / "manifest.json", manifest)
    write_frames(bundle / "frames.jsonl", rows)
    return bundle


def test_capture_quality(work: Path) -> None:
    bundle = make_orbit(work / "orbit")
    mp, fp = bundle / "manifest.json", bundle / "frames.jsonl"
    manifest, rows = read_json(mp), read_frames(fp)
    successful = run_validator(bundle, "--capture-quality")
    if successful.returncode != 0 or "usable_unique_views=72/72" not in successful.stdout:
        raise Failure(f"complete orbit must pass capture checks\n{successful.stdout}")
    print("PASS  single_source_v2 72-frame orbit meets capture quality criteria")
    cases = {
        "wrong_K": "cannot be reproduced from intrinsics_raw",
        "wrong_D": "distortion_coeffs disagree",
        "wrong_pose": "applied pose rotation disagree",
        "wrong_mask": "committed bins",
        "wrong_fps": "capture_stats.capture_fps disagrees",
        "false_sync": "requires clock_aligned=false",
        "bad_grade": "grade disagrees",
        "small_jpeg_quality": "JPEG quality >=95",
        "false_ready": "reserved capture status flag",
        "raw_time_repeat": "rgb_timestamp_ns must be positive",
        "missing_pose": "invalid pose_raw_c2w_gl",
        "fake_loop": "loop_closed=true",
        "lost_commit": "uncommitted frames",
        "raw_format_change": "changed raw_format",
        "fake_exposure": "missing usable sectors",
        "off_target": "out-of-view orbit anchors",
    }
    # Only the capture-quality cases need to decode 72 full images
    # for every run. Use the exact same validator functions in-process for
    # metadata mutations so that the tests remain practical on workstations.
    import validate_capture as vc
    for name, needle in cases.items():
        m, fs = copy.deepcopy(manifest), copy.deepcopy(rows)
        if name == "wrong_K":
            fs[0]["intrinsics"]["cx"] += 0.5
        elif name == "wrong_D":
            fs[0]["intrinsics"]["distortion_coeffs"][3] *= -1
        elif name == "wrong_pose":
            fs[0]["pose_raw_c2w_gl"]["q_xyzw"] = [0, 0, 1, 0]
        elif name == "wrong_mask":
            m["quality_summary"]["coverage"]["layer_masks"][2] = 4094
        elif name == "wrong_fps":
            m["capture_stats"]["capture_fps"] = 5.0
        elif name == "false_sync":
            m["capture_config"].update(clock_aligned=True, clock_offset_ns=4000)
            m["imu_spec"]["clock_aligned"] = True
        elif name == "bad_grade":
            m["quality_summary"]["grade"] = "C"
        elif name == "small_jpeg_quality":
            m["image_spec"]["jpeg_quality"] = 92
        elif name == "false_ready":
            m["training_ready"] = True
        elif name == "raw_time_repeat":
            fs[1]["rgb_timestamp_ns"] = fs[0]["rgb_timestamp_ns"]
        elif name == "missing_pose":
            del fs[0]["pose_raw_c2w_gl"]
        elif name == "fake_loop":
            m["quality_summary"]["coverage"]["loop_closed"] = True
        elif name == "lost_commit":
            m["capture_stats"]["writer_discarded"] = 1
        elif name == "raw_format_change":
            fs[1]["raw_format"] = 2
        elif name == "off_target":
            m["scene_anchors"]["object_anchor_world_xyz"] = [5, 0, 0]
        elif name == "fake_exposure":
            for f in fs[:2]:
                f["quality"].update(mean_luma=10.0, low_light=True)
            for key in ("quality_summary", "capture_stats"):
                m[key]["mean_luma_avg"] = 110.0 - 200.0 / 72
        if name in ("raw_time_repeat", "fake_exposure", "small_jpeg_quality", "off_target"):
            write_json(mp, m)
            write_frames(fp, fs)
            report = vc.validate(bundle, capture_quality=True)
        else:
            report = vc.Report("v1.2", strict=True)
            context = {"depth_frames": 0, "confidence_frames": 0}
            vc.check_manifest_common(m, report)
            vc.check_manifest_v12(m, fs, context, report)
            vc.check_aggregates(m, fs, context, report)
        if report.ok() or not any(needle in msg for msg in report.errors + report.warnings):
            raise Failure(f"capture checks did not reject {name} as expected: {report.errors}")
        print(f"PASS  single_source_v2 rejected {name}")


def test_candidate_quality() -> None:
    import validate_capture as vc
    # Candidate checks precede low-light rejection, queue admission and commit.
    # This 30/12/18 case mirrors the short object capture from the device.
    base = dict(quality_candidates=30, blur_rejects=12, candidate_sharpness_pass_rate=0.6,
                frames=18, frames_enqueued=18, sharpness_pass_rate=1.0)
    for name, changes, valid in (
        ("30 candidates, 12 blurred, 18 committed", {}, True),
        ("additional exposure rejection", {"frames": 17, "frames_enqueued": 17}, True),
        ("light and queue skips", {"frames": 16, "frames_enqueued": 16, "light_rejects": 1,
                                    "writer_queue_drops": 1}, True),
        ("unaccounted light rejection", {"light_rejects": 1, "writer_queue_drops": 0}, False),
        ("negative light skips", {"light_rejects": -1}, False),
        ("invalid selection skips", {"selection_skips": {"motion": -1}}, False),
        ("complete selection skips", {"selection_skips": {"motion": 12, "distance": 1, "elevation": 2,
                                                           "cell_full": 0, "repeat_angle": 3}}, True),
        ("wrong candidate rate", {"candidate_sharpness_pass_rate": 1.0}, False),
        ("wrong blur count", {"blur_rejects": 11}, False),
        ("too many rejects", {"blur_rejects": 31}, False),
        ("too many commits", {"frames": 19}, False),
        ("too many enqueued", {"frames_enqueued": 19}, False),
        ("writer-only fixture", {"quality_candidates": 0, "candidate_sharpness_pass_rate": None,
                                 "blur_rejects": 0}, True),
        ("rate without candidates", {"quality_candidates": 0, "blur_rejects": 0}, False),
        ("missing candidate count", {"quality_candidates": None}, False),
    ):
        report = vc.Report("v1.2", strict=True)
        vc.check_candidate_quality(dict(base, **changes), report)
        if report.ok() != valid:
            raise Failure(f"{name}: unexpected candidate validation {report.errors}")
        print(f"PASS  candidate counts: {name}")


def test_anchor_fit() -> None:
    import validate_capture as vc
    base = dict(rays=8, baseline_m=0.11, spread_deg=13.2, residual_m=0.004)
    for label, changes, method, expected in (
        ("valid", {}, "aim_rays", True),
        ("too few views", {"rays": 5}, "aim_rays", False),
        ("small span", {"baseline_m": 0.05}, "aim_rays", False),
        ("small angle", {"spread_deg": 6}, "aim_rays", False),
        ("excessive residual", {"residual_m": 0.011}, "aim_rays", False),
        ("invalid residual", {"residual_m": None}, "aim_rays", False),
        ("manual cannot claim measured rays", {}, "manual_45cm", False),
    ):
        report = vc.Report("v1.2", strict=True)
        vc.check_anchor_fit(dict(method=method, estimated=True, object_anchor_world_xyz=[0, 0, 0],
                                 ray_fit=dict(base, **changes)), "object", report)
        if report.ok() != expected:
            raise Failure(f"unexpected aim fit result {label}: {report.errors}")
        print(f"PASS  aim fit: {label}")


def test_grid_assumption() -> None:
    import validate_capture as vc
    for reference, angle, valid in (
        ([1440, 1080], 0, True), ([1080, 1440], 90, True),
        ([720, 540], 0, True), ([540, 720], 90, True),
        ([1440, 1080], 90, False), ([1080, 1440], 0, False),
        ([1440, 1080], 180, False), ([1080, 1440], 270, False),
        ([1920, 1080], 0, False),
    ):
        manifest = make_manifest()
        manifest["image_spec"].update(width=1440, height=1080, actual_wh=[1440, 1080],
                                      intrinsics_reference_wh=reference, image_rotation_deg=angle,
                                      orientation_source="grid_assumption")
        manifest["capture_config"]["actual_photo_wh"] = [1440, 1080]
        report = vc.Report("v1.2", strict=True)
        vc.check_image_spec_v12(manifest, [], report)
        if report.ok() != valid or (not valid and not any("grid_assumption" in e for e in report.errors)):
            raise Failure(f"grid {reference} at {angle}: unexpected validation {report.errors}")
        print(f"PASS  grid_assumption {reference} rotation={angle} accepted={valid}")


def test_interrupted(work: Path) -> None:
    bundle = make_bundle(work / "interrupted")
    (bundle / "manifest.json").write_bytes(b'{"status":"rec')
    with (bundle / "frames.jsonl").open("ab") as stream:
        stream.write(b'{"frame_id":1,"image_path":"images/frame_0000')
    (bundle / "images" / "frame_000001.jpg.tmp").write_bytes(b"partial")
    (bundle / "imu.csv.part").write_bytes(b"timestamp_ns")
    before = {p: p.read_bytes() for p in bundle.rglob("*") if p.is_file()}
    result = run_validator(bundle, "--inspect-interrupted")
    after = {p: p.read_bytes() for p in bundle.rglob("*") if p.is_file()}
    expected = ("readable_prefix=1", "unterminated", "frame_000001.jpg.tmp", "imu.csv.part")
    if before != after or result.returncode != 1 or not all(x in result.stdout for x in expected):
        raise Failure(f"inspection must be read-only and report the broken record\n{result.stdout}")
    print("PASS  interrupted journal scan, no modifications or false success")


def test_legacy_bundle() -> None:
    if not LEGACY_BUNDLE.is_dir():
        print(f"SKIP  legacy v1.1 bundle not present: {LEGACY_BUNDLE}")
        return
    result = run_validator(LEGACY_BUNDLE)
    if result.returncode != 0:
        raise Failure(
            f"legacy v1.1 bundle: unexpected exit {result.returncode}\n{result.stdout}"
        )
    if "v1.1 known defect" not in result.stdout:
        raise Failure(
            "legacy v1.1 bundle: expected explanatory 'v1.1 known defect' warnings\n"
            f"{result.stdout}"
        )
    print(f"PASS  legacy v1.1 bundle handled without crash (exit {result.returncode})")

    strict = run_validator(LEGACY_BUNDLE, "--strict-v1-2")
    if strict.returncode != 1:
        raise Failure(
            f"legacy v1.1 bundle --strict-v1-2: expected exit 1, got {strict.returncode}\n"
            f"{strict.stdout}"
        )
    if "strict-v1-2:" not in strict.stdout:
        raise Failure(
            "legacy v1.1 bundle --strict-v1-2: no strict-prefixed errors\n"
            f"{strict.stdout}"
        )
    print("PASS  legacy v1.1 bundle --strict-v1-2 fails with strict-prefixed errors")


def test_intrinsics_geometry_unit() -> None:
    """Regression for the reference_wh + rotation + uniform-scale derivation."""
    sys.path.insert(0, str(SCRIPT_DIR))
    import validate_capture as vc  # local import: test-only use of validator helpers

    base = {
        "fx": 1021.53,
        "fy": 1019.84,
        "cx": 726.86,
        "cy": 539.91,
        "distortion_coeffs": [0.0, 0.0, 0.0, 0.0, 0.0],
        "distortion_coeff_order": "k1,k2,k3,p1,p2",
        "reference_wh": [1080, 1440],
        "rotation_deg_applied": 90,
        "scaled": True,
        "camera_model": "OPENCV",
    }
    report = vc.Report("v1.2")
    vc.check_intrinsics_geometry(base, (1440, 1080), "rot90-1440x1080", report)
    if report.errors:
        raise Failure(f"rot90 1440x1080 should pass, got {report.errors}")

    report_2k = vc.Report("v1.2")
    vc.check_intrinsics_geometry(
        dict(base, fx=1500.0, fy=1500.0, cx=1024.0, cy=768.0),
        (2048, 1536),
        "rot90-2k",
        report_2k,
    )
    if report_2k.errors:
        raise Failure(f"rot90 2048x1536 should pass, got {report_2k.errors}")

    bad = vc.Report("v1.2")
    vc.check_intrinsics_geometry(
        dict(base, rotation_deg_applied=0), (1440, 1080), "bad-no-rotation", bad
    )
    if not any("cannot derive image_wh" in error for error in bad.errors):
        raise Failure(f"unrotated reference intrinsics should fail, got {bad.errors}")
    print("PASS  intrinsics geometry: 90-degree rotation and 2K uniform scale")


# ---------------------------------------------------------------------------
# v1.3 two-phase fixtures and tests
# ---------------------------------------------------------------------------

STAGED_OVERALL_ANCHOR = [0.0, 0.0, 0.0]
STAGED_DETAIL_ANCHOR = [0.12, -0.31, -0.52]
STAGED_DETAIL_REFERENCE = 12.5
STAGED_OVERALL_RAY_FIT = {"rays": 8, "baseline_m": 0.11, "spread_deg": 13.2, "residual_m": 0.004}
STAGED_DETAIL_RAY_FIT = {"rays": 7, "baseline_m": 0.061, "spread_deg": 14.2, "residual_m": 0.003}
STAGED_DETAIL_MODE_CONFIG = {
    "min_frames_for_report": 20,
    "target_frames": 45,
    "max_frames": 64,
    "min_interval_ms": 300,
    "keyframe_translation_m": 0.01,
    "keyframe_rotation_deg": 3.0,
    "distance_band_m": [0.2, 0.4],
    "coverage_goal": {"azimuth_deg": 180.0, "elevation_layers": 2, "sector_count": 8},
    "sharpness_threshold": 60.0,
    "luma_band": [35.0, 235.0],
}
STAGED_SKIP_KEYS = ("motion", "distance", "elevation", "cell_full", "repeat_angle")


def _staged_absolute_azimuth(delta: float) -> float:
    return round((STAGED_DETAIL_REFERENCE + delta) % 360.0, 8)


def staged_overall_plan(full_res: bool) -> list[tuple[float, float, float]]:
    if full_res:
        return [
            (15.0 + 18.0 * (i % 20), (10.0, 35.0, 65.0)[i // 20], 0.5)
            for i in range(60)
        ]
    return [(15.0 + 60.0 * i, 10.0, 0.5) for i in range(6)]


def staged_detail_plan(full_res: bool, kind: str = "full") -> list[tuple[float, float, float]]:
    if not full_res:
        return [
            (_staged_absolute_azimuth(delta), 15.0, 0.30)
            for delta in (-78.75, -56.25, -33.75)
        ]
    plan: list[tuple[float, float, float]] = []
    for elevation in (15.0, 50.0):
        for sector in range(8):
            plan.append((_staged_absolute_azimuth(-78.75 + 22.5 * sector), elevation, 0.30))
    if kind == "15cells":
        del plan[15]  # drop layer 1 / sector 7 so only 15 of 16 cells remain
    if kind in ("full", "15cells"):
        for sector, elevation in ((0, 15.0), (1, 15.0), (0, 50.0), (1, 50.0)):
            delta = -78.75 + 22.5 * sector + 10.0
            plan.append((_staged_absolute_azimuth(delta), elevation, 0.30))
    return plan


def staged_detail_cell_plan(kind: str) -> list[tuple[float, float, float]]:
    """Detail plans that exercise cell capacity and in-cell azimuth spacing."""
    plan: list[tuple[float, float, float]] = []
    if kind == "overflow":
        for sector in range(8):
            delta = -88.0 if sector == 0 else -78.75 + 22.5 * sector
            plan.append((_staged_absolute_azimuth(delta), 15.0, 0.30))
        for sector in range(7):  # layer 1 stays one cell short -> only 15 cells
            plan.append((_staged_absolute_azimuth(-78.75 + 22.5 * sector), 50.0, 0.30))
        for delta in (-81.0, -74.0, -68.0):  # a 4th view in cell (0,0) before 16/16
            plan.append((_staged_absolute_azimuth(delta), 15.0, 0.30))
        return plan
    if kind == "repeat":
        for elevation in (15.0, 50.0):
            for sector in range(8):
                plan.append((_staged_absolute_azimuth(-78.75 + 22.5 * sector), elevation, 0.30))
        plan.append((_staged_absolute_azimuth(-78.75 + 3.0), 15.0, 0.30))  # only 3 deg apart
        return plan
    raise ValueError(kind)


def _staged_cell(phase: str, azimuth: float, elevation: float) -> tuple[int, int] | None:
    if phase == "overall":
        if not 0.0 <= elevation <= 85.0:
            return None
        return int(elevation >= 22.0) + int(elevation >= 52.0), min(11, int(azimuth * 12 / 360.0))
    delta = ((azimuth - STAGED_DETAIL_REFERENCE + 180.0) % 360.0) - 180.0
    if abs(delta) > 90.0 or not 0.0 <= elevation <= 85.0:
        return None
    return int(elevation >= 35.0), max(0, min(7, int((delta + 90.0) / 22.5)))


def _staged_frame(
    index: int, timestamp_ns: int, position: list[float],
    azimuth: float, elevation: float, distance: float,
    sector: int | None, layer: int | None,
    full_res: bool,
) -> dict:
    frame = make_frame()
    width, height = (1440, 1080) if full_res else (8, 8)
    frame.update(
        frame_id=index,
        timestamp_ns=timestamp_ns,
        rgb_timestamp_ns=timestamp_ns,
        raw_format=1,
        photo_request_ns=0,
        photo_callback_ns=None,
        photo_latency_ns=None,
        photo_source="arengine_camera_image_capi",
        image_rotation_deg=90,
        image_wh=[width, height],
        image_path=f"images/frame_{index:06d}.jpg",
    )
    if full_res:
        frame["intrinsics"].update(
            fx=1020.0, fy=1010.0, cx=720.5, cy=538.5, reference_wh=[540, 720],
            rotation_deg_applied=90, distortion_available=True,
            distortion_coeffs=[0.0, 0.0, 0.0, -0.002, 0.001],
        )
        frame["intrinsics_raw"] = dict(
            frame["intrinsics"], fx=505.0, fy=510.0, cx=270.0, cy=360.0,
            rotation_deg_applied=0, scaled=False,
            distortion_coeffs=[0.0, 0.0, 0.0, 0.001, 0.002],
        )
    else:
        frame["intrinsics"].update(
            fx=8.0, fy=8.0, cx=4.0, cy=4.0, reference_wh=[8, 8],
            rotation_deg_applied=90, distortion_available=True,
            distortion_coeffs=[0.0, 0.0, 0.0, -0.002, 0.001],
        )
        frame["intrinsics_raw"] = dict(
            frame["intrinsics"], cx=3.0, rotation_deg_applied=0, scaled=False,
            distortion_coeffs=[0.0, 0.0, 0.0, 0.001, 0.002],
        )
    frame["pose"].update(frame="image", image_rotation_applied_deg=270)
    frame["coverage"].update(
        distance_m=distance,
        azimuth_deg=azimuth,
        elevation_deg=elevation,
        sector=sector,
        layer=layer,
    )
    az, el = math.radians(azimuth), math.radians(elevation)
    sa, ca, se, ce = math.sin(az / 2), math.cos(az / 2), math.sin(el / 2), math.cos(el / 2)
    qx, qy, qz, qw = -ca * se, sa * ce, sa * se, ca * ce
    s = math.sqrt(0.5)
    frame["pose_raw_c2w_gl"] = {"q_xyzw": [qx, qy, qz, qw], "t_xyz": position}
    frame["pose_c2w_gl"].update(
        q_xyzw=[s * (qx - qy), s * (qx + qy), s * (qz - qw), s * (qw + qz)],
        t_xyz=position,
        matrix_4x4=[
            [math.sin(az) * math.sin(el), math.cos(az), math.sin(az) * math.cos(el), position[0]],
            [-math.cos(el), 0.0, math.sin(el), position[1]],
            [math.cos(az) * math.sin(el), -math.sin(az), math.cos(az) * math.cos(el), position[2]],
            [0.0, 0.0, 0.0, 1.0],
        ],
    )
    return frame


def make_staged_bundle(
    root: Path,
    *,
    full_res: bool = False,
    overall_plan: list[tuple[float, float, float]] | None = None,
    detail_plan: list[tuple[float, float, float]] | None = None,
    schema: str = "gsplat_arengine_capture_v1.3",
    detail_anchor_method: str = "aim_rays",
    detail_ray_fit: dict | None = None,
    reference_azimuth: float | None = STAGED_DETAIL_REFERENCE,
    overall_rejects: tuple[int, int] = (6, 0),
    detail_rejects: tuple[int, int] | None = None,
) -> Path:
    """Build a completed single_source_v2 v1.3 bundle (or v1.2 when schema says so)."""
    staged = schema == "gsplat_arengine_capture_v1.3"
    if overall_plan is None:
        overall_plan = staged_overall_plan(full_res)
    if not staged:
        detail_plan = []
    elif detail_plan is None:
        detail_plan = staged_detail_plan(full_res, "full")
    if detail_rejects is None:
        detail_rejects = (5, 0) if detail_plan else (0, 0)
    bundle = root / "capture_staged_20261216_000000"
    bundle.mkdir(parents=True)
    (bundle / "images").mkdir()

    rows: list[dict] = []
    phases_frames: dict[str, list[tuple[float, float]]] = {"overall": [], "detail": []}
    index = 0
    timestamp_ns = 5000
    plans = [("overall", overall_plan, STAGED_OVERALL_ANCHOR)]
    if staged:
        plans.append(("detail", detail_plan, STAGED_DETAIL_ANCHOR))
    for phase, plan, anchor in plans:
        for pidx, (azimuth, elevation, distance) in enumerate(plan):
            az, el = math.radians(azimuth), math.radians(elevation)
            direction = [math.sin(az) * math.cos(el), math.sin(el), math.cos(az) * math.cos(el)]
            position = [anchor[k] + distance * direction[k] for k in range(3)]
            cell = _staged_cell(phase, azimuth, elevation)
            layer, sector = cell if cell is not None else (None, None)
            frame = _staged_frame(
                index, timestamp_ns, position, azimuth, elevation, distance,
                sector, layer, full_res,
            )
            if phase == "detail":
                frame["capture_phase"] = "detail"
                frame["phase_frame_id"] = pidx
            rows.append(frame)
            phases_frames[phase].append((azimuth, elevation))
            image_path = bundle / frame["image_path"]
            if full_res:
                image = Image.new("RGB", (1440, 1080), (80, 80, 80))
                draw = ImageDraw.Draw(image)
                for x in range(360 + index, 1050, 80):
                    draw.rectangle((x, 270, x + 40, 810), fill=(160, 160, 160))
                image.save(image_path, quality=95)
            else:
                image_path.write_bytes(base64.b64decode(JPEG_8X8_B64))
            index += 1
            timestamp_ns += 250_000_000

    n0 = len(phases_frames["overall"])
    nd = len(phases_frames["detail"])
    width, height = (1440, 1080) if full_res else (8, 8)
    duration_ms = (
        (rows[-1]["timestamp_ns"] - rows[0]["timestamp_ns"]) // 1_000_000 if len(rows) > 1 else 1
    )
    fps = (
        round((len(rows) - 1) * 1e9 / (rows[-1]["timestamp_ns"] - rows[0]["timestamp_ns"]), 6)
        if len(rows) > 1 else 0.0
    )

    manifest = copy.deepcopy(make_manifest())
    manifest.update(
        schema_version=schema,
        capture_profile="single_source_v2",
        training_ready=False,
        num_frames=len(rows),
        error=None,
        duration_ms=duration_ms,
        status="completed",
    )
    manifest["device"].update(camera_lens="unknown")
    manifest["camera_controls"].update(focus_mode="UNKNOWN")
    manifest["mode_config"].update(min_frames_for_report=60)
    manifest["image_spec"].update(
        orientation_source="grid_assumption" if full_res else "probe",
        width=width,
        height=height,
        actual_wh=[width, height],
        requested_wh=None,
        intrinsics_reference_wh=[540, 720] if full_res else [8, 8],
        image_rotation_deg=90,
        pose_frame="image",
        pose_rotation_deg=270,
        calibration_verified=False,
        source="arengine_camera_image_capi",
        jpeg_quality=95,
    )
    manifest["scene_anchors"].update(
        estimated=True,
        method="aim_rays",
        ray_fit=dict(STAGED_OVERALL_RAY_FIT),
        object_anchor_world_xyz=list(STAGED_OVERALL_ANCHOR),
    )
    manifest["capability_probe"].update(
        photo_stream_supported=False,
        photo_stream_ok=False,
        photo_stream_actual_wh=None,
        photo_stream_requested_wh=None,
        photo_stream_fallback_reason="camera_image_baseline",
    )
    manifest["capture_config"].update(
        requested_photo_wh=None,
        actual_photo_wh=[width, height],
        photo_stream_mode=False,
        frame_start_ns=rows[0]["timestamp_ns"],
        clock_aligned=False,
        clock_offset_ns=None,
    )
    manifest["imu_spec"]["clock_aligned"] = False
    manifest["depth_spec"]["alignment_verified"] = False
    manifest["point_cloud"].update(source="disabled_unverified_alignment", subsample=None)

    def coverage_summary(masks: list[int], sectors: int, span: float) -> dict:
        union = 0
        for mask in masks:
            union |= mask
        sectors_hit = union.bit_count()
        return {
            "cells_hit": sum(mask.bit_count() for mask in masks),
            "layer_masks": list(masks),
            "azimuth_deg": round(span * sectors_hit / sectors, 6),
            "sectors_hit": sectors_hit,
            "sectors_total": sectors,
            "layers_hit": sum(bool(mask) for mask in masks),
            "layers_total": len(masks),
            "loop_closed": False,
        }

    overall_masks = [0, 0, 0]
    for azimuth, elevation in phases_frames["overall"]:
        cell = _staged_cell("overall", azimuth, elevation)
        if cell is not None:
            overall_masks[cell[0]] |= 1 << cell[1]
    detail_masks = [0, 0]
    for azimuth, elevation in phases_frames["detail"]:
        cell = _staged_cell("detail", azimuth, elevation)
        if cell is not None:
            detail_masks[cell[0]] |= 1 << cell[1]
    overall_coverage = coverage_summary(overall_masks, 12, 360.0)
    detail_coverage = coverage_summary(detail_masks, 8, 180.0)
    overall_ready = 60 <= n0 <= 120 and overall_coverage["cells_hit"] == 36
    detail_ready = 20 <= nd <= 64 and detail_coverage["cells_hit"] == 16
    band_ok = 60 <= n0 <= 120
    grade = "A" if overall_ready else "C"
    manifest["quality_summary"].update(
        grade=grade,
        coverage_ready=overall_ready,
        coverage=dict(overall_coverage),
        sharpness_pass_rate=1.0,
        mean_luma_avg=110.0,
        frames_band_ok=band_ok,
        tracking_ok=True,
    )

    def phase_stats(frames_count: int, rejects: tuple[int, int], has_frames: bool) -> dict:
        blur, light = rejects
        candidates = frames_count + blur + light
        rate = round((candidates - blur) / candidates, 6) if candidates else None
        skips = {
            "motion": 12 if has_frames else 0,
            "distance": 3 if has_frames else 0,
            "elevation": 0,
            "cell_full": 2 if has_frames else 0,
            "repeat_angle": 1 if has_frames else 0,
        }
        return {
            "frames": frames_count,
            "quality_candidates": candidates,
            "blur_rejects": blur,
            "light_rejects": light,
            "candidate_sharpness_pass_rate": rate,
            "sharpness_pass_rate": 1.0 if frames_count else 0.0,
            "mean_luma_avg": 110.0 if frames_count else 0.0,
            "selection_skips": skips,
            "depth_frames": 0,
        }

    overall_phase_stats = phase_stats(n0, overall_rejects, n0 > 0)
    detail_phase_stats = phase_stats(nd, detail_rejects, nd > 0)
    total_candidates = overall_phase_stats["quality_candidates"] + detail_phase_stats["quality_candidates"]
    total_blur = overall_phase_stats["blur_rejects"] + detail_phase_stats["blur_rejects"]
    total_light = overall_phase_stats["light_rejects"] + detail_phase_stats["light_rejects"]
    top_candidate_rate = (
        round((total_candidates - total_blur) / total_candidates, 6) if total_candidates else None
    )
    manifest["capture_stats"].update(
        frames=len(rows),
        frames_enqueued=len(rows),
        writer_discarded=0,
        invalid_frames=0,
        selection_skips={
            key: overall_phase_stats["selection_skips"][key] + detail_phase_stats["selection_skips"][key]
            for key in STAGED_SKIP_KEYS
        },
        light_rejects=total_light,
        quality_candidates=total_candidates,
        blur_rejects=total_blur,
        candidate_sharpness_pass_rate=top_candidate_rate,
        duration_ms=duration_ms,
        capture_fps=fps,
        preview_fps_avg=30.0,
        update_ms_p50=10.0,
        update_ms_p95=20.0,
        photo_latency_ms_avg=None,
        photo_latency_ms_max=None,
        photo_timeouts=0,
        depth_attempts=0,
        depth_errors=0,
        depth_frames=0,
        confidence_frames=0,
        tracking_pauses=0,
        relocalizations=0,
        writer_queue_drops=0,
        point_count=0,
        point_samples_raw=0,
        sharpness_pass_rate=1.0,
        mean_luma_avg=110.0,
    )

    if staged:
        if detail_anchor_method == "none":
            detail_anchor = {
                "method": "none",
                "estimated": False,
                "object_anchor_world_xyz": None,
                "reference_azimuth_deg": None,
                "ray_fit": None,
            }
        else:
            detail_anchor = {
                "method": "aim_rays",
                "estimated": True,
                "object_anchor_world_xyz": list(STAGED_DETAIL_ANCHOR),
                "reference_azimuth_deg": reference_azimuth,
                "ray_fit": dict(detail_ray_fit or STAGED_DETAIL_RAY_FIT),
            }
        overall_phase = {
            "phase": "overall",
            "index": 0,
            "mode_config": copy.deepcopy(manifest["mode_config"]),
            "frames": n0,
            "frame_id_start": 0 if n0 else None,
            "frame_id_end": n0 - 1 if n0 else None,
            "start_timestamp_ns": rows[0]["timestamp_ns"] if n0 else None,
            "end_timestamp_ns": rows[n0 - 1]["timestamp_ns"] if n0 else None,
            "capture_stats": overall_phase_stats,
            "coverage": overall_coverage,
            "ready": overall_ready,
            "anchor": {
                "method": "aim_rays",
                "estimated": True,
                "object_anchor_world_xyz": list(STAGED_OVERALL_ANCHOR),
                "reference_azimuth_deg": None,
                "ray_fit": dict(STAGED_OVERALL_RAY_FIT),
            },
        }
        detail_phase = {
            "phase": "detail",
            "index": 1,
            "mode_config": copy.deepcopy(STAGED_DETAIL_MODE_CONFIG),
            "frames": nd,
            "frame_id_start": n0 if nd else None,
            "frame_id_end": n0 + nd - 1 if nd else None,
            "start_timestamp_ns": rows[n0]["timestamp_ns"] if nd else None,
            "end_timestamp_ns": rows[-1]["timestamp_ns"] if nd else None,
            "capture_stats": detail_phase_stats,
            "coverage": detail_coverage,
            "ready": detail_ready,
            "anchor": detail_anchor,
        }
        manifest["max_total_frames"] = 184
        manifest["capture_phases"] = [overall_phase, detail_phase]

    imu = chr(10).join([
        "timestamp_ns,sensor,x,y,z",
        "1000,accel,0.0,0.0,9.8",
        "1100,gyro,0.01,0.02,0.03",
        "",
    ])
    (bundle / "imu.csv").write_text(imu, encoding="utf-8")
    write_json(bundle / "manifest.json", manifest)
    write_frames(bundle / "frames.jsonl", rows)
    return bundle


def staged_v13_report(
    manifest: dict, frames: list[dict], *, capture_quality: bool = False,
    hashes: list | None = None,
) -> object:
    """Run the validator's in-process v1.3 pipeline without decoding image files."""
    sys.path.insert(0, str(SCRIPT_DIR))
    import validate_capture as vc
    report = vc.Report("v1.3", strict=True)
    context = {
        "first_image_wh": None,
        "depth_frames": 0,
        "confidence_frames": 0,
        "image_hashes": list(hashes) if hashes is not None else [f"digest-{i}" for i in range(len(frames))],
        "readable_prefix": len(frames),
    }
    vc.check_manifest_common(manifest, report)
    vc.check_bundle_v13(manifest, frames, context, report, capture_quality)
    return report


def update_manifest(bundle: Path, mutate) -> None:
    manifest = read_json(bundle / "manifest.json")
    mutate(manifest)
    write_json(bundle / "manifest.json", manifest)


def update_frames(bundle: Path, mutate) -> None:
    frames = read_frames(bundle / "frames.jsonl")
    mutate(frames)
    write_frames(bundle / "frames.jsonl", frames)


def test_staged_v13(work: Path) -> None:
    small = make_staged_bundle(work / "staged_small")
    for extra, label in (
        ((), "default"),
        (("--strict-v1-2",), "--strict-v1-2"),
        (("--strict-v1-3",), "--strict-v1-3"),
    ):
        result = run_validator(small, *extra)
        if result.returncode != 0 or "schema=v1.3" not in result.stdout:
            raise Failure(
                f"small v1.3 bundle ({label}): expected exit 0 with schema=v1.3; "
                f"{result.stdout}{result.stderr}"
            )
        print(f"PASS  v1.3 small staged bundle ({label}): exit 0")

    zero = make_staged_bundle(
        work / "staged_zero_detail", detail_plan=[], detail_anchor_method="none"
    )
    result = run_validator(zero, "--strict-v1-3")
    if result.returncode != 0:
        raise Failure(f"v1.3 zero-frame detail phase must pass strict integrity; {result.stdout}")
    print("PASS  v1.3 zero-frame detail phase passes strict integrity")

    zero_locked = make_staged_bundle(work / "staged_zero_locked", detail_plan=[])
    result = run_validator(zero_locked, "--strict-v1-3")
    if result.returncode != 0:
        raise Failure(
            f"v1.3 zero-frame detail phase with a locked aim_rays anchor must pass; {result.stdout}"
        )
    print("PASS  v1.3 zero-frame detail phase with locked anchor passes strict integrity")

    legacy = make_staged_bundle(
        work / "staged_v12", schema="gsplat_arengine_capture_v1.2", detail_plan=[]
    )
    expect_ok(legacy, "single_source_v2 v1.2 bundle from the staged builder (no detail)")


def test_staged_v13_corruptions(work: Path) -> None:
    base = make_staged_bundle(work / "staged_corrupt_base")
    overflow = make_staged_bundle(
        work / "staged_overflow", detail_plan=staged_detail_cell_plan("overflow")
    )
    repeat = make_staged_bundle(
        work / "staged_repeat", detail_plan=staged_detail_cell_plan("repeat")
    )

    def manifest_case(name: str, mutate, needle: str) -> None:
        target = corrupt(base, work / name, lambda bundle: update_manifest(bundle, mutate))
        expect_fail(target, needle, name)

    def frames_case(name: str, mutate, needle: str) -> None:
        target = corrupt(base, work / name, lambda bundle: update_frames(bundle, mutate))
        expect_fail(target, needle, name)

    manifest_case(
        "staged_missing_detail",
        lambda m: m.__setitem__("capture_phases", m["capture_phases"][:1]),
        "overall and detail phases",
    )
    manifest_case(
        "staged_swapped_phases",
        lambda m: m["capture_phases"].reverse(),
        "order is fixed: overall, detail",
    )
    manifest_case(
        "staged_missing_max_total",
        lambda m: m.pop("max_total_frames"),
        "missing the v1.3 integer field max_total_frames",
    )
    manifest_case(
        "staged_bad_max_total",
        lambda m: m.__setitem__("max_total_frames", 120),
        "must equal 184",
    )
    manifest_case(
        "staged_overall_limit",
        lambda m: m["capture_phases"][0].__setitem__("frames", 121),
        "exceeds the frozen overall limit 120",
    )
    manifest_case(
        "staged_detail_limit",
        lambda m: m["capture_phases"][1].__setitem__("frames", 65),
        "exceeds the frozen detail limit 64",
    )
    manifest_case(
        "staged_num_frames_over_total",
        lambda m: (m.__setitem__("num_frames", 185), m["capture_stats"].__setitem__("frames", 185)),
        "exceeds max_total_frames=184",
    )
    manifest_case(
        "staged_forged_detail_band",
        lambda m: m["capture_phases"][1]["mode_config"].__setitem__("distance_band_m", [0.15, 0.35]),
        "does not match the frozen detail band",
    )
    manifest_case(
        "staged_forged_detail_min",
        lambda m: m["capture_phases"][1]["mode_config"].__setitem__("min_frames_for_report", 10),
        "does not match the frozen detail value 20",
    )
    manifest_case(
        "staged_forged_detail_goal",
        lambda m: m["capture_phases"][1]["mode_config"]["coverage_goal"].__setitem__("azimuth_deg", 330.0),
        "coverage_goal.azimuth_deg must be 180.0",
    )
    manifest_case(
        "staged_forged_detail_sharpness",
        lambda m: m["capture_phases"][1]["mode_config"].__setitem__("sharpness_threshold", 55.0),
        "does not match the frozen detail value 60.0",
    )
    manifest_case(
        "staged_overall_anchor_mismatch",
        lambda m: m["capture_phases"][0]["anchor"].__setitem__("object_anchor_world_xyz", [0.05, 0.0, 0.0]),
        "disagrees with scene_anchors.object_anchor_world_xyz",
    )
    manifest_case(
        "staged_overall_anchor_reference",
        lambda m: m["capture_phases"][0]["anchor"].__setitem__("reference_azimuth_deg", 10.0),
        "reference_azimuth_deg must be null for the overall phase",
    )
    manifest_case(
        "staged_detail_anchor_rays",
        lambda m: m["capture_phases"][1]["anchor"]["ray_fit"].__setitem__("rays", 5),
        "ray_fit.rays must be 6..32",
    )
    manifest_case(
        "staged_detail_anchor_baseline",
        lambda m: m["capture_phases"][1]["anchor"]["ray_fit"].__setitem__("baseline_m", 0.04),
        "ray_fit.baseline_m is outside the accepted range for detail aim_rays",
    )
    manifest_case(
        "staged_detail_anchor_spread",
        lambda m: m["capture_phases"][1]["anchor"]["ray_fit"].__setitem__("spread_deg", 7.0),
        "ray_fit.spread_deg is outside the accepted range for detail aim_rays",
    )
    manifest_case(
        "staged_detail_anchor_residual",
        lambda m: m["capture_phases"][1]["anchor"]["ray_fit"].__setitem__("residual_m", 0.007),
        "ray_fit.residual_m is outside the accepted range for detail aim_rays",
    )
    manifest_case(
        "staged_detail_anchor_ref_null",
        lambda m: m["capture_phases"][1]["anchor"].__setitem__("reference_azimuth_deg", None),
        "reference_azimuth_deg must be a number in [0,360)",
    )
    manifest_case(
        "staged_detail_anchor_none_with_frames",
        lambda m: m["capture_phases"][1].__setitem__(
            "anchor",
            {
                "method": "none", "estimated": False, "object_anchor_world_xyz": None,
                "reference_azimuth_deg": None, "ray_fit": None,
            },
        ),
        "method is none but the detail phase contains committed frames",
    )

    def inflate_ready(m):
        m["capture_phases"][1]["ready"] = True

    manifest_case("staged_detail_ready", inflate_ready, "ready=True disagrees with CoverageReady")

    def inflate_cells(m):
        m["capture_phases"][1]["coverage"]["cells_hit"] = 16

    manifest_case("staged_detail_cells", inflate_cells, "cells_hit disagrees with committed bins")

    def masks_wrong(m):
        m["capture_phases"][1]["coverage"]["layer_masks"] = [255, 255]

    manifest_case(
        "staged_detail_masks", masks_wrong, "layer_masks disagrees with the phase's committed frames"
    )

    def azimuth_wrong(m):
        m["capture_phases"][1]["coverage"]["azimuth_deg"] = 179.0

    manifest_case("staged_detail_azimuth", azimuth_wrong, "azimuth_deg disagrees with committed bins")

    def sum_candidates(m):
        m["capture_stats"]["quality_candidates"] += 1

    manifest_case(
        "staged_sum_candidates", sum_candidates,
        "capture_stats.quality_candidates=21 must equal the sum over capture_phases (20)",
    )

    def sum_light(m):
        m["capture_stats"]["light_rejects"] += 1

    manifest_case(
        "staged_sum_light", sum_light,
        "capture_stats.light_rejects=1 must equal the sum over capture_phases",
    )

    def sum_skips(m):
        m["capture_stats"]["selection_skips"]["motion"] += 1

    manifest_case(
        "staged_sum_skips", sum_skips,
        "capture_stats.selection_skips.motion=",
    )

    def sum_depth(m):
        m["capture_stats"]["depth_frames"] = 1

    manifest_case(
        "staged_sum_depth", sum_depth,
        "capture_stats.depth_frames=1 must equal the sum over capture_phases",
    )

    def phase_frames_wrong(m):
        m["capture_phases"][0]["capture_stats"]["frames"] = 5

    manifest_case("staged_phase_frames", phase_frames_wrong, "but the phase owns 6 committed frames")

    def phase_rate_wrong(m):
        m["capture_phases"][1]["capture_stats"]["candidate_sharpness_pass_rate"] = 0.9

    manifest_case(
        "staged_phase_candidate_rate", phase_rate_wrong,
        "candidate_sharpness_pass_rate must equal",
    )

    def phase_sharpness_wrong(m):
        m["capture_phases"][0]["capture_stats"]["sharpness_pass_rate"] = 0.5

    manifest_case(
        "staged_phase_sharpness", phase_sharpness_wrong,
        "sharpness_pass_rate disagrees with the phase's committed frames",
    )

    def phase_mean_wrong(m):
        m["capture_phases"][0]["capture_stats"]["mean_luma_avg"] = 100.0

    manifest_case(
        "staged_phase_mean", phase_mean_wrong,
        "mean_luma_avg disagrees with the phase's committed frames",
    )

    def summary_mean_wrong(m):
        m["quality_summary"]["mean_luma_avg"] = 120.0

    manifest_case(
        "staged_summary_mean", summary_mean_wrong, "quality_summary.mean_luma_avg disagrees"
    )

    def top_sharpness_wrong(m):
        m["capture_stats"]["sharpness_pass_rate"] = 0.5

    manifest_case(
        "staged_top_sharpness", top_sharpness_wrong,
        "capture_stats.sharpness_pass_rate disagrees with committed frames",
    )

    def top_fps_wrong(m):
        m["capture_stats"]["capture_fps"] = 5.0

    manifest_case("staged_top_fps", top_fps_wrong, "capture_stats.capture_fps disagrees")

    def top_frame_start_wrong(m):
        m["capture_config"]["frame_start_ns"] += 1

    manifest_case(
        "staged_frame_start", top_frame_start_wrong,
        "capture_config.frame_start_ns disagrees with first committed timestamp",
    )

    def drop_capture_phase(frames):
        del frames[6]["capture_phase"]

    frames_case(
        "staged_detail_missing_phase_field", drop_capture_phase,
        "detail frames require capture_phase='detail'",
    )

    def bad_phase_id(frames):
        frames[6]["phase_frame_id"] = 1

    frames_case("staged_detail_phase_id", bad_phase_id, "detail phase_frame_id=1 is not contiguous from 0")

    def rollback(frames):
        frames[8]["capture_phase"] = "overall"
        frames[8]["phase_frame_id"] = 8

    frames_case("staged_phase_rollback", rollback, "must not return to overall after the detail phase")

    def detail_distance(frames):
        frames[6]["coverage"]["distance_m"] = 0.45

    frames_case("staged_detail_distance", detail_distance, "outside the frozen detail band")

    def detail_outside_fan(frames):
        frames[6]["coverage"]["azimuth_deg"] = round((STAGED_DETAIL_REFERENCE + 200.0) % 360.0, 8)

    frames_case(
        "staged_detail_outside_fan", detail_outside_fan, "must be null outside reference_azimuth_deg"
    )

    def detail_sector_mismatch(frames):
        frames[6]["coverage"]["sector"] = 3

    frames_case("staged_detail_sector", detail_sector_mismatch, "disagrees with the reference fan")

    def detail_layer_mismatch(frames):
        frames[6]["coverage"]["elevation_deg"] = 50.0

    frames_case("staged_detail_layer", detail_layer_mismatch, "disagrees with elevation_deg")

    def detail_layer_invalid(frames):
        frames[6]["coverage"]["elevation_deg"] = 90.0

    frames_case(
        "staged_detail_layer_invalid", detail_layer_invalid,
        "detail coverage.layer must be null when elevation_deg is outside 0..85",
    )

    def detail_sharpness(frames):
        frames[6]["quality"]["sharpness"] = 57.0

    frames_case(
        "staged_detail_sharpness", detail_sharpness,
        "quality.sharpness=57.0 < sharpness_threshold=60.0",
    )

    def forged_band_with_out_of_band_frame(frames):
        frames[6]["coverage"]["distance_m"] = 0.18

    target = corrupt(base, work / "staged_forged_band_frame", lambda bundle: (
        update_manifest(
            bundle,
            lambda m: m["capture_phases"][1]["mode_config"].__setitem__(
                "distance_band_m", [0.15, 0.35]
            ),
        ),
        update_frames(bundle, forged_band_with_out_of_band_frame),
    ))
    expect_fail(
        target,
        "outside the frozen detail band [0.2, 0.4]",
        "forged detail band cannot relax the frozen distance check",
    )

    expect_fail(
        overflow,
        "limit is 3 before all 16 cells are hit",
        "detail cell 4th frame before all 16 cells are filled",
    )
    expect_fail(
        repeat,
        "repeats a previous view within 6 deg",
        "detail in-cell azimuth repeat under 6 degrees",
    )


def test_staged_v13_hardening(work: Path) -> None:
    """Frozen overall gates, wrap-around detail spacing and missing detail bins."""
    base = make_staged_bundle(work / "hardening_base")
    quality_base = make_staged_bundle(work / "hardening_quality", full_res=True)

    def expect_rejected(bundle: Path, needle: str, label: str, *flags: str) -> None:
        result = run_validator(bundle, *flags)
        if result.returncode != 1 or needle not in result.stdout:
            raise Failure(
                f"{label} ({' '.join(flags) or 'default'}): expected exit 1 with {needle!r}\n"
                f"{result.stdout}{result.stderr}"
            )
        print(f"PASS  {label} ({' '.join(flags) or 'default'}): rejected with {needle!r}")

    # --- frozen overall quality gates: top-level mode_config is self-reported ---
    def forge_top_sharpness(bundle: Path) -> None:
        update_manifest(
            bundle, lambda m: m["mode_config"].__setitem__("sharpness_threshold", 1.0)
        )
        update_frames(
            bundle, lambda rows: rows[0]["quality"].update(sharpness=30.0, blur=False)
        )

    target = corrupt(base, work / "hardening_top_sharpness", forge_top_sharpness)
    for flags in ((), ("--strict-v1-2",), ("--capture-quality",)):
        expect_rejected(
            target,
            "manifest.mode_config.sharpness_threshold=1.0 does not match the frozen overall "
            "value 55.0",
            "forged top-level sharpness_threshold cannot admit a blur-level overall frame",
            *flags,
        )

    below_55 = corrupt(
        base,
        work / "hardening_sharpness_30",
        lambda bundle: update_frames(
            bundle, lambda rows: rows[0]["quality"].update(sharpness=30.0, blur=False)
        ),
    )
    expect_fail(
        below_55,
        "quality.sharpness=30.0 < sharpness_threshold=55.0",
        "frozen v1.3 overall threshold rejects sharpness 30",
    )

    def forge_top_luma(bundle: Path) -> None:
        update_manifest(bundle, lambda m: m["mode_config"].__setitem__("luma_band", [0.0, 255.0]))

        def darken(rows):
            rows[1]["quality"]["mean_luma"] = 10.0
            rows[1]["quality"]["low_light"] = False

        update_frames(bundle, darken)
        frames = read_frames(bundle / "frames.jsonl")
        manifest = read_json(bundle / "manifest.json")
        n0 = manifest["capture_phases"][0]["frames"]
        overall_mean = round(sum(f["quality"]["mean_luma"] for f in frames[:n0]) / n0, 6)
        total_mean = round(sum(f["quality"]["mean_luma"] for f in frames) / len(frames), 6)

        def sync_stats(m):
            m["capture_phases"][0]["capture_stats"]["mean_luma_avg"] = overall_mean
            m["quality_summary"]["mean_luma_avg"] = overall_mean
            m["capture_stats"]["mean_luma_avg"] = total_mean

        update_manifest(bundle, sync_stats)

    target = corrupt(base, work / "hardening_top_luma", forge_top_luma)
    for flags in ((), ("--strict-v1-2",), ("--capture-quality",)):
        expect_rejected(
            target,
            "manifest.mode_config.luma_band=[0.0, 255.0] does not match the frozen overall "
            "band [35.0, 235.0]",
            "forged top-level luma_band cannot admit an out-of-band overall frame",
            *flags,
        )
        result = run_validator(target, *flags)
        if "mean_luma=10.0 is outside luma_band=[35.0, 235.0] but low_light=false" not in result.stdout:
            raise Failure(
                "forged top-level luma_band: expected the frozen overall frame luma gate to "
                f"fire ({' '.join(flags) or 'default'})\n{result.stdout}"
            )

    phase_cfg = corrupt(
        base,
        work / "hardening_phase_overall_sharpness",
        lambda bundle: update_manifest(
            bundle,
            lambda m: m["capture_phases"][0]["mode_config"].__setitem__(
                "sharpness_threshold", 1.0
            ),
        ),
    )
    expect_fail(
        phase_cfg,
        "capture_phases[overall].mode_config.sharpness_threshold=1.0 does not match the "
        "frozen overall value 55.0",
        "forged capture_phases[overall].mode_config is rejected",
    )

    mismatch = corrupt(
        base,
        work / "hardening_top_phase_mismatch",
        lambda bundle: update_manifest(
            bundle, lambda m: m["mode_config"].__setitem__("keyframe_translation_m", 0.03)
        ),
    )
    expect_fail(
        mismatch,
        "manifest.mode_config.keyframe_translation_m=0.03 does not match the frozen overall "
        "value 0.02",
        "top-level mode_config inconsistent with the overall phase is rejected",
    )

    # --- in-cell azimuth spacing across the 0/360 boundary ---
    def wrap_plan(second_azimuth: float) -> list[tuple[float, float, float]]:
        plan = list(staged_detail_plan(True, "full"))
        # Sector 3 of layer 0 spans 350..360 and 0..12.5 deg at the reference
        # azimuth; move its base view to 350 so the wrap pair is clear of it.
        plan[3] = (350.0, 15.0, 0.30)
        plan.extend([(358.0, 15.0, 0.30), (second_azimuth, 15.0, 0.30)])
        return plan

    wrap_bad = make_staged_bundle(work / "hardening_wrap_repeat", detail_plan=wrap_plan(2.0))
    expect_fail(
        wrap_bad,
        "repeats a previous view within 6 deg",
        "detail cell spanning 0/360 rejects 358 deg vs 2 deg (4 deg apart)",
    )
    wrap_ok = make_staged_bundle(work / "hardening_wrap_ok", detail_plan=wrap_plan(5.0))
    for flags in ((), ("--strict-v1-2",)):
        result = run_validator(wrap_ok, *flags)
        if result.returncode != 0 or "OK" not in result.stdout:
            raise Failure(
                f"detail cell spanning 0/360 must accept 358 vs 5 deg (7 apart) "
                f"({' '.join(flags) or 'default'}): {result.stdout}{result.stderr}"
            )
    print("PASS  detail cell spanning 0/360 accepts 358 deg vs 5 deg (7 deg apart)")

    # --- detail coverage.sector/layer must be present inside fan and 0..85 deg ---
    for field in ("sector", "layer"):
        target = corrupt(
            base,
            work / f"hardening_null_{field}",
            lambda bundle, field=field: update_frames(
                bundle, lambda rows: rows[6]["coverage"].__setitem__(field, None)
            ),
        )
        for flags in ((), ("--strict-v1-2",), ("--capture-quality",)):
            expect_rejected(
                target,
                f"detail coverage.{field} is null",
                f"detail frame with null {field} inside the reference fan",
                *flags,
            )

    q_manifest = read_json(quality_base / "manifest.json")
    q_rows = read_frames(quality_base / "frames.jsonl")
    hashes = [f"digest-{i}" for i in range(len(q_rows))]
    for field in ("sector", "layer"):
        m2, fs2 = copy.deepcopy(q_manifest), copy.deepcopy(q_rows)
        fs2[60]["coverage"][field] = None
        for capture_quality in (False, True):
            report = staged_v13_report(m2, fs2, capture_quality=capture_quality, hashes=hashes)
            if report.ok() or not report.errors or not all(
                f"detail coverage.{field} is null" in error for error in report.errors
            ):
                raise Failure(
                    f"full-resolution detail null {field} (capture_quality={capture_quality}): "
                    f"expected only null-{field} errors, got {report.errors[:6]}"
                )
    print("PASS  full-resolution bundle with null detail sector/layer is rejected (strict and quality)")

    # Outside the fan or the 0..85 deg elevation range null bins remain valid.
    sys.path.insert(0, str(SCRIPT_DIR))
    import validate_capture as vc

    reference = STAGED_DETAIL_REFERENCE
    outside_fan_azimuth = round((reference + 200.0) % 360.0, 8)
    outside_fan = {
        "distance_m": 0.3, "azimuth_deg": outside_fan_azimuth,
        "elevation_deg": 15.0, "sector": None, "layer": 0,
    }
    out_of_range = {
        "distance_m": 0.3, "azimuth_deg": _staged_absolute_azimuth(0.0),
        "elevation_deg": 90.0, "sector": 4, "layer": None,
    }
    for name, item in (("outside-fan", outside_fan), ("out-of-range elevation", out_of_range)):
        report = vc.Report("v1.3", strict=True)
        vc.check_detail_frame_coverage_v13(item, 0, reference, report)
        position = vc.detail_coverage_bin(item, reference, name, report)
        if report.errors or position is not None:
            raise Failure(
                f"{name} with null bins must stay valid outside coverage, got "
                f"errors={report.errors} position={position}"
            )
    print("PASS  null detail sector/layer outside the fan or 0..85 deg remains valid")


def test_staged_v13_quality(work: Path) -> None:
    quality = make_staged_bundle(work / "staged_quality", full_res=True)
    result = run_validator(quality, "--capture-quality")
    if (
        result.returncode != 0
        or "schema=v1.3" not in result.stdout
        or "overall usable_unique_views=60/60" not in result.stdout
        or "detail usable_unique_views=20/20" not in result.stdout
    ):
        raise Failure(
            f"v1.3 staged bundle must pass --capture-quality; {result.stdout}{result.stderr}"
        )
    print("PASS  v1.3 60 overall + 20 detail bundle passes --capture-quality")

    manifest, rows = read_json(quality / "manifest.json"), read_frames(quality / "frames.jsonl")

    def quality_errors(mutator, needle: str, label: str, hashes: list | None = None) -> None:
        m, fs = copy.deepcopy(manifest), copy.deepcopy(rows)
        mutator(m, fs)
        integrity = staged_v13_report(m, fs, capture_quality=False, hashes=hashes)
        if not integrity.ok():
            raise Failure(f"{label}: mutation must keep integrity valid: {integrity.errors[:6]}")
        report = staged_v13_report(m, fs, capture_quality=True, hashes=hashes)
        if report.ok() or not any(needle in msg for msg in report.errors + report.warnings):
            raise Failure(f"{label}: expected {needle!r}, got errors={report.errors[:6]}")
        print(f"PASS  v1.3 --capture-quality rejected {label}")

    def detail_anchor_off_target(m, _fs):
        m["capture_phases"][1]["anchor"]["object_anchor_world_xyz"] = [5.0, 0.0, 0.0]

    quality_errors(
        detail_anchor_off_target,
        "out-of-view detail anchors",
        "detail anchor not visible from detail frames",
    )

    def overall_anchor_off_target(m, _fs):
        m["scene_anchors"]["object_anchor_world_xyz"] = [5.0, 0.0, 0.0]
        m["capture_phases"][0]["anchor"]["object_anchor_world_xyz"] = [5.0, 0.0, 0.0]

    quality_errors(
        overall_anchor_off_target,
        "usable unique overall frames",
        "overall anchor not visible from overall frames",
    )

    def detail_rate_low(m, _fs):
        m["capture_phases"][1]["capture_stats"].update(
            quality_candidates=28, blur_rejects=8, candidate_sharpness_pass_rate=round(20 / 28, 6)
        )
        overall = m["capture_phases"][0]["capture_stats"]
        candidates = overall["quality_candidates"] + 28
        blur = overall["blur_rejects"] + 8
        m["capture_stats"].update(
            quality_candidates=candidates,
            blur_rejects=blur,
            candidate_sharpness_pass_rate=round((candidates - blur) / candidates, 6),
        )

    quality_errors(detail_rate_low, "must be >= 0.80", "detail candidate sharpness rate below 0.80")

    duplicate_overall = [f"digest-{i}" for i in range(len(rows))]
    duplicate_overall[1] = duplicate_overall[0]

    def noop(_m, _fs):
        pass

    quality_errors(
        noop,
        "only 59 usable unique overall frames",
        "duplicate overall image digest",
        hashes=duplicate_overall,
    )
    duplicate_detail = [f"digest-{i}" for i in range(len(rows))]
    duplicate_detail[61] = duplicate_detail[60]
    quality_errors(
        noop,
        "only 19 usable unique detail frames",
        "duplicate detail image digest",
        hashes=duplicate_detail,
    )

    no_detail = make_staged_bundle(
        work / "staged_quality_zero_detail", full_res=True, detail_plan=[],
        detail_anchor_method="none",
    )
    integrity = run_validator(no_detail, "--strict-v1-3")
    if integrity.returncode != 0:
        raise Failure(f"zero-frame detail bundle must pass strict integrity; {integrity.stdout}")
    rejected = run_validator(no_detail, "--capture-quality")
    if rejected.returncode != 1 or "capture_phases[detail].frames=0" not in rejected.stdout:
        raise Failure(f"zero-frame detail bundle must fail --capture-quality; {rejected.stdout}")
    print("PASS  v1.3 zero-frame detail: strict integrity passes, --capture-quality fails")

    partial = make_staged_bundle(
        work / "staged_quality_15cells", full_res=True,
        detail_plan=staged_detail_plan(True, "15cells"), detail_rejects=(4, 0),
    )
    integrity = run_validator(partial, "--strict-v1-3")
    if integrity.returncode != 0:
        raise Failure(f"15-cell detail bundle must pass strict integrity; {integrity.stdout}")
    rejected = run_validator(partial, "--capture-quality")
    if (
        rejected.returncode != 1
        or "capture quality requires capture_phases[detail].ready=true" not in rejected.stdout
        or "15/16 cells" not in rejected.stdout
    ):
        raise Failure(f"15-cell detail bundle must fail --capture-quality; {rejected.stdout}")
    print("PASS  v1.3 15-cell detail: strict integrity passes, --capture-quality fails")


def test_quality_metadata(work: Path) -> None:
    """Lightweight checks for IMU window, ROI tile and depth diagnostic fields."""
    base = make_bundle(work / "quality_meta_base")

    def add_new_fields(bundle: Path) -> None:
        manifest = read_json(bundle / "manifest.json")
        manifest["frame_span_ms"] = 0
        manifest["capture_config"].update(imu_gate_rad_s=0.1, roi_sharpness_gate=True)
        manifest["depth_spec"].update(sdk_status=0, last_reject_reason=0)
        manifest["capture_stats"].update(
            imu_rejects=0,
            selection_skips={
                "motion": 0, "distance": 0, "elevation": 0,
                "cell_full": 0, "repeat_angle": 0, "imu_shake": 0,
            },
        )
        write_json(bundle / "manifest.json", manifest)
        frames = read_frames(bundle / "frames.jsonl")
        frames[0]["quality"].update(
            imu_angular_speed_rad_s=0.04,
            imu_angular_speed_max_rad_s=0.05,
            imu_sample_count=3,
            roi_sharpness=120.0,
            roi_mean_luma=108.0,
            roi_tiles=4,
            sharpness_tiles=[100.0] * 16,
            luma_tiles=[108.0] * 16,
        )
        write_frames(bundle / "frames.jsonl", frames)

    valid = corrupt(base, work / "quality_meta_valid", add_new_fields)
    expect_ok(valid, "valid v1.2 bundle with IMU/ROI/depth diagnostic fields")

    def frame_mutation(mutator):
        def apply(bundle: Path) -> None:
            frames = read_frames(bundle / "frames.jsonl")
            mutator(frames[0]["quality"])
            write_frames(bundle / "frames.jsonl", frames)
        return apply

    frame_cases = (
        (
            "negative gyro peak",
            frame_mutation(lambda q: q.update(imu_angular_speed_max_rad_s=-1.0)),
            "imu_angular_speed_max_rad_s must be null or non-negative",
        ),
        (
            "peak below mean",
            frame_mutation(lambda q: q.update(imu_angular_speed_max_rad_s=0.01)),
            "imu_angular_speed_max_rad_s must be >= imu_angular_speed_rad_s",
        ),
        (
            "zero samples with speed",
            frame_mutation(lambda q: q.update(imu_sample_count=0)),
            "imu_sample_count=0 requires null angular speed fields",
        ),
        (
            "roi_tiles without roi metrics",
            frame_mutation(lambda q: q.update(roi_tiles=0)),
            "roi_tiles=0 requires null roi_sharpness and roi_mean_luma",
        ),
        (
            "roi_tiles out of range",
            frame_mutation(lambda q: q.update(roi_tiles=17)),
            "roi_tiles must be an integer in 0..16",
        ),
        (
            "short sharpness_tiles",
            frame_mutation(lambda q: q.update(sharpness_tiles=[100.0] * 15)),
            "sharpness_tiles must be 16 non-negative numbers",
        ),
        (
            "luma_tiles out of range",
            frame_mutation(lambda q: q.update(luma_tiles=[300.0] + [108.0] * 15)),
            "luma_tiles values must be within 0..255",
        ),
    )
    for label, mutator, needle in frame_cases:
        expect_fail(corrupt(valid, work / f"quality_meta_{label.replace(' ', '_')}", mutator),
                    needle, label)

    def manifest_mutation(mutator):
        def apply(bundle: Path) -> None:
            manifest = read_json(bundle / "manifest.json")
            mutator(manifest)
            write_json(bundle / "manifest.json", manifest)
        return apply

    manifest_cases = (
        (
            "negative frame_span_ms",
            manifest_mutation(lambda m: m.update(frame_span_ms=-1)),
            "manifest.frame_span_ms must be a non-negative number",
        ),
        (
            "imu_gate_rad_s out of range",
            manifest_mutation(lambda m: m["capture_config"].update(imu_gate_rad_s=6.0)),
            "capture_config.imu_gate_rad_s must be a number in 0..5",
        ),
        (
            "non-boolean roi_sharpness_gate",
            manifest_mutation(lambda m: m["capture_config"].update(roi_sharpness_gate="yes")),
            "capture_config.roi_sharpness_gate must be a boolean",
        ),
        (
            "negative last_reject_reason",
            manifest_mutation(lambda m: m["depth_spec"].update(last_reject_reason=-1)),
            "depth_spec.last_reject_reason must be a non-negative integer",
        ),
        (
            "negative imu_rejects",
            manifest_mutation(lambda m: m["capture_stats"].update(imu_rejects=-1)),
            "capture_stats.imu_rejects must be a non-negative integer",
        ),
        (
            "imu_rejects disagrees with imu_shake",
            manifest_mutation(
                lambda m: m["capture_stats"]["selection_skips"].update(imu_shake=2)
            ),
            "capture_stats.imu_rejects must equal selection_skips.imu_shake",
        ),
    )
    for label, mutator, needle in manifest_cases:
        expect_fail(corrupt(valid, work / f"quality_meta_{label.replace(' ', '_')}", mutator),
                    needle, label)

    # v1.3 phase stats and sums accept the optional IMU counters and reject
    # inconsistent phase totals.
    sys.path.insert(0, str(SCRIPT_DIR))
    import validate_capture as vc
    stats = {
        "frames": 1,
        "quality_candidates": 1,
        "blur_rejects": 0,
        "light_rejects": 0,
        "depth_frames": 0,
        "imu_rejects": 1,
        "candidate_sharpness_pass_rate": 1.0,
        "sharpness_pass_rate": 1.0,
        "mean_luma_avg": 110.0,
        "selection_skips": {
            "motion": 0, "distance": 0, "elevation": 0,
            "cell_full": 0, "repeat_angle": 0, "imu_shake": 1,
        },
    }
    report = vc.Report("v1.3", strict=True)
    vc.check_phase_stats_v13("overall", stats, None, report)
    if not report.ok():
        raise Failure(f"v1.3 phase stats with IMU counters rejected: {report.errors}")
    bad_stats = copy.deepcopy(stats)
    bad_stats["imu_rejects"] = 0
    report = vc.Report("v1.3", strict=True)
    vc.check_phase_stats_v13("overall", bad_stats, None, report)
    if report.ok() or not any("imu_rejects must equal selection_skips.imu_shake" in m
                              for m in report.errors):
        raise Failure(f"v1.3 phase stats must reject mismatched IMU counters: {report.errors}")

    phase_a = {"capture_stats": copy.deepcopy(stats)}
    phase_b_stats = copy.deepcopy(stats)
    phase_b_stats["imu_rejects"] = 2
    phase_b_stats["selection_skips"]["imu_shake"] = 2
    phase_b = {"capture_stats": phase_b_stats}
    top_stats = {
        "quality_candidates": 2,
        "blur_rejects": 0,
        "light_rejects": 0,
        "candidate_sharpness_pass_rate": 1.0,
        "sharpness_pass_rate": 1.0,
        "mean_luma_avg": 110.0,
        "depth_frames": 0,
        "imu_rejects": 3,
        "selection_skips": {
            "motion": 0, "distance": 0, "elevation": 0,
            "cell_full": 0, "repeat_angle": 0, "imu_shake": 3,
        },
    }
    report = vc.Report("v1.3", strict=True)
    vc.check_phase_sums_v13({"capture_stats": top_stats}, [phase_a, phase_b], 1, 1, True, report)
    if not report.ok():
        raise Failure(f"v1.3 phase sums with IMU counters rejected: {report.errors}")
    top_stats["imu_rejects"] = 4
    report = vc.Report("v1.3", strict=True)
    vc.check_phase_sums_v13({"capture_stats": top_stats}, [phase_a, phase_b], 1, 1, True, report)
    if report.ok() or not any("capture_stats.imu_rejects=4" in m for m in report.errors):
        raise Failure(f"v1.3 phase sums must reject wrong IMU totals: {report.errors}")
    print("PASS  IMU/ROI/depth metadata fields validated in v1.2 and v1.3")


def main() -> int:
    if not VALIDATOR.is_file():
        print(f"FAIL  validator not found: {VALIDATOR}", file=sys.stderr)
        return 1
    failures = 0
    with tempfile.TemporaryDirectory(prefix="validate_capture_test_") as temp_dir:
        work = Path(temp_dir)
        try:
            test_valid_bundles(work)
            test_depth_unverified_projection(work)
        except (Failure, OSError, ValueError, KeyError, TypeError) as exc:
            print(f"FAIL  valid bundle fixtures: {exc}", file=sys.stderr)
            failures += 1
        try:
            test_corruptions(work)
            test_review_probes(work)
            test_capture_quality(work)
            test_candidate_quality()
            test_grid_assumption()
            test_anchor_fit()
            test_interrupted(work)
        except (Failure, OSError, ValueError, KeyError, TypeError) as exc:
            print(f"FAIL  corruption fixtures: {exc}", file=sys.stderr)
            failures += 1
        try:
            test_intrinsics_geometry_unit()
        except (Failure, OSError, ValueError, KeyError, TypeError) as exc:
            print(f"FAIL  intrinsics geometry unit: {exc}", file=sys.stderr)
            failures += 1
        try:
            test_staged_v13(work)
            test_staged_v13_corruptions(work)
            test_staged_v13_hardening(work)
            test_staged_v13_quality(work)
        except (Failure, OSError, ValueError, KeyError, TypeError) as exc:
            print(f"FAIL  staged v1.3 fixtures: {exc}", file=sys.stderr)
            failures += 1
        try:
            test_quality_metadata(work)
        except (Failure, OSError, ValueError, KeyError, TypeError) as exc:
            print(f"FAIL  quality metadata fixtures: {exc}", file=sys.stderr)
            failures += 1
        try:
            test_legacy_bundle()
        except (Failure, OSError, ValueError, KeyError, TypeError) as exc:
            print(f"FAIL  legacy bundle: {exc}", file=sys.stderr)
            failures += 1

    if failures:
        print(f"\n{failures} test group(s) FAILED", file=sys.stderr)
        return 1
    print("\nALL TESTS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
