#!/usr/bin/env python3
"""Read-only capture validation. Requires Python 3.10+ and Pillow.

Default: verify files, decoded pixels, transforms and v1.1/v1.2/v1.3 records.
v1.1 protocol gaps remain warnings. --strict-v1-2 requires a completed v1.2
bundle (or a v1.3 two-phase bundle); --strict-v1-3 is a synonym for --strict-v1-2
that documents intent for v1.3 bundles. --capture-quality additionally checks
image quality, framing and coverage, including the detail phase of v1.3 bundles.
A pass does not certify physical camera orientation or sensor timing.

Exit codes: 0 passed (possibly warnings), 1 invalid or unsuitable bundle,
2 invocation or missing dependency. --inspect-interrupted is read-only and always exits 1 for a scan.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import struct
import sys
from pathlib import Path
from typing import Any

try:
    from PIL import Image
except ImportError:
    Image = None

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

SINGLE_SOURCE = "single_source_v2"
SCHEMA_V11 = "gsplat_arengine_capture_v1.1"
SCHEMA_V12 = "gsplat_arengine_capture_v1.2"
SCHEMA_V13 = "gsplat_arengine_capture_v1.3"
SCHEMA_PREFIX = "gsplat_arengine_capture_v1."

PHOTO_SOURCES = ("arengine_photo_capi", "arengine_camera_image_capi")
# image_spec.source may additionally be "mixed" when a session started on the
# photo stream and fell back to AcquireCameraImage mid-capture.
MANIFEST_SOURCES = PHOTO_SOURCES + ("mixed",)
CONTRACT_FALLBACK_REASONS = (
    "mode_rejected",
    "size_rejected",
    "callback_timeout",
    "photo_error",
    "camera_image_unavailable",
    "camera_image_baseline",
)
# CaptureApp uses a few more specific reasons; accept them but surface the drift.
IMPL_FALLBACK_REASONS = ("configure_failed", "photo_stream_unavailable", "photo_stream_error")
FALLBACK_REASONS = ("",) + CONTRACT_FALLBACK_REASONS + IMPL_FALLBACK_REASONS
TRACKING_STATES = ("TRACKING", "PAUSED", "STOPPED", "UNKNOWN")
TRACKING_REASONS = ("NONE", "EXCESSIVE_MOTION", "INSUFFICIENT_FEATURES", "UNKNOWN")
GRADES = ("A", "B", "C")
ROTATIONS = (0, 90, 180, 270)
DISTORTION_ORDER = "k1,k2,k3,p1,p2"

# Static per-mode protocol from docs/capture_contract_v1.2.md section 2.
# coverage_goal is (azimuth_deg, elevation_layers, sector_count); it is only
# compared verbatim for object/portrait because the contract does not fix the
# room/free goal numbers.
MODE_SPECS: dict[str, dict[str, Any]] = {
    "object": {
        "target_frames": 90,
        "max_frames": 120,
        "min_interval_ms": 250,
        "keyframe_translation_m": 0.02,
        "keyframe_rotation_deg": 3.0,
        "distance_band_m": (0.40, 0.60),
        "coverage_goal": (330.0, 3, 12),
        "focus": "AUTO",
    },
    "portrait": {
        "target_frames": 90,
        "max_frames": 120,
        "min_interval_ms": 300,
        "keyframe_translation_m": 0.03,
        "keyframe_rotation_deg": 3.0,
        "distance_band_m": (1.0, 1.5),
        "coverage_goal": (300.0, 2, 12),
        "focus": "AUTO",
    },
    "room": {
        "target_frames": 240,
        "max_frames": 400,
        "min_interval_ms": 300,
        "keyframe_translation_m": 0.10,
        "keyframe_rotation_deg": 8.0,
        "distance_band_m": (0.8, 1.5),
        "coverage_goal": None,
        "focus": "AUTO",
    },
    "free": {
        "target_frames": 120,
        "max_frames": 300,
        "min_interval_ms": 250,
        "keyframe_translation_m": 0.03,
        "keyframe_rotation_deg": 5.0,
        "distance_band_m": (0.30, 2.0),
        "coverage_goal": None,
        "focus": "AUTO_OR_FIXED",
    },
}

# v1.2-only fields that a legacy v1.1 bundle cannot provide.
V11_KNOWN_DEFECT_FIELDS = (
    "photo_request_ns",
    "photo_callback_ns",
    "photo_latency_ns",
    "photo_source",
    "image_rotation_deg",
    "pose",
    "tracking",
    "quality",
    "coverage",
)

# Frozen two-phase protocol from docs/capture_contract_v1.3.md. Detail constants
# are never read from the manifest: capture_phases[detail].mode_config is
# checked against this table and all detail geometry/gates use it directly.
OVERALL_PHASE_MODE_CONFIG: dict[str, Any] = {
    "min_frames_for_report": 60,
    "target_frames": 90,
    "max_frames": 120,
    "min_interval_ms": 250,
    "keyframe_translation_m": 0.02,
    "keyframe_rotation_deg": 3.0,
    "distance_band_m": [0.40, 0.60],
    "coverage_goal": {"azimuth_deg": 330.0, "elevation_layers": 3, "sector_count": 12},
    "sharpness_threshold": 55.0,
    "luma_band": [35.0, 235.0],
}
DETAIL_MODE_CONFIG: dict[str, Any] = {
    "min_frames_for_report": 20,
    "target_frames": 45,
    "max_frames": 64,
    "min_interval_ms": 300,
    "keyframe_translation_m": 0.01,
    "keyframe_rotation_deg": 3.0,
    "distance_band_m": [0.20, 0.40],
    "coverage_goal": {"azimuth_deg": 180.0, "elevation_layers": 2, "sector_count": 8},
    "sharpness_threshold": 60.0,
    "luma_band": [35.0, 235.0],
}
DETAIL_SECTORS = 8
DETAIL_LAYERS = 2
DETAIL_AZIMUTH_SPAN_DEG = 180.0
DETAIL_FAN_HALF_DEG = 90.0
DETAIL_ELEVATION_MIN_DEG = 0.0
DETAIL_ELEVATION_CUT_DEG = 35.0
DETAIL_ELEVATION_MAX_DEG = 85.0
DETAIL_CELL_RESERVE = 3
DETAIL_CELL_MAX = 4
DETAIL_REPEAT_AZIMUTH_DEG = 6.0
DETAIL_ANCHOR_RATIO_TOLERANCE = 1e-3
OVERALL_PHASE_MIN_FRAMES = 60
OVERALL_PHASE_MAX_FRAMES = 120
DETAIL_PHASE_MIN_FRAMES = 20
DETAIL_PHASE_MAX_FRAMES = 64
DETAIL_PHASE_CELLS = DETAIL_SECTORS * DETAIL_LAYERS
MAX_TOTAL_FRAMES_V13 = OVERALL_PHASE_MAX_FRAMES + DETAIL_PHASE_MAX_FRAMES


class Report:
    """Collect diagnostics and apply the v1.1 downgrade policy."""

    def __init__(self, schema: str = "unknown", strict: bool = False) -> None:
        self.schema = schema
        self.strict = strict
        self.errors: list[str] = []
        self.warnings: list[str] = []
        self.notes: list[str] = []

    def error(self, message: str) -> None:
        self.errors.append(message)

    def warn(self, message: str) -> None:
        self.warnings.append(message)

    def defect(self, message: str) -> None:
        """A v1.2 rule: error for v1.2/unknown, downgraded for legacy v1.1."""
        if self.schema == "v1.1" and not self.strict:
            self.warnings.append(message + " [v1.1 known defect]")
        elif self.schema == "v1.1":
            self.errors.append("strict-v1-2: " + message)
        else:
            self.errors.append(message)

    def ok(self) -> bool:
        return not self.errors


# ---------------------------------------------------------------------------
# Low level helpers
# ---------------------------------------------------------------------------


def parse_record(text: str) -> dict[str, Any]:
    """Require a finite JSON object and unambiguous keys at every level."""
    def finite(token: str) -> float:
        value = float(token)
        if not math.isfinite(value):
            raise ValueError(f"non-finite JSON number: {token}")
        return value

    def unique(items: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for name, value in items:
            if name in result:
                raise ValueError(f"duplicate JSON field: {name}")
            result[name] = value
        return result

    obj = json.loads(text, parse_float=finite, parse_constant=finite, object_pairs_hook=unique)
    if not isinstance(obj, dict):
        raise ValueError("expected a JSON object")
    return obj


def decoded_image(path: Path, kind: str, expected_wh: tuple[int, int] | None,
                  label: str, report: Report, sha256: Any = None) -> str | None:
    """Verify the container AND decode the pixel stream, including every PNG row."""
    if Image is None:
        report.error("Pillow is required to decode capture files")
        return
    try:
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if sha256 is not None and digest != sha256:
            raise ValueError("SHA-256 mismatch")
        jpeg = kind == "image"
        if jpeg:
            if not data.endswith(b"\xff\xd9"):
                raise ValueError("missing JPEG end marker")
        else:
            expected_bits = 16 if kind == "depth" else 8
            if (data[:8] != PNG_SIGNATURE or data[12:16] != b"IHDR"
                    or data[24:26] != bytes((expected_bits, 0))
                    or not data.endswith(b"\x00\x00\x00\x00IEND\xaeB\x60\x82")):
                raise ValueError(f"expected a complete {expected_bits}-bit grayscale PNG")
        with Image.open(io.BytesIO(data), formats=["JPEG" if jpeg else "PNG"]) as image:
            if expected_wh is not None and image.size != expected_wh:
                raise ValueError(f"decoded size {image.size} != declared {expected_wh}")
            if jpeg and image.mode != "RGB":
                raise ValueError(f"expected RGB JPEG, got {image.mode}")
            image.verify()
        # Pillow requires reopening the image after verify().
        with Image.open(io.BytesIO(data), formats=["JPEG" if jpeg else "PNG"]) as image:
            image.load()
            if kind == "depth" and image.getextrema()[1] == 0:
                raise ValueError("depth PNG is all zeros")
            if kind == "confidence":
                values = image.getcolors(maxcolors=256)
                if values is None or any(v not in (0, 128, 255) for _, v in values):
                    raise ValueError("confidence contains unexpected values")
        return digest
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError, struct.error) as exc:
        report.error(f"{label}: cannot decode {kind} {path.name}: {exc}")


def vector(value: Any, length: int) -> bool:
    return isinstance(value, list) and len(value) == length and all(is_num(v) for v in value)


def quat_to_matrix(q: list[float]) -> list[list[float]]:
    x, y, z, w = q
    return [
        [1 - 2 * (y * y + z * z), 2 * (x * y - w * z), 2 * (x * z + w * y)],
        [2 * (x * y + w * z), 1 - 2 * (x * x + z * z), 2 * (y * z - w * x)],
        [2 * (x * z - w * y), 2 * (y * z + w * x), 1 - 2 * (x * x + y * y)],
    ]


def matrix_checks(matrix: list[list[float]], q: list[float]) -> list[str]:
    errors: list[str] = []
    if len(matrix) != 4 or not all(vector(row, 4) for row in matrix):
        return ["matrix_4x4 must be 4x4 with finite numbers"]
    if not vector(q, 4):
        return ["q_xyzw must have 4 finite components"]
    if max(abs(a - b) for a, b in zip(matrix[3], (0, 0, 0, 1))) > 1e-6:
        errors.append("matrix_4x4 last row must be [0,0,0,1]")
    if any(abs(v) > 1.001 for row in matrix[:3] for v in row[:3]):
        return ["rotation contains an out-of-range component"]
    r = [[float(matrix[row][col]) for col in range(3)] for row in range(3)]
    # Orthonormality: max |R^T R - I|
    max_orth = 0.0
    for i in range(3):
        for j in range(3):
            value = sum(r[k][i] * r[k][j] for k in range(3))
            target = 1.0 if i == j else 0.0
            max_orth = max(max_orth, abs(value - target))
    det = (
        r[0][0] * (r[1][1] * r[2][2] - r[1][2] * r[2][1])
        - r[0][1] * (r[1][0] * r[2][2] - r[1][2] * r[2][0])
        + r[0][2] * (r[1][0] * r[2][1] - r[1][1] * r[2][0])
    )
    if max_orth > 1e-4:
        errors.append(f"matrix not orthonormal: max|R^T R-I|={max_orth:.6f}")
    if abs(det - 1.0) > 1e-4:
        errors.append(f"matrix determinant {det:.6f} not 1")
    norm = math.sqrt(sum(v * v for v in q))
    if abs(norm - 1.0) > 1e-3:
        errors.append(f"quaternion norm {norm:.6f} not 1")
    rq = quat_to_matrix(q)
    max_diff = max(abs(r[row][col] - rq[row][col]) for row in range(3) for col in range(3))
    if max_diff > 1e-4:
        errors.append(f"quaternion and matrix disagree: max diff {max_diff:.6f}")
    return errors


def is_num(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def as_wh(value: Any) -> tuple[int, int] | None:
    if (
        isinstance(value, list)
        and len(value) == 2
        and all(is_int(item) and item > 0 for item in value)
    ):
        return int(value[0]), int(value[1])
    return None


def resolve_in_bundle(bundle: Path, relative: Any) -> Path | None:
    if not isinstance(relative, str) or not relative:
        return None
    if Path(relative).anchor or ".." in Path(relative).parts or "\x00" in relative:
        return None
    try:
        candidate = (bundle / relative).resolve()
        candidate.relative_to(bundle.resolve())
    except (OSError, ValueError, RuntimeError):
        return None
    return candidate


def principal_point_warnings(
    label: str,
    cx: float,
    cy: float,
    image_wh: tuple[int, int],
    report: Report,
) -> None:
    """Warn when the principal point is more than 10% of the image from centre."""
    width, height = image_wh
    dx = abs(cx - width / 2.0) / float(width)
    dy = abs(cy - height / 2.0) / float(height)
    worst = max(dx, dy)
    if worst > 0.10:
        report.warn(
            f"{label}: principal point ({cx:.2f},{cy:.2f}) is {worst * 100:.1f}% "
            f"from image centre ({width}x{height}); contract threshold is 10%"
        )


# ---------------------------------------------------------------------------
# Common manifest checks (both v1.1 and v1.2)
# ---------------------------------------------------------------------------


def check_manifest_common(manifest: dict[str, Any], report: Report) -> None:
    platform = manifest.get("platform")
    if platform != "harmonyos":
        report.warn(f"manifest.platform is {platform!r}, expected 'harmonyos'")

    units = as_dict(manifest.get("units"))
    expected_units = {
        "pose_translation": "meter",
        "depth_image": "millimeter_uint16",
        "depth_type": "planar_z",
    }
    for key, expected in expected_units.items():
        if units.get(key) != expected:
            report.error(f"manifest.units.{key} must be {expected!r}, got {units.get(key)!r}")

    coordinate_system = as_dict(manifest.get("coordinate_system"))
    expected_frames = {
        "world_frame": "ar_engine_right_handed_y_up",
        "camera_frame": "ar_engine_opengl_x_right_y_up_z_back",
        "pose_direction": "camera_to_world",
        "quaternion_order": "xyzw",
        "matrix_layout": "row_major",
    }
    for key, expected in expected_frames.items():
        if coordinate_system.get(key) != expected:
            report.error(
                f"manifest.coordinate_system.{key} must be {expected!r}, "
                f"got {coordinate_system.get(key)!r}"
            )

    device = as_dict(manifest.get("device"))
    if device.get("model") in (None, "", "unknown"):
        report.warn("manifest.device.model is unknown; deviceInfo was not recorded")

    status = manifest.get("status")
    if status not in ("recording", "completed", "aborted"):
        report.error(f"manifest.status must be recording/completed/aborted, got {status!r}")
    elif status != "completed":
        (report.error if report.strict else report.warn)(
            f"manifest.status={status}: incomplete capture, inspection only"
        )
    if manifest.get("capture_profile") not in (None, SINGLE_SOURCE):
        report.error("unrecognized capture_profile")
    if manifest.get("capture_profile") == SINGLE_SOURCE:
        if report.schema not in ("v1.2", "v1.3") or manifest.get("training_ready") is not False:
            report.error("invalid single_source_v2 schema or reserved capture status flag")

    duration = manifest.get("duration_ms")
    if not is_int(duration) or duration < 0:
        report.error("manifest.duration_ms is missing or negative")
    # frame_span_ms = last-first committed frame timestamp; optional for
    # legacy bundles, checked for type when present.
    if "frame_span_ms" in manifest:
        frame_span = manifest.get("frame_span_ms")
        if not is_num(frame_span) or frame_span < 0:
            report.error("manifest.frame_span_ms must be a non-negative number")

    image_spec = as_dict(manifest.get("image_spec"))
    if not isinstance(manifest.get("image_spec"), dict):
        report.error("manifest.image_spec is missing or not an object")
    else:
        if image_spec.get("format") != "jpeg":
            report.error(f"manifest.image_spec.format must be 'jpeg', got {image_spec.get('format')!r}")
        if image_spec.get("distortion_coeff_order") != DISTORTION_ORDER:
            report.error("manifest.image_spec.distortion_coeff_order must be k1,k2,k3,p1,p2")
        if image_spec.get("distortion_model") != "OPENCV":
            report.defect("manifest.image_spec.distortion_model must be OPENCV")
        if image_spec.get("is_undistorted") is not False:
            report.warn("verify whether the saved RGB stream already has distortion correction")
        source = image_spec.get("source")
        if source not in MANIFEST_SOURCES:
            report.error(
                "manifest.image_spec.source must be arengine_photo_capi, "
                f"arengine_camera_image_capi or mixed, got {source!r}"
            )
        width = image_spec.get("width")
        height = image_spec.get("height")
        if not is_int(width) or not is_int(height) or width <= 0 or height <= 0:
            report.error("manifest.image_spec.width/height are missing or not positive integers")
        quality = image_spec.get("jpeg_quality")
        if is_num(quality) and quality > 100:
            report.error("manifest.image_spec.jpeg_quality must be <=100")
        elif is_num(quality) and quality < 90:
            report.defect(f"manifest.image_spec.jpeg_quality={quality} is below the v1.2 minimum q90")
        elif not is_num(quality):
            report.defect("manifest.image_spec.jpeg_quality is missing or not numeric")

    depth_spec = as_dict(manifest.get("depth_spec"))
    if not isinstance(manifest.get("depth_spec"), dict):
        report.error("manifest.depth_spec is missing or not an object")
    else:
        if depth_spec.get("unit") != "millimeter_uint16":
            report.error("manifest.depth_spec.unit must be millimeter_uint16")
        if depth_spec.get("confidence_encoding") not in ("mapped_0_255", "arengine_enum_0_1_2"):
            report.error("manifest.depth_spec.confidence_encoding is missing or unsupported")
        if depth_spec.get("source") != "arengine_depth16":
            report.warn(f"manifest.depth_spec.source is {depth_spec.get('source')!r}, expected arengine_depth16")
        present = depth_spec.get("present")
        if not isinstance(present, bool):
            report.error("manifest.depth_spec.present must be a boolean")
        width = depth_spec.get("width")
        height = depth_spec.get("height")
        if present is True:
            if not is_int(width) or not is_int(height) or width <= 0 or height <= 0:
                report.error("manifest.depth_spec width/height must be positive when present=true")
        elif not is_int(width) or not is_int(height) or width < 0 or height < 0:
            report.error("manifest.depth_spec width/height must be non-negative integers")
        min_valid = depth_spec.get("min_valid_m")
        max_valid = depth_spec.get("max_valid_m")
        if not is_num(min_valid) or not is_num(max_valid) or min_valid < 0 or max_valid <= min_valid:
            report.error("manifest.depth_spec.min_valid_m/max_valid_m are invalid")

    camera_controls = as_dict(manifest.get("camera_controls"))
    if not isinstance(manifest.get("camera_controls"), dict):
        report.error("manifest.camera_controls is missing or not an object")
    else:
        focus_modes = ("AUTO", "FIXED", "UNKNOWN") if manifest.get("capture_profile") == SINGLE_SOURCE else ("AUTO", "FIXED")
        if camera_controls.get("focus_mode") not in focus_modes:
            report.error(
                f"manifest.camera_controls.focus_mode must be one of {focus_modes}, "
                f"got {camera_controls.get('focus_mode')!r}"
            )
        for key in ("ae_locked", "awb_locked", "af_locked"):
            value = camera_controls.get(key)
            if value is not False:
                report.error(
                    f"manifest.camera_controls.{key} must be false: AR Engine exposes no "
                    "AE/AWB/AF lock, so a true value is a fabricated promise"
                )

    capture_config = as_dict(manifest.get("capture_config"))
    if not isinstance(manifest.get("capture_config"), dict):
        report.error("manifest.capture_config is missing or not an object")
    else:
        preview_wh = as_wh(capture_config.get("preview_wh"))
        requested_wh = as_wh(capture_config.get("requested_photo_wh"))
        actual_wh = as_wh(capture_config.get("actual_photo_wh"))
        if preview_wh is None:
            report.error("manifest.capture_config.preview_wh is missing or invalid")
        if requested_wh is None:
            if manifest.get("capture_profile") == SINGLE_SOURCE and capture_config.get("requested_photo_wh") is None:
                pass
            elif capture_config.get("photo_stream_mode") is False:
                # Fallback-only device: the photo stream was never negotiated, so
                # there is no request size to record. Honest null is acceptable.
                report.warn(
                    "manifest.capture_config.requested_photo_wh is null on the "
                    "AcquireCameraImage fallback path"
                )
            else:
                report.error("manifest.capture_config.requested_photo_wh is missing or invalid")
        if actual_wh is None:
            report.error("manifest.capture_config.actual_photo_wh is missing or invalid")
        elif is_int(image_spec.get("width")) and is_int(image_spec.get("height")):
            if actual_wh != (image_spec.get("width"), image_spec.get("height")):
                report.error(
                    "manifest.capture_config.actual_photo_wh does not match "
                    "image_spec.width/height"
                )
        if not isinstance(capture_config.get("photo_stream_mode"), bool):
            report.error("manifest.capture_config.photo_stream_mode must be a boolean")


# ---------------------------------------------------------------------------
# Common frame checks (both v1.1 and v1.2)
# ---------------------------------------------------------------------------


def check_frames_common(
    bundle: Path,
    frames: list[dict[str, Any]],
    manifest: dict[str, Any],
    report: Report,
) -> dict[str, Any]:
    context: dict[str, Any] = {
        "first_image_wh": None, "depth_frames": 0, "confidence_frames": 0, "image_hashes": [],
        "readable_prefix": 0,
    }
    seen: set[Path] = set()
    prev_timestamp = prev_rgb = 0
    folders = {"image": "images", "depth": "depth", "confidence": "confidence"}
    for index, frame in enumerate(frames):
        label = f"frame {index}"
        prior_errors = len(report.errors)
        if not is_int(frame.get("frame_id")) or frame["frame_id"] != index:
            report.error(f"{label}: frame_id must be contiguous from 0")

        image_wh = as_wh(frame.get("image_wh"))
        if image_wh is None:
            report.error(f"{label}: image_wh is missing or invalid")
        elif index == 0:
            context["first_image_wh"] = image_wh
        elif image_wh != context["first_image_wh"]:
            report.error(f"{label}: image_wh differs from first frame")

        for kind, folder in folders.items():
            key = kind + "_path"
            relative = frame.get(key)
            if relative is None and kind != "image":
                continue
            if kind != "image":
                context[kind + "_frames"] += 1
            path = resolve_in_bundle(bundle, relative)
            if path is None or not path.is_relative_to((bundle / folder).resolve()):
                report.error(f"{label}: {key} missing or outside {folder}/")
            elif path in seen:
                report.error(f"{label}: duplicate {key} {relative}")
            elif not path.is_file():
                report.error(f"{label}: {kind} missing: {relative}")
            else:
                seen.add(path)
                expected_wh = image_wh if kind == "image" else as_wh(frame.get("depth_wh"))
                digest = decoded_image(path, kind, expected_wh, label, report, frame.get(kind + "_sha256"))
                if kind == "image":
                    context["image_hashes"].append(digest)

        if frame.get("confidence_path") is not None and frame.get("depth_path") is None:
            report.error(f"{label}: confidence_path is set while depth_path is null")

        timestamp = frame.get("timestamp_ns")
        if not is_int(timestamp) or timestamp <= prev_timestamp:
            report.error(f"{label}: timestamp_ns must be positive and strictly increasing")
        else:
            prev_timestamp = timestamp
        rgb = frame.get("rgb_timestamp_ns")
        if rgb is not None:
            if not is_int(rgb) or rgb <= prev_rgb:
                report.error(f"{label}: rgb_timestamp_ns must be positive and strictly increasing")
            else:
                prev_rgb = rgb

        pose = as_dict(frame.get("pose_c2w_gl"))
        q, matrix, t = pose.get("q_xyzw"), pose.get("matrix_4x4"), pose.get("t_xyz")
        if not vector(t, 3):
            report.error(f"{label}: pose_c2w_gl.t_xyz must have 3 finite components")
        if not isinstance(q, list) or not isinstance(matrix, list):
            report.error(f"{label}: pose_c2w_gl incomplete")
        else:
            errors = matrix_checks(matrix, q)
            for message in errors:
                report.error(f"{label}: {message}")
            if not errors and vector(t, 3) and max(abs(matrix[j][3] - t[j]) for j in range(3)) > 1e-4:
                report.error(f"{label}: t_xyz disagrees with matrix_4x4 translation")
        if pose.get("matrix_layout") != "row_major":
            report.error(f"{label}: pose_c2w_gl.matrix_layout must be row_major")
        if prior_errors == len(report.errors) and context["readable_prefix"] == index:
            context["readable_prefix"] += 1

    for folder in folders.values():
        directory = bundle / folder
        if directory.exists():
            if not directory.resolve().is_relative_to(bundle.resolve()) or not directory.is_dir():
                report.error(f"{folder}/ must be a directory inside the bundle")
                continue
            for path in directory.rglob("*"):
                if path.is_file() and path.resolve() not in seen:
                    report.error(f"unreferenced file {path.relative_to(bundle)}")
    return context


# ---------------------------------------------------------------------------
# v1.2 manifest checks
# ---------------------------------------------------------------------------


def check_mode_config(manifest: dict[str, Any], report: Report) -> str | None:
    mode = manifest.get("capture_mode")
    if not isinstance(mode, str) or mode not in MODE_SPECS:
        report.defect(
            f"manifest.capture_mode must be one of {sorted(MODE_SPECS)}, got {mode!r}"
        )
        return None
    mode_config = manifest.get("mode_config")
    if not isinstance(mode_config, dict):
        report.defect("manifest.mode_config is missing or not an object")
        return mode
    spec = MODE_SPECS[mode]

    for key in ("target_frames", "max_frames", "min_interval_ms"):
        expected = spec[key]
        value = mode_config.get(key)
        if not is_int(value):
            report.defect(f"mode_config.{key} is missing or not an integer")
        elif value != expected:
            report.defect(
                f"mode_config.{key}={value} does not match the contract value {expected} "
                f"for capture_mode={mode}"
            )
    for key in ("keyframe_translation_m", "keyframe_rotation_deg"):
        expected = float(spec[key])
        value = mode_config.get(key)
        if not is_num(value):
            report.defect(f"mode_config.{key} is missing or not numeric")
        elif abs(float(value) - expected) > 1e-3:
            report.defect(
                f"mode_config.{key}={value} does not match the contract value {expected} "
                f"for capture_mode={mode}"
            )
    band = mode_config.get("distance_band_m")
    expected_band = spec["distance_band_m"]
    if not isinstance(band, list) or len(band) != 2 or not all(is_num(v) for v in band):
        report.defect("mode_config.distance_band_m must be [min,max] metres")
    elif abs(float(band[0]) - expected_band[0]) > 1e-3 or abs(float(band[1]) - expected_band[1]) > 1e-3:
        report.defect(
            f"mode_config.distance_band_m={band} does not match the contract band "
            f"{list(expected_band)} for capture_mode={mode}"
        )
    elif float(band[0]) >= float(band[1]):
        report.defect("mode_config.distance_band_m min must be less than max")

    target = mode_config.get("target_frames")
    maximum = mode_config.get("max_frames")
    if is_int(target) and is_int(maximum) and target > maximum:
        report.defect("mode_config.target_frames must be <= mode_config.max_frames")

    goal = mode_config.get("coverage_goal")
    expected_goal = spec["coverage_goal"]
    if expected_goal is not None:
        if not isinstance(goal, dict):
            report.defect(f"mode_config.coverage_goal is required for capture_mode={mode}")
        else:
            azimuth = goal.get("azimuth_deg")
            layers = goal.get("elevation_layers")
            sectors = goal.get("sector_count")
            expected_azimuth, expected_layers, expected_sectors = expected_goal
            if not is_num(azimuth) or abs(float(azimuth) - expected_azimuth) > 0.5:
                report.defect(
                    f"mode_config.coverage_goal.azimuth_deg must be {expected_azimuth} "
                    f"for capture_mode={mode}"
                )
            if layers != expected_layers:
                report.defect(
                    f"mode_config.coverage_goal.elevation_layers must be {expected_layers} "
                    f"for capture_mode={mode}"
                )
            if sectors != expected_sectors:
                report.defect(
                    f"mode_config.coverage_goal.sector_count must be {expected_sectors} "
                    f"for capture_mode={mode}"
                )
    elif goal is not None:
        if not isinstance(goal, dict):
            report.defect("mode_config.coverage_goal must be an object or null")
        else:
            azimuth = goal.get("azimuth_deg")
            layers = goal.get("elevation_layers")
            sectors = goal.get("sector_count")
            if not is_num(azimuth) or not 0 < float(azimuth) <= 360:
                report.defect("mode_config.coverage_goal.azimuth_deg must be in (0,360]")
            if not is_int(layers) or not 1 <= layers <= 8:
                report.defect("mode_config.coverage_goal.elevation_layers must be an integer in 1..8")
            if not is_int(sectors) or not 4 <= sectors <= 32:
                report.defect("mode_config.coverage_goal.sector_count must be an integer in 4..32")

    sharpness = mode_config.get("sharpness_threshold")
    if not is_num(sharpness) or sharpness <= 0:
        report.defect("mode_config.sharpness_threshold is missing or not positive")
    luma_band = mode_config.get("luma_band")
    if (
        not isinstance(luma_band, list)
        or len(luma_band) != 2
        or not all(is_num(v) for v in luma_band)
        or not 0 <= float(luma_band[0]) < float(luma_band[1]) <= 255
    ):
        report.defect("mode_config.luma_band must be [min,max] within 0..255")

    focus = as_dict(manifest.get("camera_controls")).get("focus_mode")
    if manifest.get("capture_profile") == SINGLE_SOURCE:
        return mode  # The hardware may reject AUTO. UNKNOWN must stay explicit.
    if spec["focus"] == "AUTO" and focus != "AUTO":
        report.defect(
            f"camera_controls.focus_mode must be AUTO for capture_mode={mode} "
            "(FIXED focuses at infinity and blurs near objects)"
        )
    elif spec["focus"] == "AUTO_OR_FIXED" and focus not in ("AUTO", "FIXED"):
        report.defect("camera_controls.focus_mode must be AUTO or FIXED for capture_mode=free")
    return mode


def check_image_spec_v12(
    manifest: dict[str, Any], frames: list[dict[str, Any]], report: Report
) -> None:
    image_spec = as_dict(manifest.get("image_spec"))
    capture_config = as_dict(manifest.get("capture_config"))
    required = (
        "requested_wh",
        "actual_wh",
        "intrinsics_reference_wh",
        "image_rotation_deg",
        "orientation_source",
        "pose_frame",
        "pose_rotation_deg",
    )
    for key in required:
        if key not in image_spec:
            report.defect(f"manifest.image_spec is missing v1.2 field: {key}")

    requested_wh = as_wh(image_spec.get("requested_wh"))
    actual_wh = as_wh(image_spec.get("actual_wh"))
    reference_wh = as_wh(image_spec.get("intrinsics_reference_wh"))
    if requested_wh is None:
        if manifest.get("capture_profile") == SINGLE_SOURCE and image_spec.get("requested_wh") is None:
            pass
        elif capture_config.get("photo_stream_mode") is False:
            report.warn(
                "image_spec.requested_wh is null; the photo stream was never negotiated "
                "(fallback-only device)"
            )
        else:
            report.defect("image_spec.requested_wh is invalid")
    if actual_wh is None:
        report.defect("image_spec.actual_wh is invalid")
    if reference_wh is None:
        report.defect("image_spec.intrinsics_reference_wh is invalid")

    width = image_spec.get("width")
    height = image_spec.get("height")
    if actual_wh is not None and is_int(width) and is_int(height) and actual_wh != (width, height):
        report.defect("image_spec.actual_wh must equal image_spec.width/height")

    if frames:
        first = frames[0]
        first_wh = as_wh(first.get("image_wh"))
        if actual_wh is not None and first_wh is not None and actual_wh != first_wh:
            report.defect(
                f"image_spec.actual_wh {actual_wh} != first frame image_wh {first_wh}"
            )
        first_intrinsics = as_dict(first.get("intrinsics"))
        frame_reference = as_wh(first_intrinsics.get("reference_wh"))
        if reference_wh is not None and frame_reference is not None and reference_wh != frame_reference:
            report.defect(
                f"image_spec.intrinsics_reference_wh {reference_wh} != first frame "
                f"intrinsics.reference_wh {frame_reference}"
            )
        frame_rotation = first.get("image_rotation_deg")
        if frame_rotation in ROTATIONS and image_spec.get("image_rotation_deg") not in (
            None,
            frame_rotation,
        ):
            report.defect(
                "image_spec.image_rotation_deg disagrees with the first frame "
                f"({frame_rotation})"
            )
        pose = as_dict(first.get("pose"))
        if pose.get("frame") in ("sensor", "image") and image_spec.get("pose_frame") not in (
            None,
            pose.get("frame"),
        ):
            report.defect(
                f"image_spec.pose_frame={image_spec.get('pose_frame')!r} disagrees with "
                f"first frame pose.frame={pose.get('frame')!r}"
            )

    rotation = image_spec.get("image_rotation_deg")
    if not is_int(rotation) or rotation not in ROTATIONS:
        report.defect(f"image_spec.image_rotation_deg must be one of {list(ROTATIONS)}, got {rotation!r}")
    pose_frame = image_spec.get("pose_frame")
    if pose_frame not in ("sensor", "image"):
        report.defect(f"image_spec.pose_frame must be 'sensor' or 'image', got {pose_frame!r}")
    pose_rotation = image_spec.get("pose_rotation_deg")
    if not is_int(pose_rotation) or pose_rotation not in ROTATIONS:
        report.defect(
            f"image_spec.pose_rotation_deg must be one of {list(ROTATIONS)}, got {pose_rotation!r}"
        )
    elif pose_frame == "sensor" and pose_rotation != 0:
        report.defect("image_spec.pose_rotation_deg must be 0 when pose_frame is 'sensor'")
    elif pose_frame == "image" and pose_rotation == 0:
        report.defect("image_spec.pose_frame=image requires a nonzero pose_rotation_deg")

    orientation_source = image_spec.get("orientation_source")
    if not isinstance(orientation_source, str) or not orientation_source:
        report.defect("image_spec.orientation_source is missing or not a string")
    elif orientation_source == "grid_assumption" and actual_wh and reference_wh:
        # Match GridRotationHypothesis: equal aspect wins, including square grids.
        # A transposed grid does not independently establish the rotation sign.
        w, h = actual_wh
        rw, rh = reference_wh
        expected = 0 if w * rh == h * rw else 90 if w * rw == h * rh else None
        if expected is None or rotation != expected:
            report.defect(f"grid_assumption: image_rotation_deg={rotation} inconsistent with "
                          f"reference {reference_wh} and image {actual_wh} (expected {expected})")
    elif orientation_source not in ("config", "probe", "manual", "grid_assumption"):
        report.warn(
            f"image_spec.orientation_source={orientation_source!r} is not a documented "
            "value (config/probe/manual/grid_assumption)"
        )

    if capture_config:
        requested_config = as_wh(capture_config.get("requested_photo_wh"))
        actual_config = as_wh(capture_config.get("actual_photo_wh"))
        if requested_wh is not None and requested_config is not None and requested_wh != requested_config:
            report.defect("capture_config.requested_photo_wh != image_spec.requested_wh")
        if actual_wh is not None and actual_config is not None and actual_wh != actual_config:
            report.defect("capture_config.actual_photo_wh != image_spec.actual_wh")
        photo_stream_mode = capture_config.get("photo_stream_mode")
        source = image_spec.get("source")
        if isinstance(photo_stream_mode, bool):
            if photo_stream_mode != (source == "arengine_photo_capi"):
                report.defect(
                    "capture_config.photo_stream_mode contradicts image_spec.source "
                    f"(photo_stream_mode={photo_stream_mode}, source={source!r}); the "
                    "fallback path must set photo_stream_mode=false"
                )
        intrinsics_scaled = capture_config.get("intrinsics_scaled")
        if not isinstance(intrinsics_scaled, bool):
            report.defect("capture_config.intrinsics_scaled must be a boolean")
        if frames:
            first_scaled = as_dict(frames[0].get("intrinsics")).get("scaled")
            if isinstance(intrinsics_scaled, bool) and isinstance(first_scaled, bool):
                if intrinsics_scaled != first_scaled:
                    report.defect(
                        "capture_config.intrinsics_scaled disagrees with first frame "
                        "intrinsics.scaled"
                    )


def check_capability_probe(manifest: dict[str, Any], report: Report) -> None:
    probe = as_dict(manifest.get("capability_probe"))
    if not isinstance(manifest.get("capability_probe"), dict):
        report.defect("manifest.capability_probe is missing or not an object")
        return
    required = (
        "depth_supported",
        "depth_check_status",
        "depth_enabled",
        "photo_stream_supported",
        "photo_stream_ok",
        "photo_stream_mode_status",
        "photo_stream_size_status",
        "photo_stream_requested_wh",
        "photo_stream_actual_wh",
        "photo_stream_fallback_reason",
        "photo_stream_error",
        "photo_timeouts",
        "update_errors",
        "ar_engine_version",
        "min_os_version",
        "capability_check_min_os",
    )
    for key in required:
        if key not in probe:
            report.defect(f"capability_probe is missing v1.2 field: {key}")

    for key in ("depth_supported", "depth_enabled", "photo_stream_supported", "photo_stream_ok"):
        if not isinstance(probe.get(key), bool):
            report.defect(f"capability_probe.{key} must be a boolean")
    if probe.get("depth_enabled") is True and probe.get("depth_supported") is not True:
        report.defect("capability_probe.depth_enabled=true requires depth_supported=true")
    if probe.get("photo_stream_ok") is True and probe.get("photo_stream_supported") is not True:
        report.defect("capability_probe.photo_stream_ok=true requires photo_stream_supported=true")

    for key in ("photo_stream_mode_status", "photo_stream_size_status", "photo_stream_error"):
        if not is_int(probe.get(key)):
            report.defect(f"capability_probe.{key} must be an integer")
    for key in ("photo_timeouts", "update_errors", "depth_check_status"):
        value = probe.get(key)
        if not is_int(value):
            report.defect(f"capability_probe.{key} must be an integer")
    if is_int(probe.get("photo_timeouts")) and probe["photo_timeouts"] < 0:
        report.defect("capability_probe.photo_timeouts must be non-negative")
    if is_int(probe.get("update_errors")) and probe["update_errors"] < 0:
        report.defect("capability_probe.update_errors must be non-negative")

    requested_wh = as_wh(probe.get("photo_stream_requested_wh"))
    actual_wh = as_wh(probe.get("photo_stream_actual_wh"))
    image_spec = as_dict(manifest.get("image_spec"))
    if requested_wh is None:
        if manifest.get("capture_profile") == SINGLE_SOURCE and probe.get("photo_stream_requested_wh") is None:
            pass
        elif image_spec.get("source") == "arengine_camera_image_capi":
            report.warn(
                "capability_probe.photo_stream_requested_wh is null on the "
                "AcquireCameraImage fallback path"
            )
        else:
            report.defect("capability_probe.photo_stream_requested_wh is invalid")
    elif requested_wh != as_wh(image_spec.get("requested_wh")):
        report.defect("capability_probe.photo_stream_requested_wh != image_spec.requested_wh")
    baseline = (manifest.get("capture_profile") == SINGLE_SOURCE
                and image_spec.get("source") == "arengine_camera_image_capi"
                and probe.get("photo_stream_fallback_reason") == "camera_image_baseline")
    if baseline:
        if probe.get("photo_stream_actual_wh") is not None or probe.get("photo_stream_ok") is not False:
            report.error("camera_image_baseline must not claim a successful photo stream")
    elif actual_wh is None:
        report.defect("capability_probe.photo_stream_actual_wh is invalid")
    elif actual_wh != as_wh(image_spec.get("actual_wh")):
        report.defect("capability_probe.photo_stream_actual_wh != image_spec.actual_wh")

    hint = probe.get("photo_stream_fallback_reason")
    source = image_spec.get("source")
    if source == "arengine_photo_capi":
        if hint not in (None, "") and str(hint).lower() not in ("none", "ok", "success"):
            report.defect(
                "capability_probe.photo_stream_fallback_reason must be empty when "
                "image_spec.source is arengine_photo_capi"
            )
        if probe.get("photo_stream_ok") is False:
            report.warn(
                "photo_stream_ok=false while the bundle source is arengine_photo_capi; "
                "verify the fallback metadata"
            )
    else:
        if hint not in FALLBACK_REASONS or hint == "":
            report.defect(
                "capability_probe.photo_stream_fallback_reason must be one of "
                f"{[r for r in CONTRACT_FALLBACK_REASONS]}, got {hint!r}"
            )
        elif hint not in CONTRACT_FALLBACK_REASONS:
            report.warn(
                f"capability_probe.photo_stream_fallback_reason={hint!r} is an implementation "
                "extension not listed in the contract enum"
            )

    depth_spec = as_dict(manifest.get("depth_spec"))
    if isinstance(probe.get("depth_supported"), bool) and depth_spec.get("supported") is not probe.get(
        "depth_supported"
    ):
        report.defect("capability_probe.depth_supported != depth_spec.supported")
    if isinstance(probe.get("depth_enabled"), bool) and depth_spec.get("enabled") is not probe.get(
        "depth_enabled"
    ):
        report.defect("capability_probe.depth_enabled != depth_spec.enabled")

    stats = as_dict(manifest.get("capture_stats"))
    if is_int(probe.get("photo_timeouts")) and is_int(stats.get("photo_timeouts")):
        if probe["photo_timeouts"] != stats["photo_timeouts"]:
            report.defect(
                "capability_probe.photo_timeouts != capture_stats.photo_timeouts"
            )

    for key in ("ar_engine_version", "min_os_version", "capability_check_min_os"):
        value = probe.get(key)
        if not isinstance(value, str) or not value:
            report.defect(f"capability_probe.{key} is missing or not a string")


def check_depth_spec_v12(manifest: dict[str, Any], report: Report) -> None:
    depth_spec = as_dict(manifest.get("depth_spec"))
    if not isinstance(manifest.get("depth_spec"), dict):
        return
    required = (
        "supported",
        "enabled",
        "present",
        "width",
        "height",
        "unit",
        "min_valid_m",
        "max_valid_m",
        "confidence_encoding",
        "source",
        "attempts",
        "errors",
        "error_code",
    )
    for key in required:
        if key not in depth_spec:
            report.defect(f"depth_spec is missing v1.2 field: {key}")
    for key in ("supported", "enabled", "present"):
        if not isinstance(depth_spec.get(key), bool):
            report.defect(f"depth_spec.{key} must be a boolean")
    for key in ("attempts", "errors"):
        if not is_int(depth_spec.get(key)) or depth_spec.get(key, -1) < 0:
            report.defect(f"depth_spec.{key} must be a non-negative integer")
    error_code = depth_spec.get("error_code")
    if error_code is not None and not is_int(error_code):
        report.defect("depth_spec.error_code must be null or an integer")
    # Issue P1-1 diagnostics (optional on legacy bundles): the SDK return code
    # and the app-side reject reason are kept apart.
    if "sdk_status" in depth_spec and not is_int(depth_spec.get("sdk_status")):
        report.defect("depth_spec.sdk_status must be an integer")
    if "last_reject_reason" in depth_spec:
        reason = depth_spec.get("last_reject_reason")
        if not is_int(reason) or reason < 0:
            report.defect("depth_spec.last_reject_reason must be a non-negative integer")
        elif depth_spec.get("present") is False and is_int(error_code) and error_code != 0 and reason == 0:
            report.warn(
                "depth_spec.error_code is set but last_reject_reason=0; the rejection cause "
                "is not recorded"
            )

    present = depth_spec.get("present")
    if present is False:
        if error_code is not None:
            # Native acquisition can return negative application error codes
            # when the SDK supplied an empty or unreadable buffer.
            if error_code != 0 and depth_spec.get("errors") == 0:
                report.warn(
                    "depth_spec.error_code is set but depth_spec.errors=0; check the depth "
                    "error counters"
                )
        if depth_spec.get("width") != 0 or depth_spec.get("height") != 0:
            report.warn(
                "depth_spec.width/height are non-zero although present=false; the contract "
                "recommends 0 for a depth-less bundle"
            )
        if depth_spec.get("enabled") is True:
            report.warn("depth_spec.enabled=true but present=false; no depth frame was saved")
    elif present is True:
        if depth_spec.get("supported") is not True:
            report.defect("depth_spec.present=true requires depth_spec.supported=true")
        if depth_spec.get("enabled") is not True:
            report.defect("depth_spec.present=true requires depth_spec.enabled=true")
        if not is_int(depth_spec.get("width")) or depth_spec["width"] <= 0:
            report.defect("depth_spec.width must be positive when present=true")
        if not is_int(depth_spec.get("height")) or depth_spec["height"] <= 0:
            report.defect("depth_spec.height must be positive when present=true")
        if is_int(depth_spec.get("attempts")) and depth_spec["attempts"] <= 0:
            report.warn("depth_spec.present=true but attempts=0")

    point_cloud = as_dict(manifest.get("point_cloud"))
    if point_cloud.get("present") is True and present is not True:
        report.defect("point_cloud.present=true requires depth_spec.present=true")


def check_capture_config_v12(manifest: dict[str, Any], report: Report) -> None:
    config = as_dict(manifest.get("capture_config"))
    if not isinstance(manifest.get("capture_config"), dict):
        return
    required = (
        "preview_wh",
        "display_wh",
        "requested_photo_wh",
        "actual_photo_wh",
        "photo_stream_mode",
        "min_os_version",
        "intrinsics_scaled",
        "writer_queue_capacity",
        "imu_start_ns",
        "frame_start_ns",
        "clock_offset_ns",
        "clock_aligned",
    )
    for key in required:
        if key not in config:
            report.defect(f"capture_config is missing v1.2 field: {key}")

    preview = as_wh(config.get("preview_wh"))
    display = as_wh(config.get("display_wh"))
    if preview is None:
        report.defect("capture_config.preview_wh is invalid")
    if display is None:
        report.defect("capture_config.display_wh is invalid")
    if preview is not None and display is not None:
        if preview == display:
            report.defect(
                "capture_config.preview_wh equals display_wh; preview_wh must be the AR "
                "preview size (e.g. 1440x1080), not the screen size"
            )
        elif preview[0] < preview[1]:
            report.warn("capture_config.preview_wh is portrait; the AR preview is normally 4:3 landscape")
        if abs(preview[0] / preview[1] - 4.0 / 3.0) > 0.05:
            report.warn("capture_config.preview_wh is not close to 4:3")

    capacity = config.get("writer_queue_capacity")
    if not is_int(capacity) or not 1 <= capacity <= 32:
        report.defect("capture_config.writer_queue_capacity must be an integer in 1..32")
    if not isinstance(config.get("intrinsics_scaled"), bool):
        report.defect("capture_config.intrinsics_scaled must be a boolean")
    if not isinstance(config.get("photo_stream_mode"), bool):
        report.defect("capture_config.photo_stream_mode must be a boolean")
    if not isinstance(config.get("clock_aligned"), bool):
        report.defect("capture_config.clock_aligned must be a boolean")

    imu_start = config.get("imu_start_ns")
    frame_start = config.get("frame_start_ns")
    clock_offset = config.get("clock_offset_ns")
    for key, value in (
        ("imu_start_ns", imu_start),
        ("frame_start_ns", frame_start),
        ("clock_offset_ns", clock_offset),
    ):
        # The writer writes null for "not measured yet" (clock_aligned=false).
        if value is not None and (not is_int(value) or (key != "clock_offset_ns" and value <= 0)):
            report.defect(f"capture_config.{key} must be null or an integer timestamp/delta")
    if manifest.get("capture_profile") == SINGLE_SOURCE:
        if config.get("clock_aligned") is not False or clock_offset is not None:
            report.defect("single_source_v2 requires clock_aligned=false and clock_offset_ns=null")
    if config.get("clock_aligned") is True:
        if not is_int(imu_start) or imu_start <= 0:
            report.defect("clock_aligned=true requires capture_config.imu_start_ns > 0")
        if not is_int(frame_start) or frame_start <= 0:
            report.defect("clock_aligned=true requires capture_config.frame_start_ns > 0")
        if not is_int(clock_offset):
            report.defect("clock_aligned=true requires capture_config.clock_offset_ns")
        elif is_int(imu_start) and is_int(frame_start):
            expected = frame_start - imu_start
            if abs(clock_offset - expected) > 1_000_000:
                report.defect(
                    f"capture_config.clock_offset_ns={clock_offset} != "
                    f"frame_start_ns-imu_start_ns={expected} (tolerance 1 ms)"
                )
    elif clock_offset not in (None, 0):
        report.warn("capture_config.clock_offset_ns is set while clock_aligned=false")

    imu_spec = as_dict(manifest.get("imu_spec"))
    if imu_spec.get("present") is not True and config.get("clock_aligned") is True:
        report.defect("capture_config.clock_aligned=true requires imu_spec.present=true")
    if imu_spec.get("present") is True:
        imu_start_spec = imu_spec.get("start_ns")
        if is_int(imu_start_spec) and is_int(imu_start) and imu_start_spec != imu_start:
            report.defect("imu_spec.start_ns != capture_config.imu_start_ns")
        if isinstance(imu_spec.get("clock_aligned"), bool) and isinstance(
            config.get("clock_aligned"), bool
        ):
            if imu_spec["clock_aligned"] != config["clock_aligned"]:
                report.defect("imu_spec.clock_aligned != capture_config.clock_aligned")
    if config.get("min_os_version") in (None, ""):
        report.defect("capture_config.min_os_version is missing")
    # Issue P0-2 / P0-3 gates (optional on legacy bundles).
    if "imu_gate_rad_s" in config:
        gate = config.get("imu_gate_rad_s")
        if not is_num(gate) or not 0 <= gate <= 5:
            report.defect("capture_config.imu_gate_rad_s must be a number in 0..5")
    if "roi_sharpness_gate" in config and not isinstance(config.get("roi_sharpness_gate"), bool):
        report.defect("capture_config.roi_sharpness_gate must be a boolean")


def check_candidate_quality(stats: dict[str, Any], report: Report) -> None:
    """Candidate blur is measured before exposure, queue and file checks."""
    if "selection_skips" in stats:
        skips = as_dict(stats["selection_skips"])
        for key in ("motion", "distance", "elevation", "cell_full", "repeat_angle"):
            if not is_int(skips.get(key)) or skips[key] < 0:
                report.error(f"selection_skips.{key} must be a non-negative integer")
        if "imu_shake" in skips and (not is_int(skips["imu_shake"]) or skips["imu_shake"] < 0):
            report.error("selection_skips.imu_shake must be a non-negative integer")
        if "imu_rejects" in stats:
            imu_rejects = stats.get("imu_rejects")
            if not is_int(imu_rejects) or imu_rejects < 0:
                report.error("capture_stats.imu_rejects must be a non-negative integer")
            elif is_int(skips.get("imu_shake")) and imu_rejects != skips["imu_shake"]:
                report.error("capture_stats.imu_rejects must equal selection_skips.imu_shake")
    elif "imu_rejects" in stats and (not is_int(stats["imu_rejects"]) or stats["imu_rejects"] < 0):
        report.error("capture_stats.imu_rejects must be a non-negative integer")
    if "light_rejects" in stats and (not is_int(stats["light_rejects"]) or stats["light_rejects"] < 0):
        report.error("light_rejects must be a non-negative integer")
        return
    count_key = "quality_candidates"
    rate_key = "candidate_sharpness_pass_rate"
    if count_key not in stats and rate_key not in stats:
        return  # Legacy captures and fixtures without candidate telemetry.
    total, rate, rejected = stats.get(count_key), stats.get(rate_key), stats.get("blur_rejects")
    if not is_int(total) or total < 0 or rate_key not in stats:
        report.error("capture_stats requires quality_candidates and candidate_sharpness_pass_rate together")
        return
    if not is_int(rejected) or rejected < 0:
        report.error("capture_stats.blur_rejects must be a non-negative integer")
        return
    if total == 0:
        # A writer-only fixture can supply committed images without observations
        # of the capture gate. No candidate rate can be inferred in that case.
        if rate is not None:
            report.error("candidate_sharpness_pass_rate must be null without quality_candidates")
        if rejected:
            report.warn("no quality_candidates reported; blur_rejects cannot be cross-checked")
        return
    if rejected > total:
        report.error("blur_rejects exceeds quality_candidates")
        return
    passed = total - rejected
    if "light_rejects" in stats:
        enqueued, drops = stats.get("frames_enqueued"), stats.get("writer_queue_drops")
        if is_int(enqueued) and is_int(drops) and passed != stats["light_rejects"] + enqueued + drops:
            report.error("candidate count disagrees with blur, brightness, queue drops and admissions")
    # Writer serializes a float with six fractional digits.
    if not is_num(rate) or not 0 <= rate <= 1 or abs(rate - passed / total) > 0.0000006:
        report.error(f"candidate_sharpness_pass_rate must equal ({total} - {rejected}) / {total}")
    for key in ("frames", "frames_enqueued"):
        if is_int(stats.get(key)) and stats[key] > passed:
            report.error(f"capture_stats.{key} exceeds the {passed} candidates that passed sharpness")


def check_capture_stats_v12(
    manifest: dict[str, Any], context: dict[str, Any], report: Report
) -> None:
    stats = as_dict(manifest.get("capture_stats"))
    if not isinstance(manifest.get("capture_stats"), dict):
        return
    check_candidate_quality(stats, report)
    required_counts = (
        "frames",
        "photo_timeouts",
        "depth_attempts",
        "depth_errors",
        "depth_frames",
        "confidence_frames",
        "blur_rejects",
        "tracking_pauses",
        "relocalizations",
        "writer_queue_drops",
        "point_count",
        "point_samples_raw",
    )
    for key in required_counts:
        if key not in stats:
            report.defect(f"capture_stats is missing v1.2 field: {key}")
        elif not is_int(stats[key]) or stats[key] < 0:
            report.defect(f"capture_stats.{key} must be a non-negative integer")
    required_numbers = (
        "duration_ms",
        "capture_fps",
        "preview_fps_avg",
        "update_ms_p50",
        "update_ms_p95",
        "sharpness_pass_rate",
        "mean_luma_avg",
    )
    for key in required_numbers:
        if key not in stats:
            report.defect(f"capture_stats is missing v1.2 field: {key}")
        elif not is_num(stats[key]) or stats[key] < 0:
            report.defect(f"capture_stats.{key} must be a non-negative number")

    num_frames = manifest.get("num_frames")
    if is_int(stats.get("frames")) and is_int(num_frames) and stats["frames"] != num_frames:
        report.defect("capture_stats.frames != manifest.num_frames")
    if is_int(stats.get("duration_ms")) and is_int(manifest.get("duration_ms")):
        if abs(stats["duration_ms"] - manifest["duration_ms"]) > 1:
            report.defect("capture_stats.duration_ms != manifest.duration_ms")
    if is_num(stats.get("update_ms_p50")) and is_num(stats.get("update_ms_p95")):
        if stats["update_ms_p95"] < stats["update_ms_p50"]:
            report.defect("capture_stats.update_ms_p95 must be >= update_ms_p50")

    source = as_dict(manifest.get("image_spec")).get("source")
    latency_avg = stats.get("photo_latency_ms_avg")
    latency_max = stats.get("photo_latency_ms_max")
    for key in ("photo_latency_ms_avg", "photo_latency_ms_max"):
        value = stats.get(key)
        if value is not None and not is_num(value):
            report.defect(f"capture_stats.{key} must be null or numeric")
    if source == "arengine_photo_capi":
        for key, value in (
            ("photo_latency_ms_avg", latency_avg),
            ("photo_latency_ms_max", latency_max),
        ):
            if value is None:
                report.defect(f"capture_stats.{key} must be numeric for the photo path (not null)")
            elif is_num(value) and value < 0:
                report.defect(f"capture_stats.{key} must be non-negative")
        if is_num(latency_avg) and is_num(latency_max) and latency_max < latency_avg:
            report.defect("capture_stats.photo_latency_ms_max must be >= photo_latency_ms_avg")
    elif source == "mixed":
        # A mixed session started on the photo stream and fell back mid-capture,
        # so some frames do carry a real photo latency: numeric is allowed, and
        # when present the usual ordering / sign rules apply.
        for key, value in (
            ("photo_latency_ms_avg", latency_avg),
            ("photo_latency_ms_max", latency_max),
        ):
            if value is not None and (not is_num(value) or value < 0):
                report.defect(f"capture_stats.{key} must be null or non-negative for a mixed session")
        if is_num(latency_avg) and is_num(latency_max) and latency_max < latency_avg:
            report.defect("capture_stats.photo_latency_ms_max must be >= photo_latency_ms_avg")
    else:
        for key, value in (
            ("photo_latency_ms_avg", latency_avg),
            ("photo_latency_ms_max", latency_max),
        ):
            if value is not None:
                report.defect(
                    f"capture_stats.{key} must be null on the AcquireCameraImage fallback path"
                )

    rate = stats.get("sharpness_pass_rate")
    if is_num(rate) and not 0 <= rate <= 1:
        report.defect("capture_stats.sharpness_pass_rate must be within 0..1")
    luma = stats.get("mean_luma_avg")
    if is_num(luma) and not 0 <= luma <= 255:
        report.defect("capture_stats.mean_luma_avg must be within 0..255")

    if is_int(num_frames):
        for key in ("depth_frames", "confidence_frames"):
            if is_int(stats.get(key)) and stats[key] > num_frames:
                report.defect(f"capture_stats.{key} exceeds num_frames")
        if (
            is_int(stats.get("depth_frames"))
            and is_int(stats.get("confidence_frames"))
            and stats["confidence_frames"] > stats["depth_frames"]
        ):
            report.defect("capture_stats.confidence_frames must be <= depth_frames")
    if (
        is_int(stats.get("depth_attempts"))
        and is_int(stats.get("depth_errors"))
        and stats["depth_errors"] > stats["depth_attempts"]
    ):
        report.warn("capture_stats.depth_errors exceeds depth_attempts; check depth counters")

    if "depth_frames" in stats and is_int(stats["depth_frames"]):
        if stats["depth_frames"] != context.get("depth_frames"):
            report.defect(
                f"capture_stats.depth_frames={stats['depth_frames']} but frames.jsonl has "
                f"{context.get('depth_frames')} depth path(s)"
            )
    if "confidence_frames" in stats and is_int(stats["confidence_frames"]):
        if stats["confidence_frames"] != context.get("confidence_frames"):
            report.defect(
                f"capture_stats.confidence_frames={stats['confidence_frames']} but "
                f"frames.jsonl has {context.get('confidence_frames')} confidence path(s)"
            )


def required_sector_count(mode: Any, goal: dict[str, Any]) -> int | None:
    """Minimum covered sectors implied by the mode contract (None if free/unknown)."""
    sectors = goal.get("sector_count")
    if not is_int(sectors) or sectors <= 0:
        return None
    if mode == "room":
        # Contract: wall sectors >=80%.
        return int(math.ceil(sectors * 0.8))
    if mode in ("object", "portrait"):
        azimuth = goal.get("azimuth_deg")
        if not is_num(azimuth):
            return None
        return int(math.ceil(sectors * float(azimuth) / 360.0))
    return None


def check_quality_summary(manifest: dict[str, Any], report: Report) -> None:
    summary = as_dict(manifest.get("quality_summary"))
    if not isinstance(manifest.get("quality_summary"), dict):
        report.defect("manifest.quality_summary is missing or not an object")
        return
    for key in ("grade", "coverage", "sharpness_pass_rate", "mean_luma_avg", "frames_band_ok", "tracking_ok"):
        if key not in summary:
            report.defect(f"quality_summary is missing v1.2 field: {key}")
    grade = summary.get("grade")
    if grade not in GRADES:
        report.defect(f"quality_summary.grade must be one of {list(GRADES)}, got {grade!r}")
    rate = summary.get("sharpness_pass_rate")
    if not is_num(rate) or not 0 <= rate <= 1:
        report.defect("quality_summary.sharpness_pass_rate must be within 0..1")
    luma = summary.get("mean_luma_avg")
    if not is_num(luma) or not 0 <= luma <= 255:
        report.defect("quality_summary.mean_luma_avg must be within 0..255")
    for key in ("frames_band_ok", "tracking_ok"):
        if not isinstance(summary.get(key), bool):
            report.defect(f"quality_summary.{key} must be a boolean")

    coverage = as_dict(summary.get("coverage"))
    mode = manifest.get("capture_mode")
    required_sectors: int | None = None
    if not isinstance(summary.get("coverage"), dict):
        report.defect("quality_summary.coverage is missing or not an object")
        coverage = {}
    else:
        azimuth = coverage.get("azimuth_deg")
        if not is_num(azimuth) or not 0 <= azimuth <= 360:
            report.defect("quality_summary.coverage.azimuth_deg must be within 0..360")
        for key in ("sectors_hit", "sectors_total", "layers_hit", "layers_total"):
            value = coverage.get(key)
            if not is_int(value) or value < 0:
                report.defect(f"quality_summary.coverage.{key} must be a non-negative integer")
        sectors_hit = coverage.get("sectors_hit")
        sectors_total = coverage.get("sectors_total")
        layers_hit = coverage.get("layers_hit")
        layers_total = coverage.get("layers_total")
        if is_int(sectors_hit) and is_int(sectors_total) and sectors_hit > sectors_total:
            report.defect("quality_summary.coverage.sectors_hit > sectors_total")
        if is_int(layers_hit) and is_int(layers_total) and layers_hit > layers_total:
            report.defect("quality_summary.coverage.layers_hit > layers_total")
        if not isinstance(coverage.get("loop_closed"), bool):
            report.defect("quality_summary.coverage.loop_closed must be a boolean")

        mode = manifest.get("capture_mode")
        mode_config = as_dict(manifest.get("mode_config"))
        goal = as_dict(mode_config.get("coverage_goal"))
        goal_sectors = goal.get("sector_count")
        goal_layers = goal.get("elevation_layers")
        if is_int(goal_sectors) and is_int(sectors_total) and goal_sectors != sectors_total:
            report.defect(
                f"quality_summary.coverage.sectors_total={sectors_total} != "
                f"mode_config.coverage_goal.sector_count={goal_sectors}"
            )
        if is_int(goal_layers) and is_int(layers_total) and goal_layers != layers_total:
            report.defect(
                f"quality_summary.coverage.layers_total={layers_total} != "
                f"mode_config.coverage_goal.elevation_layers={goal_layers}"
            )
        if mode in ("object", "portrait", "free") and coverage.get("loop_closed") is True:
            report.defect(
                f"quality_summary.coverage.loop_closed=true is only valid for capture_mode=room "
                f"(got {mode})"
            )
        required_sectors = required_sector_count(mode, goal)
        if manifest.get("capture_profile") == SINGLE_SOURCE and mode in ("object", "portrait"):
            required_sectors = 12
        if (
            is_int(sectors_hit)
            and required_sectors is not None
            and sectors_hit < required_sectors
        ):
            report.warn(
                f"coverage sectors_hit={sectors_hit} is below the mode requirement "
                f"{required_sectors}"
            )

    top_loop = manifest.get("loop_closed")
    if "loop_closed" in manifest:
        if not isinstance(top_loop, bool):
            report.defect("manifest.loop_closed must be a boolean when present")
        elif isinstance(coverage.get("loop_closed"), bool) and top_loop != coverage["loop_closed"]:
            report.defect(
                "manifest.loop_closed disagrees with quality_summary.coverage.loop_closed"
            )
        elif manifest.get("capture_mode") in ("object", "portrait", "free") and top_loop:
            report.defect("manifest.loop_closed=true is only valid for capture_mode=room")

    if isinstance(grade, str) and grade in GRADES:
        pass_rate = float(rate) if is_num(rate) else 0.0
        tracking_ok = summary.get("tracking_ok") is True
        if grade == "A":
            if pass_rate < 0.9 - 1e-9:
                report.defect(
                    f"quality_summary.grade=A requires sharpness_pass_rate>=0.9, got {pass_rate}"
                )
            if not tracking_ok:
                report.defect("quality_summary.grade=A requires tracking_ok=true")
            if mode == "room" and coverage.get("loop_closed") is not True:
                report.defect("quality_summary.grade=A for room requires loop_closed=true")
            hit = coverage.get("sectors_hit")
            if is_int(hit) and required_sectors is not None and hit < required_sectors:
                report.defect(
                    f"quality_summary.grade=A requires at least {required_sectors} covered "
                    f"sectors, got {hit}"
                )
            if mode in ("object", "portrait") and is_int(coverage.get("layers_hit")) and is_int(
                coverage.get("layers_total")
            ):
                if coverage["layers_hit"] < coverage["layers_total"]:
                    report.defect(
                        "quality_summary.grade=A requires all elevation layers, got "
                        f"{coverage['layers_hit']}/{coverage['layers_total']}"
                    )
        elif grade == "B":
            if pass_rate < 0.8 - 1e-9:
                report.defect(
                    f"quality_summary.grade=B requires sharpness_pass_rate>=0.8, got {pass_rate}"
                )


# Mirrors coverage_policy.h. Rebuild all counts from the JSONL, never from
# candidate/queue totals or UI estimates. Legacy v1.2 did not store bitmasks.
MIN_FRAMES = {"object": 60, "portrait": 60, "room": 150, "free": 40}


def coverage_bin(mode: str, item: dict[str, Any], label: str, report: Report) -> tuple[int, int] | None:
    sector, layer = item.get("sector"), item.get("layer")
    az, el = item.get("azimuth_deg"), item.get("elevation_deg")
    if not all(k in item for k in ("sector", "layer", "distance_m")) or not (
        is_num(az) and 0 <= az <= 360 and is_num(el) and -90 <= el <= 90
        and is_num(item.get("distance_m")) and item["distance_m"] >= 0
    ):
        report.error(f"{label}: incomplete or invalid coverage coordinates")
        return None
    sectors = 8 if mode == "room" else 12
    if mode == "room":
        if layer is not None:
            report.error(f"{label}: room layer must be null")
        layer = 0
    else:
        if mode == "portrait":
            expected = int(el >= 10)
        elif mode == "object" and not 0 <= el <= 85:
            expected = None
        else:
            expected = int(el >= 22) + int(el >= 52)
        if expected != layer:
            report.error(f"{label}: layer disagrees with elevation_deg")
    if sector is None or layer is None:
        return None
    if not is_int(sector) or not 0 <= sector < sectors or not is_int(layer) or not 0 <= layer < 3:
        report.error(f"{label}: invalid coverage bin")
        return None
    if sector != min(sectors - 1, int(az * sectors / 360)):
        report.error(f"{label}: sector disagrees with azimuth_deg")
    return layer, sector


def check_raw_geometry(frame: dict[str, Any], image: dict[str, Any], label: str, report: Report) -> None:
    """Independently reproduce capture_geometry.h on the original SDK grid."""
    raw, fitted = as_dict(frame.get("intrinsics_raw")), frame["intrinsics"]
    wh = as_wh(raw.get("reference_wh"))
    if (not wh or raw.get("reference_wh") != fitted["reference_wh"]
            or fitted["reference_wh"] != image["intrinsics_reference_wh"]
            or raw.get("rotation_deg_applied") != 0 or raw.get("scaled") is not False
            or raw.get("camera_model") != "OPENCV" or raw.get("distortion_coeff_order") != DISTORTION_ORDER
            or not isinstance(raw.get("distortion_available"), bool)
            or fitted.get("distortion_available") is not raw.get("distortion_available")):
        report.error(f"{label}: invalid intrinsics_raw or inconsistent reference grid / distortion metadata")
        return
    check_intrinsics_geometry(raw, wh, f"{label}: intrinsics_raw", report, require_scaled=False)
    if not report.ok():
        return
    w, h = wh
    fx, fy, cx, cy = (raw[k] for k in ("fx", "fy", "cx", "cy"))
    k1, k2, k3, p1, p2 = raw["distortion_coeffs"]
    for _ in range(frame["image_rotation_deg"] // 90):
        fx, fy = fy, fx
        cx, cy = cy, w - 1 - cx
        w, h = h, w
        p1, p2 = -p2, p1
    width, height = frame["image_wh"]
    scale = width / w
    expected = (fx * scale, fy * scale, (cx + 0.5) * scale - 0.5, (cy + 0.5) * scale - 0.5)
    if width * h != height * w or any(
        not math.isclose(fitted[key], v, rel_tol=1e-6, abs_tol=1e-4)
        for key, v in zip(("fx", "fy", "cx", "cy"), expected)
    ):
        report.error(f"{label}: intrinsics cannot be reproduced from intrinsics_raw")
    if any(abs(a - b) > 2e-6 for a, b in zip(fitted["distortion_coeffs"], (k1, k2, k3, p1, p2))):
        report.error(f"{label}: distortion_coeffs disagree with reference-grid rotation")

    raw_pose = as_dict(frame.get("pose_raw_c2w_gl"))
    q, t = raw_pose.get("q_xyzw"), raw_pose.get("t_xyz")
    if not vector(q, 4) or not vector(t, 3) or abs(sum(v * v for v in q) - 1) > 1e-4:
        report.error(f"{label}: missing or invalid pose_raw_c2w_gl")
        return
    rotation = quat_to_matrix(q)
    for _ in range(image["pose_rotation_deg"] // 90):
        rotation = [[y, -x, z] for x, y, z in rotation]
    matrix = frame["pose_c2w_gl"]["matrix_4x4"]
    if any(abs(a - b) > 1e-4 for i, row in enumerate(rotation)
           for a, b in zip(row + [t[i]], matrix[i])):
        report.error(f"{label}: pose_raw_c2w_gl and applied pose rotation disagree")


def check_anchor_fit(
    anchors: dict[str, Any], mode: str, report: Report, label: str = "scene_anchors"
) -> None:
    """Verify the recorded aim-point estimator independently of the UI."""
    method, fit = anchors.get("method"), anchors.get("ray_fit")
    if method is None and fit is None:
        return  # Earlier captures did not identify the centre estimator.
    if method not in ("none", "manual_45cm", "portrait_assumption", "aim_rays"):
        report.error(f"{label}.method is not recognized")
        return
    if method != "none":
        if (mode != ("portrait" if method == "portrait_assumption" else "object")
                or anchors.get("estimated") is not True or not vector(anchors.get("object_anchor_world_xyz"), 3)):
            report.error(
                f"{label}: centre estimation requires an estimated anchor for the matching capture mode"
            )
    if method != "aim_rays":
        if fit is not None:
            report.error(f"{label}: only aim_rays may report ray_fit")
        return
    fit = as_dict(fit)
    count = fit.get("rays")
    if not is_int(count) or not 6 <= count <= 32:
        report.error(f"{label}.ray_fit.rays must be 6..32")
    for key, lower, upper in (("baseline_m", 0.085, 2.5), ("spread_deg", 7, 180), ("residual_m", 0, 0.010)):
        value = fit.get(key)
        if not is_num(value) or not lower <= value <= upper:
            report.error(f"{label}.ray_fit.{key} is outside the accepted range")


def check_aggregates(
    manifest: dict[str, Any], frames: list[dict[str, Any]], context: dict[str, Any], report: Report,
) -> None:
    summary, stats = manifest["quality_summary"], manifest["capture_stats"]
    coverage, mode = summary["coverage"], manifest["capture_mode"]
    image = manifest["image_spec"]
    n = len(frames)
    tracking_ok = stats["tracking_pauses"] == 0 and stats["relocalizations"] == 0
    if summary["tracking_ok"] != tracking_ok:
        report.error("quality_summary.tracking_ok disagrees with tracking_pauses/relocalizations")
    for key in ("sharpness_pass_rate", "mean_luma_avg"):
        if abs(summary[key] - stats[key]) > 0.0051:
            report.error(f"quality_summary.{key} disagrees with capture_stats")
    depth = manifest["depth_spec"]
    if (depth["attempts"] != stats["depth_attempts"] or depth["errors"] != stats["depth_errors"]
            or depth["errors"] > depth["attempts"]):
        report.error("inconsistent depth attempts/errors")
    if manifest["depth_spec"]["present"] != (context["depth_frames"] > 0):
        report.error("depth_spec.present disagrees with committed depth_frames")
    if image["source"] == "mixed" and len({f["photo_source"] for f in frames}) < 2:
        report.error("image_spec.source=mixed requires both frame sources")
    if manifest.get("capture_profile") != SINGLE_SOURCE:
        # Legacy coverage had separate sector/layer counters. It cannot prove
        # complete orbits, but impossible counters must not pass strict mode.
        if mode in ("object", "portrait"):
            for key in ("sector", "layer"):
                count = len({f["coverage"].get(key) for f in frames if f["coverage"].get(key) is not None})
                if coverage[key + "s_hit"] != count:
                    (report.error if report.strict else report.warn)(
                        f"quality_summary.coverage.{key}s_hit disagrees with committed frames"
                    )
        return

    if (not depth["supported"] and depth["error_code"] is not None) or (
        depth["attempts"] > 0 and depth["attempts"] == depth["errors"] and depth["error_code"] in (None, 0)
    ):
        report.error("depth_spec.error_code does not reflect depth acquisition outcome")
    if image["source"] not in PHOTO_SOURCES or image.get("calibration_verified") is not False:
        report.error("single_source_v2 requires one source and calibration_verified=false")
    if manifest["depth_spec"].get("alignment_verified") is not False or manifest["point_cloud"]["present"]:
        report.error("single_source_v2 requires alignment_verified=false and no unverified point cloud")
    if image.get("is_undistorted") is not False:
        report.error("single_source_v2 requires original distorted RGB images")
    check_anchor_fit(manifest["scene_anchors"], mode, report)
    if not isinstance(manifest["scene_anchors"].get("estimated"), bool):
        report.error("scene_anchors.estimated must be boolean")
    if manifest["status"] == "completed" and ("error" not in manifest or manifest["error"] is not None):
        report.error("completed capture must have no terminal error")
    if (manifest["capture_config"].get("imu_start_ns") != manifest["imu_spec"].get("start_ns")
            or manifest["imu_spec"].get("clock_aligned") is not False):
        report.error("IMU start_ns or clock_aligned inconsistent with capture_config")
    if manifest["capture_config"].get("frame_start_ns") != frames[0]["timestamp_ns"]:
        report.error("capture_config.frame_start_ns disagrees with first committed timestamp")
    if manifest["mode_config"].get("min_frames_for_report") != MIN_FRAMES[mode]:
        report.error("mode_config.min_frames_for_report does not match the capture mode")
    for key in ("invalid_frames", "frames_enqueued", "writer_discarded"):
        if not is_int(stats.get(key)) or stats[key] < 0:
            report.error(f"capture_stats.{key} must be a non-negative integer")
    if manifest["status"] == "completed" and (stats.get("frames_enqueued") != n or stats.get("writer_discarded") != 0):
        report.error("completed capture has uncommitted frames")
    if not report.ok():
        return

    masks = [0, 0, 0]
    for i, frame in enumerate(frames):
        label = f"frame {i}"
        if (not is_int(frame.get("raw_format")) or not 1 <= frame["raw_format"] <= 8
                or frame["raw_format"] != frames[0]["raw_format"]):
            report.error(f"{label}: invalid or changed raw_format")
        if frame["pose"].get("source") != "ARPose":
            report.error(f"{label}: single_source_v2 requires ARPose")
        if "rgb_timestamp_ns" not in frame:
            report.error(f"{label}: missing rgb_timestamp_ns")
        check_raw_geometry(frame, image, label, report)
        position = coverage_bin(mode, as_dict(frame.get("coverage")), label, report)
        if position is not None:
            layer, sector = position
            masks[layer] |= 1 << sector
        if not report.ok():
            return
    cells = sum(mask.bit_count() for mask in masks)
    sectors = (masks[0] | masks[1] | masks[2]).bit_count()
    layers = 0 if mode == "room" else sum(bool(m) for m in masks)
    recorded = coverage.get("layer_masks")
    if (recorded != masks or not all(is_int(v) for v in recorded)
            or not is_int(coverage.get("cells_hit")) or coverage["cells_hit"] != cells
            or coverage["sectors_hit"] != sectors or coverage["layers_hit"] != layers
            or coverage["sectors_total"] != (8 if mode == "room" else 12)
            or abs(coverage["azimuth_deg"] - 360 * sectors / coverage["sectors_total"]) > 0.01):
        report.error(f"quality_summary.coverage disagrees with committed bins (masks={masks}, cells={cells})")

    rate = sum(not f["quality"]["blur"] for f in frames) / n
    mean = sum(f["quality"]["mean_luma"] for f in frames) / n
    fps = (n - 1) * 1e9 / (frames[-1]["timestamp_ns"] - frames[0]["timestamp_ns"]) if n > 1 else 0
    for key, expected in (("sharpness_pass_rate", rate), ("mean_luma_avg", mean), ("capture_fps", fps)):
        if abs(expected - stats[key]) > 0.01:
            report.error(f"capture_stats.{key} disagrees with committed frames")
    band = MIN_FRAMES[mode] <= n <= MODE_SPECS[mode]["max_frames"]
    ready = band and (
        mode == "free" or (mode == "room" and sectors >= 7 and coverage["loop_closed"])
        or (mode == "object" and cells == 36) or (mode == "portrait" and cells == 24)
    )
    if summary["frames_band_ok"] != band or summary.get("coverage_ready") is not ready:
        report.error("quality_summary frames_band_ok or coverage_ready disagrees with committed frames")
    grade = "C"
    if manifest["status"] == "completed" and ready and tracking_ok and rate >= 0.8:
        grade = "A" if rate >= 0.9 else "B"
    if summary["grade"] != grade:
        report.error(f"quality_summary.grade disagrees with committed observations (expected {grade})")


def visible_orbit_anchor(frame: dict[str, Any], anchor: list[float]) -> bool:
    """Require a consistent orbit and a nominally visible anchor, before lens refinement."""
    pose, c = frame["pose_c2w_gl"], frame["coverage"]
    d = [a - b for a, b in zip(pose["t_xyz"], anchor)]
    az, el = math.radians(c["azimuth_deg"]), math.radians(c["elevation_deg"])
    direction = (math.cos(el) * math.sin(az), math.sin(el), math.cos(el) * math.cos(az))
    # The manifest may round each anchor component to 0.01 m.
    if math.dist(d, [c["distance_m"] * axis for axis in direction]) > 0.01:
        return False
    r = pose["matrix_4x4"]
    x, y, z = (sum(r[i][j] * d[i] for i in range(3)) for j in range(3))
    if z <= 0:
        return False
    # d is camera minus anchor, GL y is up and -z is forward.
    k = frame["intrinsics"]
    u = k["cx"] - k["fx"] * x / z
    v = k["cy"] + k["fy"] * y / z
    return 0 <= u < frame["image_wh"][0] and 0 <= v < frame["image_wh"][1]


def check_capture_quality(
    manifest: dict[str, Any], frames: list[dict[str, Any]], context: dict[str, Any], report: Report,
) -> None:
    """Check capture completeness, usable unique views and framing."""
    if manifest.get("capture_profile") != SINGLE_SOURCE:
        report.error("capture quality requires single_source_v2 raw camera observations")
        return
    mode, image = manifest["capture_mode"], manifest["image_spec"]
    summary = manifest["quality_summary"]
    w, h = image["actual_wh"]
    if max(w, h) < 1440 or min(w, h) < 1080 or image["jpeg_quality"] < 95:
        report.error("capture quality requires at least 1440x1080 RGB and JPEG quality >=95")
    if summary["grade"] not in ("A", "B") or not summary["coverage_ready"] or not summary["tracking_ok"]:
        report.error("capture quality requires grade A/B, complete coverage and continuous tracking")
    stats = manifest["capture_stats"]
    if stats.get("quality_candidates"):
        report.notes.append(
            f"candidates={stats['quality_candidates']} blur_rejects={stats['blur_rejects']} "
            f"candidate_sharpness={stats['candidate_sharpness_pass_rate']:.2%} "
            f"committed={len(frames)} committed_sharpness={stats['sharpness_pass_rate']:.2%}"
        )
    if "selection_skips" in stats:
        report.notes.append("selection skips before image checks " + str(stats["selection_skips"]))
    if image.get("orientation_source") == "grid_assumption":
        report.notes.append("image rotation inferred from reference dimensions; verify orientation on the device")
    if manifest["camera_controls"]["focus_mode"] != "AUTO":
        report.warn("focus is fixed or unknown: inspect near-field sharpness on the subject")
    if any(not f["intrinsics"]["distortion_available"] for f in frames):
        report.warn("measured distortion unavailable for one or more images")
    if any(f["rgb_timestamp_ns"] is None for f in frames):
        report.warn("RGB timestamp unavailable: independently verify exposure-to-pose timing")
    anchors = manifest["scene_anchors"]
    if anchors["estimated"]:
        report.warn("estimated anchor: independently verify foreground centring and orbit coverage")
    if anchors.get("method") == "aim_rays":
        fit = anchors["ray_fit"]
        report.notes.append(f"centre from {fit['rays']} poses, lateral span {fit['baseline_m'] * 100:.1f} cm, "
                            f"angular spread {fit['spread_deg']:.1f} deg, "
                            f"ray residual {fit['residual_m'] * 1000:.1f} mm (not absolute accuracy)")

    # Exact duplicate RGB files, clipped/dark observations and out-of-band
    # positions must not fill holes in an otherwise incomplete orbit.
    anchor = manifest["scene_anchors"].get("object_anchor_world_xyz")
    if mode in ("object", "portrait") and not vector(anchor, 3):
        report.error("valid object_anchor_world_xyz required for orbit screening")
        return
    valid = []
    unseen_anchor = 0
    seen: set[str] = set()
    lower, upper = manifest["mode_config"]["distance_band_m"]
    for digest, frame in zip(context["image_hashes"], frames):
        if digest in seen or frame["quality"]["low_light"]:
            continue
        if mode in ("object", "portrait"):
            if not lower <= frame["coverage"]["distance_m"] <= upper:
                continue
            if not visible_orbit_anchor(frame, anchor):
                unseen_anchor += 1
                continue
        valid.append(frame)
        seen.add(digest)
    report.notes.append(f"usable_unique_views={len(valid)}/{len(frames)} "
                        f"coverage_cells={summary['coverage']['cells_hit']} grade={summary['grade']}")
    if unseen_anchor:
        report.warn(f"excluded {unseen_anchor} frames with inconsistent or out-of-view orbit anchors")
    if len(valid) < MIN_FRAMES[mode]:
        report.error(f"only {len(valid)} usable unique frames, require {MIN_FRAMES[mode]} for {mode}")
    if valid:
        origin = valid[0]["pose_c2w_gl"]["t_xyz"]
        baseline = max(math.dist(origin, f["pose_c2w_gl"]["t_xyz"]) for f in valid)
        if baseline < manifest["mode_config"]["keyframe_translation_m"]:
            report.error("insufficient camera translation: move around the subject instead of turning in place")
    if mode in ("object", "portrait"):
        for layer in range(3 if mode == "object" else 2):
            ring = [f["coverage"] for f in valid if f["coverage"]["layer"] == layer]
            missing = sorted(set(range(12)) - {c["sector"] for c in ring})
            if missing:
                report.error(f"layer {layer} missing usable sectors: {missing}")
            azimuths = sorted(c["azimuth_deg"] for c in ring)
            if azimuths:
                gaps = [b - a for a, b in zip(azimuths, azimuths[1:] + [azimuths[0] + 360])]
                if max(gaps) > 45:
                    report.error(f"layer {layer} largest azimuth gap {max(gaps):.2f} exceeds 45 degrees")
    elif mode == "room":
        if len({f["coverage"]["sector"] for f in valid if f["coverage"]["sector"] is not None}) < 7:
            report.error("room requires at least 7 usable sectors")
        home = manifest["scene_anchors"].get("home_pose_world_xyz")
        if vector(home, 3):
            distances = [
                math.hypot(f["pose_c2w_gl"]["t_xyz"][0] - home[0], f["pose_c2w_gl"]["t_xyz"][2] - home[2])
                for f in valid
            ]
            far = next((i for i, d in enumerate(distances) if d >= 1.49), None)
            if far is None or not any(d <= 0.61 for d in distances[far + 1:]):
                report.error("room poses do not support the reported return to the start")
        else:
            report.error("room capture requires home_pose_world_xyz")
        report.warn("room positions alone do not verify wall visibility or visual loop closure")
    else:
        report.warn("free mode has no object orbit target: review coverage manually")


def check_point_cloud_v12(manifest: dict[str, Any], report: Report) -> None:
    point_cloud = as_dict(manifest.get("point_cloud"))
    if not isinstance(manifest.get("point_cloud"), dict):
        return
    required = (
        "present",
        "path",
        "num_points",
        "source",
        "subsample",
        "min_depth_m",
        "max_depth_m",
        "voxel_size_m",
        "deduplicated",
        "samples_raw",
    )
    for key in required:
        if key not in point_cloud:
            report.defect(f"point_cloud is missing v1.2 field: {key}")
    present = point_cloud.get("present")
    if not isinstance(present, bool):
        report.defect("point_cloud.present must be a boolean")
        return
    stats = as_dict(manifest.get("capture_stats"))
    if present:
        if not isinstance(point_cloud.get("path"), str) or not point_cloud["path"]:
            report.defect("point_cloud.path must be a non-empty string when present=true")
        num_points = point_cloud.get("num_points")
        samples_raw = point_cloud.get("samples_raw")
        if not is_int(num_points) or num_points <= 0:
            report.defect("point_cloud.num_points must be a positive integer when present=true")
        if not is_int(samples_raw) or samples_raw < 0:
            report.defect("point_cloud.samples_raw must be a non-negative integer")
        elif is_int(num_points) and samples_raw < num_points:
            report.defect("point_cloud.samples_raw must be >= point_cloud.num_points")
        if point_cloud.get("source") != "depth_backprojection":
            report.warn("point_cloud.source is not depth_backprojection")
        if is_int(num_points) and is_int(stats.get("point_count")) and stats["point_count"] != num_points:
            report.defect("capture_stats.point_count != point_cloud.num_points")
        if is_int(samples_raw) and is_int(stats.get("point_samples_raw")):
            if stats["point_samples_raw"] != samples_raw:
                report.defect("capture_stats.point_samples_raw != point_cloud.samples_raw")
    else:
        if point_cloud.get("path") is not None:
            report.defect("point_cloud.path must be null when present=false")
        if point_cloud.get("num_points") not in (0, None):
            report.defect("point_cloud.num_points must be 0 when present=false")
        samples_raw = point_cloud.get("samples_raw")
        if samples_raw is not None and (not is_int(samples_raw) or samples_raw < 0):
            report.defect("point_cloud.samples_raw must be a non-negative integer")
        if is_int(stats.get("point_count")) and stats["point_count"] != 0:
            report.defect("capture_stats.point_count must be 0 when point_cloud.present=false")
        if (
            is_int(samples_raw)
            and is_int(stats.get("point_samples_raw"))
            and stats["point_samples_raw"] != samples_raw
        ):
            report.defect("capture_stats.point_samples_raw != point_cloud.samples_raw")
    subsample = point_cloud.get("subsample")
    if manifest.get("capture_profile") == SINGLE_SOURCE and not present:
        if point_cloud.get("source") != "disabled_unverified_alignment" or subsample is not None:
            report.error("unverified alignment must disable point sampling")
    elif not is_int(subsample) or subsample < 1:
        report.defect("point_cloud.subsample must be an integer >= 1")


def check_imu_spec_v12(manifest: dict[str, Any], report: Report) -> None:
    imu_spec = as_dict(manifest.get("imu_spec"))
    if not isinstance(manifest.get("imu_spec"), dict):
        return
    required = ("present", "path", "format", "clock", "target_rate_hz", "start_ns", "clock_aligned")
    for key in required:
        if key not in imu_spec:
            report.defect(f"imu_spec is missing v1.2 field: {key}")
    present = imu_spec.get("present")
    if not isinstance(present, bool):
        report.defect("imu_spec.present must be a boolean")
        return
    if present:
        if imu_spec.get("path") != "imu.csv":
            report.defect("imu_spec.path must be 'imu.csv'")
        if imu_spec.get("format") != "timestamp_ns,sensor,x,y,z":
            report.defect("imu_spec.format must be timestamp_ns,sensor,x,y,z")
        if imu_spec.get("clock") != "sensor_ns":
            report.defect("imu_spec.clock must be 'sensor_ns'")
        rate = imu_spec.get("target_rate_hz")
        if not is_num(rate) or rate <= 0:
            report.defect("imu_spec.target_rate_hz must be positive")
        start_ns = imu_spec.get("start_ns")
        if start_ns is not None and (not is_int(start_ns) or start_ns < 0):
            report.defect("imu_spec.start_ns must be null or a non-negative integer")
        if imu_spec.get("clock_aligned") is True and (not is_int(start_ns) or start_ns <= 0):
            report.defect("imu_spec.clock_aligned=true requires imu_spec.start_ns > 0")
        if start_ns is None and imu_spec.get("clock_aligned") is not True:
            report.warn("imu_spec.start_ns is null; IMU/ARFrame clock alignment was not recorded")
        if not isinstance(imu_spec.get("clock_aligned"), bool):
            report.defect("imu_spec.clock_aligned must be a boolean")
    else:
        if imu_spec.get("clock_aligned") is True:
            report.defect("imu_spec.clock_aligned must be false when imu_spec.present=false")

    scene_anchors = as_dict(manifest.get("scene_anchors"))
    mode = manifest.get("capture_mode")
    if mode in ("object", "portrait"):
        anchor = scene_anchors.get("object_anchor_world_xyz")
        if not (isinstance(anchor, list) and len(anchor) == 3 and all(is_num(v) for v in anchor)):
            report.warn(
                f"scene_anchors.object_anchor_world_xyz is missing for capture_mode={mode}; "
                "object/portrait coverage cannot be reproduced downstream"
            )
    elif mode == "room":
        home = scene_anchors.get("home_pose_world_xyz")
        if home is not None and not (isinstance(home, list) and len(home) == 3):
            report.warn("scene_anchors.home_pose_world_xyz must be null or [x,y,z]")


def check_manifest_v12(
    manifest: dict[str, Any], frames: list[dict[str, Any]], context: dict[str, Any], report: Report
) -> None:
    for key in ("capture_mode", "mode_config", "capability_probe", "quality_summary"):
        if key not in manifest:
            report.defect(f"manifest.json is missing v1.2 field: {key}")
    for key in ("capture_stats", "point_cloud", "imu_spec", "scene_anchors", "device"):
        if not as_dict(manifest.get(key)):
            report.defect(f"manifest.json is missing a nonempty object: {key}")

    check_mode_config(manifest, report)
    check_image_spec_v12(manifest, frames, report)
    check_capability_probe(manifest, report)
    check_depth_spec_v12(manifest, report)
    check_capture_config_v12(manifest, report)
    check_capture_stats_v12(manifest, context, report)
    check_quality_summary(manifest, report)
    check_point_cloud_v12(manifest, report)
    check_imu_spec_v12(manifest, report)

    capture_stats = as_dict(manifest.get("capture_stats"))
    num_frames = manifest.get("num_frames")
    mode_config = as_dict(manifest.get("mode_config"))
    maximum = mode_config.get("max_frames")
    if report.schema != "v1.3" and is_int(num_frames) and is_int(maximum) and num_frames > maximum:
        report.defect(
            f"num_frames={num_frames} exceeds mode_config.max_frames={maximum}"
        )
    stats_frames = capture_stats.get("frames")
    if is_int(stats_frames) and is_int(num_frames) and stats_frames != num_frames:
        report.defect("capture_stats.frames does not match num_frames")


# ---------------------------------------------------------------------------
# v1.2 per-frame checks
# ---------------------------------------------------------------------------


def check_intrinsics_geometry(
    intrinsics: dict[str, Any],
    image_wh: tuple[int, int] | None,
    label: str,
    report: Report,
    require_scaled: bool = True,
    allow_non_uniform: bool = False,
) -> None:
    fx = intrinsics.get("fx")
    fy = intrinsics.get("fy")
    cx = intrinsics.get("cx")
    cy = intrinsics.get("cy")
    for name, value in (("fx", fx), ("fy", fy), ("cx", cx), ("cy", cy)):
        if not is_num(value) or value < 0 or (name in ("fx", "fy") and value == 0):
            report.defect(f"{label}.{name} invalid: require positive focal length and in-bounds principal point")
    coeffs = intrinsics.get("distortion_coeffs")
    if not isinstance(coeffs, list) or len(coeffs) != 5 or not all(is_num(v) for v in coeffs):
        report.defect(f"{label}.distortion_coeffs must be 5 numbers (k1,k2,k3,p1,p2)")
    order = intrinsics.get("distortion_coeff_order")
    if order is not None and order != DISTORTION_ORDER:
        report.defect(f"{label}.distortion_coeff_order must be k1,k2,k3,p1,p2")

    reference_wh = as_wh(intrinsics.get("reference_wh"))
    rotation = intrinsics.get("rotation_deg_applied")
    scaled = intrinsics.get("scaled")
    if reference_wh is None:
        report.defect(f"{label}.reference_wh is missing or invalid")
    if not is_int(rotation) or rotation not in ROTATIONS:
        report.defect(
            f"{label}.rotation_deg_applied must be one of {list(ROTATIONS)}, got {rotation!r}"
        )
    if not isinstance(scaled, bool):
        report.defect(f"{label}.scaled must be a boolean")
    elif require_scaled and scaled is not True:
        report.defect(
            f"{label}.scaled=false: intrinsics are still in the AR Engine reference frame and "
            "do not describe the encoded image"
        )

    if reference_wh is not None and rotation in ROTATIONS and image_wh is not None:
        rotated = (reference_wh[1], reference_wh[0]) if rotation in (90, 270) else reference_wh
        scale_x = image_wh[0] / float(rotated[0])
        scale_y = image_wh[1] / float(rotated[1])
        worst = max(abs(scale_x - scale_y) / max(scale_x, scale_y), 0.0)
        if worst > 0.02 and not allow_non_uniform:
            report.defect(
                f"{label}: reference_wh={list(reference_wh)} with rotation={rotation} cannot "
                f"derive image_wh={list(image_wh)} (scale_x={scale_x:.4f}, "
                f"scale_y={scale_y:.4f}, aspect error {worst * 100:.2f}% > 2%)"
            )
        if is_num(cx) and is_num(cy):
            if not (0 <= cx < image_wh[0]) or not (0 <= cy < image_wh[1]):
                report.defect(
                    f"{label}: principal point ({cx:.2f},{cy:.2f}) is outside image_wh "
                    f"{list(image_wh)}"
                )
            else:
                principal_point_warnings(label, float(cx), float(cy), image_wh, report)


def check_frame_v12(
    frame: dict[str, Any],
    index: int,
    manifest: dict[str, Any],
    report: Report,
    context: dict[str, Any],
    phase: str | None = None,
    detail_reference: float | None = None,
) -> None:
    if not isinstance(frame, dict):
        return
    for key in V11_KNOWN_DEFECT_FIELDS:
        if key not in frame:
            report.defect(f"frame {index}: missing v1.2 field {key}")
    for key in ("intrinsics", "pose", "tracking", "quality", "motion_quality"):
        if not as_dict(frame.get(key)):
            report.defect(f"frame {index}: {key} must be a non-empty object")
    for key in ("depth_path", "confidence_path", "depth_timestamp_ns", "depth_wh", "depth_intrinsics"):
        if key not in frame:
            report.defect(f"frame {index}: missing v1.2 field {key}")

    image_spec = as_dict(manifest.get("image_spec"))
    mode = manifest.get("capture_mode")
    mode_config = as_dict(manifest.get("mode_config"))
    detail_phase = phase == "detail"
    overall_v13 = phase == "overall" and report.schema == "v1.3"
    if detail_phase:
        # Boundary thresholds come from the frozen detail table, never from the
        # manifest's self-declared phase config.
        mode_config = DETAIL_MODE_CONFIG
    elif overall_v13:
        # v1.3 overall frames are gated by the frozen overall table too; the
        # manifest's top-level mode_config is only self-reported metadata.
        mode_config = OVERALL_PHASE_MODE_CONFIG
    basis_goal = as_dict(mode_config.get("coverage_goal"))
    image_wh = as_wh(frame.get("image_wh"))

    # ---- intrinsics / rotation ----
    intrinsics = as_dict(frame.get("intrinsics"))
    rotation = frame.get("image_rotation_deg")
    if not is_int(rotation) or rotation not in ROTATIONS:
        report.defect(
            f"frame {index}: image_rotation_deg must be one of {list(ROTATIONS)}, got {rotation!r}"
        )
    elif rotation != image_spec.get("image_rotation_deg"):
        report.defect(
            f"frame {index}: image_rotation_deg={rotation} disagrees with "
            f"image_spec.image_rotation_deg={image_spec.get('image_rotation_deg')}"
        )
    if isinstance(intrinsics, dict) and intrinsics:
        check_intrinsics_geometry(intrinsics, image_wh, f"frame {index}: intrinsics", report)
        if intrinsics.get("camera_model") != "OPENCV":
            report.defect(f"frame {index}: intrinsics.camera_model must be 'OPENCV'")
        applied = intrinsics.get("rotation_deg_applied")
        if applied in ROTATIONS and rotation in ROTATIONS and applied != rotation:
            report.defect(
                f"frame {index}: intrinsics.rotation_deg_applied={applied} disagrees with "
                f"image_rotation_deg={rotation}"
            )
        if intrinsics.get("distortion_coeff_order") != DISTORTION_ORDER:
            report.defect(
                f"frame {index}: intrinsics.distortion_coeff_order must be k1,k2,k3,p1,p2"
            )

    # ---- pose frame / rotation semantics ----
    pose = as_dict(frame.get("pose"))
    if pose:
        pose_source = pose.get("source")
        if pose_source != "ARPose":
            report.warn(f"frame {index}: pose.source is {pose_source!r}, expected 'ARPose'")
        pose_frame = pose.get("frame")
        if pose_frame not in ("sensor", "image"):
            report.defect(f"frame {index}: pose.frame must be 'sensor' or 'image'")
        applied = pose.get("image_rotation_applied_deg")
        if not is_int(applied) or applied not in ROTATIONS:
            report.defect(
                f"frame {index}: pose.image_rotation_applied_deg must be one of "
                f"{list(ROTATIONS)}, got {applied!r}"
            )
        if pose_frame == "sensor" and applied not in (0, None):
            report.defect(
                f"frame {index}: pose.frame='sensor' requires "
                "pose.image_rotation_applied_deg=0"
            )
        if pose_frame in ("sensor", "image") and pose_frame != image_spec.get("pose_frame"):
            report.defect(
                f"frame {index}: pose.frame={pose_frame!r} disagrees with "
                f"image_spec.pose_frame={image_spec.get('pose_frame')!r}"
            )
        if applied in ROTATIONS and applied != image_spec.get("pose_rotation_deg"):
            report.defect(
                f"frame {index}: pose.image_rotation_applied_deg={applied} differs from "
                "image_spec.pose_rotation_deg"
            )

    # ---- photo timestamps / source ----
    source = frame.get("photo_source")
    manifest_source = image_spec.get("source")
    if source not in PHOTO_SOURCES:
        report.defect(
            f"frame {index}: photo_source must be arengine_photo_capi or "
            f"arengine_camera_image_capi, got {source!r}"
        )
    elif manifest_source == "mixed":
        # Mixed sessions legitimately contain both photo and camera-image frames;
        # image_spec.source=="mixed" is the honest session-level summary.
        pass
    elif source != manifest_source:
        report.defect(
            f"frame {index}: photo_source={source!r} disagrees with "
            f"image_spec.source={manifest_source!r}"
        )

    request_ns = frame.get("photo_request_ns")
    callback_ns = frame.get("photo_callback_ns")
    latency_ns = frame.get("photo_latency_ns")
    if source == "arengine_photo_capi":
        if not is_int(request_ns) or request_ns <= 0:
            report.defect(f"frame {index}: photo_request_ns must be a positive integer on the photo path")
        if not is_int(callback_ns) or callback_ns <= 0:
            report.defect(f"frame {index}: photo_callback_ns must be a positive integer on the photo path")
        if is_int(request_ns) and is_int(callback_ns) and request_ns > callback_ns:
            report.defect(
                f"frame {index}: photo_request_ns={request_ns} > photo_callback_ns={callback_ns}"
            )
        if not is_int(latency_ns) or latency_ns < 0:
            report.defect(f"frame {index}: photo_latency_ns must be an integer on the photo path")
        elif is_int(request_ns) and is_int(callback_ns):
            expected = callback_ns - request_ns
            if abs(latency_ns - expected) > 1_000_000:
                report.defect(
                    f"frame {index}: photo_latency_ns={latency_ns} != "
                    f"callback-request={expected} (tolerance 1 ms)"
                )
    elif source == "arengine_camera_image_capi":
        if request_ns not in (0, None):
            report.defect(
                f"frame {index}: fallback frame must write photo_request_ns=0, got {request_ns!r}"
            )
        if callback_ns is not None:
            report.defect(
                f"frame {index}: fallback frame must write photo_callback_ns=null, got {callback_ns!r}"
            )
        if latency_ns is not None:
            report.defect(
                f"frame {index}: fallback frame must write photo_latency_ns=null, got {latency_ns!r}"
            )

    # ---- tracking ----
    tracking = as_dict(frame.get("tracking"))
    if tracking:
        state = tracking.get("state")
        reason = tracking.get("reason")
        if state not in TRACKING_STATES:
            report.defect(f"frame {index}: tracking.state={state!r} is not a known enum value")
        elif state != "TRACKING":
            report.defect(
                f"frame {index}: tracking.state={state}; PAUSED/STOPPED frames must not be enqueued"
            )
        if reason not in TRACKING_REASONS:
            report.defect(f"frame {index}: tracking.reason={reason!r} is not a known enum value")
        elif state == "TRACKING" and reason != "NONE":
            report.warn(
                f"frame {index}: tracking.reason={reason} while state=TRACKING; reason is only "
                "meaningful for PAUSED/STOPPED"
            )

    # ---- quality ----
    quality = as_dict(frame.get("quality"))
    if quality:
        sharpness = quality.get("sharpness")
        mean_luma = quality.get("mean_luma")
        if not is_num(sharpness) or sharpness < 0:
            report.defect(f"frame {index}: quality.sharpness must be a non-negative number")
        if not is_num(mean_luma) or not 0 <= mean_luma <= 255:
            report.defect(f"frame {index}: quality.mean_luma must be within 0..255")
        blur = quality.get("blur")
        low_light = quality.get("low_light")
        if not isinstance(blur, bool):
            report.defect(f"frame {index}: quality.blur must be a boolean")
        if not isinstance(low_light, bool):
            report.defect(f"frame {index}: quality.low_light must be a boolean")
        if blur is True:
            report.defect(
                f"frame {index}: quality.blur=true; blurred frames must be rejected before enqueue"
            )
        threshold = mode_config.get("sharpness_threshold")
        if is_num(threshold) and is_num(sharpness) and sharpness + 1e-5 < float(threshold):
            report.defect(
                f"frame {index}: quality.sharpness={sharpness} < sharpness_threshold={threshold} "
                "but blur=false; the frame should have been rejected"
            )
        luma_band = mode_config.get("luma_band")
        if (
            isinstance(luma_band, list)
            and len(luma_band) == 2
            and all(is_num(v) for v in luma_band)
            and is_num(mean_luma)
        ):
            inside = float(luma_band[0]) <= mean_luma <= float(luma_band[1])
            if not inside and low_light is not True:
                report.defect(
                    f"frame {index}: mean_luma={mean_luma} is outside luma_band={luma_band} "
                    "but low_light=false"
                )
            if inside and low_light is True:
                report.defect(
                    f"frame {index}: mean_luma={mean_luma} is inside luma_band={luma_band} "
                    "but low_light=true"
                )
        if "imu_angular_speed_rad_s" not in quality:
            report.warn(f"frame {index}: quality.imu_angular_speed_rad_s is missing")
        else:
            speed = quality.get("imu_angular_speed_rad_s")
            if speed is not None and (not is_num(speed) or speed < 0):
                report.defect(
                    f"frame {index}: quality.imu_angular_speed_rad_s must be null or non-negative"
                )
        # Issue P0-2 gyro window metadata (optional on legacy bundles).
        speed = quality.get("imu_angular_speed_rad_s")
        peak = quality.get("imu_angular_speed_max_rad_s")
        if "imu_angular_speed_max_rad_s" in quality:
            if peak is not None and (not is_num(peak) or peak < 0):
                report.defect(
                    f"frame {index}: quality.imu_angular_speed_max_rad_s must be null or non-negative"
                )
            elif is_num(speed) and is_num(peak) and peak + 1e-6 < speed:
                report.defect(
                    f"frame {index}: quality.imu_angular_speed_max_rad_s must be >= "
                    "imu_angular_speed_rad_s"
                )
        if "imu_sample_count" in quality:
            sample_count = quality.get("imu_sample_count")
            if not is_int(sample_count) or sample_count < 0:
                report.defect(f"frame {index}: quality.imu_sample_count must be a non-negative integer")
            elif sample_count == 0 and (speed is not None or peak is not None):
                report.defect(
                    f"frame {index}: imu_sample_count=0 requires null angular speed fields"
                )
        # Issue P0-3 tile grid and anchor ROI metrics (optional on legacy bundles).
        roi_tiles = quality.get("roi_tiles")
        if "roi_tiles" in quality:
            if not is_int(roi_tiles) or not 0 <= roi_tiles <= 16:
                report.defect(f"frame {index}: quality.roi_tiles must be an integer in 0..16")
            elif roi_tiles == 0:
                if quality.get("roi_sharpness") is not None or quality.get("roi_mean_luma") is not None:
                    report.defect(
                        f"frame {index}: roi_tiles=0 requires null roi_sharpness and roi_mean_luma"
                    )
            else:
                for key in ("roi_sharpness", "roi_mean_luma"):
                    value = quality.get(key)
                    if value is None:
                        report.defect(f"frame {index}: quality.{key} is required when roi_tiles > 0")
                    elif not is_num(value) or value < 0:
                        report.defect(
                            f"frame {index}: quality.{key} must be null or non-negative"
                        )
        roi_sharpness = quality.get("roi_sharpness")
        if roi_sharpness is not None and (not is_num(roi_sharpness) or roi_sharpness < 0):
            report.defect(f"frame {index}: quality.roi_sharpness must be null or non-negative")
        roi_luma = quality.get("roi_mean_luma")
        if roi_luma is not None and (not is_num(roi_luma) or not 0 <= roi_luma <= 255):
            report.defect(f"frame {index}: quality.roi_mean_luma must be within 0..255")
        if (
            as_dict(manifest.get("capture_config")).get("roi_sharpness_gate") is True
            and is_int(roi_tiles)
            and roi_tiles > 0
            and is_num(threshold)
            and is_num(roi_sharpness)
            and roi_sharpness + 1e-5 < float(threshold)
            and blur is False
        ):
            report.defect(
                f"frame {index}: quality.roi_sharpness={roi_sharpness} < "
                f"sharpness_threshold={threshold} but blur=false"
            )
        for key in ("sharpness_tiles", "luma_tiles"):
            if key not in quality:
                continue
            tiles = quality.get(key)
            if not isinstance(tiles, list) or len(tiles) != 16 or not all(
                is_num(v) and v >= 0 for v in tiles
            ):
                report.defect(f"frame {index}: quality.{key} must be 16 non-negative numbers")
            elif key == "luma_tiles" and any(float(v) > 255.0001 for v in tiles):
                report.defect(f"frame {index}: quality.luma_tiles values must be within 0..255")

    # ---- coverage ----
    coverage = frame.get("coverage")
    sectors_total = basis_goal.get("sector_count")
    layers_total = basis_goal.get("elevation_layers")
    if detail_phase:
        check_detail_frame_coverage_v13(coverage, index, detail_reference, report)
    elif mode in ("object", "portrait"):
        if not isinstance(coverage, dict):
            report.defect(f"frame {index}: coverage is required for capture_mode={mode}")
        else:
            distance = coverage.get("distance_m")
            azimuth = coverage.get("azimuth_deg")
            elevation = coverage.get("elevation_deg")
            sector = coverage.get("sector")
            layer = coverage.get("layer")
            if not is_num(distance) or distance < 0:
                report.defect(f"frame {index}: coverage.distance_m must be non-negative")
            if not is_num(azimuth):
                report.defect(f"frame {index}: coverage.azimuth_deg must be numeric")
            if not is_num(elevation) or not -90 <= elevation <= 90:
                report.defect(f"frame {index}: coverage.elevation_deg must be within -90..90")
            # sector/layer are null when the anchor/coverage estimate was not
            # available for that frame (JsonOptionalInt writes null for -1).
            if sector is None:
                report.warn(
                    f"frame {index}: coverage.sector is null; sector coverage was not computed"
                )
            elif not is_int(sector) or sector < 0:
                report.defect(f"frame {index}: coverage.sector must be a non-negative integer or null")
            elif is_int(sectors_total) and sector >= sectors_total:
                report.defect(
                    f"frame {index}: coverage.sector={sector} >= sector_count={sectors_total}"
                )
            if layer is None:
                report.warn(
                    f"frame {index}: coverage.layer is null; elevation layer was not computed"
                )
            elif not is_int(layer) or layer < 0:
                report.defect(f"frame {index}: coverage.layer must be a non-negative integer or null")
            elif is_int(layers_total) and layer >= layers_total:
                report.defect(
                    f"frame {index}: coverage.layer={layer} >= elevation_layers={layers_total}"
                )
            band = mode_config.get("distance_band_m")
            if (
                isinstance(band, list)
                and len(band) == 2
                and all(is_num(v) for v in band)
                and is_num(distance)
                and not float(band[0]) <= distance <= float(band[1])
            ):
                report.warn(
                    f"frame {index}: coverage.distance_m={distance} outside the mode band "
                    f"{band}; HUD guidance should have prevented this"
                )
    elif coverage is not None:
        if not isinstance(coverage, dict):
            report.defect(f"frame {index}: coverage must be an object or null")
        else:
            distance = coverage.get("distance_m")
            if distance is not None and (not is_num(distance) or distance < 0):
                report.defect(f"frame {index}: coverage.distance_m must be non-negative")
            for key in ("sector", "layer"):
                value = coverage.get(key)
                if value is not None and (not is_int(value) or value < -1):
                    report.defect(f"frame {index}: coverage.{key} must be an integer >= -1")

    # ---- motion ----
    motion = as_dict(frame.get("motion_quality"))
    if motion:
        if motion.get("is_keyframe") is not True:
            report.defect(f"frame {index}: motion_quality.is_keyframe must be true in v1.2")
        if "overlap_prev" in motion:
            report.warn(
                f"frame {index}: motion_quality.overlap_prev must not be written in v1.2"
            )

    # ---- depth null semantics ----
    depth_spec = as_dict(manifest.get("depth_spec"))
    depth_present = depth_spec.get("present") is True
    depth_rel = frame.get("depth_path")
    depth_timestamp = frame.get("depth_timestamp_ns")
    depth_wh = frame.get("depth_wh")
    depth_intrinsics = frame.get("depth_intrinsics")
    confidence_rel = frame.get("confidence_path")
    if not depth_present:
        if depth_rel is not None:
            report.defect(f"frame {index}: depth_path must be null when depth_spec.present=false")
        if depth_timestamp is not None:
            report.defect(
                f"frame {index}: depth_timestamp_ns must be null when depth_spec.present=false"
            )
        if depth_wh is not None:
            report.defect(f"frame {index}: depth_wh must be null when depth_spec.present=false")
        if depth_intrinsics is not None:
            report.defect(
                f"frame {index}: depth_intrinsics must be null when depth_spec.present=false"
            )
        if confidence_rel is not None:
            report.defect(
                f"frame {index}: confidence_path must be null when depth_spec.present=false"
            )
    elif depth_rel is not None:
        if depth_timestamp is None and manifest.get("capture_profile") == SINGLE_SOURCE:
            pass  # The SDK may omit the raw depth time. No clock mapping is assumed.
        elif not is_int(depth_timestamp) or depth_timestamp <= 0:
            report.defect(
                f"frame {index}: depth_timestamp_ns must be a positive integer when depth exists"
            )
        # Legacy v1.2 assumed a common frame clock. In the new profile
        # a raw unaligned depth timestamp is diagnostic only.
        if manifest.get("capture_profile") != SINGLE_SOURCE and is_int(depth_timestamp):
            timestamp = frame.get("timestamp_ns")
            if is_int(timestamp) and abs(depth_timestamp - timestamp) >= 10_000_000:
                report.defect(f"frame {index}: depth_timestamp_ns is not within 10 ms of timestamp_ns")
        depth_image_wh = as_wh(depth_wh)
        if depth_image_wh is None:
            report.defect(f"frame {index}: depth_wh is missing or invalid")
        elif depth_image_wh != (depth_spec.get("width"), depth_spec.get("height")):
            report.defect(f"frame {index}: depth_wh disagrees with depth_spec")
        if not isinstance(depth_intrinsics, dict):
            report.defect(f"frame {index}: depth_intrinsics is required when depth exists")
        else:
            depth_uniform_scale = depth_intrinsics.get("uniform_scale")
            depth_alignment_verified = depth_intrinsics.get("alignment_verified")
            if depth_uniform_scale is not None and not isinstance(depth_uniform_scale, bool):
                report.defect(f"frame {index}: depth_intrinsics.uniform_scale must be a boolean")
            if depth_alignment_verified is not None and not isinstance(depth_alignment_verified, bool):
                report.defect(f"frame {index}: depth_intrinsics.alignment_verified must be a boolean")
            if depth_alignment_verified is True:
                report.defect(
                    f"frame {index}: depth_intrinsics.alignment_verified must be false; "
                    "AR Engine depth has no verified RGB alignment"
                )
            if depth_uniform_scale is False and depth_alignment_verified is not False:
                report.defect(
                    f"frame {index}: depth_intrinsics.uniform_scale=false requires "
                    "alignment_verified=false"
                )
            check_intrinsics_geometry(
                depth_intrinsics,
                depth_image_wh,
                f"frame {index}: depth_intrinsics",
                report,
                require_scaled=False,
                allow_non_uniform=depth_uniform_scale is False and depth_alignment_verified is False,
            )
            if depth_intrinsics.get("scaled") is not True:
                report.warn(
                    f"frame {index}: depth_intrinsics.scaled=false; depth intrinsics should be "
                    "direction-corrected to match depth_wh"
                )
        if confidence_rel is None:
            report.warn(f"frame {index}: confidence_path is null for a depth frame")
    elif any(v is not None for v in (depth_timestamp, depth_wh, depth_intrinsics)):
        report.defect(f"frame {index}: depth fields must be null when depth_path is null")


# ---------------------------------------------------------------------------
# v1.3 two-phase helpers and checks
# ---------------------------------------------------------------------------


def relative_azimuth_deg(azimuth: float, reference: float) -> float:
    """Signed azimuth delta in (-180, 180], mirroring CaptureApp::RelativeAzimuthDeg."""
    value = (float(azimuth) - float(reference)) % 360.0
    if value > 180.0:
        value -= 360.0
    return value


def detail_sector_for(delta: float) -> int:
    """Map a delta inside the reference fan onto one of the 8 detail sectors."""
    step = DETAIL_AZIMUTH_SPAN_DEG / DETAIL_SECTORS
    return max(0, min(DETAIL_SECTORS - 1, int((delta + DETAIL_FAN_HALF_DEG) / step)))


def check_detail_frame_coverage_v13(
    coverage: Any, index: int, reference: float | None, report: Report
) -> None:
    """Validate one detail frame's coverage fields against frozen v1.3 constants."""
    label = f"frame {index}"
    if not isinstance(coverage, dict):
        report.defect(f"{label}: coverage is required for capture_mode=object")
        return
    distance = coverage.get("distance_m")
    azimuth = coverage.get("azimuth_deg")
    elevation = coverage.get("elevation_deg")
    sector = coverage.get("sector")
    layer = coverage.get("layer")
    band = DETAIL_MODE_CONFIG["distance_band_m"]
    if not is_num(distance) or distance < 0:
        report.defect(f"{label}: coverage.distance_m must be non-negative")
    elif not band[0] <= distance <= band[1]:
        report.error(
            f"{label}: detail coverage.distance_m={distance} is outside the frozen detail band {band}"
        )
    if not is_num(azimuth):
        report.defect(f"{label}: coverage.azimuth_deg must be numeric")
    if not is_num(elevation):
        report.defect(f"{label}: coverage.elevation_deg must be numeric")

    # Layer: 0 = 0..<35 deg horizontal oblique, 1 = 35..85 deg cavity look-down.
    if is_num(elevation):
        if DETAIL_ELEVATION_MIN_DEG <= elevation <= DETAIL_ELEVATION_MAX_DEG:
            expected_layer = int(elevation >= DETAIL_ELEVATION_CUT_DEG)
            if layer is None:
                report.defect(
                    f"{label}: detail coverage.layer is null for an in-range elevation; expected "
                    f"{expected_layer} (frozen detail cut is {DETAIL_ELEVATION_CUT_DEG:g} deg)"
                )
            elif not is_int(layer) or layer != expected_layer:
                report.defect(
                    f"{label}: detail coverage.layer={layer!r} disagrees with elevation_deg={elevation} "
                    f"(frozen detail cut is {DETAIL_ELEVATION_CUT_DEG:g} deg)"
                )
        elif layer is not None:
            report.defect(
                f"{label}: detail coverage.layer must be null when elevation_deg is outside "
                f"{DETAIL_ELEVATION_MIN_DEG:g}..{DETAIL_ELEVATION_MAX_DEG:g}"
            )
    elif layer is not None:
        report.defect(f"{label}: detail coverage.layer must be null without a numeric elevation_deg")

    # Sector: a 180 degree fan centred on the detail anchor reference azimuth,
    # split into 8 x 22.5 degree sectors. Positions behind the fan are not coverage.
    if is_num(azimuth) and is_num(reference):
        if not 0 <= azimuth <= 360:
            report.defect(f"{label}: coverage.azimuth_deg must be within 0..360")
        delta = relative_azimuth_deg(azimuth, reference)
        if abs(delta) <= DETAIL_FAN_HALF_DEG + 1e-5:
            expected_sector = detail_sector_for(delta)
            if sector is None:
                report.defect(
                    f"{label}: detail coverage.sector is null for a position inside the reference fan; "
                    f"expected {expected_sector}"
                )
            elif not is_int(sector) or sector != expected_sector:
                report.defect(
                    f"{label}: detail coverage.sector={sector!r} disagrees with the reference fan "
                    f"(delta={delta:.3f} deg, expected {expected_sector})"
                )
        elif sector is not None:
            report.defect(
                f"{label}: detail coverage.sector={sector!r} must be null outside "
                f"reference_azimuth_deg {reference} +/- {DETAIL_FAN_HALF_DEG:g} deg "
                f"(delta={delta:.3f} deg)"
            )
    elif sector is not None:
        report.defect(
            f"{label}: detail coverage.sector must be null when the position or reference azimuth is invalid"
        )


