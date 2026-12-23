import re
from datetime import datetime

from PIL import Image

from scripts import audit_capture_bundle as kpi_audit
from scripts import validate_capture as contract

from .core import Problem

VERSION = "capture-v1.1+single_source_v2+v1.3+kpi-audit1"
I64 = 2**63 - 1
TIMESTAMPS = ("timestamp_ns", "rgb_timestamp_ns", "depth_timestamp_ns", "photo_request_ns",
              "photo_callback_ns", "photo_latency_ns")


class Rejected(Problem):
    def __init__(self, message, **details):
        super().__init__(422, "INVALID_CAPTURE", message, details)


def validation_kind(purpose, schema):
    if purpose != "archive":
        return "diagnostic"
    if schema == contract.SCHEMA_V13:
        return "strict-v1-3"
    if schema == contract.SCHEMA_V12:
        return "strict-v1-2"
    return "unknown"


def manifest_schema(bundle):
    """Best-effort schema_version of a raw manifest for failure attribution."""
    try:
        manifest = record((bundle / "manifest.json").read_bytes(), "manifest.json")
    except (Rejected, OSError):
        return None
    if not isinstance(manifest, dict):
        return None
    schema = manifest.get("schema_version")
    return schema if isinstance(schema, str) else None


def unexpected_failure(purpose, bundle):
    """Rejected marker for validator crashes, tagged with the bundle's schema kind."""
    error = Rejected("Malformed capture data")
    error.validation_kind = validation_kind(purpose, manifest_schema(bundle))
    return error


def recorded_kind(purpose, error):
    """Validation kind recorded for a terminal upload failure.

    Failures carry the kind determined at validation time; any untagged failure
    is archived as an unknown schema rather than claiming strict-v1-2.
    """
    return getattr(error, "validation_kind", None) or validation_kind(purpose, None)


def record(data, path, **details):
    try:
        return contract.parse_record(data.decode("utf-8"))
    except (ValueError, RecursionError):
        raise Rejected("Expected UTF-8 JSON with unique fields and finite numbers", path=path, **details) from None


def valid_text(value):
    try:
        return isinstance(value, str) and "\0" not in value and bool(value.encode("utf-8"))
    except UnicodeEncodeError:
        return False


def check_metadata_strings(value):
    if isinstance(value, str):
        if value and not valid_text(value):
            raise Rejected("Manifest contains unsupported Unicode", path="manifest.json")
    elif isinstance(value, dict):
        for name, item in value.items():
            check_metadata_strings(name)
            check_metadata_strings(item)
    elif isinstance(value, list):
        for item in value:
            check_metadata_strings(item)


def timestamp(value, *, optional, minimum=1):
    return (optional and value is None) or (type(value) is int and minimum <= value <= I64)


def preflight(bundle, files, purpose, settings):
    manifest = record((bundle / "manifest.json").read_bytes(), "manifest.json")
    try:
        check_metadata_strings(manifest)
    except RecursionError:
        raise Rejected("Manifest is nested too deeply", path="manifest.json") from None
    status = "completed" if purpose == "archive" else "aborted"
    if (manifest.get("schema_version") not in (contract.SCHEMA_V12, contract.SCHEMA_V13)
            or manifest.get("capture_profile") != contract.SINGLE_SOURCE
            or manifest.get("status") != status):
        raise Rejected("Capture profile, schema or status is incompatible with this upload", path="manifest.json")
    source = manifest.get("session_id")
    mode = manifest.get("capture_mode")
    if not valid_text(source) or len(source) > 255 or mode not in ("object", "portrait", "room", "free"):
        raise Rejected("Invalid session_id or capture_mode", path="manifest.json")
    try:
        captured = datetime.fromisoformat(manifest["created_at_utc"])
        if captured.utcoffset() is None or captured.utcoffset().total_seconds() != 0:
            raise ValueError()
    except (KeyError, TypeError, ValueError):
        raise Rejected("Invalid created_at_utc", path="manifest.json") from None

    paths = {file["path"] for file in files}
    required = {"manifest.json", "frames.jsonl"}
    frames = []
    with (bundle / "frames.jsonl").open("rb") as journal:
        while line := journal.readline(256 * 1024 + 1):
            index = len(frames)
            where = {"path": "frames.jsonl", "line": index + 1, "frame_id": index}
            if index >= settings.max_files or len(line) > 256 * 1024 or not line.endswith(b"\n"):
                raise Rejected("Frame line exceeds limits or has no terminating newline", **where)
            frame = record(line, "frames.jsonl", line=index + 1)
            if type(frame.get("frame_id")) is not int or frame["frame_id"] != index:
                raise Rejected("Frame IDs must be contiguous from zero", **where)
            for field in TIMESTAMPS:
                if not timestamp(frame.get(field), optional=field != "timestamp_ns",
                                 minimum=0 if field.startswith("photo_") else 1):
                    raise Rejected(f"{field} is outside its signed 64-bit range", **where)
            for kind, folder, extension in (("image", "images", "jpg"), ("depth", "depth", "png"),
                                             ("confidence", "confidence", "png")):
                reference = frame.get(f"{kind}_path")
                if reference is None and kind != "image":
                    continue
                expected = f"{folder}/frame_{index:06}.{extension}"
                if reference != expected or expected not in paths:
                    raise Rejected("Missing or mismatched frame reference", expected=expected, **where)
                if kind == "confidence" and frame.get("depth_path") is None:
                    raise Rejected("Confidence requires depth", **where)
                dimensions = contract.as_wh(frame.get("image_wh" if kind == "image" else "depth_wh"))
                if not dimensions or dimensions[0] * dimensions[1] > settings.max_pixels:
                    raise Rejected("Invalid declared image dimensions", path=expected, frame_id=index)
                try:
                    with Image.open(bundle / expected, formats=["JPEG" if kind == "image" else "PNG"]) as image:
                        if image.size != dimensions:
                            raise ValueError()
                except (OSError, ValueError, Image.DecompressionBombError):
                    raise Rejected("Image does not match declared format or dimensions",
                                   path=expected, frame_id=index) from None
                required.add(expected)
            frames.append(frame)
    stats = contract.as_dict(manifest.get("capture_stats"))
    count = len(frames)
    if any(type(value) is not int or value != count for value in (manifest.get("num_frames"), stats.get("frames"))):
        raise Rejected("Committed frame count differs from journal", path="manifest.json", journal_frames=count)
    if purpose == "archive" and (count == 0 or "error" not in manifest or manifest["error"] is not None
            or type(stats.get("frames_enqueued")) is not int or stats["frames_enqueued"] != count
            or type(stats.get("writer_discarded")) is not int or stats["writer_discarded"] != 0):
        raise Rejected("Capture has not finished cleanly", path="manifest.json")
    for field in ("error", "stop_tracking_reason"):
        value = manifest.get(field)
        if value is not None and (not isinstance(value, str) or len(value) > 4096):
            raise Rejected(f"Invalid {field}", path="manifest.json")
    imu = contract.as_dict(manifest.get("imu_spec"))
    present = imu.get("present")
    if type(present) is not bool or (present and imu.get("path") != "imu.csv"):
        raise Rejected("IMU declaration is invalid", path="manifest.json")
    if present:
        required.add("imu.csv")
    if paths != required:
        raise Rejected("Inventory differs from files referenced by the bundle",
                       missing=sorted(required - paths)[:40], extra=sorted(paths - required)[:40])
    if present:
        if not timestamp(imu.get("start_ns"), optional=True):
            raise Rejected("Invalid IMU start_ns", path="manifest.json")
        try:
            with (bundle / "imu.csv").open(encoding="utf-8") as csv:
                for line_number, line in enumerate(csv, 1):
                    if line_number == 1 or not line.strip():
                        continue
                    token = line.split(",", 1)[0]
                    if not re.fullmatch("[0-9]{1,19}", token) or not timestamp(int(token), optional=False):
                        raise Rejected("Invalid IMU timestamp", path="imu.csv", line=line_number)
        except UnicodeError:
            raise Rejected("IMU must be UTF-8", path="imu.csv") from None
    return manifest, captured, frames


