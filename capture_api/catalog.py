import re
import unicodedata
from datetime import datetime, timezone
from uuid import uuid4

from flask import Blueprint, g, request
from psycopg2.errors import UniqueViolation

from scripts import validate_capture as contract

from .app import data, pagination, require_dataset, services
from .core import ROLES, Problem, exact_keys, identifier, invalid, missing

bp = Blueprint("catalog", __name__, url_prefix="/v1")
STATS = """
    SELECT COUNT(*) FILTER (WHERE capture_status='completed') AS capture_count,
           COALESCE(SUM(num_frames) FILTER (WHERE capture_status='completed'),0)::bigint AS frame_count,
           COALESCE(SUM(total_bytes) FILTER (WHERE capture_status='completed'),0)::bigint AS total_bytes,
           MAX(published_at) FILTER (WHERE capture_status='completed') AS latest_received_at,
           COUNT(*) FILTER (WHERE capture_status='aborted') AS diagnostic_count
    FROM capture.sessions WHERE dataset_id=%s AND published_at IS NOT NULL AND deleted_at IS NULL
"""
SESSION_COLUMNS = """
    s.capture_id, s.dataset_id, s.folder_id, s.title, s.source_session_id, s.capture_status,
    s.captured_at, s.mode, s.num_frames, s.grade, s.total_bytes, s.integrity_state, s.published_at,
    s.deleted_at, s.version, p.state AS preview_state
"""
SCHEMA_VERSIONS = """
    SELECT DISTINCT s.manifest->>'schema_version' AS schema_version
    FROM capture.sessions s
    WHERE s.dataset_id=%s AND s.published_at IS NOT NULL AND s.deleted_at IS NULL
      AND s.capture_status='completed' AND s.manifest->>'schema_version' IS NOT NULL
"""
KNOWN_SCHEMAS = (contract.SCHEMA_V11, contract.SCHEMA_V12, contract.SCHEMA_V13)


def summarize_schema_versions(versions):
    """Return (latest, present) for the dataset's published completed bundles.

    present lists distinct non-empty schema versions in ascending contract order
    (recognized versions first, then unrecognized strings lexicographically);
    latest is the highest present version or None when none is recorded.
    """
    present = {value for value in versions if isinstance(value, str) and value}
    order = {value: index for index, value in enumerate(KNOWN_SCHEMAS)}
    ordered = sorted(present, key=lambda value: (0, order[value]) if value in order else (1, value))
    return (ordered[-1] if ordered else None, ordered)


def coverage_goal_cells(goal):
    """Required coverage cell count of a mode_config.coverage_goal object."""
    if not isinstance(goal, dict):
        return None
    cells = goal.get("cells_required")
    if type(cells) is int and cells >= 0:
        return cells
    sectors, layers = goal.get("sector_count"), goal.get("elevation_layers")
    if type(sectors) is int and type(layers) is int and sectors >= 0 and layers >= 0:
        return sectors * layers
    return None


def training_readiness(validation):
    """Project the advisory KPI audit stored in an upload's validation summary.

    Returns null training_ready when no audit was recorded (failed or legacy
    uploads), and a bounded reason list for display.
    """
    audit = validation.get("audit") if isinstance(validation, dict) else None
    if not isinstance(audit, dict):
        return {"training_ready": None, "audit_reasons": []}
    ready = audit.get("training_ready")
    reasons = audit.get("reasons")
    clean = ([reason[:200] for reason in reasons[:20] if isinstance(reason, str)]
             if isinstance(reasons, list) else [])
    return {"training_ready": ready if isinstance(ready, bool) else None,
            "audit_reasons": clean}