def detail_coverage_bin(
    item: dict[str, Any], reference: float | None, label: str, report: Report
) -> tuple[int, int] | None:
    """Recompute a detail frame's 8 x 2 cell; None means the frame is invalid coverage."""
    sector, layer = item.get("sector"), item.get("layer")
    az, el = item.get("azimuth_deg"), item.get("elevation_deg")
    distance = item.get("distance_m")
    if not (
        is_num(az) and 0 <= az <= 360 and is_num(el) and is_num(distance) and distance >= 0
    ):
        report.error(f"{label}: incomplete or invalid detail coverage coordinates")
        return None
    if not is_num(reference):
        report.error(
            f"{label}: detail anchor reference_azimuth_deg is missing; cannot recompute detail coverage"
        )
        return None
    delta = relative_azimuth_deg(az, reference)
    sector_in_fan = abs(delta) <= DETAIL_FAN_HALF_DEG + 1e-5
    expected_sector = detail_sector_for(delta) if sector_in_fan else None
    layer_in_range = DETAIL_ELEVATION_MIN_DEG <= el <= DETAIL_ELEVATION_MAX_DEG
    expected_layer = int(el >= DETAIL_ELEVATION_CUT_DEG) if layer_in_range else None
    if expected_sector is not None:
        if sector is None:
            report.error(
                f"{label}: detail coverage.sector is null for a frame inside the reference fan; "
                f"expected {expected_sector}"
            )
        elif not is_int(sector) or sector != expected_sector:
            report.error(
                f"{label}: detail coverage.sector={sector!r} disagrees with the reference fan "
                f"(expected {expected_sector})"
            )
    elif sector is not None:
        report.error(f"{label}: detail coverage.sector={sector!r} must be null outside the reference fan")
    if expected_layer is not None:
        if layer is None:
            report.error(
                f"{label}: detail coverage.layer is null for an in-range elevation; "
                f"expected {expected_layer}"
            )
        elif not is_int(layer) or layer != expected_layer:
            report.error(
                f"{label}: detail coverage.layer={layer!r} disagrees with elevation_deg={el} "
                f"(expected {expected_layer})"
            )
    elif layer is not None:
        report.error(f"{label}: detail coverage.layer={layer!r} must be null outside 0..85 deg")
    if expected_sector is None or expected_layer is None:
        return None
    return expected_layer, expected_sector


