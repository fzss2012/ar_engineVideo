import logging
from datetime import datetime, timezone
from pathlib import Path
from threading import BoundedSemaphore
from types import SimpleNamespace
from uuid import UUID, uuid4

import jwt
import psycopg2
from flask import Flask, current_app, g, request, send_from_directory
from itsdangerous import BadData, URLSafeSerializer
from werkzeug.exceptions import HTTPException, ClientDisconnected

from .core import (ROLES, SLUG, Database, Problem, Scratch, Settings, StrictUUID, invalid, load_json, missing,
                   unavailable)
from .storage import Storage


def services():
    return current_app.extensions["capture"]


def data(max_bytes=None):
    if request.mimetype != "application/json":
        raise invalid("Content-Type must be application/json")
    # Separate JSON limits from the streaming binary ingress.
    limit = min(8 * 1024**2, services().settings.max_files * 220 + 65536)
    if max_bytes is not None:
        limit = min(limit, max_bytes)
    body = request.stream.read(limit + 1)
    if len(body) > limit:
        raise Problem(413, "LIMIT_EXCEEDED", "Request JSON exceeds limit", {"max_bytes": limit})
    return load_json(body)


def require_dataset(cur, *, slug=None, dataset_id=None, minimum="viewer", lock=False):
    if slug is not None and not SLUG.fullmatch(slug):
        raise missing()
    field, value = ("slug", slug) if slug is not None else ("dataset_id", dataset_id)
    cur.execute(f"SELECT * FROM capture.datasets WHERE {field}=%s" + (" FOR UPDATE" if lock else ""), (value,))
    ds = cur.fetchone()
    if ds is None:
        raise missing()
    cur.execute("SELECT role FROM capture.members WHERE dataset_id=%s AND subject_id=%s", (ds["dataset_id"], g.subject))
    member = cur.fetchone()
    if member is None:
        raise missing()
    if ROLES[member["role"]] < ROLES[minimum]:
        raise Problem(403, "FORBIDDEN", "Insufficient dataset permission")
    ds["role"] = member["role"]
    return ds


def pagination(scope, frames=False):
    raw_limit = request.args.get("limit", "50")
    if not raw_limit.isascii() or not raw_limit.isdecimal() or len(raw_limit) > 3 or not 1 <= int(raw_limit) <= 100:
        raise invalid("limit must be between 1 and 100")
    serializer = services().cursor

    def encode(*position):
        return serializer.dumps([scope, list(position)])

    token = request.args.get("cursor")
    position = (-1,) if frames else (None, None)
    if token:
        try:
            bound, raw = serializer.loads(token)
            if bound != scope:
                raise ValueError()
            if frames:
                (position_id,) = raw
                if type(position_id) is not int or not 0 <= position_id <= 999999:
                    raise ValueError()
                position = (position_id,)
            else:
                position = datetime.fromisoformat(raw[0]), UUID(raw[1])
                if position[0].tzinfo is None:
                    raise ValueError()
        except (BadData, ValueError, TypeError, IndexError):
            raise invalid("Cursor is invalid for the current filters") from None
    return int(raw_limit), position, encode


class CaptureJSON(Flask.json_provider_class):
    @staticmethod
    def default(value):
        if isinstance(value, datetime):
            return value.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')
        return Flask.json_provider_class.default(value)


class CaptureFlask(Flask):
    json_provider_class = CaptureJSON


def create_app(settings=None, db=None, storage=None):
    from .auth import bp as password_auth, install_signer, session_active
    from .catalog import bp as catalog
    from .media import bp as media
    from .uploads import bp as uploads
    settings = settings or Settings.from_env()
    app = CaptureFlask(__name__, static_folder=None)
    app.extensions["capture"] = SimpleNamespace(
        settings=settings, db=db or Database(settings), storage=storage or Storage(settings),
        scratch=Scratch(settings), put_slots=BoundedSemaphore(settings.transfers),
        cursor=URLSafeSerializer(settings.cursor_secret, salt="capture-v1-cursor"),
    )
    app.url_map.converters["ident"] = StrictUUID
    app.register_blueprint(catalog)
    app.register_blueprint(uploads)
    app.register_blueprint(media)
    app.register_blueprint(password_auth)
    key = jwt.algorithms.get_default_algorithms()["RS256"].prepare_key(settings.public_key)
    install_signer(app.extensions["capture"], key)

    @app.before_request
    def auth():
        g.request_id = str(uuid4())
        if not request.path.startswith("/v1/") or request.blueprint == password_auth.name:
            return
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        try:
            if scheme.lower() != "bearer" or not token or len(token) > 8192:
                raise jwt.InvalidTokenError()
            claims = jwt.decode(token, key, algorithms=["RS256"], issuer=settings.issuer,
                                audience=settings.audience, leeway=10,
                                options={"require": ["sub", "exp", "iat", "iss", "aud"]})
            subject = claims["sub"]
            if not isinstance(subject, str) or not subject.strip() or len(subject) > 255 or "\0" in subject:
                raise jwt.InvalidTokenError()
            subject.encode("utf-8")
            if (type(claims["iat"]) is not int or type(claims["exp"]) is not int
                    or not 0 < claims["exp"] - claims["iat"] <= 3600):
                raise jwt.InvalidTokenError()
        except (jwt.InvalidTokenError, UnicodeError, ValueError, TypeError, OverflowError):
            raise Problem(401, "UNAUTHENTICATED", "A valid short-lived bearer token is required") from None
        if "capture_session" in claims and not session_active(services(), subject, claims["capture_session"]):
            raise Problem(401, "SESSION_EXPIRED", "登录已过期，请重新登录")
        g.subject = subject

    @app.after_request
    def headers(response):
        response.headers["X-Request-ID"] = g.request_id
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        if request.path.startswith("/v1/"):
            response.headers["Cache-Control"] = "private, no-store"
        return response

    @app.errorhandler(Problem)
    def problem(error):
        headers = {"Retry-After": str(error.details.get("retry_after", 3))} if error.retryable else {}
        if error.status == 401:
            headers["WWW-Authenticate"] = "Bearer"
        logging.getLogger("capture.api").info("request_id=%s code=%s", g.request_id, error.code)
        return error.body(g.request_id), error.status, headers

    @app.errorhandler(psycopg2.Error)
    def database_error(error):
        return problem(unavailable())

    @app.errorhandler(ClientDisconnected)
    def disconnected(error):
        return problem(Problem(422, "FILE_MISMATCH", "Request body ended before the declared length"))

    @app.errorhandler(HTTPException)
    def http_error(error):
        return problem(missing() if error.code == 404 else Problem(error.code, error.name.upper().replace(" ", "_"),
                                                                error.name))

    @app.errorhandler(Exception)
    def internal(error):
        logging.getLogger("capture.api").error("request_id=%s code=INTERNAL error_type=%s",
                                                g.request_id, type(error).__name__)
        return problem(Problem(500, "INTERNAL", "An unexpected server error occurred"))

    @app.get("/healthz")
    def health():
        return {"status": "ok"}

    @app.get("/v1/me")
    def whoami():
        return {"subject_id": g.subject}

    web_root = Path(__file__).parent / "web"

    @app.get("/")
    @app.get("/app.js")
    @app.get("/app.css")
    def web():
        name = request.path[1:] or "index.html"
        response = send_from_directory(web_root, name)
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' blob:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
        )
        return response

    return app
