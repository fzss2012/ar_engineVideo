import json
import logging
import re
from datetime import datetime, timedelta, timezone
from uuid import UUID

from psycopg2.extras import Json

from scripts import validate_capture as contract

from .catalog import SCHEMA_VERSIONS, STATS, summarize_schema_versions, revise
from .core import UPLOADABLE, Problem
from .media import damaged, set_pending
from .storage import ChangedObject, MissingObject, preview_base
from .uploads import UPLOAD_ROW, finish, upload_by_id

FINAL = re.compile(r"datasets/([^/]+)/(data|diagnostics)/([0-9a-f-]{36})/(.+)")

log = logging.getLogger("capture.maintenance")


def expire(svc):
    with svc.db.cursor() as cur:
        cur.execute(UPLOAD_ROW + """
            WHERE u.state IN ('pending','uploading') AND u.expires_at<=clock_timestamp()
            ORDER BY u.expires_at FOR UPDATE OF u SKIP LOCKED LIMIT 100
        """)
        for row in cur.fetchall():
            finish(cur, row, "expired")


def reconcile_staging(svc):
    with svc.db.cursor() as cur:
        cur.execute("""
            SELECT f.file_id,f.path,f.staging_key,u.upload_id FROM capture.files f
            JOIN capture.uploads u USING (capture_id) WHERE u.state IN ('pending','uploading')
                AND f.staging_key IS NOT NULL AND f.verified_at IS NOT NULL
        """)
        registered = cur.fetchall()
    for item in registered:
        try:
            svc.storage.get(item["staging_key"])["Body"].close()
        except MissingObject:
            # Confirm absence once more outside any transaction before removing the registration.
            try:
                svc.storage.get(item["staging_key"])["Body"].close()
                continue
            except MissingObject:
                pass
            with svc.db.cursor() as cur:
                row = upload_by_id(cur, item["upload_id"], lock=True)
                if row["state"] not in UPLOADABLE:
                    continue
                cur.execute("""
                    UPDATE capture.files SET staging_key=NULL,verified_at=NULL WHERE file_id=%s AND staging_key=%s
                """, (item["file_id"], item["staging_key"]))
                if cur.rowcount:
                    error = Problem(409, "STAGED_FILE_LOST", "Upload this file again",
                                    {"path": item["path"], "file_id": str(item["file_id"])}, retryable=True)
                    cur.execute("UPDATE capture.uploads SET last_error=%s WHERE upload_id=%s",
                                (Json(error.body()), item["upload_id"]))


def cleanup_staging(svc):
    now = datetime.now(timezone.utc)
    grace = timedelta(seconds=svc.settings.staging_grace)
    failed = timedelta(seconds=svc.settings.failed_retention)
    for obj in svc.storage.list("uploads/"):
        key = obj["Key"]
        if now - obj["LastModified"] < grace:
            continue
        try:
            _, task, file, attempt = key.split("/")
            task, file, attempt = UUID(task), UUID(file), UUID(attempt)
        except ValueError:
            log.warning("stage=reconcile code=UNRECOGNIZED_STAGING_OBJECT")
            continue
        with svc.db.attempt(attempt, wait=False) as acquired:
            if not acquired:
                continue
            with svc.db.cursor() as cur:
                cur.execute("""
                    SELECT u.state,u.finished_at,f.staging_key FROM capture.files f
                    JOIN capture.uploads u USING (capture_id) WHERE u.upload_id=%s AND f.file_id=%s
                """, (task, file))
                row = cur.fetchone()
            if row and row["staging_key"] == key:
                if row["finished_at"] is None or now - row["finished_at"] < (failed if row["state"] == "failed" else grace):
                    continue
            svc.storage.delete_staging(key)
            if row and row["staging_key"] == key:
                with svc.db.cursor() as cur:
                    cur.execute("UPDATE capture.files SET staging_key=NULL WHERE file_id=%s AND staging_key=%s", (file, key))


def export_info(ds, stats, schemas):
    """Build meta/info.json for a dataset.

    schema_version is the newest schema among the dataset's published completed
    bundles (None when none exist); schema_versions lists the versions actually
    present in ascending order. Both use the same session scope as capture_count.
    """
    latest, present = summarize_schema_versions(schemas)
    return dict(layout_version=1, slug=ds["slug"], title=ds["title"], schema_version=latest,
                schema_versions=present, capture_profile=contract.SINGLE_SOURCE,
                generated_at=datetime.now(timezone.utc).isoformat(),
                stats={key: val for key, val in stats.items() if key != "diagnostic_count"})


