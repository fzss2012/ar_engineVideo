import hashlib
import logging
import os
import re
import shutil
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import BoundedSemaphore, Lock
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import psycopg2
from psycopg2 import extensions
from psycopg2.extras import RealDictCursor, register_uuid
from psycopg2.pool import ThreadedConnectionPool
from werkzeug.routing import BaseConverter, ValidationError

from scripts.validate_capture import parse_record

log = logging.getLogger("capture")
register_uuid()
SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
FRAME_PATH = re.compile(r"(images|depth|confidence)/frame_([0-9]{6})\.(jpg|png)")
FIXED = {"manifest.json": "manifest", "frames.jsonl": "journal", "imu.csv": "imu"}
UPLOADABLE = ("pending", "uploading")
TERMINAL = ("received", "failed", "canceled", "expired")
ROLES = {"viewer": 0, "uploader": 1, "manager": 2}
CHUNK = 256 * 1024


class Problem(Exception):
    def __init__(self, status, code, message, details=None, retryable=False):
        super().__init__(message)
        self.status, self.code, self.details, self.retryable = status, code, details or {}, retryable

    def body(self, request_id=None):
        return dict(code=self.code, message=str(self), retryable=self.retryable,
                    request_id=request_id or str(uuid4()), details=self.details)


def invalid(message, **details):
    return Problem(400, "INVALID_REQUEST", message, details)


def missing():
    return Problem(404, "NOT_FOUND", "Resource not found")


def unavailable():
    return Problem(503, "DEPENDENCY_UNAVAILABLE", "Storage temporarily unavailable", retryable=True)


def identifier(value, field):
    if isinstance(value, str):
        try:
            parsed = UUID(value)
            if str(parsed) == value.lower():
                return parsed
        except ValueError:
            pass
    raise invalid(f"{field} must be a UUID")


class StrictUUID(BaseConverter):
    regex = r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"

    def to_python(self, value):
        try:
            return UUID(value)
        except ValueError:
            raise ValidationError from None


def exact_keys(data, required, optional=()):
    if (set(required) - data.keys()) or (data.keys() - set(required) - set(optional)):
        raise invalid("Unexpected or missing request fields", required=list(required), optional=list(optional))


def file_kind(path):
    if not isinstance(path, str):
        raise invalid("File path must be a string")
    if path in FIXED:
        return FIXED[path], None
    match = FRAME_PATH.fullmatch(path)
    if match and (match[1] == "images") == (match[3] == "jpg"):
        return {"images": "image"}.get(match[1], match[1]), int(match[2])
    raise invalid("File path is outside the capture contract", path=path[:160])


def inventory(files):
    canonical = "".join(f"{f['path']}\t{f['size_bytes']}\t{f['sha256']}\n"
                        for f in sorted(files, key=lambda f: f["path"]))
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def read_inventory(data, settings):
    exact_keys(data, ("client_upload_id", "folder_id", "purpose", "files"))
    client = identifier(data["client_upload_id"], "client_upload_id")
    folder = None if data["folder_id"] is None else identifier(data["folder_id"], "folder_id")
    purpose, files = data["purpose"], data["files"]
    if purpose not in ("archive", "diagnostic") or not isinstance(files, list):
        raise invalid("Expected archive or diagnostic purpose and a file list")
    if len(files) > settings.max_files:
        raise Problem(413, "LIMIT_EXCEEDED", "Too many files", {"max_files": settings.max_files})
    paths, total = set(), 0
    for item in files:
        if not isinstance(item, dict):
            raise invalid("Expected a file object")
        exact_keys(item, ("path", "size_bytes", "sha256"))
        path, size, digest = item["path"], item["size_bytes"], item["sha256"]
        item["kind"], item["frame_id"] = file_kind(path)
        if path in paths:
            raise invalid("Duplicate path", path=path)
        paths.add(path)
        if type(size) is not int or size < 0 or (size == 0 and (purpose, path) != ("diagnostic", "frames.jsonl")):
            raise invalid("Invalid size_bytes", path=path)
        if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise invalid("Expected lowercase SHA-256", path=path)
        total += size
        if size > settings.max_file or total > settings.max_bundle:
            raise Problem(413, "LIMIT_EXCEEDED", "Capture exceeds byte limits",
                          {"path": path, "max_file_bytes": settings.max_file, "max_bundle_bytes": settings.max_bundle})
    if not {"manifest.json", "frames.jsonl"} <= paths:
        raise invalid("manifest.json and frames.jsonl are required")
    return client, folder, purpose, files, total, inventory(files)


