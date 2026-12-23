import hashlib
from datetime import timedelta
from uuid import uuid4

from flask import Blueprint, g, request
from psycopg2.extras import Json, execute_values

from .core import (UPLOADABLE, Problem, invalid, missing, read_inventory, unavailable)
from .storage import Body

bp = Blueprint("uploads", __name__, url_prefix="/v1")

UPLOAD_ROW = """
    SELECT u.*, s.dataset_id, s.folder_id, s.total_bytes, d.slug,
           u.expires_at <= clock_timestamp() AS is_expired
    FROM capture.uploads u JOIN capture.sessions s USING (capture_id)
    JOIN capture.datasets d USING (dataset_id)
"""


def finish(cur, row, state, error=None, validation=None):
    cur.execute("""
        UPDATE capture.uploads SET state=%s, finished_at=clock_timestamp(), lease_token=NULL,
            lease_until=NULL, last_error=%s, validation=%s WHERE upload_id=%s
    """, (state, Json(error) if error else None, Json(validation) if validation else None, row["upload_id"]))
    cur.execute("UPDATE capture.sessions SET folder_id=NULL WHERE capture_id=%s", (row["capture_id"],))


def upload_by_id(cur, upload_id, *, lock=False):
    cur.execute(UPLOAD_ROW + " WHERE u.upload_id=%s" + (" FOR UPDATE OF u" if lock else ""), (upload_id,))
    row = cur.fetchone()
    if row is None:
        raise missing()
    return row


def upload_view(cur, row):
    cur.execute("""
        SELECT file_id, path, (verified_at IS NOT NULL) AS verified, size_bytes
        FROM capture.files WHERE capture_id=%s
        ORDER BY CASE path WHEN 'manifest.json' THEN 0 WHEN 'frames.jsonl' THEN 1 ELSE 2 END, path
    """, (row["capture_id"],))
    files = cur.fetchall()
    return {
        "upload_id": row["upload_id"], "capture_id": row["capture_id"], "state": row["state"],
        "expires_at": None if row["state"] == "received" else row["expires_at"],
        "verified_bytes": sum(f["size_bytes"] for f in files if f["verified"]),
        "total_bytes": row["total_bytes"], "last_error": row["last_error"], "receipt": row["receipt"],
        "files": [{key: f[key] for key in ("file_id", "path", "verified")} for f in files],
    }


def ensure_open(row):
    if row["state"] == "expired" or (row["state"] in UPLOADABLE and row["is_expired"]):
        raise Problem(410, "UPLOAD_EXPIRED", "Upload deadline passed")
    if row["state"] not in UPLOADABLE:
        raise Problem(409, "UPLOAD_STATE_CONFLICT", "Upload no longer accepts changes", {"state": row["state"]})


def authorized_upload(cur, upload_id, lock=False):
    from .app import require_dataset
    row = upload_by_id(cur, upload_id, lock=lock)
    role = require_dataset(cur, dataset_id=row["dataset_id"], minimum="uploader")["role"]
    if row["subject_id"] != g.subject and role != "manager":
        raise missing()
    return row


def ensure_owner(row):
    if row["subject_id"] != g.subject:
        raise Problem(403, "FORBIDDEN", "Only the upload owner can transfer files or complete this task")