def detail_phase_summary(manifest):
    """Catalog fields for the v1.3 detail phase recorded in a manifest.

    A v1.2 or unreadable manifest reports detail_started=False with null detail
    fields. A v1.3 manifest keeps its detail phase even with 0 frames, so
    detail_ready mirrors the recorded phase readiness (False when not a bool).
    """
    source = manifest if isinstance(manifest, dict) else {}
    schema = source.get("schema_version")
    detail = None
    phases = source.get("capture_phases")
    if isinstance(phases, list):
        for item in phases:
            if isinstance(item, dict) and item.get("phase") == "detail":
                detail = item
                break
    summary = {
        "schema_version": schema if isinstance(schema, str) and schema else None,
        "detail_started": detail is not None,
        "detail_frames": None,
        "detail_target_frames": None,
        "detail_max_frames": None,
        "detail_ready": None,
        "detail_cells_hit": None,
        "detail_cells_total": None,
    }
    if detail is None:
        return summary
    frames = detail.get("frames")
    summary["detail_frames"] = frames if type(frames) is int and frames >= 0 else None
    summary["detail_ready"] = detail.get("ready") if isinstance(detail.get("ready"), bool) else False
    config = detail.get("mode_config")
    if isinstance(config, dict):
        target, maximum = config.get("target_frames"), config.get("max_frames")
        summary["detail_target_frames"] = target if type(target) is int and target >= 0 else None
        summary["detail_max_frames"] = maximum if type(maximum) is int and maximum >= 0 else None
    coverage = detail.get("coverage")
    if isinstance(coverage, dict):
        hit = coverage.get("cells_hit")
        summary["detail_cells_hit"] = hit if type(hit) is int and hit >= 0 else None
        sectors, layers = coverage.get("sectors_total"), coverage.get("layers_total")
        if type(sectors) is int and type(layers) is int and sectors >= 0 and layers >= 0:
            summary["detail_cells_total"] = sectors * layers
    if summary["detail_cells_total"] is None and isinstance(config, dict):
        summary["detail_cells_total"] = coverage_goal_cells(config.get("coverage_goal"))
    return summary


def text(value, field, limit, empty=False):
    if not isinstance(value, str):
        raise invalid(f"{field} must be text")
    normalized = unicodedata.normalize("NFC", value.strip())
    try:
        normalized.encode("utf-8")
    except UnicodeError:
        raise invalid(f"{field} contains invalid Unicode") from None
    if len(normalized) > limit or (not empty and not normalized) or "\0" in normalized:
        raise invalid(f"Invalid {field}", max_length=limit)
    return normalized


def folder_name(value):
    name = text(value, "name", 120)
    if name in (".", "..") or "/" in name or "\\" in name or any(ord(c) < 32 for c in name):
        raise invalid("Folder name cannot contain separators, dot segments or control characters")
    return name


def body_folder(value, field):
    return None if value is None else identifier(value, field)


def query_folder(field):
    value = request.args.get(field)
    return None if value in (None, "root") else identifier(value, field)


def check_version(row):
    match = re.fullmatch(r'(?:"([0-9]{1,19})"|([0-9]{1,19}))', request.headers.get("If-Match", ""))
    if not match:
        raise Problem(428, "VERSION_REQUIRED", "Send the current version in If-Match")
    if int(match[1] or match[2]) != row["version"]:
        raise Problem(412, "VERSION_MISMATCH", "Reload this record and retry", {"version": row["version"]})


def revise(cur, dataset_id):
    cur.execute("UPDATE capture.datasets SET revision=revision+1 WHERE dataset_id=%s", (dataset_id,))


def require_folder(cur, dataset_id, folder_id):
    cur.execute("SELECT * FROM capture.folders WHERE dataset_id=%s AND folder_id=%s", (dataset_id, folder_id))
    row = cur.fetchone()
    if row is None:
        raise missing()
    return row


def breadcrumb(cur, dataset_id, folder_id):
    if folder_id is None:
        return []
    cur.execute("""
        WITH RECURSIVE trail AS (
            SELECT folder_id, parent_id, name, 0 AS depth FROM capture.folders
            WHERE dataset_id=%s AND folder_id=%s
            UNION ALL
            SELECT f.folder_id, f.parent_id, f.name, trail.depth+1
            FROM capture.folders f JOIN trail ON f.folder_id=trail.parent_id WHERE f.dataset_id=%s
        )
        SELECT folder_id, name FROM trail ORDER BY depth DESC
    """, (dataset_id, folder_id, dataset_id))
    return cur.fetchall()