def audit_summary(bundle):
    """Compact reconstruction-readiness audit (issue section 4 KPI table).

    Advisory metadata: strict validation still decides admission, while
    training_ready only tells consumers whether every MUST KPI is verified.
    The audit must never block an otherwise valid upload.
    """
    try:
        report = kpi_audit.audit_bundle(bundle)
    except Exception:  # noqa: BLE001 - audit is advisory and must stay fail-closed
        return {"training_ready": False, "summary": {}, "reasons": ["audit failed"],
                "must_fail": [], "must_unknown": []}
    kpis = report.get("kpis") if isinstance(report.get("kpis"), list) else []
    reasons = report.get("reasons") if isinstance(report.get("reasons"), list) else []
    summary = report.get("summary") if isinstance(report.get("summary"), dict) else {}

    def ids(status):
        return [str(item.get("id")) for item in kpis
                if isinstance(item, dict) and item.get("level") == kpi_audit.MUST
                and item.get("status") == status]

    return {"training_ready": report.get("training_ready") is True,
            "summary": summary,
            "reasons": [str(reason)[:200] for reason in reasons[:20]],
            "must_fail": ids(kpi_audit.FAIL),
            "must_unknown": ids(kpi_audit.UNKNOWN)}


def validate(bundle, files, purpose, settings):
    try:
        manifest, captured, frames = preflight(bundle, files, purpose, settings)
    except Rejected as error:
        # Tag the failure so worker.py records the same strict-v1-* kind that a
        # successful bundle of this schema would get. Preflight failures happen
        # before the schema is trusted, so re-read the raw manifest if possible;
        # unknown schemas are recorded as "unknown".
        error.validation_kind = validation_kind(purpose, manifest_schema(bundle))
        raise
    schema = manifest.get("schema_version")
    kind = validation_kind(purpose, schema)
    if purpose == "archive":
        report = contract.validate(bundle, strict=True)
    else:
        report = contract.Report("v1.3" if schema == contract.SCHEMA_V13 else "v1.2", strict=True)
        context = contract.check_frames_common(bundle, frames, manifest, report)
        contract.check_imu_spec_v12(manifest, report)
        contract.check_imu_file(bundle, manifest, report)
        if context["readable_prefix"] < len(frames):
            report.error(f"journal readable prefix ends after {context['readable_prefix']} frames")
    if not report.ok():
        failure = Rejected("Capture validation failed", errors=[error[:400] for error in report.errors[:40]],
                           warnings=[warning[:400] for warning in report.warnings[:40]])
        failure.validation_kind = kind
        raise failure
    audit = audit_summary(bundle)
    summary = {"kind": kind,
               "validator_version": VERSION, "result": "passed", "errors": [],
               "warnings": [warning[:400] for warning in report.warnings[:40]],
               "training_ready": audit["training_ready"], "audit": audit}
    return manifest, captured, frames, summary