def check_phase_mode_config_v13(
    label: str, mode_config: Any, expected: dict[str, Any], report: Report,
    prefix: str | None = None,
) -> None:
    prefix = prefix or f"capture_phases[{label}].mode_config"
    if not isinstance(mode_config, dict):
        report.defect(f"{prefix} is missing or not an object")
        return
    for key in ("min_frames_for_report", "target_frames", "max_frames", "min_interval_ms"):
        want = expected[key]
        value = mode_config.get(key)
        if not is_int(value):
            report.defect(f"{prefix}.{key} is missing or not an integer")
        elif value != want:
            report.defect(f"{prefix}.{key}={value} does not match the frozen {label} value {want}")
    for key in ("keyframe_translation_m", "keyframe_rotation_deg", "sharpness_threshold"):
        want = float(expected[key])
        value = mode_config.get(key)
        if not is_num(value):
            report.defect(f"{prefix}.{key} is missing or not numeric")
        elif abs(float(value) - want) > 1e-3:
            report.defect(
                f"{prefix}.{key}={value} does not match the frozen {label} value {expected[key]}"
            )
    band = mode_config.get("distance_band_m")
    expected_band = expected["distance_band_m"]
    if not isinstance(band, list) or len(band) != 2 or not all(is_num(v) for v in band):
        report.defect(f"{prefix}.distance_band_m must be [min,max] metres")
    elif (abs(float(band[0]) - expected_band[0]) > 1e-3
            or abs(float(band[1]) - expected_band[1]) > 1e-3):
        report.defect(
            f"{prefix}.distance_band_m={band} does not match the frozen {label} band {expected_band}"
        )
    goal = mode_config.get("coverage_goal")
    expected_goal = expected["coverage_goal"]
    if not isinstance(goal, dict):
        report.defect(f"{prefix}.coverage_goal is missing or not an object")
    else:
        azimuth = goal.get("azimuth_deg")
        if not is_num(azimuth) or abs(float(azimuth) - expected_goal["azimuth_deg"]) > 0.5:
            report.defect(
                f"{prefix}.coverage_goal.azimuth_deg must be {expected_goal['azimuth_deg']} "
                f"for the frozen {label} phase"
            )
        if goal.get("elevation_layers") != expected_goal["elevation_layers"]:
            report.defect(
                f"{prefix}.coverage_goal.elevation_layers must be {expected_goal['elevation_layers']}"
            )
        if goal.get("sector_count") != expected_goal["sector_count"]:
            report.defect(
                f"{prefix}.coverage_goal.sector_count must be {expected_goal['sector_count']}"
            )
    luma_band = mode_config.get("luma_band")
    expected_luma = expected["luma_band"]
    if (not isinstance(luma_band, list) or len(luma_band) != 2
            or not all(is_num(v) for v in luma_band)):
        report.defect(f"{prefix}.luma_band must be [min,max] within 0..255")
    elif (abs(float(luma_band[0]) - expected_luma[0]) > 1e-3
            or abs(float(luma_band[1]) - expected_luma[1]) > 1e-3):
        report.defect(
            f"{prefix}.luma_band={luma_band} does not match the frozen {label} band {expected_luma}"
        )