def export_cards(svc):
    with svc.db.cursor() as cur:
        cur.execute("SELECT dataset_id FROM capture.datasets WHERE exported_revision<>revision ORDER BY slug LIMIT 50")
        queue = cur.fetchall()
    for item in queue:
        dataset_id = item["dataset_id"]
        # Export tasks serialize across worker processes without holding a transaction during object writes.
        with svc.db.attempt(dataset_id, wait=False) as acquired:
            if not acquired:
                continue
            with svc.db.cursor() as cur:
                cur.execute("SELECT * FROM capture.datasets WHERE dataset_id=%s", (dataset_id,))
                ds = cur.fetchone()
                if ds["revision"] == ds["exported_revision"]:
                    continue
                cur.execute(STATS, (dataset_id,))
                stats = cur.fetchone()
                cur.execute(SCHEMA_VERSIONS, (dataset_id,))
                schemas = [item["schema_version"] for item in cur.fetchall()]
            base = f"datasets/{ds['slug']}"
            readme = (f"# {ds['title']}\n\n{ds['description']}\n\n"
                      f"Capture formats: {contract.SCHEMA_V12} (overall only) and "
                      f"{contract.SCHEMA_V13} (overall + detail); profile {contract.SINGLE_SOURCE}.\n\n"
                      "Completed bundles are in data/. Interrupted captures are in diagnostics/.\n"
                      "Each bundle contains the raw journal, manifest and referenced media.\n")
            info = export_info(ds, stats, schemas)
            svc.storage.put(f"{base}/README.md", readme.encode(), content_type="text/markdown; charset=utf-8")
            svc.storage.put(f"{base}/meta/info.json", json.dumps(info, default=lambda value: value.isoformat(),
                            ensure_ascii=False).encode(), content_type="application/json")
            with svc.db.cursor() as cur:
                cur.execute("UPDATE capture.datasets SET exported_revision=%s WHERE dataset_id=%s",
                            (ds["revision"], dataset_id))


def verify_originals(svc, item):
    with svc.db.cursor() as cur:
        cur.execute("SELECT * FROM capture.files WHERE capture_id=%s ORDER BY path", (item["capture_id"],))
        files = cur.fetchall()
    try:
        for file in files:
            svc.storage.verify_file(file["object_key"], file)
    except (MissingObject, ChangedObject):
        damaged(svc.db, item["capture_id"], item["dataset_id"])
        log.warning("capture_id=%s stage=reconcile code=CAPTURE_DAMAGED", item["capture_id"])
        return False
    if item["integrity_state"] == "damaged":
        with svc.db.cursor() as cur:
            cur.execute("SELECT 1 FROM capture.datasets WHERE dataset_id=%s FOR UPDATE", (item["dataset_id"],))
            cur.execute("""
                UPDATE capture.sessions SET integrity_state='verified',version=version+1
                WHERE capture_id=%s AND integrity_state='damaged' AND version=%s
            """, (item["capture_id"], item["version"]))
            if cur.rowcount:
                revise(cur, item["dataset_id"])
    return True


def audit_published(svc, position=None, batch=10):
    with svc.db.cursor() as cur:
        cur.execute("""
            SELECT s.capture_id,s.dataset_id,s.version,s.integrity_state,p.state AS preview_state,
                   p.cover_key,s.num_frames,d.slug
            FROM capture.sessions s JOIN capture.datasets d USING (dataset_id)
            LEFT JOIN capture.previews p USING (capture_id)
            WHERE s.published_at IS NOT NULL AND (%s::uuid IS NULL OR s.capture_id>%s)
            ORDER BY s.capture_id LIMIT %s
        """, (position, position, batch))
        items = cur.fetchall()
    for item in items:
        if verify_originals(svc, item) and item["preview_state"] == "ready":
            base = preview_base(item)
            stored = {x["Key"] for x in svc.storage.list(base + "/")}
            expected = {f"{base}/thumbs/frame_{i:06}.jpg" for i in range(item["num_frames"])}
            if item["cover_key"] not in stored or not expected <= stored:
                set_pending(svc.db, item["capture_id"])
    return items[-1]["capture_id"] if len(items) == batch else None


def audit_layout(svc):
    with svc.db.cursor() as cur:
        cur.execute("SELECT dataset_id,slug FROM capture.datasets WHERE exported_revision=revision")
        items = cur.fetchall()
    for item in items:
        base = f"datasets/{item['slug']}"
        for suffix in ("README.md", "meta/info.json"):
            try:
                svc.storage.get(f"{base}/{suffix}")["Body"].close()
            except MissingObject:
                with svc.db.cursor() as cur:
                    cur.execute("UPDATE capture.datasets SET exported_revision=0 WHERE dataset_id=%s", (item["dataset_id"],))
                break
    candidates = []
    for obj in svc.storage.list("datasets/"):
        key = obj["Key"]
        match = FINAL.fullmatch(key)
        if match is None:
            continue
        try:
            candidates.append((key, UUID(match[3]), match[4]))
        except ValueError:
            log.warning("stage=reconcile code=UNOWNED_ORIGINAL")
        if len(candidates) == 500:
            check_final_ownership(svc, candidates)
            candidates.clear()
    if candidates:
        check_final_ownership(svc, candidates)


def check_final_ownership(svc, candidates):
    keys, identifiers, paths = zip(*candidates)
    with svc.db.cursor() as cur:
        cur.execute("""
            SELECT seen.capture_id FROM unnest(%s::text[],%s::uuid[],%s::text[]) AS seen(key,capture_id,path)
            LEFT JOIN capture.sessions s ON s.capture_id=seen.capture_id
            LEFT JOIN capture.datasets d USING (dataset_id)
            LEFT JOIN capture.uploads u ON u.capture_id=s.capture_id
            LEFT JOIN capture.files f ON f.capture_id=s.capture_id AND f.path=seen.path
            WHERE NOT COALESCE(
                (u.state='received' AND f.object_key=seen.key)
                OR (u.state='finalizing' AND f.file_id IS NOT NULL AND
                    seen.key='datasets/' || d.slug || '/' ||
                    CASE u.purpose WHEN 'archive' THEN 'data' ELSE 'diagnostics' END || '/' ||
                    s.capture_id::text || '/' || f.path),
                false
            )
        """, (list(keys), list(identifiers), list(paths)))
        for row in cur:
            log.warning("capture_id=%s stage=reconcile code=UNOWNED_ORIGINAL", row["capture_id"])