def dataset_summary(cur, row):
    fields = {k: row[k] for k in ("dataset_id", "slug", "title", "description", "revision", "role")}
    cur.execute(STATS, (row["dataset_id"],))
    fields["stats"] = cur.fetchone()
    return fields


@bp.get("/datasets")
def datasets():
    with services().db.cursor() as cur:
        cur.execute("""
            SELECT d.*, m.role FROM capture.datasets d JOIN capture.members m USING (dataset_id)
            WHERE m.subject_id=%s ORDER BY d.slug
        """, (g.subject,))
        return {"items": [dataset_summary(cur, row) for row in cur.fetchall()]}


@bp.route("/datasets/<slug>", methods=["GET", "PATCH"])
def dataset(slug):
    with services().db.cursor() as cur:
        modify = request.method == "PATCH"
        change = data() if modify else {}
        ds = require_dataset(cur, slug=slug, minimum="manager" if modify else "viewer", lock=modify)
        if modify:
            exact_keys(change, (), ("title", "description"))
            if not change:
                raise invalid("Provide title or description")
            title = text(change.get("title", ds["title"]), "title", 255)
            description = text(change.get("description", ds["description"]), "description", 12000, empty=True)
            cur.execute("""
                UPDATE capture.datasets SET title=%s, description=%s, revision=revision+1 WHERE dataset_id=%s
                RETURNING title,description,revision
            """, (title, description, ds["dataset_id"]))
            ds.update(cur.fetchone())
        return dataset_summary(cur, ds)


@bp.get("/datasets/<slug>/members")
def list_members(slug):
    with services().db.cursor() as cur:
        ds = require_dataset(cur, slug=slug, minimum="manager")
        cur.execute("SELECT subject_id, role FROM capture.members WHERE dataset_id=%s ORDER BY subject_id",
                    (ds["dataset_id"],))
        return {"items": cur.fetchall()}


@bp.route("/datasets/<slug>/members/<subject>", methods=["PUT", "DELETE"])
def member(slug, subject):
    if text(subject, "subject_id", 255) != subject:
        raise invalid("Invalid subject_id")
    role = None
    if request.method == "PUT":
        change = data()
        exact_keys(change, ("role",))
        role = change["role"]
        if role not in tuple(ROLES):
            raise invalid("Invalid member role")
    with services().db.cursor() as cur:
        ds = require_dataset(cur, slug=slug, minimum="manager", lock=True)
        dataset_id = ds["dataset_id"]
        if role != "manager":
            cur.execute("SELECT 1 FROM capture.members WHERE dataset_id=%s AND role='manager' AND subject_id<>%s",
                        (dataset_id, subject))
            if cur.fetchone() is None:
                raise Problem(409, "LAST_MANAGER", "The dataset requires a manager")
        if role is None:
            cur.execute("DELETE FROM capture.members WHERE dataset_id=%s AND subject_id=%s", (dataset_id, subject))
        else:
            cur.execute("""
                INSERT INTO capture.members (dataset_id,subject_id,role) VALUES (%s,%s,%s)
                ON CONFLICT (dataset_id,subject_id) DO UPDATE SET role=EXCLUDED.role
            """, (dataset_id, subject, role))
        revise(cur, dataset_id)
        return ("", 204) if role is None else {"subject_id": subject, "role": role}