def check_overall_phase_anchor_v13(
    anchor: Any, manifest: dict[str, Any], report: Report
) -> None:
    prefix = "capture_phases[overall].anchor"
    if not isinstance(anchor, dict):
        report.defect(f"{prefix} is missing or not an object")
        return
    for key in ("method", "estimated", "object_anchor_world_xyz", "ray_fit", "reference_azimuth_deg"):
        if key not in anchor:
            report.defect(f"{prefix} is missing v1.3 field: {key}")
    if anchor.get("reference_azimuth_deg") is not None:
        report.defect(f"{prefix}.reference_azimuth_deg must be null for the overall phase")
    if not isinstance(anchor.get("estimated"), bool):
        report.defect(f"{prefix}.estimated must be a boolean")
    check_anchor_fit(anchor, "object", report, label=prefix)
    top = as_dict(manifest.get("scene_anchors"))
    if anchor.get("method") != top.get("method"):
        report.defect(f"{prefix}.method disagrees with scene_anchors.method")
    if anchor.get("estimated") != top.get("estimated"):
        report.defect(f"{prefix}.estimated disagrees with scene_anchors.estimated")
    va, vb = anchor.get("object_anchor_world_xyz"), top.get("object_anchor_world_xyz")
    if (va is None) != (vb is None):
        report.defect(
            f"{prefix}.object_anchor_world_xyz disagrees with scene_anchors.object_anchor_world_xyz"
        )
    elif vector(va, 3):
        if not vector(vb, 3) or max(abs(float(a) - float(b)) for a, b in zip(va, vb)) > 0.01:
            report.defect(
                f"{prefix}.object_anchor_world_xyz disagrees with scene_anchors.object_anchor_world_xyz"
            )
    elif va is not None:
        report.defect(f"{prefix}.object_anchor_world_xyz must be null or [x,y,z]")
    fa, fb = anchor.get("ray_fit"), top.get("ray_fit")
    if (fa is None) != (fb is None):
        report.defect(f"{prefix}.ray_fit disagrees with scene_anchors.ray_fit")
    elif isinstance(fa, dict) and isinstance(fb, dict):
        if fa.get("rays") != fb.get("rays"):
            report.defect(f"{prefix}.ray_fit.rays disagrees with scene_anchors.ray_fit.rays")
        for key in ("baseline_m", "spread_deg", "residual_m"):
            a, b = fa.get(key), fb.get(key)
            if is_num(a) != is_num(b) or (is_num(a) and is_num(b) and abs(float(a) - float(b)) > 1e-3):
                report.defect(f"{prefix}.ray_fit.{key} disagrees with scene_anchors.ray_fit.{key}")
    elif fa is not None and not isinstance(fa, dict):
        report.defect(f"{prefix}.ray_fit must be null or an object")