@bp.post("/datasets/<slug>/uploads")
def create_upload(slug):
    from .app import data, require_dataset, services
    from .catalog import require_folder
    svc = services()
    client, folder, purpose, files, total, fingerprint = read_inventory(data(), svc.settings)
    request_hash = hashlib.sha256(f"{slug}\n{folder or 'root'}\n{purpose}\n{fingerprint}".encode()).hexdigest()
    with svc.db.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"{g.subject}:{client}",))
        ds = require_dataset(cur, slug=slug, minimum="uploader", lock=True)
        cur.execute(UPLOAD_ROW + " WHERE u.subject_id=%s AND u.client_upload_id=%s FOR UPDATE OF u",
                    (g.subject, client))
        existing = cur.fetchone()
        if existing:
            if existing["request_hash"] != request_hash:
                raise Problem(409, "IDEMPOTENCY_CONFLICT", "Client upload ID is already bound to different parameters")
            if existing["state"] in UPLOADABLE and existing["is_expired"]:
                finish(cur, existing, "expired")
                existing["state"] = "expired"
            return upload_view(cur, existing), 200
        if folder is not None:
            require_folder(cur, ds["dataset_id"], folder)
        capture_id, upload_id = uuid4(), uuid4()
        cur.execute("INSERT INTO capture.sessions (capture_id,dataset_id,folder_id,total_bytes) VALUES (%s,%s,%s,%s)",
                    (capture_id, ds["dataset_id"], folder, total))
        cur.execute("""
            INSERT INTO capture.uploads
              (upload_id,capture_id,subject_id,client_upload_id,purpose,request_hash,inventory_sha256,state,expires_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,'pending',clock_timestamp()+%s)
        """, (upload_id, capture_id, g.subject, client, purpose, request_hash, fingerprint,
              timedelta(hours=svc.settings.upload_hours)))
        execute_values(cur, """
            INSERT INTO capture.files (file_id,capture_id,path,kind,frame_id,size_bytes,sha256) VALUES %s
        """, [(uuid4(), capture_id, f["path"], f["kind"], f["frame_id"], f["size_bytes"], f["sha256"]) for f in files])
        return upload_view(cur, upload_by_id(cur, upload_id)), 201, {"Location": f"/v1/uploads/{upload_id}"}


@bp.get("/uploads/<ident:upload_id>")
def status(upload_id):
    from .app import services
    with services().db.cursor() as cur:
        row = authorized_upload(cur, upload_id, lock=True)
        if row["state"] in UPLOADABLE and row["is_expired"]:
            finish(cur, row, "expired")
            row["state"] = "expired"
        return upload_view(cur, row)


@bp.put("/uploads/<ident:upload_id>/files/<ident:file_id>")
def put_file(upload_id, file_id):
    from .app import services
    svc = services()
    if request.mimetype != "application/octet-stream":
        raise invalid("Content-Type must be application/octet-stream")
    with svc.db.cursor() as cur:
        row = authorized_upload(cur, upload_id)
        ensure_owner(row)
        ensure_open(row)
        cur.execute("SELECT * FROM capture.files WHERE file_id=%s AND capture_id=%s", (file_id, row["capture_id"]))
        file = cur.fetchone()
        if file is None:
            raise missing()
    if request.content_length != file["size_bytes"]:
        raise Problem(422, "FILE_MISMATCH", "Content-Length must match inventory", {"path": file["path"]})
    if not svc.put_slots.acquire(blocking=False):
        raise Problem(429, "TRANSFER_LIMIT", "Too many concurrent transfers", retryable=True)
    try:
        attempt_id = uuid4()
        key = f"uploads/{upload_id}/{file_id}/{attempt_id}"
        with svc.db.attempt(attempt_id):
            if file["verified_at"] is None:
                svc.storage.receive(key, request.stream, file)
            else:
                body = Body(request.stream, file["size_bytes"])
                while body.read():
                    pass
                if body.digest.hexdigest() != file["sha256"]:
                    raise Problem(422, "FILE_MISMATCH", "SHA-256 must match the previously verified file",
                                  {"path": file["path"]})
            with svc.db.cursor() as cur:
                row = authorized_upload(cur, upload_id, lock=True)
                ensure_open(row)
                if file["verified_at"] is not None:
                    # Reconciliation may clear the original during a duplicate request.
                    cur.execute("SELECT verified_at FROM capture.files WHERE file_id=%s", (file_id,))
                    if cur.fetchone()["verified_at"] is None:
                        raise unavailable()
                else:
                    cur.execute("""
                        UPDATE capture.files SET staging_key=%s, verified_at=clock_timestamp()
                        WHERE file_id=%s AND verified_at IS NULL
                    """, (key, file_id))
                    if row["state"] == "pending":
                        cur.execute("UPDATE capture.uploads SET state='uploading', last_error=NULL WHERE upload_id=%s",
                                    (upload_id,))
                    elif row["last_error"]:
                        cur.execute("UPDATE capture.uploads SET last_error=NULL WHERE upload_id=%s", (upload_id,))
                cur.execute("""
                    SELECT COALESCE(SUM(size_bytes), 0)::bigint AS bytes FROM capture.files
                    WHERE capture_id=%s AND verified_at IS NOT NULL
                """, (row["capture_id"],))
                return {"file_id": file_id, "verified": True, "verified_bytes": cur.fetchone()["bytes"]}
    finally:
        svc.put_slots.release()