@bp.route("/datasets/<slug>/folders", methods=["GET", "POST"])
def folders(slug):
    modify = request.method == "POST"
    change = data() if modify else {}
    with services().db.cursor() as cur:
        ds = require_dataset(cur, slug=slug, minimum="manager" if modify else "viewer", lock=modify)
        dataset_id = ds["dataset_id"]
        if modify:
            exact_keys(change, ("parent_id", "name"))
            parent = body_folder(change["parent_id"], "parent_id")
        else:
            parent = query_folder("parent_id")
        if parent is not None:
            require_folder(cur, dataset_id, parent)
        if modify:
            try:
                cur.execute("""
                    INSERT INTO capture.folders (folder_id, dataset_id, parent_id, name) VALUES (%s,%s,%s,%s)
                    RETURNING folder_id,parent_id,name,version
                """, (uuid4(), dataset_id, parent, folder_name(change["name"])))
            except UniqueViolation:
                raise Problem(409, "FOLDER_NAME_CONFLICT", "A sibling directory already has this name") from None
            row = cur.fetchone()
            revise(cur, dataset_id)
            return row, 201
        cur.execute("""
            SELECT f.folder_id,f.parent_id,f.name,f.version,
              (SELECT COUNT(*) FROM capture.sessions s WHERE s.dataset_id=f.dataset_id AND s.folder_id=f.folder_id
                AND s.published_at IS NOT NULL AND s.deleted_at IS NULL AND s.capture_status='completed') AS capture_count
            FROM capture.folders f WHERE f.dataset_id=%s AND f.parent_id IS NOT DISTINCT FROM %s
            ORDER BY f.name,f.folder_id
        """, (dataset_id, parent))
        return {"items": cur.fetchall(), "breadcrumb": breadcrumb(cur, dataset_id, parent)}


@bp.route("/folders/<ident:folder_id>", methods=["PATCH", "DELETE"])
def edit_folder(folder_id):
    with services().db.cursor() as cur:
        cur.execute("SELECT dataset_id FROM capture.folders WHERE folder_id=%s", (folder_id,))
        lookup = cur.fetchone()
        if lookup is None:
            raise missing()
        dataset_id = require_dataset(cur, dataset_id=lookup["dataset_id"], minimum="manager", lock=True)["dataset_id"]
        row = require_folder(cur, dataset_id, folder_id)
        check_version(row)
        if request.method == "DELETE":
            cur.execute("""
                SELECT EXISTS (SELECT 1 FROM capture.folders WHERE parent_id=%s)
                    OR EXISTS (SELECT 1 FROM capture.sessions WHERE folder_id=%s) AS occupied
            """, (folder_id, folder_id))
            if cur.fetchone()["occupied"]:
                raise Problem(409, "FOLDER_NOT_EMPTY", "Directory contains folders, captures or active uploads")
            cur.execute("DELETE FROM capture.folders WHERE folder_id=%s", (folder_id,))
            revise(cur, dataset_id)
            return "", 204
        change = data()
        exact_keys(change, (), ("name", "parent_id"))
        if not change:
            raise invalid("Provide name or parent_id")
        name = folder_name(change["name"]) if "name" in change else row["name"]
        parent = body_folder(change["parent_id"], "parent_id") if "parent_id" in change else row["parent_id"]
        if parent is not None:
            require_folder(cur, dataset_id, parent)
            if any(item["folder_id"] == folder_id for item in breadcrumb(cur, dataset_id, parent)):
                raise Problem(409, "DIRECTORY_CYCLE", "A directory cannot be moved into itself or its descendants")
        try:
            cur.execute("""
                UPDATE capture.folders SET parent_id=%s,name=%s,version=version+1 WHERE folder_id=%s
                RETURNING folder_id,parent_id,name,version
            """, (parent, name, folder_id))
        except UniqueViolation:
            raise Problem(409, "FOLDER_NAME_CONFLICT", "A sibling directory already has this name") from None
        result = cur.fetchone()
        revise(cur, dataset_id)
        return result


def utc_filter(name):
    value = request.args.get(name)
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            raise ValueError()
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise invalid(f"{name} requires an ISO 8601 timestamp with a timezone") from None


def capture_item(row):
    row.pop("dataset_id", None)
    row["cover_url"] = f"/v1/captures/{row['capture_id']}/cover" if row["preview_state"] == "ready" and row[
        "integrity_state"] == "verified" and row["deleted_at"] is None else None
    return row