def check_detail_phase_anchor_v13(
    anchor: Any, has_frames: bool, report: Report
) -> dict[str, Any]:
    prefix = "capture_phases[detail].anchor"
    info: dict[str, Any] = {"vector": None, "reference": None, "method": None, "usable": False}
    if not isinstance(anchor, dict):
        report.defect(f"{prefix} is missing or not an object")
        return info
    for key in ("method", "estimated", "object_anchor_world_xyz", "ray_fit", "reference_azimuth_deg"):
        if key not in anchor:
            report.defect(f"{prefix} is missing v1.3 field: {key}")
    method, estimated = anchor.get("method"), anchor.get("estimated")
    vec, fit = anchor.get("object_anchor_world_xyz"), anchor.get("ray_fit")
    reference = anchor.get("reference_azimuth_deg")
    info["method"] = method
    if not isinstance(estimated, bool):
        report.defect(f"{prefix}.estimated must be a boolean")
    if method == "none":
        if estimated is not False:
            report.defect(f"{prefix}.estimated must be false when the detail anchor method is none")
        if vec is not None:
            report.defect(f"{prefix}.object_anchor_world_xyz must be null when method is none")
        if fit is not None:
            report.defect(f"{prefix}.ray_fit must be null when method is none")
        if reference is not None:
            report.defect(f"{prefix}.reference_azimuth_deg must be null when method is none")
        if has_frames:
            report.defect(
                f"{prefix}.method is none but the detail phase contains committed frames"
            )
        else:
            info["usable"] = True
        return info
    if method != "aim_rays":
        report.defect(f"{prefix}.method must be 'aim_rays' or 'none', got {method!r}")
        return info
    before = len(report.errors)
    if estimated is not True:
        report.defect(f"{prefix}.estimated must be true for aim_rays")
    if vector(vec, 3):
        info["vector"] = vec
    else:
        report.defect(f"{prefix}.object_anchor_world_xyz must be [x,y,z] for detail aim_rays")
    if not isinstance(fit, dict):
        report.defect(f"{prefix}.ray_fit must be an object for aim_rays")
    else:
        count = fit.get("rays")
        if not is_int(count) or not 6 <= count <= 32:
            report.defect(f"{prefix}.ray_fit.rays must be 6..32")
        for key, lower, upper in (
            ("baseline_m", 0.05, 2.5),
            ("spread_deg", 8.0, 180.0),
            ("residual_m", 0.0, 0.006),
        ):
            value = fit.get(key)
            if not is_num(value) or not lower <= value <= upper:
                report.defect(
                    f"{prefix}.ray_fit.{key} is outside the accepted range for detail aim_rays "
                    f"({lower:g}..{upper:g})"
                )
    if is_num(reference) and 0.0 <= float(reference) < 360.0:
        info["reference"] = float(reference)
    else:
        report.defect(
            f"{prefix}.reference_azimuth_deg must be a number in [0,360) once the detail anchor is locked"
        )
    info["usable"] = len(report.errors) == before
    return info


