import io
import logging
import threading
from datetime import timedelta, timezone
from uuid import uuid4

import psycopg2
from PIL import Image
from psycopg2.extras import Json, execute_values

from scripts import validate_capture as contract

from .catalog import require_folder, revise
from .core import TERMINAL, UPLOADABLE, Problem
from .media import damaged
from .storage import ChangedObject, MissingObject, final_key, mime, preview_base
from .uploads import finish, upload_by_id
from .validation import VERSION, Rejected, recorded_kind, unexpected_failure, validate

log = logging.getLogger("capture.worker")
LEASE_QUERIES = {
    "upload": ("capture.uploads", "upload_id", "state='finalizing'"),
    "preview": ("capture.previews", "capture_id", "state IN ('pending','failed')"),
}


class LostLease(Exception):
    pass


class Lease:
    def __init__(self, svc, kind, identifier, token):
        self.svc, self.identifier, self.token = svc, identifier, token
        self.table, self.id_column, self.predicate = LEASE_QUERIES[kind]
        self.period = timedelta(seconds=svc.settings.lease_seconds)
        self.stop, self.lost = threading.Event(), threading.Event()
        self.thread = threading.Thread(target=self.heartbeat, daemon=True)

    def heartbeat(self):
        while not self.stop.wait(self.period.total_seconds() / 3):
            try:
                with self.svc.db.cursor() as cur:
                    cur.execute(f"""
                        UPDATE {self.table} SET lease_until=clock_timestamp()+%s
                        WHERE {self.id_column}=%s AND {self.predicate}
                            AND lease_token=%s AND lease_until>clock_timestamp()
                    """, (self.period, self.identifier, self.token))
                    if not cur.rowcount:
                        self.lost.set()
                        return
            except psycopg2.Error:
                # Commit paths independently check the lease against the database clock.
                continue

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.stop.set()
        self.thread.join()

    def check(self):
        if self.lost.is_set():
            raise LostLease()

    def lock(self, cur):
        self.check()
        cur.execute(f"""
            SELECT 1 FROM {self.table} WHERE {self.id_column}=%s AND {self.predicate}
                AND lease_token=%s AND lease_until>clock_timestamp() FOR UPDATE
        """, (self.identifier, self.token))
        if cur.fetchone() is None:
            raise LostLease()


def claim_upload(svc):
    token = uuid4()
    with svc.db.cursor() as cur:
        cur.execute("""
            WITH claim AS (
                SELECT upload_id FROM capture.uploads WHERE state='finalizing'
                    AND (lease_until IS NULL OR lease_until<=clock_timestamp())
                ORDER BY lease_until NULLS FIRST,created_at FOR UPDATE SKIP LOCKED LIMIT 1
            )
            UPDATE capture.uploads u SET lease_token=%s, lease_until=clock_timestamp()+%s,attempts=attempts+1
            FROM claim WHERE u.upload_id=claim.upload_id RETURNING u.upload_id
        """, (token, timedelta(seconds=svc.settings.lease_seconds)))
        row = cur.fetchone()
        return Lease(svc, "upload", row["upload_id"], token) if row else None