@bp.get("/datasets/<slug>/captures")
def captures(slug):
    view = request.args.get("view", "library")
    if view not in ("library", "diagnostics", "trash"):
        raise invalid("Invalid capture view")
    scope = {"dataset": slug, "view": view, "subject": g.subject}
    conditions = ["s.published_at IS NOT NULL"]
    status = "completed" if view == "library" else "aborted"
    conditions.append("s.deleted_at IS NOT NULL" if view == "trash" else "s.deleted_at IS NULL AND s.capture_status=%s")
    parameters = [] if view == "trash" else [status]
    folder = query_folder("folder_id")
    if "folder_id" in request.args:
        scope["folder_id"] = str(folder) if folder else "root"
        conditions.append("s.folder_id IS NOT DISTINCT FROM %s")
        parameters.append(folder)
    for name, allowed in (("mode", ("object", "portrait", "room", "free")), ("grade", ("A", "B", "C"))):
        if name in request.args:
            value = request.args[name]
            if value not in allowed:
                raise invalid(f"Invalid {name}")
            conditions.append(f"s.{name}=%s")
            parameters.append(value)
            scope[name] = value
    start, end = utc_filter("from"), utc_filter("to")
    if start and end and start >= end:
        raise invalid("from must precede to")
    for field, operator, value in (("from", ">=", start), ("to", "<", end)):
        if value:
            conditions.append(f"s.captured_at {operator} %s")
            parameters.append(value)
            scope[field] = value.isoformat()
    query = text(request.args.get("q", ""), "q", 255, empty=True)
    if query:
        conditions.append("(strpos(lower(s.title),lower(%s))>0 OR strpos(lower(s.source_session_id),lower(%s))>0)")
        parameters.extend((query, query))
        scope["q"] = query
    limit, position, encode = pagination(scope)
    if position[0]:
        conditions.append("(s.captured_at,s.capture_id)<(%s,%s)")
        parameters.extend(position)
    with services().db.cursor() as cur:
        ds = require_dataset(cur, slug=slug, minimum="manager" if view == "trash" else "viewer")
        if folder:
            require_folder(cur, ds["dataset_id"], folder)
        cur.execute(f"""
            SELECT {SESSION_COLUMNS}, s.manifest->>'schema_version' AS schema_version,
                   s.manifest->'capture_phases' AS capture_phases
            FROM capture.sessions s LEFT JOIN capture.previews p USING (capture_id)
            WHERE s.dataset_id=%s AND {' AND '.join(conditions)}
            ORDER BY s.captured_at DESC,s.capture_id DESC LIMIT %s
        """, (ds["dataset_id"], *parameters, limit + 1))
        items = cur.fetchall()
        last = items[limit-1] if len(items) > limit else None
        cursor = encode(last["captured_at"].isoformat(), str(last["capture_id"])) if last else None
        rows = []
        for row in items[:limit]:
            phases = {"schema_version": row.pop("schema_version"), "capture_phases": row.pop("capture_phases")}
            row.update(detail_phase_summary(phases))
            rows.append(capture_item(row))
        return {"items": rows, "next_cursor": cursor,
                "breadcrumb": breadcrumb(cur, ds["dataset_id"], folder), "revision": ds["revision"]}


def authorized_capture(cur, capture_id, *, manager=False, media=False):
    cur.execute("SELECT dataset_id FROM capture.sessions WHERE capture_id=%s AND published_at IS NOT NULL", (capture_id,))
    found = cur.fetchone()
    if found is None:
        raise missing()
    ds = require_dataset(cur, dataset_id=found["dataset_id"], minimum="manager" if manager else "viewer", lock=manager)
    cur.execute(f"""
        SELECT {SESSION_COLUMNS}, s.manifest, p.cover_key, u.validation, u.receipt
        FROM capture.sessions s LEFT JOIN capture.previews p USING (capture_id)
        JOIN capture.uploads u USING (capture_id) WHERE s.capture_id=%s AND s.published_at IS NOT NULL
    """, (capture_id,))
    row = cur.fetchone()
    if row["deleted_at"] and (media or ds["role"] != "manager"):
        raise missing()
    row["slug"] = ds["slug"]
    return row