def check_phase_bounds_v13(
    item: dict[str, Any],
    label: str,
    phase_frames: list[dict[str, Any]],
    count: int,
    start_id: int,
    report: Report,
) -> None:
    prefix = f"capture_phases[{label}]"
    expected_ids = {
        "frame_id_start": start_id if count else None,
        "frame_id_end": start_id + count - 1 if count else None,
    }
    for key, want in expected_ids.items():
        value = item.get(key)
        if count == 0:
            if value is not None:
                report.defect(f"{prefix}.{key} must be null for an empty phase, got {value!r}")
        elif not is_int(value) or value != want:
            report.defect(f"{prefix}.{key}={value!r} does not match the phase frames ({want})")
    timestamp_expectations = {
        "start_timestamp_ns": phase_frames[0].get("timestamp_ns") if count else None,
        "end_timestamp_ns": phase_frames[-1].get("timestamp_ns") if count else None,
    }
    for key, want in timestamp_expectations.items():
        value = item.get(key)
        if count == 0:
            if value is not None:
                report.defect(f"{prefix}.{key} must be null for an empty phase, got {value!r}")
        elif not is_int(value) or value != want:
            report.defect(
                f"{prefix}.{key}={value!r} does not match the phase frames ({want!r})"
            )


def recompute_overall_masks_v13(
    frames: list[dict[str, Any]], report: Report
) -> list[int]:
    masks = [0, 0, 0]
    for offset, frame in enumerate(frames):
        position = coverage_bin(
            "object", as_dict(frame.get("coverage")) if isinstance(frame, dict) else {},
            f"frame {offset}", report,
        )
        if position is not None:
            masks[position[0]] |= 1 << position[1]
    return masks


def recompute_detail_masks_v13(
    frames: list[dict[str, Any]], start_index: int, reference: float | None, report: Report
) -> list[int]:
    masks = [0] * DETAIL_LAYERS
    for offset, frame in enumerate(frames):
        item = as_dict(frame.get("coverage")) if isinstance(frame, dict) else {}
        position = detail_coverage_bin(item, reference, f"frame {start_index + offset}", report)
        if position is not None:
            masks[position[0]] |= 1 << position[1]
    return masks


def check_phase_coverage_v13(
    label: str,
    coverage: Any,
    masks: list[int] | None,
    report: Report,
) -> None:
    prefix = f"capture_phases[{label}].coverage"
    if not isinstance(coverage, dict):
        report.defect(f"{prefix} is missing or not an object")
        return
    detail = label == "detail"
    expected_layers = DETAIL_LAYERS if detail else 3
    expected_sectors = DETAIL_SECTORS if detail else 12
    expected_span = DETAIL_AZIMUTH_SPAN_DEG if detail else 360.0
    required = (
        "cells_hit", "layer_masks", "azimuth_deg", "sectors_hit", "sectors_total",
        "layers_hit", "layers_total", "loop_closed",
    )
    for key in required:
        if key not in coverage:
            report.defect(f"{prefix} is missing v1.3 field: {key}")
    recorded = coverage.get("layer_masks")
    recorded_ok = (
        isinstance(recorded, list)
        and len(recorded) == expected_layers
        and all(is_int(v) and 0 <= v < (1 << expected_sectors) for v in recorded)
    )
    if not recorded_ok:
        report.defect(
            f"{prefix}.layer_masks must be {expected_layers} integers within "
            f"0..{(1 << expected_sectors) - 1}"
        )
    loop = coverage.get("loop_closed")
    if not isinstance(loop, bool):
        report.defect(f"{prefix}.loop_closed must be a boolean")
    elif loop:
        report.defect(f"{prefix}.loop_closed=true is only valid for capture_mode=room")
    if masks is None:
        return
    cells = sum(mask.bit_count() for mask in masks)
    union = 0
    for mask in masks:
        union |= mask
    sectors = union.bit_count()
    layers = sum(bool(mask) for mask in masks)
    azimuth = expected_span * sectors / expected_sectors
    if recorded_ok and recorded != masks:
        report.defect(
            f"{prefix}.layer_masks disagrees with the phase's committed frames (masks={masks})"
        )
    if not is_int(coverage.get("cells_hit")) or coverage["cells_hit"] != cells:
        report.defect(f"{prefix}.cells_hit disagrees with committed bins (expected {cells})")
    if not is_int(coverage.get("sectors_hit")) or coverage["sectors_hit"] != sectors:
        report.defect(f"{prefix}.sectors_hit disagrees with committed bins (expected {sectors})")
    if not is_int(coverage.get("sectors_total")) or coverage["sectors_total"] != expected_sectors:
        report.defect(f"{prefix}.sectors_total must be {expected_sectors}")
    if not is_int(coverage.get("layers_hit")) or coverage["layers_hit"] != layers:
        report.defect(f"{prefix}.layers_hit disagrees with committed bins (expected {layers})")
    if not is_int(coverage.get("layers_total")) or coverage["layers_total"] != expected_layers:
        report.defect(f"{prefix}.layers_total must be {expected_layers}")
    if not is_num(coverage.get("azimuth_deg")) or abs(float(coverage["azimuth_deg"]) - azimuth) > 0.01:
        report.defect(
            f"{prefix}.azimuth_deg disagrees with committed bins (expected {azimuth:.1f})"
        )


def expected_phase_ready_v13(label: str, frame_count: int, masks: list[int]) -> bool:
    if label == "overall":
        low, high, cells_total = OVERALL_PHASE_MIN_FRAMES, OVERALL_PHASE_MAX_FRAMES, 36
    else:
        low, high, cells_total = DETAIL_PHASE_MIN_FRAMES, DETAIL_PHASE_MAX_FRAMES, DETAIL_PHASE_CELLS
    cells = sum(mask.bit_count() for mask in masks)
    return low <= frame_count <= high and cells == cells_total


def check_detail_cell_rules_v13(
    frames: list[dict[str, Any]], start_index: int, reference: float | None, report: Report
) -> None:
    """Mirror CaptureGate::CheckView cell budget and in-cell azimuth spacing."""
    counts: dict[tuple[int, int], int] = {}
    azimuths: dict[tuple[int, int], list[float]] = {}
    cells_hit = 0
    for offset, frame in enumerate(frames):
        index = start_index + offset
        label = f"frame {index}"
        coverage = as_dict(frame.get("coverage")) if isinstance(frame, dict) else {}
        position = detail_coverage_bin(coverage, reference, label, report)
        if position is None:
            continue
        cell = position
        limit = DETAIL_CELL_RESERVE if cells_hit < DETAIL_PHASE_CELLS else DETAIL_CELL_MAX
        count = counts.get(cell, 0)
        if count >= limit:
            report.error(
                f"{label}: detail cell {cell} already has {count} frames; limit is {DETAIL_CELL_RESERVE} "
                f"before all {DETAIL_PHASE_CELLS} cells are hit and {DETAIL_CELL_MAX} afterwards"
            )
        azimuth = coverage.get("azimuth_deg")
        if is_num(azimuth):
            for previous in azimuths.get(cell, []):
                # Circular difference: detail fans may straddle the 0/360
                # azimuth boundary, where a plain subtraction hides repeats.
                if abs(relative_azimuth_deg(float(azimuth), previous)) < DETAIL_REPEAT_AZIMUTH_DEG - 1e-3:
                    report.error(
                        f"{label}: detail cell {cell} azimuth_deg={azimuth} repeats a previous view "
                        f"within {DETAIL_REPEAT_AZIMUTH_DEG:g} deg"
                    )
                    break
        if cell not in counts:
            cells_hit += 1
        counts[cell] = count + 1
        if is_num(azimuth):
            azimuths.setdefault(cell, []).append(float(azimuth))


PHASE_SKIP_KEYS = ("motion", "distance", "elevation", "cell_full", "repeat_angle")


def check_phase_stats_v13(
    label: str,
    stats: Any,
    phase_frames: list[dict[str, Any]] | None,
    report: Report,
) -> None:
    prefix = f"capture_phases[{label}].capture_stats"
    if not isinstance(stats, dict):
        report.defect(f"{prefix} is missing or not an object")
        return
    for key in ("frames", "quality_candidates", "blur_rejects", "light_rejects", "depth_frames"):
        if key not in stats:
            report.defect(f"{prefix} is missing v1.3 field: {key}")
        elif not is_int(stats[key]) or stats[key] < 0:
            report.defect(f"{prefix}.{key} must be a non-negative integer")
    if (
        "frames" in stats and is_int(stats["frames"]) and phase_frames is not None
        and stats["frames"] != len(phase_frames)
    ):
        report.defect(
            f"{prefix}.frames={stats['frames']} but the phase owns {len(phase_frames)} committed frames"
        )
    skips = stats.get("selection_skips")
    if not isinstance(skips, dict):
        report.defect(f"{prefix}.selection_skips must be an object with {list(PHASE_SKIP_KEYS)}")
    else:
        for key in PHASE_SKIP_KEYS:
            if not is_int(skips.get(key)) or skips[key] < 0:
                report.defect(f"{prefix}.selection_skips.{key} must be a non-negative integer")
        if "imu_shake" in skips and (not is_int(skips["imu_shake"]) or skips["imu_shake"] < 0):
            report.defect(f"{prefix}.selection_skips.imu_shake must be a non-negative integer")
    if "imu_rejects" in stats:
        imu_rejects = stats.get("imu_rejects")
        if not is_int(imu_rejects) or imu_rejects < 0:
            report.defect(f"{prefix}.imu_rejects must be a non-negative integer")
        elif (
            isinstance(skips, dict)
            and is_int(skips.get("imu_shake"))
            and imu_rejects != skips["imu_shake"]
        ):
            report.defect(f"{prefix}.imu_rejects must equal selection_skips.imu_shake")
    for key in ("candidate_sharpness_pass_rate", "sharpness_pass_rate", "mean_luma_avg"):
        if key not in stats:
            report.defect(f"{prefix} is missing v1.3 field: {key}")
    candidates, blurred = stats.get("quality_candidates"), stats.get("blur_rejects")
    candidate_rate = stats.get("candidate_sharpness_pass_rate")
    if is_int(candidates) and candidates >= 0 and is_int(blurred) and blurred >= 0:
        if blurred > candidates:
            report.defect(f"{prefix}.blur_rejects exceeds quality_candidates")
        elif candidates == 0:
            if "candidate_sharpness_pass_rate" in stats and candidate_rate is not None:
                report.defect(
                    f"{prefix}.candidate_sharpness_pass_rate must be null without quality_candidates"
                )
            if is_int(stats.get("light_rejects")) and stats["light_rejects"] != 0:
                report.defect(f"{prefix}.light_rejects must be 0 without quality_candidates")
        else:
            passed = candidates - blurred
            if "candidate_sharpness_pass_rate" in stats and (
                not is_num(candidate_rate) or not 0 <= candidate_rate <= 1
                or abs(float(candidate_rate) - passed / candidates) > 0.0000006
            ):
                report.defect(
                    f"{prefix}.candidate_sharpness_pass_rate must equal "
                    f"({candidates} - {blurred}) / {candidates}"
                )
            light = stats.get("light_rejects")
            committed = len(phase_frames) if phase_frames is not None else stats.get("frames")
            if is_int(light) and light >= 0 and is_int(committed) and passed < light + committed:
                report.defect(
                    f"{prefix}: {passed} sharpness-passing candidates cannot cover {light} "
                    f"light_rejects plus {committed} committed frames"
                )
    if phase_frames is not None:
        count = len(phase_frames)
        qualities = [
            as_dict(frame.get("quality")) if isinstance(frame, dict) else {}
            for frame in phase_frames
        ]
        rate = stats.get("sharpness_pass_rate")
        if "sharpness_pass_rate" in stats:
            if not is_num(rate) or not 0 <= rate <= 1:
                report.defect(f"{prefix}.sharpness_pass_rate must be within 0..1")
            elif count and all(isinstance(q.get("blur"), bool) for q in qualities):
                expected = sum(not q["blur"] for q in qualities) / count
                if abs(float(rate) - expected) > 0.01:
                    report.defect(f"{prefix}.sharpness_pass_rate disagrees with the phase's committed frames")
            elif not count and abs(float(rate)) > 0.01:
                report.defect(f"{prefix}.sharpness_pass_rate must be 0 for an empty phase")
        mean = stats.get("mean_luma_avg")
        if "mean_luma_avg" in stats:
            if not is_num(mean) or not 0 <= mean <= 255:
                report.defect(f"{prefix}.mean_luma_avg must be within 0..255")
            elif count and all(is_num(q.get("mean_luma")) for q in qualities):
                expected = sum(float(q["mean_luma"]) for q in qualities) / count
                if abs(float(mean) - expected) > 0.01:
                    report.defect(f"{prefix}.mean_luma_avg disagrees with the phase's committed frames")
            elif not count and abs(float(mean)) > 0.01:
                report.defect(f"{prefix}.mean_luma_avg must be 0 for an empty phase")
        depth = stats.get("depth_frames")
        if "depth_frames" in stats and is_int(depth) and depth >= 0:
            expected_depth = sum(
                1 for frame in phase_frames
                if isinstance(frame, dict) and frame.get("depth_path") is not None
            )
            if depth != expected_depth:
                report.defect(
                    f"{prefix}.depth_frames={depth} but the phase has {expected_depth} depth frame(s)"
                )


def check_phase_sums_v13(
    manifest: dict[str, Any],
    items: list[dict[str, Any]],
    overall_n: int | None,
    detail_n: int | None,
    split_ok: bool,
    report: Report,
) -> None:
    top = as_dict(manifest.get("capture_stats"))
    for key in (
        "quality_candidates", "blur_rejects", "light_rejects", "candidate_sharpness_pass_rate",
        "sharpness_pass_rate", "mean_luma_avg", "selection_skips", "depth_frames",
    ):
        if key not in top:
            report.defect(f"capture_stats is missing v1.3 summary field: {key}")
    phase_stats = [as_dict(item.get("capture_stats")) for item in items]
    for key in ("quality_candidates", "blur_rejects", "light_rejects"):
        values = [stats.get(key) for stats in phase_stats]
        if all(is_int(v) and v >= 0 for v in values):
            total = sum(values)
            top_value = top.get(key)
            if not is_int(top_value) or top_value < 0:
                report.defect(f"capture_stats.{key} must be a non-negative integer")
            elif top_value != total:
                report.defect(
                    f"capture_stats.{key}={top_value} must equal the sum over capture_phases ({total})"
                )
    top_skips = as_dict(top.get("selection_skips"))
    for key in PHASE_SKIP_KEYS:
        values = [as_dict(stats.get("selection_skips")).get(key) for stats in phase_stats]
        top_value = top_skips.get(key)
        if not is_int(top_value) or top_value < 0:
            report.defect(f"capture_stats.selection_skips.{key} must be a non-negative integer")
        elif all(is_int(v) and v >= 0 for v in values):
            total = sum(values)
            if top_value != total:
                report.defect(
                    f"capture_stats.selection_skips.{key}={top_value} must equal the sum over "
                    f"capture_phases ({total})"
                )
    phase_shakes = [as_dict(stats.get("selection_skips")).get("imu_shake") for stats in phase_stats]
    if "imu_shake" in top_skips:
        top_shake = top_skips.get("imu_shake")
        if not is_int(top_shake) or top_shake < 0:
            report.defect("capture_stats.selection_skips.imu_shake must be a non-negative integer")
        elif all(is_int(v) and v >= 0 for v in phase_shakes):
            total = sum(phase_shakes)
            if top_shake != total:
                report.defect(
                    f"capture_stats.selection_skips.imu_shake={top_shake} must equal the sum over "
                    f"capture_phases ({total})"
                )
    phase_imu = [stats.get("imu_rejects") for stats in phase_stats]
    if "imu_rejects" in top:
        top_imu = top.get("imu_rejects")
        if not is_int(top_imu) or top_imu < 0:
            report.defect("capture_stats.imu_rejects must be a non-negative integer")
        elif all(is_int(v) and v >= 0 for v in phase_imu):
            total = sum(phase_imu)
            if top_imu != total:
                report.defect(
                    f"capture_stats.imu_rejects={top_imu} must equal the sum over capture_phases "
                    f"({total})"
                )
    if split_ok and is_int(overall_n) and is_int(detail_n):
        depth_values = [stats.get("depth_frames") for stats in phase_stats]
        if (
            all(is_int(v) and v >= 0 for v in depth_values)
            and is_int(top.get("depth_frames"))
            and top["depth_frames"] != sum(depth_values)
        ):
            report.defect(
                f"capture_stats.depth_frames={top['depth_frames']} must equal the sum over "
                f"capture_phases ({sum(depth_values)})"
            )
        if is_int(top.get("frames")) and top["frames"] != overall_n + detail_n:
            report.defect("capture_stats.frames must equal the sum of capture_phases frames")