def read_sources(svc, lease, upload, files, root):
    for file in files:
        lease.check()
        target = root / file["path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        stage = file["staging_key"]
        try:
            if not stage:
                raise MissingObject()
            with target.open("xb") as output:
                svc.storage.verify_file(stage, file, output)
        except (MissingObject, ChangedObject):
            try:
                with target.open("wb") as output:
                    svc.storage.verify_file(final_key(upload, file["path"]), file, output)
            except MissingObject:
                raise Problem(422, "STAGED_FILE_LOST", "A verified staging file was lost, start a new upload",
                              {"path": file["path"]}) from None
            except ChangedObject:
                raise Problem(409, "OBJECT_CONFLICT", "Final object differs from inventory",
                              {"path": file["path"]}) from None
        target.chmod(0o444)


def write_originals(svc, lease, upload, files, root):
    keys = []
    for file in files:
        lease.check()
        key = final_key(upload, file["path"])
        with (root / file["path"]).open("rb") as body:
            svc.storage.put(key, body, content_type=mime(file["kind"]), create=True)
        try:
            svc.storage.verify_file(key, file)
        except ChangedObject:
            raise Problem(409, "OBJECT_CONFLICT", "Final object differs from inventory",
                          {"path": file["path"]}) from None
        except MissingObject:
            raise Problem(503, "FINAL_READ_PENDING", "Unable to read the final object yet", retryable=True) from None
        keys.append((file["file_id"], key))
    return keys


def publish(svc, lease, upload, files, keys, manifest, captured, frames, summary):
    capture_id, dataset_id = upload["capture_id"], upload["dataset_id"]
    quality = contract.as_dict(manifest.get("quality_summary"))
    grade = quality.get("grade")
    with svc.db.cursor() as cur:
        cur.execute("SELECT 1 FROM capture.datasets WHERE dataset_id=%s FOR UPDATE", (dataset_id,))
        lease.lock(cur)
        cur.execute("SELECT role FROM capture.members WHERE dataset_id=%s AND subject_id=%s",
                    (dataset_id, upload["subject_id"]))
        role = cur.fetchone()
        if not role or role["role"] not in ("uploader", "manager"):
            raise Problem(403, "UPLOAD_ACCESS_REVOKED", "Upload permission was revoked before publication")
        row = upload_by_id(cur, upload["upload_id"])
        if row["folder_id"] is not None:
            require_folder(cur, dataset_id, row["folder_id"])
        execute_values(cur, """
            UPDATE capture.files f SET object_key=input.key FROM (VALUES %s) AS input(file_id,key)
            WHERE f.file_id=input.file_id
        """, keys)
        if frames:
            execute_values(cur, """
                INSERT INTO capture.frames (capture_id,frame_id,timestamp_ns,rgb_timestamp_ns,depth_timestamp_ns,width,height)
                VALUES %s
            """, [(capture_id, f["frame_id"], f["timestamp_ns"], f.get("rgb_timestamp_ns"),
                   f.get("depth_timestamp_ns"), *f["image_wh"]) for f in frames])
        cur.execute("""
            UPDATE capture.sessions SET title=%s,source_session_id=%s,capture_status=%s,captured_at=%s,mode=%s,
                num_frames=%s,grade=%s,manifest=%s,integrity_state='verified',published_at=clock_timestamp()
            WHERE capture_id=%s RETURNING published_at
        """, (manifest["session_id"], manifest["session_id"], manifest["status"], captured, manifest["capture_mode"],
              len(frames), grade if grade in ("A", "B", "C") else None, Json(manifest), capture_id))
        instant = cur.fetchone()["published_at"]
        receipt = dict(upload_id=str(upload["upload_id"]), capture_id=str(capture_id), dataset=upload["slug"],
                       state="received", capture_status=manifest["status"], file_count=len(files),
                       total_bytes=upload["total_bytes"], inventory_sha256=upload["inventory_sha256"],
                       published_at=instant.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"))
        cur.execute("""
            UPDATE capture.uploads SET state='received',receipt=%s,validation=%s,last_error=NULL,
                finished_at=%s,lease_token=NULL,lease_until=NULL
            WHERE upload_id=%s AND lease_token=%s AND lease_until>clock_timestamp()
        """, (Json(receipt), Json(summary), instant, upload["upload_id"], lease.token))
        if not cur.rowcount:
            raise LostLease()
        cur.execute("INSERT INTO capture.previews (capture_id,state) VALUES (%s,%s)",
                    (capture_id, "pending" if frames else "none"))
        revise(cur, dataset_id)


def backoff(attempts):
    return timedelta(seconds=min(1800, 2 ** min(attempts, 11)))


def upload_error(svc, lease, upload, error):
    identifier = upload["upload_id"]
    with svc.db.cursor() as cur:
        lease.lock(cur)
        if error.retryable:
            cur.execute("""
                UPDATE capture.uploads SET last_error=%s,lease_token=NULL,lease_until=clock_timestamp()+%s
                WHERE upload_id=%s
            """, (Json(error.body()), backoff(upload["attempts"]), identifier))
        else:
            # validation.py tags Rejected failures with the strict-v1-* kind that
            # matches the bundle's manifest schema (v1.3 -> strict-v1-3); an
            # untagged archive failure is never promoted to strict-v1-2.
            kind = recorded_kind(upload["purpose"], error)
            validation = (
                {"kind": kind,
                 "validator_version": VERSION, "result": "failed",
                 "warnings": error.details.get("warnings", []), "errors": error.details.get("errors", [str(error)])}
                if isinstance(error, Rejected) else None
            )
            finish(cur, upload, "failed", error.body(), validation)
    level = logging.WARNING if not error.retryable or upload["attempts"] >= 5 else logging.INFO
    log.log(level, "upload_id=%s stage=finalize code=%s attempts=%s", identifier, error.code, upload["attempts"])


def finalize(svc):
    lease = claim_upload(svc)
    if lease is None:
        return False
    with lease:
        with svc.db.cursor() as cur:
            upload = upload_by_id(cur, lease.identifier)
            cur.execute("SELECT * FROM capture.files WHERE capture_id=%s ORDER BY path", (upload["capture_id"],))
            files = cur.fetchall()
        try:
            with svc.scratch.directory(upload["total_bytes"]) as root:
                read_sources(svc, lease, upload, files, root)
                try:
                    manifest, captured, frames, summary = validate(root, files, upload["purpose"], svc.settings)
                except (TypeError, KeyError, OverflowError, ValueError, RecursionError):
                    # Attribute crashes to the schema read from the staged manifest
                    # so v1.3 failures are not recorded as strict-v1-2.
                    raise unexpected_failure(upload["purpose"], root) from None
                keys = write_originals(svc, lease, upload, files, root)
                publish(svc, lease, upload, files, keys, manifest, captured, frames, summary)
            log.info("upload_id=%s stage=published files=%s bytes=%s", lease.identifier, len(files), upload["total_bytes"])
        except LostLease:
            pass
        except Problem as error:
            try:
                upload_error(svc, lease, upload, error)
            except LostLease:
                pass
    return True


def claim_preview(svc):
    token = uuid4()
    with svc.db.cursor() as cur:
        cur.execute("""
            WITH claim AS (
                SELECT p.capture_id FROM capture.previews p JOIN capture.sessions s USING (capture_id)
                WHERE p.state IN ('pending','failed') AND s.integrity_state='verified'
                    AND (p.next_retry_at IS NULL OR p.next_retry_at<=clock_timestamp())
                    AND (p.lease_until IS NULL OR p.lease_until<=clock_timestamp())
                ORDER BY p.next_retry_at NULLS FIRST,p.capture_id FOR UPDATE OF p SKIP LOCKED LIMIT 1
            )
            UPDATE capture.previews p SET lease_token=%s,lease_until=clock_timestamp()+%s,attempts=attempts+1
            FROM claim WHERE p.capture_id=claim.capture_id RETURNING p.capture_id,p.attempts
        """, (token, timedelta(seconds=svc.settings.lease_seconds)))
        row = cur.fetchone()
        if row:
            return Lease(svc, "preview", row["capture_id"], token), row["attempts"]
    return None, None


def encode_preview(image, dimensions):
    scaled = image.copy()
    scaled.thumbnail(dimensions, Image.Resampling.LANCZOS)
    output = io.BytesIO()
    scaled.save(output, "JPEG", quality=85, optimize=True)
    return output.getvalue()


def previews(svc):
    lease, attempts = claim_preview(svc)
    if lease is None:
        return False
    capture_id = lease.identifier
    with lease:
        with svc.db.cursor() as cur:
            cur.execute("""
                SELECT f.*,s.dataset_id,d.slug FROM capture.files f JOIN capture.sessions s USING (capture_id)
                JOIN capture.datasets d USING (dataset_id) WHERE capture_id=%s AND kind='image' ORDER BY frame_id
            """, (capture_id,))
            images = cur.fetchall()
        cover, state, error = None, "ready", None
        try:
            first = images[0]
            base = preview_base(first)
            for file in images:
                lease.check()
                data = io.BytesIO()
                svc.storage.verify_file(file["object_key"], file, data)
                data.seek(0)
                with Image.open(data, formats=["JPEG"]) as image:
                    if image.width * image.height > svc.settings.max_pixels:
                        raise ValueError("preview pixel limit")
                    small = encode_preview(image, (256, 256))
                    svc.storage.put(f"{base}/thumbs/frame_{file['frame_id']:06}.jpg", small, content_type="image/jpeg")
                    if cover is None:
                        cover = f"{base}/cover.jpg"
                        svc.storage.put(cover, encode_preview(image, (896, 896)), content_type="image/jpeg")
        except LostLease:
            return True
        except (MissingObject, ChangedObject):
            damaged(svc.db, capture_id, first["dataset_id"])
            state, error = "failed", Problem(409, "CAPTURE_DAMAGED", "An original failed preview integrity checks")
        except (Problem, OSError, ValueError, Image.DecompressionBombError):
            state, error = "failed", Problem(503, "PREVIEW_FAILED", "Preview generation will retry", retryable=True)
        try:
            with svc.db.cursor() as cur:
                lease.lock(cur)
                cur.execute("""
                    UPDATE capture.previews SET state=%s,cover_key=%s,source_frame_id=%s,
                        next_retry_at=CASE WHEN %s THEN clock_timestamp()+%s ELSE NULL END,
                        last_error=%s,lease_token=NULL,lease_until=NULL WHERE capture_id=%s
                """, (state, cover if not error else None, images[0]["frame_id"] if not error else None,
                      bool(error), backoff(attempts), Json(error.body()) if error else None, capture_id))
        except LostLease:
            pass
    return True