def detail(cur, row):
    row["breadcrumb"] = breadcrumb(cur, row["dataset_id"], row["folder_id"])
    manifest = row.pop("manifest")
    if not isinstance(manifest, dict):
        manifest = {}
    row.update(detail_phase_summary(manifest))
    row.update(training_readiness(row.get("validation")))
    row.pop("cover_key")
    row["device"] = manifest.get("device")
    row["error"] = manifest.get("error")
    row["stop_tracking_reason"] = manifest.get("stop_tracking_reason")
    quality = manifest.get("quality_summary")
    coverage = quality.get("coverage") if isinstance(quality, dict) else None
    row["coverage"] = None
    if isinstance(coverage, dict):
        goal = manifest.get("mode_config")
        goal = goal.get("coverage_goal") if isinstance(goal, dict) else None
        cells = coverage.get("cells_hit")
        sectors, layers = coverage.get("sectors_total"), coverage.get("layers_total")
        row["coverage"] = {"cells_hit": cells, "cells_total": sectors * layers if type(sectors) is type(layers) is int else None,
                           "goal": coverage_goal_cells(goal)}
    imu, depth = manifest.get("imu_spec"), manifest.get("depth_spec")
    row["imu_present"] = isinstance(imu, dict) and imu.get("present") is True
    row["depth_supported"] = depth.get("supported") if isinstance(depth, dict) else None
    row["depth_enabled"] = depth.get("enabled") if isinstance(depth, dict) else None
    cur.execute("SELECT EXISTS (SELECT 1 FROM capture.files WHERE capture_id=%s AND kind='depth') AS present",
                (row["capture_id"],))
    row["depth_present"] = cur.fetchone()["present"]
    return capture_item(row)


@bp.route("/captures/<ident:capture_id>", methods=["GET", "PATCH", "DELETE"])
def capture(capture_id):
    with services().db.cursor() as cur:
        modify = request.method != "GET"
        row = authorized_capture(cur, capture_id, manager=modify)
        if not modify:
            return detail(cur, row)
        check_version(row)
        if row["deleted_at"]:
            raise Problem(409, "CAPTURE_IN_TRASH", "Restore this capture before making changes")
        if request.method == "DELETE":
            cur.execute("UPDATE capture.sessions SET deleted_at=clock_timestamp(),version=version+1 WHERE capture_id=%s",
                        (capture_id,))
            revise(cur, row["dataset_id"])
            return "", 204
        change = data()
        exact_keys(change, (), ("title", "folder_id"))
        if not change:
            raise invalid("Provide title or folder_id")
        title = text(change["title"], "title", 255) if "title" in change else row["title"]
        folder = body_folder(change["folder_id"], "folder_id") if "folder_id" in change else row["folder_id"]
        if folder is not None:
            require_folder(cur, row["dataset_id"], folder)
        cur.execute("UPDATE capture.sessions SET folder_id=%s,title=%s,version=version+1 WHERE capture_id=%s",
                    (folder, title, capture_id))
        revise(cur, row["dataset_id"])
        return detail(cur, authorized_capture(cur, capture_id))


@bp.post("/captures/<ident:capture_id>/restore")
def restore(capture_id):
    with services().db.cursor() as cur:
        row = authorized_capture(cur, capture_id, manager=True)
        check_version(row)
        if row["deleted_at"] is None:
            raise Problem(409, "CAPTURE_NOT_IN_TRASH", "Capture is already in the directory")
        cur.execute("UPDATE capture.sessions SET deleted_at=NULL,version=version+1 WHERE capture_id=%s", (capture_id,))
        revise(cur, row["dataset_id"])
        return detail(cur, authorized_capture(cur, capture_id))