@bp.post("/uploads/<ident:upload_id>/complete")
def complete(upload_id):
    from .app import services
    with services().db.cursor() as cur:
        row = authorized_upload(cur, upload_id, lock=True)
        ensure_owner(row)
        if row["state"] == "received":
            return row["receipt"]
        if row["state"] != "finalizing":
            ensure_open(row)
            cur.execute("SELECT file_id FROM capture.files WHERE capture_id=%s AND verified_at IS NULL ORDER BY path",
                        (row["capture_id"],))
            absent = [str(file["file_id"]) for file in cur]
            if absent:
                raise Problem(409, "FILES_MISSING", "Some files still need uploading", {"missing_file_ids": absent})
            cur.execute("UPDATE capture.uploads SET state='finalizing',last_error=NULL WHERE upload_id=%s", (upload_id,))
        location = f"/v1/uploads/{upload_id}"
        return {"state": "finalizing", "status_url": location}, 202, {"Location": location, "Retry-After": "2"}


@bp.post("/uploads/<ident:upload_id>/cancel")
def cancel(upload_id):
    from .app import services
    with services().db.cursor() as cur:
        row = authorized_upload(cur, upload_id, lock=True)
        if row["state"] != "canceled":
            ensure_open(row)
            finish(cur, row, "canceled")
        return {"upload_id": upload_id, "state": "canceled"}


@bp.get("/datasets/<slug>/uploads")
def list_uploads(slug):
    from .app import pagination, require_dataset, services
    svc = services()
    with svc.db.cursor() as cur:
        ds = require_dataset(cur, slug=slug, minimum="uploader")
        limit, position, encode = pagination({"dataset": slug, "view": "uploads", "subject": g.subject})
        manager = ds["role"] == "manager"
        cur.execute("""
            SELECT u.upload_id, u.capture_id, u.subject_id, u.purpose,
                   CASE WHEN u.state IN ('pending','uploading') AND u.expires_at <= clock_timestamp()
                        THEN 'expired' ELSE u.state END AS state,
                   u.last_error, u.created_at, s.total_bytes,
                   (SELECT COALESCE(SUM(f.size_bytes),0)::bigint FROM capture.files f
                    WHERE f.capture_id=s.capture_id AND f.verified_at IS NOT NULL) AS verified_bytes
            FROM capture.uploads u JOIN capture.sessions s USING (capture_id)
            WHERE s.dataset_id=%s AND (%s OR u.subject_id=%s) AND
                (%s::timestamptz IS NULL OR (u.created_at,u.upload_id)<(%s::timestamptz,%s::uuid))
            ORDER BY u.created_at DESC,u.upload_id DESC LIMIT %s
        """, (ds["dataset_id"], manager, g.subject, position[0], *position, limit + 1))
        items = cur.fetchall()
        cursor = encode(items[limit-1]["created_at"].isoformat(), str(items[limit-1]["upload_id"])) if len(items) > limit else None
        return {"items": items[:limit], "next_cursor": cursor}