def check_manifest_v13(
    manifest: dict[str, Any],
    frames: list[dict[str, Any]],
    context: dict[str, Any],
    report: Report,
) -> dict[str, Any]:
    layout: dict[str, Any] = {
        "overall_count": None, "detail_count": None,
        "overall_frames": [], "detail_frames": [],
        "overall_anchor": None, "detail_anchor": None,
        "detail_reference": None, "detail_method": None,
        "phase_items": [],
    }
    if manifest.get("capture_mode") != "object":
        report.defect("schema v1.3 requires capture_mode=object; the detail phase is object-only")
    if manifest.get("capture_profile") != SINGLE_SOURCE:
        report.defect("schema v1.3 requires capture_profile=single_source_v2")
    max_total = manifest.get("max_total_frames")
    num_frames = manifest.get("num_frames")
    if not is_int(max_total):
        report.defect("manifest.json is missing the v1.3 integer field max_total_frames")
    elif max_total != MAX_TOTAL_FRAMES_V13:
        report.defect(
            f"manifest.max_total_frames={max_total} must equal {MAX_TOTAL_FRAMES_V13} "
            "(overall 120 + detail 64)"
        )
    if is_int(num_frames) and is_int(max_total) and num_frames > max_total:
        report.defect(f"num_frames={num_frames} exceeds max_total_frames={max_total}")
    # The top-level mode_config describes the overall phase; it must match the
    # frozen overall constants (and therefore capture_phases[overall].mode_config)
    # instead of trusting self-reported thresholds.
    check_phase_mode_config_v13(
        "overall", manifest.get("mode_config"), OVERALL_PHASE_MODE_CONFIG, report,
        prefix="manifest.mode_config",
    )
    phases = manifest.get("capture_phases")
    if not isinstance(phases, list):
        report.defect("manifest.capture_phases is missing or not an array")
        return layout
    if len(phases) != 2:
        report.defect(
            "manifest.capture_phases must contain exactly the overall and detail phases in that "
            f"order, got {len(phases)} item(s)"
        )
        return layout
    required_fields = (
        "phase", "index", "mode_config", "frames", "frame_id_start", "frame_id_end",
        "start_timestamp_ns", "end_timestamp_ns", "capture_stats", "coverage", "ready", "anchor",
    )
    expected_configs = (OVERALL_PHASE_MODE_CONFIG, DETAIL_MODE_CONFIG)
    items: list[dict[str, Any]] = []
    for position, name in enumerate(("overall", "detail")):
        item = phases[position]
        if not isinstance(item, dict):
            report.defect(f"capture_phases[{position}] must be an object")
            return layout
        items.append(item)
        for key in required_fields:
            if key not in item:
                report.defect(f"capture_phases[{name}] is missing v1.3 field: {key}")
        if item.get("phase") != name:
            report.defect(
                f"capture_phases[{position}].phase must be {name!r}, got {item.get('phase')!r} "
                "(order is fixed: overall, detail)"
            )
        if not is_int(item.get("index")) or item.get("index") != position:
            report.defect(f"capture_phases[{name}].index must be {position}, got {item.get('index')!r}")
        check_phase_mode_config_v13(name, item.get("mode_config"), expected_configs[position], report)
    layout["phase_items"] = items
    overall_item, detail_item = items
    total = len(frames)
    overall_n = overall_item.get("frames")
    detail_n = detail_item.get("frames")
    if not is_int(overall_n) or overall_n < 0:
        report.defect("capture_phases[overall].frames must be a non-negative integer")
        overall_n = None
    elif overall_n > OVERALL_PHASE_MAX_FRAMES:
        report.defect(
            f"capture_phases[overall].frames={overall_n} exceeds the frozen overall limit "
            f"{OVERALL_PHASE_MAX_FRAMES}"
        )
    if not is_int(detail_n) or detail_n < 0:
        report.defect("capture_phases[detail].frames must be a non-negative integer")
        detail_n = None
    elif detail_n > DETAIL_PHASE_MAX_FRAMES:
        report.defect(
            f"capture_phases[detail].frames={detail_n} exceeds the frozen detail limit "
            f"{DETAIL_PHASE_MAX_FRAMES}"
        )
    if overall_n is not None and detail_n is not None:
        if overall_n + detail_n != total:
            report.defect(
                f"capture_phases frames {overall_n}+{detail_n}={overall_n + detail_n} do not match "
                f"frames.jsonl ({total})"
            )
        if is_int(num_frames) and overall_n + detail_n != num_frames:
            report.defect(
                f"capture_phases frames sum {overall_n + detail_n} does not match "
                f"manifest.num_frames={num_frames}"
            )
    split_ok = (
        overall_n is not None and detail_n is not None and overall_n + detail_n == total
    )
    if overall_n is not None and overall_n <= total:
        overall_frames = frames[:overall_n]
        detail_frames = frames[overall_n:]
    else:
        overall_frames = frames
        detail_frames = []
        split_ok = False
    layout["overall_frames"] = overall_frames
    layout["detail_frames"] = detail_frames
    if split_ok:
        layout["overall_count"] = overall_n
        layout["detail_count"] = detail_n
        check_phase_bounds_v13(overall_item, "overall", overall_frames, overall_n, 0, report)
        check_phase_bounds_v13(detail_item, "detail", detail_frames, detail_n, overall_n, report)
    overall_anchor = overall_item.get("anchor")
    check_overall_phase_anchor_v13(overall_anchor, manifest, report)
    layout["overall_anchor"] = overall_anchor if isinstance(overall_anchor, dict) else None
    detail_has_frames = bool(detail_frames) if split_ok else bool(detail_n)
    detail_info = check_detail_phase_anchor_v13(detail_item.get("anchor"), detail_has_frames, report)
    layout["detail_anchor"] = detail_info["vector"] if detail_info["usable"] else None
    layout["detail_reference"] = detail_info["reference"]
    layout["detail_method"] = detail_info["method"]
    reference = layout["detail_reference"]
    overall_masks = None
    detail_masks = None
    if split_ok:
        overall_masks = recompute_overall_masks_v13(overall_frames, report)
        detail_masks = recompute_detail_masks_v13(detail_frames, overall_n, reference, report)
    check_phase_coverage_v13("overall", overall_item.get("coverage"), overall_masks, report)
    check_phase_coverage_v13("detail", detail_item.get("coverage"), detail_masks, report)
    for name, item, phase_masks, phase_frames in (
        ("overall", overall_item, overall_masks, overall_frames),
        ("detail", detail_item, detail_masks, detail_frames),
    ):
        ready = item.get("ready")
        if not isinstance(ready, bool):
            report.defect(f"capture_phases[{name}].ready must be a boolean")
        elif split_ok and phase_masks is not None:
            expected_ready = expected_phase_ready_v13(name, len(phase_frames), phase_masks)
            if ready != expected_ready:
                report.defect(
                    f"capture_phases[{name}].ready={ready} disagrees with CoverageReady "
                    f"(expected {expected_ready})"
                )
    if split_ok and detail_frames:
        check_detail_cell_rules_v13(detail_frames, overall_n, reference, report)
    check_phase_stats_v13(
        "overall", overall_item.get("capture_stats"), overall_frames if split_ok else None, report
    )
    check_phase_stats_v13(
        "detail", detail_item.get("capture_stats"), detail_frames if split_ok else None, report
    )
    check_phase_sums_v13(manifest, items, overall_n, detail_n, split_ok, report)
    return layout


def check_frame_phases_v13(
    frames: list[dict[str, Any]], layout: dict[str, Any], report: Report
) -> list[str]:
    """Attribute frames to phases, enforcing overall -> detail order and phase_frame_id."""
    phases: list[str] = []
    seen_detail = False
    detail_ordinal = 0
    overall_count = layout.get("overall_count")
    for index, frame in enumerate(frames):
        label = f"frame {index}"
        if not isinstance(frame, dict):
            phases.append("overall")
            continue
        if "capture_phase" not in frame:
            declared = None
            phase = "overall"
            if "phase_frame_id" in frame:
                value = frame.get("phase_frame_id")
                if not is_int(value) or value != index:
                    report.defect(
                        f"{label}: overall phase_frame_id must equal frame_id {index} when "
                        "capture_phase is omitted"
                    )
        else:
            declared = frame.get("capture_phase")
            if declared == "detail":
                phase = "detail"
                value = frame.get("phase_frame_id")
                if not is_int(value):
                    report.defect(f"{label}: detail frame requires an integer phase_frame_id")
                elif value != detail_ordinal:
                    report.defect(
                        f"{label}: detail phase_frame_id={value} is not contiguous from 0 "
                        f"(expected {detail_ordinal})"
                    )
            elif declared == "overall":
                phase = "overall"
                if "phase_frame_id" in frame:
                    value = frame.get("phase_frame_id")
                    if not is_int(value) or value != index:
                        report.defect(f"{label}: overall phase_frame_id must equal frame_id {index}")
            else:
                report.defect(
                    f"{label}: capture_phase must be 'overall' or 'detail', got {declared!r}"
                )
                phase = "overall"
        if phase == "overall" and seen_detail:
            report.defect(f"{label}: capture phase must not return to overall after the detail phase")
        if phase == "detail":
            seen_detail = True
            detail_ordinal += 1
        if is_int(overall_count) and 0 <= overall_count <= len(frames):
            expected = "overall" if index < overall_count else "detail"
            if phase != expected:
                if expected == "detail":
                    report.defect(
                        f"{label}: capture_phases places this frame in the detail phase but "
                        f"capture_phase is {declared!r}; detail frames require capture_phase='detail'"
                    )
                else:
                    report.defect(
                        f"{label}: capture_phases places this frame in the overall phase but "
                        "capture_phase is 'detail'"
                    )
        phases.append(phase)
    return phases


def check_aggregates_v13(
    manifest: dict[str, Any],
    frames: list[dict[str, Any]],
    context: dict[str, Any],
    layout: dict[str, Any],
    report: Report,
) -> None:
    summary, stats = manifest["quality_summary"], manifest["capture_stats"]
    coverage, mode = summary["coverage"], manifest["capture_mode"]
    image = manifest["image_spec"]
    overall_frames = layout["overall_frames"]
    detail_frames = layout["detail_frames"]
    overall_count = layout["overall_count"]
    reference = layout.get("detail_reference")
    n = len(frames)
    overall_stats = as_dict(layout["phase_items"][0].get("capture_stats"))
    tracking_ok = stats["tracking_pauses"] == 0 and stats["relocalizations"] == 0
    if summary["tracking_ok"] != tracking_ok:
        report.error("quality_summary.tracking_ok disagrees with tracking_pauses/relocalizations")
    for key in ("sharpness_pass_rate", "mean_luma_avg"):
        if (
            is_num(summary[key]) and is_num(overall_stats.get(key))
            and abs(summary[key] - overall_stats[key]) > 0.0051
        ):
            report.error(
                f"quality_summary.{key} disagrees with capture_phases[overall].capture_stats"
            )
    depth = manifest["depth_spec"]
    if (
        depth["attempts"] != stats["depth_attempts"] or depth["errors"] != stats["depth_errors"]
        or depth["errors"] > depth["attempts"]
    ):
        report.error("inconsistent depth attempts/errors")
    if manifest["depth_spec"]["present"] != (context["depth_frames"] > 0):
        report.error("depth_spec.present disagrees with committed depth_frames")
    if image["source"] == "mixed" and len({f["photo_source"] for f in frames}) < 2:
        report.error("image_spec.source=mixed requires both frame sources")
    if (not depth["supported"] and depth["error_code"] is not None) or (
        depth["attempts"] > 0 and depth["attempts"] == depth["errors"]
        and depth["error_code"] in (None, 0)
    ):
        report.error("depth_spec.error_code does not reflect depth acquisition outcome")
    if image["source"] not in PHOTO_SOURCES or image.get("calibration_verified") is not False:
        report.error("single_source_v2 requires one source and calibration_verified=false")
    if manifest["depth_spec"].get("alignment_verified") is not False or manifest["point_cloud"]["present"]:
        report.error("single_source_v2 requires alignment_verified=false and no unverified point cloud")
    if image.get("is_undistorted") is not False:
        report.error("single_source_v2 requires original distorted RGB images")
    check_anchor_fit(manifest["scene_anchors"], mode, report)
    if not isinstance(manifest["scene_anchors"].get("estimated"), bool):
        report.error("scene_anchors.estimated must be boolean")
    if manifest["status"] == "completed" and ("error" not in manifest or manifest["error"] is not None):
        report.error("completed capture must have no terminal error")
    if (
        manifest["capture_config"].get("imu_start_ns") != manifest["imu_spec"].get("start_ns")
        or manifest["imu_spec"].get("clock_aligned") is not False
    ):
        report.error("IMU start_ns or clock_aligned inconsistent with capture_config")
    if manifest["capture_config"].get("frame_start_ns") != frames[0]["timestamp_ns"]:
        report.error("capture_config.frame_start_ns disagrees with first committed timestamp")
    if manifest["mode_config"].get("min_frames_for_report") != MIN_FRAMES[mode]:
        report.error("mode_config.min_frames_for_report does not match the capture mode")
    for key in ("invalid_frames", "frames_enqueued", "writer_discarded"):
        if not is_int(stats.get(key)) or stats[key] < 0:
            report.error(f"capture_stats.{key} must be a non-negative integer")
    if manifest["status"] == "completed" and (
        stats.get("frames_enqueued") != n or stats.get("writer_discarded") != 0
    ):
        report.error("completed capture has uncommitted frames")
    if not report.ok():
        return

    masks = [0, 0, 0]
    for i, frame in enumerate(frames):
        label = f"frame {i}"
        if (
            not is_int(frame.get("raw_format")) or not 1 <= frame["raw_format"] <= 8
            or frame["raw_format"] != frames[0]["raw_format"]
        ):
            report.error(f"{label}: invalid or changed raw_format")
        if frame["pose"].get("source") != "ARPose":
            report.error(f"{label}: single_source_v2 requires ARPose")
        if "rgb_timestamp_ns" not in frame:
            report.error(f"{label}: missing rgb_timestamp_ns")
        check_raw_geometry(frame, image, label, report)
        if i < overall_count:
            position = coverage_bin(mode, as_dict(frame.get("coverage")), label, report)
            if position is not None:
                masks[position[0]] |= 1 << position[1]
        else:
            detail_coverage_bin(as_dict(frame.get("coverage")), reference, label, report)
        if not report.ok():
            return
    cells = sum(mask.bit_count() for mask in masks)
    sectors = (masks[0] | masks[1] | masks[2]).bit_count()
    layers = sum(bool(mask) for mask in masks)
    recorded = coverage.get("layer_masks")
    if (
        recorded != masks or not all(is_int(v) for v in recorded)
        or not is_int(coverage.get("cells_hit")) or coverage["cells_hit"] != cells
        or coverage["sectors_hit"] != sectors or coverage["layers_hit"] != layers
        or coverage["sectors_total"] != 12
        or abs(coverage["azimuth_deg"] - 360 * sectors / coverage["sectors_total"]) > 0.01
    ):
        report.error(
            f"quality_summary.coverage disagrees with overall-phase committed bins "
            f"(masks={masks}, cells={cells})"
        )

    rate = sum(not f["quality"]["blur"] for f in frames) / n
    mean = sum(f["quality"]["mean_luma"] for f in frames) / n
    fps = (n - 1) * 1e9 / (frames[-1]["timestamp_ns"] - frames[0]["timestamp_ns"]) if n > 1 else 0
    for key, expected in (("sharpness_pass_rate", rate), ("mean_luma_avg", mean), ("capture_fps", fps)):
        if abs(expected - stats[key]) > 0.01:
            report.error(f"capture_stats.{key} disagrees with committed frames")
    n0 = len(overall_frames)
    if n0:
        rate_overall = sum(not f["quality"]["blur"] for f in overall_frames) / n0
        mean_overall = sum(f["quality"]["mean_luma"] for f in overall_frames) / n0
    else:
        rate_overall = mean_overall = 0.0
    for key, expected in (("sharpness_pass_rate", rate_overall), ("mean_luma_avg", mean_overall)):
        if abs(summary[key] - expected) > 0.01:
            report.error(f"quality_summary.{key} disagrees with overall-phase committed frames")
    band = MIN_FRAMES[mode] <= n0 <= MODE_SPECS[mode]["max_frames"]
    ready = band and (mode == "free" or (mode == "object" and cells == 36))
    if summary["frames_band_ok"] != band or summary.get("coverage_ready") is not ready:
        report.error("quality_summary frames_band_ok or coverage_ready disagrees with committed frames")
    grade = "C"
    if manifest["status"] == "completed" and ready and tracking_ok and rate_overall >= 0.8:
        grade = "A" if rate_overall >= 0.9 else "B"
    if summary["grade"] != grade:
        report.error(f"quality_summary.grade disagrees with committed observations (expected {grade})")


def check_capture_quality_v13(
    manifest: dict[str, Any],
    frames: list[dict[str, Any]],
    context: dict[str, Any],
    layout: dict[str, Any],
    report: Report,
) -> None:
    """Apply the original object quality gate to overall frames, then the detail gates."""
    if manifest.get("capture_profile") != SINGLE_SOURCE:
        report.error("capture quality requires single_source_v2 raw camera observations")
        return
    mode = manifest.get("capture_mode")
    if mode != "object":
        report.error("v1.3 capture quality requires capture_mode=object")
        return
    image, summary, stats = manifest["image_spec"], manifest["quality_summary"], manifest["capture_stats"]
    w, h = image["actual_wh"]
    if max(w, h) < 1440 or min(w, h) < 1080 or image["jpeg_quality"] < 95:
        report.error("capture quality requires at least 1440x1080 RGB and JPEG quality >=95")
    if summary["grade"] not in ("A", "B") or not summary["coverage_ready"] or not summary["tracking_ok"]:
        report.error("capture quality requires grade A/B, complete coverage and continuous tracking")
    if stats.get("quality_candidates"):
        report.notes.append(
            f"candidates={stats['quality_candidates']} blur_rejects={stats['blur_rejects']} "
            f"candidate_sharpness={stats['candidate_sharpness_pass_rate']:.2%} "
            f"committed={len(frames)} committed_sharpness={stats['sharpness_pass_rate']:.2%}"
        )
    if "selection_skips" in stats:
        report.notes.append("selection skips before image checks " + str(stats["selection_skips"]))
    if image.get("orientation_source") == "grid_assumption":
        report.notes.append("image rotation inferred from reference dimensions; verify orientation on the device")
    if manifest["camera_controls"]["focus_mode"] != "AUTO":
        report.warn("focus is fixed or unknown: inspect near-field sharpness on the subject")
    if any(not f["intrinsics"]["distortion_available"] for f in frames):
        report.warn("measured distortion unavailable for one or more images")
    if any(f["rgb_timestamp_ns"] is None for f in frames):
        report.warn("RGB timestamp unavailable: independently verify exposure-to-pose timing")
    anchors = manifest["scene_anchors"]
    if anchors["estimated"]:
        report.warn("estimated anchor: independently verify foreground centring and orbit coverage")
    if anchors.get("method") == "aim_rays":
        fit = anchors["ray_fit"]
        report.notes.append(
            f"overall centre from {fit['rays']} poses, lateral span {fit['baseline_m'] * 100:.1f} cm, "
            f"angular spread {fit['spread_deg']:.1f} deg, ray residual {fit['residual_m'] * 1000:.1f} mm "
            "(not absolute accuracy)"
        )
    hashes = context.get("image_hashes")
    if not isinstance(hashes, list) or len(hashes) != len(frames):
        report.error("capture quality requires per-frame image digests from the bundle")
        return
    overall_frames = layout["overall_frames"]
    detail_frames = layout["detail_frames"]
    n0, nd = len(overall_frames), len(detail_frames)
    overall_hashes = hashes[:n0]
    detail_hashes = hashes[n0:n0 + nd]
    overall_item, detail_item = layout["phase_items"]

    # ---- overall phase: the original object-mode quality gate on overall frames ----
    if not OVERALL_PHASE_MIN_FRAMES <= n0 <= OVERALL_PHASE_MAX_FRAMES:
        report.error(
            f"overall phase has {n0} frames; capture quality requires "
            f"{OVERALL_PHASE_MIN_FRAMES}..{OVERALL_PHASE_MAX_FRAMES}"
        )
    if summary["coverage"].get("cells_hit") != 36:
        report.error(
            f"overall phase covers {summary['coverage'].get('cells_hit')} cells; "
            "capture quality requires all 36"
        )
    anchor = anchors.get("object_anchor_world_xyz")
    if not vector(anchor, 3):
        report.error("valid object_anchor_world_xyz required for orbit screening")
        return
    lower, upper = manifest["mode_config"]["distance_band_m"]
    valid: list[dict[str, Any]] = []
    unseen_anchor = 0
    seen: set[Any] = set()
    for digest, frame in zip(overall_hashes, overall_frames):
        if digest in seen or frame["quality"]["low_light"]:
            continue
        if not lower <= frame["coverage"]["distance_m"] <= upper:
            continue
        if not visible_orbit_anchor(frame, anchor):
            unseen_anchor += 1
            continue
        valid.append(frame)
        seen.add(digest)
    report.notes.append(
        f"overall usable_unique_views={len(valid)}/{n0} "
        f"coverage_cells={summary['coverage']['cells_hit']} grade={summary['grade']}"
    )
    if unseen_anchor:
        report.warn(f"excluded {unseen_anchor} overall frames with inconsistent or out-of-view orbit anchors")
    if len(valid) < MIN_FRAMES["object"]:
        report.error(
            f"only {len(valid)} usable unique overall frames, require {MIN_FRAMES['object']} for object"
        )
    if valid:
        origin = valid[0]["pose_c2w_gl"]["t_xyz"]
        baseline = max(math.dist(origin, f["pose_c2w_gl"]["t_xyz"]) for f in valid)
        if baseline < manifest["mode_config"]["keyframe_translation_m"]:
            report.error("insufficient camera translation: move around the subject instead of turning in place")
    for layer in range(3):
        ring = [f["coverage"] for f in valid if f["coverage"]["layer"] == layer]
        missing = sorted(set(range(12)) - {c["sector"] for c in ring})
        if missing:
            report.error(f"overall layer {layer} missing usable sectors: {missing}")
        azimuths = sorted(c["azimuth_deg"] for c in ring)
        if azimuths:
            gaps = [b - a for a, b in zip(azimuths, azimuths[1:] + [azimuths[0] + 360])]
            if max(gaps) > 45:
                report.error(f"overall layer {layer} largest azimuth gap {max(gaps):.2f} exceeds 45 degrees")

    # ---- detail phase ----
    detail_stats = as_dict(detail_item.get("capture_stats"))
    if nd == 0:
        report.error(
            "capture quality requires a completed detail phase: capture_phases[detail].frames=0"
        )
        return
    if detail_item.get("ready") is not True:
        report.error("capture quality requires capture_phases[detail].ready=true")
    if not DETAIL_PHASE_MIN_FRAMES <= nd <= DETAIL_PHASE_MAX_FRAMES:
        report.error(
            f"detail phase has {nd} frames; capture quality requires "
            f"{DETAIL_PHASE_MIN_FRAMES}..{DETAIL_PHASE_MAX_FRAMES}"
        )
    reference = layout.get("detail_reference")
    detail_anchor = layout.get("detail_anchor")
    dmasks = [0] * DETAIL_LAYERS
    invalid_detail = 0
    for offset, frame in enumerate(detail_frames):
        index = n0 + offset
        position = detail_coverage_bin(
            as_dict(frame.get("coverage")), reference, f"frame {index}", report
        )
        if position is None:
            invalid_detail += 1
        else:
            dmasks[position[0]] |= 1 << position[1]
    cells = sum(mask.bit_count() for mask in dmasks)
    if cells != DETAIL_PHASE_CELLS:
        report.error(
            f"detail phase covers {cells}/{DETAIL_PHASE_CELLS} cells; capture quality requires all 16"
        )
    if invalid_detail:
        report.error(
            f"{invalid_detail} detail frames have invalid coverage (outside the reference fan or "
            "elevation layers)"
        )
    if not vector(detail_anchor, 3) or not is_num(reference):
        report.error("capture quality requires a locked aim_rays detail anchor with reference_azimuth_deg")
        return
    lower, upper = DETAIL_MODE_CONFIG["distance_band_m"]
    valid_detail: list[dict[str, Any]] = []
    unseen_detail = 0
    seen_detail: set[Any] = set()
    for digest, frame in zip(detail_hashes, detail_frames):
        if digest in seen_detail or frame["quality"]["low_light"]:
            continue
        if not lower <= frame["coverage"]["distance_m"] <= upper:
            continue
        if not visible_orbit_anchor(frame, detail_anchor):
            unseen_detail += 1
            continue
        valid_detail.append(frame)
        seen_detail.add(digest)
    if unseen_detail:
        report.error(
            f"{unseen_detail} detail frames have inconsistent or out-of-view detail anchors"
        )
    if len(valid_detail) < DETAIL_PHASE_MIN_FRAMES:
        report.error(
            f"only {len(valid_detail)} usable unique detail frames, require {DETAIL_PHASE_MIN_FRAMES}"
        )
    if valid_detail:
        origin = valid_detail[0]["pose_c2w_gl"]["t_xyz"]
        baseline = max(math.dist(origin, f["pose_c2w_gl"]["t_xyz"]) for f in valid_detail)
        if baseline < DETAIL_MODE_CONFIG["keyframe_translation_m"] - 1e-9:
            report.error(
                "insufficient camera translation in the detail phase: move laterally around the detail anchor"
            )
    report.notes.append(
        f"detail usable_unique_views={len(valid_detail)}/{nd} cells={cells}/{DETAIL_PHASE_CELLS} "
        f"ready={detail_item.get('ready')}"
    )
    candidates = detail_stats.get("quality_candidates")
    candidate_rate = detail_stats.get("candidate_sharpness_pass_rate")
    if is_num(candidate_rate):
        report.notes.append(
            f"detail candidates={candidates} blur_rejects={detail_stats.get('blur_rejects')} "
            f"candidate_sharpness={candidate_rate:.2%}"
        )
    else:
        report.notes.append(
            f"detail candidates={candidates} blur_rejects={detail_stats.get('blur_rejects')} "
            "candidate_sharpness=null"
        )
    if is_int(candidates) and candidates > 0:
        if not is_num(candidate_rate) or candidate_rate < 0.80 - 1e-9:
            report.error(
                f"detail candidate_sharpness_pass_rate={candidate_rate!r} must be >= 0.80 "
                f"(quality_candidates={candidates})"
            )
    phase_detail_anchor = as_dict(layout["phase_items"][1].get("anchor"))
    detail_fit = as_dict(phase_detail_anchor.get("ray_fit"))
    if detail_fit:
        report.notes.append(
            f"detail centre from {detail_fit.get('rays')} poses, lateral span "
            f"{float(detail_fit.get('baseline_m', 0.0)) * 100:.1f} cm, angular spread "
            f"{float(detail_fit.get('spread_deg', 0.0)):.1f} deg, ray residual "
            f"{float(detail_fit.get('residual_m', 0.0)) * 1000:.1f} mm "
            f"(reference azimuth {phase_detail_anchor.get('reference_azimuth_deg')} deg)"
        )


