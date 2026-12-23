from contextlib import ExitStack
from zipfile import ZIP_STORED, ZipFile

from flask import Blueprint, Response
from werkzeug.http import dump_options_header

from .app import pagination, services
from .catalog import authorized_capture, revise
from .core import CHUNK, Problem, missing
from .storage import ChangedObject, MissingObject, mime, preview_base

bp = Blueprint("media", __name__, url_prefix="/v1")


def damaged(db, capture_id, dataset_id):
    with db.cursor() as cur:
        cur.execute("SELECT 1 FROM capture.datasets WHERE dataset_id=%s FOR UPDATE", (dataset_id,))
        cur.execute("""
            UPDATE capture.sessions SET integrity_state='damaged',version=version+1
            WHERE capture_id=%s AND integrity_state='verified'
        """, (capture_id,))
        if cur.rowcount:
            revise(cur, dataset_id)


def check_integrity(row):
    if row["integrity_state"] != "verified":
        raise Problem(409, "CAPTURE_DAMAGED", "Capture originals require integrity recovery")


def set_pending(db, capture_id):
    with db.cursor() as cur:
        cur.execute("""
            UPDATE capture.previews SET state='pending',next_retry_at=NULL,attempts=0
            WHERE capture_id=%s AND state='ready'
        """, (capture_id,))


@bp.get("/captures/<ident:capture_id>/frames")
def frames(capture_id):
    svc = services()
    limit, position, encode = pagination({"capture_id": str(capture_id), "view": "frames"}, frames=True)
    with svc.db.cursor() as cur:
        row = authorized_capture(cur, capture_id, media=True)
        cur.execute("""
            SELECT f.frame_id, f.timestamp_ns::text, f.rgb_timestamp_ns::text, f.depth_timestamp_ns::text,
                f.width, f.height, rgb.file_id AS image_file_id, d.file_id AS depth_file_id,
                c.file_id AS confidence_file_id
            FROM capture.frames f
            JOIN capture.files rgb ON (rgb.capture_id,rgb.frame_id,rgb.kind)=(f.capture_id,f.frame_id,'image')
            LEFT JOIN capture.files d ON (d.capture_id,d.frame_id,d.kind)=(f.capture_id,f.frame_id,'depth')
            LEFT JOIN capture.files c ON (c.capture_id,c.frame_id,c.kind)=(f.capture_id,f.frame_id,'confidence')
            WHERE f.capture_id=%s AND f.frame_id>%s ORDER BY f.frame_id LIMIT %s
        """, (capture_id, position[0], limit + 1))
        items = cur.fetchall()
    for frame in items:
        frame["thumb_url"] = (
            f"/v1/captures/{capture_id}/frames/{frame['frame_id']}/thumb"
            if row["preview_state"] == "ready" and row["integrity_state"] == "verified" else None
        )
    return {"items": items[:limit], "next_cursor": encode(items[limit-1]["frame_id"]) if len(items) > limit else None}


def preview(capture_id, frame_id=None):
    svc = services()
    with svc.db.cursor() as cur:
        row = authorized_capture(cur, capture_id, media=True)
        check_integrity(row)
        if row["preview_state"] != "ready":
            raise missing()
        if frame_id is None:
            key = row["cover_key"]
        else:
            cur.execute("SELECT 1 FROM capture.frames WHERE capture_id=%s AND frame_id=%s", (capture_id, frame_id))
            if cur.fetchone() is None:
                raise missing()
            key = f"{preview_base(row)}/thumbs/frame_{frame_id:06}.jpg"
    try:
        file = svc.storage.get(key)
    except MissingObject:
        set_pending(svc.db, capture_id)
        raise missing() from None
    body = file["Body"]
    response = Response(body.iter_chunks(CHUNK), mimetype="image/jpeg")
    response.content_length = file["ContentLength"]
    response.call_on_close(body.close)
    return response


@bp.get("/captures/<ident:capture_id>/cover")
def cover(capture_id):
    return preview(capture_id)


@bp.get("/captures/<ident:capture_id>/frames/<int:frame_id>/thumb")
def thumb(capture_id, frame_id):
    if frame_id > 999999:
        raise missing()
    return preview(capture_id, frame_id)


class ZipOutput:
    def __init__(self):
        self.data = bytearray()

    def write(self, data):
        self.data.extend(data)
        return len(data)

    def flush(self):
        pass

    def drain(self):
        data = bytes(self.data)
        self.data.clear()
        return data


def stream_zip(root, files):
    output = ZipOutput()
    with ZipFile(output, "w", compression=ZIP_STORED) as archive:
        for file in files:
            with archive.open(file["path"], "w", force_zip64=True) as member, (root / file["path"]).open("rb") as source:
                while chunk := source.read(CHUNK):
                    member.write(chunk)
                    yield output.drain()
            yield output.drain()
    yield output.drain()


def original(capture_id, file_id=None):
    svc = services()
    with svc.db.cursor() as cur:
        row = authorized_capture(cur, capture_id, media=True)
        check_integrity(row)
        if file_id:
            cur.execute("SELECT * FROM capture.files WHERE capture_id=%s AND file_id=%s", (capture_id, file_id))
        else:
            cur.execute("SELECT * FROM capture.files WHERE capture_id=%s ORDER BY path", (capture_id,))
        files = cur.fetchall()
        if not files:
            raise missing()
    resources = ExitStack()
    try:
        root = resources.enter_context(svc.scratch.directory(sum(file["size_bytes"] for file in files)))
        for file in files:
            destination = root / file["path"]
            destination.parent.mkdir(parents=True, exist_ok=True)
            try:
                with destination.open("xb") as output:
                    svc.storage.verify_file(file["object_key"], file, output)
            except (MissingObject, ChangedObject):
                damaged(svc.db, capture_id, row["dataset_id"])
                raise Problem(409, "CAPTURE_DAMAGED", "An original is missing or differs from its SHA-256",
                              {"path": file["path"]}) from None
        # Check again after preparing potentially large responses.
        with svc.db.cursor() as cur:
            check_integrity(authorized_capture(cur, capture_id, media=True))
        if file_id:
            file = files[0]
            stream = resources.enter_context((root / file["path"]).open("rb"))
            response = Response(iter(lambda: stream.read(CHUNK), b""), mimetype=mime(file["kind"]))
            response.content_length = file["size_bytes"]
        else:
            response = Response(stream_zip(root, files), mimetype="application/zip")
            response.headers["Content-Disposition"] = dump_options_header("attachment", {"filename": f"{capture_id}.zip"})
        response.call_on_close(resources.close)
        return response
    except BaseException:
        resources.close()
        raise


@bp.get("/captures/<ident:capture_id>/files/<ident:file_id>")
def original_file(capture_id, file_id):
    return original(capture_id, file_id)


@bp.get("/captures/<ident:capture_id>/download")
def download(capture_id):
    return original(capture_id)