@dataclass(frozen=True)
class Settings:
    dsn: str
    endpoint: str
    bucket: str
    access_key: str
    secret_key: str
    issuer: str
    audience: str
    public_key: str
    cursor_secret: bytes
    scratch: Path = Path(tempfile.gettempdir())
    max_file: int = 32 * 1024**2
    max_bundle: int = 512 * 1024**2
    max_files: int = 3000
    max_pixels: int = 20_000_000
    scratch_reserve: int = 512 * 1024**2
    upload_hours: int = 24
    lease_seconds: int = 90
    staging_grace: int = 3600
    failed_retention: int = 7 * 86400
    audit_interval: int = 3600
    transfers: int = 4
    port: int = 8080
    ca_bundle: str | None = None
    signing_key: str | None = None
    auth_trust_proxy: bool = False

    @classmethod
    def from_env(cls):
        env = os.environ
        dsn = env["CAPTURE_DSN"]
        endpoint = env["CAPTURE_S3_ENDPOINT"].rstrip("/")
        s3_url = urlsplit(endpoint)
        pg = extensions.parse_dsn(dsn)
        local = {"localhost", "127.0.0.1", "::1"}
        pg_host = pg.get("host", env.get("PGHOST", "localhost"))
        pg_address = pg.get("hostaddr", env.get("PGHOSTADDR", ""))
        remote = any(host not in local and not host.startswith("/") for host in pg_host.split(","))
        remote = remote or any(address and address not in local for address in pg_address.split(","))
        if remote:
            if pg.get("sslmode") != "verify-full":
                raise ValueError("A remote PostgreSQL host requires sslmode=verify-full")
        if (s3_url.scheme not in ("http", "https") or s3_url.path or s3_url.query or s3_url.fragment
                or s3_url.username or not s3_url.hostname or (s3_url.scheme == "http" and s3_url.hostname not in local)):
            raise ValueError("S3 endpoint must be an HTTPS origin or an HTTP loopback origin")
        secret = env["CAPTURE_CURSOR_SECRET"].encode()
        if len(secret) < 32:
            raise ValueError("CAPTURE_CURSOR_SECRET requires at least 32 bytes")
        numbers = {field: int(env["CAPTURE_" + field.upper()]) for field in (
            "max_file", "max_bundle", "max_files", "max_pixels", "scratch_reserve", "upload_hours",
            "lease_seconds", "staging_grace", "failed_retention", "audit_interval", "transfers", "port"
        ) if "CAPTURE_" + field.upper() in env}
        if any(number <= 0 for number in numbers.values()):
            raise ValueError("Capture limits must be positive")
        signing_path = env.get("CAPTURE_JWT_SIGNING_KEY")
        if not signing_path and env.get("CREDENTIALS_DIRECTORY"):
            credential = Path(env["CREDENTIALS_DIRECTORY"]) / "capture-jwt"
            signing_path = credential if credential.is_file() else None
        return cls(dsn, endpoint, env.get("CAPTURE_S3_BUCKET", "simready-capture"),
                   env["CAPTURE_S3_ACCESS_KEY"], env["CAPTURE_S3_SECRET_KEY"],
                   env["CAPTURE_JWT_ISSUER"], env["CAPTURE_JWT_AUDIENCE"],
                   Path(env["CAPTURE_JWT_PUBLIC_KEY"]).read_text(encoding="utf-8"), secret,
                   scratch=Path(env.get("CAPTURE_SCRATCH", tempfile.gettempdir())),
                   ca_bundle=env.get("CAPTURE_S3_CA"),
                   signing_key=Path(signing_path).read_text(encoding="utf-8") if signing_path else None,
                   auth_trust_proxy=env.get("CAPTURE_AUTH_TRUST_PROXY") == "1", **numbers)


class Database:
    def __init__(self, settings):
        self.pool = ThreadedConnectionPool(1, settings.transfers * 2 + 12,
                                           settings.dsn, connect_timeout=5)

    @contextmanager
    def cursor(self, autocommit=False):
        connection = self.pool.getconn()
        try:
            connection.autocommit = autocommit
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                yield cursor
            if not autocommit:
                connection.commit()
        except BaseException:
            if not connection.closed and not autocommit:
                connection.rollback()
            raise
        finally:
            self.pool.putconn(connection, close=bool(connection.closed))

    @contextmanager
    def attempt(self, attempt_id, wait=True):
        # Session-level lock spans a streaming write without holding a transaction.
        key = "capture-attempt:" + str(attempt_id)
        with self.cursor(autocommit=True) as cur:
            command = "pg_advisory_lock" if wait else "pg_try_advisory_lock"
            cur.execute(f"SELECT {command}(hashtextextended(%s, 0)) AS acquired", (key,))
            acquired = wait or cur.fetchone()["acquired"]
            try:
                yield acquired
            finally:
                if acquired:
                    cur.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", (key,))


class Scratch:
    def __init__(self, settings):
        self.path = settings.scratch
        self.path.mkdir(parents=True, exist_ok=True)
        self.reserve = settings.scratch_reserve
        self.slots = BoundedSemaphore(settings.transfers)
        self.lock = Lock()
        self.reserved = 0

    @contextmanager
    def directory(self, size):
        if not self.slots.acquire(blocking=False):
            raise unavailable()
        admitted = False
        try:
            with self.lock:
                if shutil.disk_usage(self.path).free < self.reserved + size + self.reserve:
                    raise unavailable()
                self.reserved += size
                admitted = True
            with tempfile.TemporaryDirectory(dir=self.path, prefix="capture-") as directory:
                yield Path(directory)
        finally:
            if admitted:
                with self.lock:
                    self.reserved -= size
            self.slots.release()


def load_json(data):
    try:
        return parse_record(data.decode("utf-8"))
    except (ValueError, RecursionError):
        raise invalid("Expected a UTF-8 JSON object with unique fields and finite numbers") from None