def check_bundle_v13(
    manifest: dict[str, Any],
    frames: list[dict[str, Any]],
    context: dict[str, Any],
    report: Report,
    capture_quality: bool,
) -> None:
    check_manifest_v12(manifest, frames, context, report)
    layout = check_manifest_v13(manifest, frames, context, report)
    frame_phases = check_frame_phases_v13(frames, layout, report)
    reference = layout.get("detail_reference")
    for index, frame in enumerate(frames):
        check_frame_v12(
            frame, index, manifest, report, context,
            phase=frame_phases[index], detail_reference=reference,
        )
    if report.ok():
        check_aggregates_v13(manifest, frames, context, layout, report)
    if report.ok() and capture_quality:
        check_capture_quality_v13(manifest, frames, context, layout, report)


# ---------------------------------------------------------------------------
# Legacy v1.1 downgrade report
# ---------------------------------------------------------------------------


def check_legacy_defects(
    manifest: dict[str, Any],
    frames: list[dict[str, Any]],
    report: Report,
) -> None:
    """Emit one explanatory WARN per v1.2 rule that a v1.1 bundle predates."""
    report.warn(
        "schema_version=gsplat_arengine_capture_v1.1: v1.2-only requirements are "
        "reported as WARN [v1.1 known defect]; use --strict-v1-2 to fail on them"
    )

    missing_protocol = [
        key
        for key in ("capture_mode", "mode_config", "capability_probe", "quality_summary")
        if key not in manifest
    ]
    if missing_protocol:
        report.defect(
            "manifest.json lacks v1.2 protocol fields: " + ", ".join(missing_protocol)
        )

    image_spec = as_dict(manifest.get("image_spec"))
    missing_image = [
        key
        for key in (
            "requested_wh",
            "actual_wh",
            "intrinsics_reference_wh",
            "image_rotation_deg",
            "orientation_source",
            "pose_frame",
            "pose_rotation_deg",
        )
        if key not in image_spec
    ]
    if missing_image:
        report.defect(
            "image_spec lacks v1.2 direction/source fields: " + ", ".join(missing_image)
        )
    capture_config = as_dict(manifest.get("capture_config"))
    missing_config = [
        key
        for key in (
            "display_wh",
            "writer_queue_capacity",
            "imu_start_ns",
            "frame_start_ns",
            "clock_offset_ns",
            "clock_aligned",
        )
        if key not in capture_config
    ]
    if missing_config:
        report.defect(
            "capture_config lacks v1.2 async/clock fields: " + ", ".join(missing_config)
        )
    missing_stats = [
        key
        for key in (
            "capture_fps",
            "preview_fps_avg",
            "update_ms_p50",
            "update_ms_p95",
            "photo_timeouts",
            "depth_attempts",
            "depth_errors",
            "blur_rejects",
            "tracking_pauses",
            "relocalizations",
            "writer_queue_drops",
            "point_count",
            "point_samples_raw",
            "sharpness_pass_rate",
            "mean_luma_avg",
        )
        if key not in as_dict(manifest.get("capture_stats"))
    ]
    if missing_stats:
        report.defect(
            "capture_stats lacks v1.2 fields: " + ", ".join(missing_stats)
        )
    missing_depth = [
        key
        for key in ("supported", "enabled", "attempts", "errors", "error_code")
        if key not in as_dict(manifest.get("depth_spec"))
    ]
    if missing_depth:
        report.defect(
            "depth_spec lacks v1.2 capability/error fields: " + ", ".join(missing_depth)
        )
    if "samples_raw" not in as_dict(manifest.get("point_cloud")):
        report.defect("point_cloud lacks v1.2 samples_raw")
    missing_imu = [
        key
        for key in ("start_ns", "clock_aligned")
        if key not in as_dict(manifest.get("imu_spec"))
    ]
    if missing_imu:
        report.defect(
            "imu_spec lacks v1.2 clock-alignment fields: " + ", ".join(missing_imu)
        )

    focus = as_dict(manifest.get("camera_controls")).get("focus_mode")
    if focus != "AUTO":
        report.defect(
            f"camera_controls.focus_mode={focus!r}; v1.1 used FIXED (focus at infinity), "
            "which blurs near objects; object/portrait/room must use AUTO"
        )
    if frames:
        first = frames[0]
        intrinsics = as_dict(first.get("intrinsics"))
        image_wh = as_wh(first.get("image_wh"))
        reference_wh = as_wh(intrinsics.get("reference_wh"))
        rotation = intrinsics.get("rotation_deg_applied")
        scaled = intrinsics.get("scaled")
        if image_wh is not None and reference_wh is not None:
            rotated = (
                (reference_wh[1], reference_wh[0])
                if rotation in (90, 270)
                else reference_wh
            )
            scale_x = image_wh[0] / rotated[0]
            scale_y = image_wh[1] / rotated[1]
            if abs(scale_x - scale_y) / max(scale_x, scale_y) > 0.02:
                report.defect(
                    "intrinsics.reference_wh="
                    f"{list(reference_wh)} with rotation={rotation} cannot derive "
                    f"image_wh={list(image_wh)} (scale_x={scale_x:.3f}, "
                    f"scale_y={scale_y:.3f}); the principal point is in the wrong frame"
                )
        if scaled is not True:
            report.defect(
                "intrinsics.scaled=false and image_rotation_deg is not recorded; intrinsics "
                "were not rotated/scaled to the encoded image"
            )

        missing_frame = [
            key
            for key in V11_KNOWN_DEFECT_FIELDS
            if key not in first
        ]
        if missing_frame:
            report.defect(
                "frames.jsonl lacks v1.2 fields: " + ", ".join(missing_frame)
            )

        zero_latency = all(
            frame.get("photo_callback_latency_ns") == 0
            for frame in frames
            if isinstance(frame, dict)
        )
        if zero_latency:
            report.defect(
                "photo_callback_latency_ns is 0 on every frame and photo_latency_ms_* is 0; "
                "the photo request/callback distinction is not recorded"
            )
        if (
            image_spec.get("source") == "arengine_photo_capi"
            and capture_config.get("photo_stream_mode") is True
            and zero_latency
        ):
            report.defect(
                "image_spec.source/photo_stream_mode claim the 2K photo path while the photo "
                "latency is 0; source and fallback flags are not trustworthy"
            )

        if capture_config.get("preview_wh") is not None and "display_wh" not in capture_config:
            preview = as_wh(capture_config.get("preview_wh"))
            if preview is not None and preview[0] < preview[1]:
                report.defect(
                    "capture_config.preview_wh looks like the portrait screen size, not the AR "
                    "preview size (display_wh is missing)"
                )
        if image_wh is not None and reference_wh is not None and rotation is None:
            report.defect(
                "frames.jsonl has no image_rotation_deg / rotation_deg_applied, so image, "
                "intrinsics and pose orientation cannot be checked for self-consistency"
            )

        zero_depth_timestamp = any(
            isinstance(frame, dict)
            and frame.get("depth_path") is None
            and frame.get("depth_timestamp_ns") == 0
            for frame in frames
        )
        if zero_depth_timestamp:
            report.defect(
                "depth_timestamp_ns=0 is used for frames without depth; v1.2 requires null "
                "instead of a fake zero"
            )

        not_tracking = [
            frame.get("tracking_state")
            for frame in frames
            if isinstance(frame, dict) and frame.get("tracking_state") != "TRACKING"
        ]
        if not_tracking:
            report.defect(
                f"{len(not_tracking)} frame(s) are not TRACKING; PAUSED/STOPPED frames must be "
                "filtered or the tracking reason must be recorded"
            )

        keyframes = [
            as_dict(frame.get("motion_quality")).get("is_keyframe")
            for frame in frames
            if isinstance(frame, dict)
        ]
        if keyframes and all(value is True for value in keyframes):
            report.defect(
                "motion_quality.is_keyframe is constant true; the v1.1 writer cannot prove the "
                "flag reflects real keyframe decisions"
            )
        if any(as_dict(frame.get("camera_meta")).get("focus_mode") == "FIXED" for frame in frames):
            report.defect("frame camera_meta.focus_mode=FIXED is the v1.1 near-focus bug")

    if "loop_closed" in manifest and manifest.get("loop_closed") is False:
        report.defect(
            "manifest.loop_closed is hard-coded false; room-mode loop closure is not measured"
        )


# ---------------------------------------------------------------------------
# PLY / IMU payload checks (both schemas)
# ---------------------------------------------------------------------------


def check_ply(bundle: Path, manifest: dict[str, Any], report: Report) -> None:
    point_cloud = as_dict(manifest.get("point_cloud"))
    present = point_cloud.get("present")
    if present is True:
        path_value = point_cloud.get("path", "dense_points.ply")
        ply_path = resolve_in_bundle(bundle, path_value)
        if ply_path is None:
            report.error("point_cloud.path escapes the bundle")
            return
        if not ply_path.is_file() or ply_path.stat().st_size == 0:
            report.error(f"point cloud missing or empty: {ply_path.name}")
            return
        data = ply_path.read_bytes()
        header_end = data.find(b"end_header\n")
        if header_end < 0 or not data.startswith(b"ply\n"):
            report.error("dense_points.ply is not a valid PLY")
            return
        header = data[: header_end + len(b"end_header\n")].decode("ascii", errors="replace")
        vertex_count = None
        for line in header.splitlines():
            if line.startswith("element vertex "):
                try:
                    vertex_count = int(line.split()[-1])
                except ValueError:
                    vertex_count = None
        if vertex_count is None or vertex_count <= 0:
            report.error("dense_points.ply has no vertices")
            return
        expected = header_end + len(b"end_header\n") + vertex_count * 19
        if len(data) != expected:
            report.error(
                f"dense_points.ply size {len(data)} != expected {expected} for "
                f"{vertex_count} vertices"
            )
        elif "format binary_little_endian 1.0" not in header:
            report.error("dense_points.ply format must be binary_little_endian 1.0")
        else:
            payload = memoryview(data)[header_end + len(b"end_header\n"):]
            for x, y, z, _, _, _, confidence in struct.iter_unpack("<fffBBBf", payload):
                if not 0 <= confidence <= 1 or not all(map(math.isfinite, (x, y, z))):
                    report.error("dense_points.ply contains invalid coordinates or confidence")
                    break
        if point_cloud.get("num_points") != vertex_count:
            report.error("manifest.point_cloud.num_points does not match PLY header")
        if vertex_count * 19 > 200 * 1024 * 1024:
            report.warn("dense_points.ply is larger than 200 MB")
    elif present is False:
        if (bundle / "dense_points.ply").exists():
            report.defect("point_cloud.present=false but dense_points.ply exists")


def check_imu_file(bundle: Path, manifest: dict[str, Any], report: Report) -> None:
    imu_spec = as_dict(manifest.get("imu_spec"))
    present = imu_spec.get("present")
    if present is True:
        path_value = imu_spec.get("path", "imu.csv")
        imu_path = resolve_in_bundle(bundle, path_value)
        if imu_path is None:
            report.error("imu_spec.path escapes the bundle")
            return
        if not imu_path.is_file() or imu_path.stat().st_size == 0:
            report.error(f"imu.csv missing or empty: {imu_path.name}")
            return
        try:
            lines = imu_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as exc:
            report.error(f"cannot read imu.csv: {exc}")
            return
        if not lines or lines[0].strip() != "timestamp_ns,sensor,x,y,z":
            report.error("imu.csv header must be timestamp_ns,sensor,x,y,z")
        data_rows = 0
        previous: dict[str, int] = {}
        for line_number, line in enumerate(lines[1:], start=2):
            if not line.strip():
                continue
            parts = line.split(",")
            if len(parts) != 5:
                report.error(f"imu.csv line {line_number}: expected 5 columns")
                continue
            if parts[1] not in ("accel", "gyro"):
                report.error(f"imu.csv line {line_number}: sensor must be accel/gyro")
            try:
                ts = int(parts[0])
                if ts <= previous.get(parts[1], 0):
                    report.error(f"imu.csv line {line_number}: invalid or repeated sensor timestamp")
                previous[parts[1]] = ts
                if not all(math.isfinite(float(value)) for value in parts[2:]):
                    report.error(f"imu.csv line {line_number}: non-finite sample")
                if data_rows == 0 and imu_spec.get("start_ns") not in (None, ts):
                    report.defect("imu.csv first timestamp disagrees with imu_spec.start_ns")
            except ValueError:
                report.error(f"imu.csv line {line_number}: numeric parse failed")
            data_rows += 1
        if data_rows == 0:
            report.error("imu.csv has no data rows")
    elif present is False:
        if (bundle / "imu.csv").exists():
            report.defect("imu_spec.present=false but imu.csv exists")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def validate(bundle: Path, strict: bool = False, capture_quality: bool = False) -> Report:
    report = Report("unknown", strict or capture_quality)
    try:
        return _validate(bundle.resolve(), report, capture_quality)
    except (OSError, ValueError, OverflowError, RecursionError, RuntimeError) as exc:
        report.error(f"invalid bundle: {exc}")
        return report


def _validate(bundle: Path, report: Report, capture_quality: bool) -> Report:
    manifest_path = bundle / "manifest.json"
    frames_path = bundle / "frames.jsonl"
    if not all(p.resolve().is_relative_to(bundle) for p in (manifest_path, frames_path)):
        report.error("manifest.json and frames.jsonl must reside inside the bundle")
        return report
    if not manifest_path.is_file():
        report.error("manifest.json is missing")
        return report
    if not frames_path.is_file():
        report.error("frames.jsonl is missing")
        return report
    try:
        manifest = parse_record(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        report.error(f"manifest.json is invalid: {exc}")
        return report
    if not isinstance(manifest, dict):
        report.error("manifest.json must contain a JSON object")
        return report

    schema = str(manifest.get("schema_version", ""))
    if schema == SCHEMA_V12:
        report.schema = "v1.2"
    elif schema == SCHEMA_V13:
        report.schema = "v1.3"
    elif schema == SCHEMA_V11:
        report.schema = "v1.1"
    elif schema.startswith(SCHEMA_PREFIX):
        report.error(
            f"unsupported schema_version: {schema!r} "
            f"(expected {SCHEMA_V11}, {SCHEMA_V12} or {SCHEMA_V13})"
        )
    else:
        report.error(f"unexpected schema_version: {schema!r}")

    frames: list[dict[str, Any]] = []
    try:
        with frames_path.open("r", encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, start=1):
                if manifest.get("capture_profile") == SINGLE_SOURCE and not line.endswith("\n"):
                    report.error(f"frames.jsonl line {line_number} missing journal terminator")
                line = line.strip()
                if not line:
                    continue
                try:
                    value = parse_record(line)
                except ValueError as exc:
                    report.error(f"frames.jsonl line {line_number} is invalid: {exc}")
                    continue
                frames.append(value)
    except OSError as exc:
        report.error(f"cannot read frames.jsonl: {exc}")
        return report

    check_manifest_common(manifest, report)
    context = check_frames_common(bundle, frames, manifest, report)

    num_frames = manifest.get("num_frames")
    if not is_int(num_frames) or num_frames != len(frames):
        report.error(
            f"manifest.num_frames={num_frames!r} but frames.jsonl has {len(frames)}"
        )
    if not frames:
        report.error("frames.jsonl has no frames")
        check_ply(bundle, manifest, report)
        check_imu_file(bundle, manifest, report)
        return report

    capture_stats = as_dict(manifest.get("capture_stats"))
    if isinstance(manifest.get("capture_stats"), dict):
        if capture_stats.get("frames") != num_frames:
            report.error("capture_stats.frames does not match num_frames")

    first = frames[0]
    first_image_wh = as_wh(first.get("image_wh"))
    image_spec = as_dict(manifest.get("image_spec"))
    if first_image_wh is not None:
        if image_spec.get("width") != first_image_wh[0] or image_spec.get("height") != first_image_wh[1]:
            report.error(
                "manifest.image_spec width/height does not match first frame image_wh"
            )

    check_ply(bundle, manifest, report)
    check_imu_file(bundle, manifest, report)

    if report.schema == "v1.2":
        check_manifest_v12(manifest, frames, context, report)
        for index, frame in enumerate(frames):
            check_frame_v12(frame, index, manifest, report, context)
        if report.ok():
            check_aggregates(manifest, frames, context, report)
        if report.ok() and capture_quality:
            check_capture_quality(manifest, frames, context, report)
    elif report.schema == "v1.3":
        check_bundle_v13(manifest, frames, context, report, capture_quality)
    elif report.schema == "v1.1":
        check_legacy_defects(manifest, frames, report)
    else:
        # Unknown schema: still apply the v1.2 rules so the report explains the
        # contract gaps instead of stopping at the version error.
        check_manifest_v12(manifest, frames, context, report)
        for index, frame in enumerate(frames):
            check_frame_v12(frame, index, manifest, report, context)

    return report


def inspect_interrupted(bundle: Path) -> int:
    """Read complete journal records without promoting or rewriting a partial bundle."""
    bundle = bundle.resolve()
    report = Report()
    rows: list[dict[str, Any]] = []
    prefix = 0
    try:
        journal = resolve_in_bundle(bundle, "frames.jsonl")
        if journal is None or not journal.is_file():
            raise ValueError("missing or unsafe frames.jsonl")
        # A terminated JSONL record is the writer's commit boundary. Stop at
        # the first broken record even if later files happen to be readable.
        with journal.open("rb") as handle:
            for number, line in enumerate(handle, start=1):
                if not line.endswith(b"\n"):
                    report.error(f"frames.jsonl line {number}: unterminated journal record")
                    break
                try:
                    rows.append(parse_record(line.decode("utf-8")))
                except ValueError as exc:
                    report.error(f"frames.jsonl line {number}: {exc}")
                    break
        context = check_frames_common(bundle, rows, {}, report)
        prefix = context["readable_prefix"]
        for path in bundle.iterdir():
            if path.suffix in (".part", ".tmp"):
                report.warn(f"uncommitted file {path.name}")
    except (ValueError, OSError, OverflowError, RuntimeError) as exc:
        report.error(str(exc))
    print(f"INSPECT  readable_prefix={prefix} parsed_rows={len(rows)}")
    for issue in report.errors + report.warnings:
        print(f"ISSUE  {issue}")
    print("INFO  Only complete rows, pose structure and payloads were checked. "
          "Original files unchanged. Inspection never grants a validation pass.")
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Validate a HarmonyOS AR Engine capture bundle "
            "(spec v1.1 / contract v1.2 / contract v1.3 two-phase)."
        )
    )
    parser.add_argument("bundle", type=Path, help="capture_<object>_<timestamp> directory")
    parser.add_argument(
        "--capture-quality", action="store_true",
        help="check completed single-source capture, image quality, framing and coverage",
    )
    parser.add_argument(
        "--for-reconstruction", action="store_true", dest="capture_quality", help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--strict-v1-2",
        action="store_true",
        dest="strict_v1_2",
        help=(
            "require a completed v1.2 or v1.3 bundle (strict integrity: structure, "
            "statistics, phases and files) and promote legacy defects to errors"
        ),
    )
    parser.add_argument(
        "--strict-v1-3",
        action="store_true",
        dest="strict_v1_3",
        help=(
            "synonym for --strict-v1-2 that documents intent for v1.3 two-phase bundles "
            "(accepts v1.1/v1.2/v1.3; v1.1 still fails)"
        ),
    )
    parser.add_argument(
        "--inspect-interrupted", action="store_true",
        help="read-only diagnostic of the complete frame prefix, never a validation pass (exit 1)",
    )
    args = parser.parse_args(argv)
    strict = args.strict_v1_2 or args.strict_v1_3
    if args.inspect_interrupted and (strict or args.capture_quality):
        parser.error("--inspect-interrupted cannot be used with validation gates")
    if not args.bundle.is_dir():
        print(f"error: not a directory: {args.bundle}", file=sys.stderr)
        return 2

    if Image is None:
        print("error: Pillow is required for full image decoding (python -m pip install Pillow)", file=sys.stderr)
        return 2
    if args.inspect_interrupted:
        return inspect_interrupted(args.bundle)
    report = validate(args.bundle, strict=strict, capture_quality=args.capture_quality)
    for note in report.notes:
        print(f"INFO  {note}")
    for warning in report.warnings:
        print(f"WARN  {warning}")
    for error in report.errors:
        print(f"ERROR {error}")
    if report.ok():
        if report.warnings:
            print(
                f"OK    {args.bundle} (schema={report.schema}, "
                f"{len(report.warnings)} warning(s))"
            )
        else:
            print(f"OK    {args.bundle} (schema={report.schema})")
        return 0
    print(
        f"FAIL  {args.bundle} ({len(report.errors)} error(s), "
        f"{len(report.warnings)} warning(s), schema={report.schema})"
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
