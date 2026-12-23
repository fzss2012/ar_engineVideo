import hashlib
import hmac
import ipaddress
import re
import secrets
from datetime import datetime, timedelta, timezone
from threading import BoundedSemaphore
from uuid import UUID, uuid4

import jwt
from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError
from flask import Blueprint, request

from .app import data, services
from .core import Problem, exact_keys, invalid, unavailable

bp = Blueprint("password_auth", __name__, url_prefix="/v1/auth")
USERNAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._@-]{0,127}")
REFRESH_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
PASSWORD_HASHER = PasswordHasher(type=Type.ID, time_cost=3, memory_cost=32768, parallelism=1)
ACCESS_SECONDS = 900
SESSION_LIFETIME = timedelta(days=30)
PASSWORD_SLOTS = BoundedSemaphore(3)


def denied():
    return Problem(401, "LOGIN_FAILED", "用户名或密码不正确")


def expired():
    return Problem(401, "SESSION_EXPIRED", "登录已过期，请重新登录")


def install_signer(svc, public_key):
    if not svc.settings.signing_key:
        return
    signing_key = jwt.algorithms.get_default_algorithms()["RS256"].prepare_key(svc.settings.signing_key)
    if signing_key.public_key().public_numbers() != public_key.public_numbers():
        raise ValueError("The Capture password-login signing key does not match the configured public key")
    svc.signing_key = signing_key
    svc.dummy_password_hash = PASSWORD_HASHER.hash(secrets.token_urlsafe(36))


def auth_service():
    svc = services()
    if not getattr(svc, "signing_key", None):
        raise Problem(503, "PASSWORD_LOGIN_DISABLED", "服务尚未启用密码登录")
    return svc


def session_active(svc, subject, session):
    try:
        session_id = UUID(session)
    except (TypeError, ValueError, AttributeError):
        return False
    with svc.db.cursor() as cur:
        cur.execute("""
            SELECT 1 FROM capture.auth_sessions WHERE session_id=%s AND subject_id=%s
                AND revoked_at IS NULL AND expires_at > clock_timestamp()
        """, (session_id, subject))
        return cur.fetchone() is not None


def client_ip(svc):
    try:
        host = ipaddress.ip_address(request.remote_addr or "0.0.0.0")
        if svc.settings.auth_trust_proxy and host.is_loopback:
            forwarded = request.headers.get("X-Capture-Client-IP")
            if forwarded:
                return str(ipaddress.ip_address(forwarded))
        return str(host)
    except ValueError:
        return "unknown"


def reserve_login(svc, username):
    """Reserve attempts before doing expensive password verification."""
    with svc.db.cursor() as cur:
        cur.execute("""
            SELECT subject_id,password_hash FROM capture.auth_accounts WHERE COALESCE(login_name,subject_id)=%s
        """, (username,))
        account = cur.fetchone()
        scopes = [(f"source:{client_ip(svc)}", 35, 300), ("global", 120, 60)]
        if account:
            scopes.append((f"account:{account['subject_id']}", 10, 300))
        for scope, max_attempts, seconds in scopes:
            key = hmac.digest(svc.settings.cursor_secret, scope.encode("utf-8"), "sha256").hex()
            cur.execute("""
                INSERT INTO capture.auth_login_limits AS rate (scope, resets_at, attempts)
                VALUES (%s, clock_timestamp() + %s, 1)
                ON CONFLICT (scope) DO UPDATE SET
                    resets_at = CASE WHEN rate.resets_at <= clock_timestamp() THEN EXCLUDED.resets_at
                                ELSE rate.resets_at END,
                    attempts = CASE WHEN rate.resets_at <= clock_timestamp() THEN 1
                               ELSE LEAST(rate.attempts + 1, %s) END
                RETURNING attempts, GREATEST(1, CEIL(EXTRACT(EPOCH FROM resets_at - clock_timestamp())))::integer AS retry
            """, (key, timedelta(seconds=seconds), max_attempts + 1))
            rate = cur.fetchone()
            if rate["attempts"] > max_attempts:
                return None, rate["retry"]
            if scope == "global" and rate["attempts"] == 1:
                cur.execute("""
                    DELETE FROM capture.auth_login_limits WHERE scope IN (
                        SELECT scope FROM capture.auth_login_limits
                        WHERE resets_at < clock_timestamp() - interval '1 day' FOR UPDATE SKIP LOCKED LIMIT 500
                    )
                """)
                cur.execute("""
                    DELETE FROM capture.auth_sessions WHERE session_id IN (
                        SELECT session_id FROM capture.auth_sessions
                        WHERE expires_at < clock_timestamp() - interval '1 day' FOR UPDATE SKIP LOCKED LIMIT 500
                    )
                """)
        return account, None


def sign(svc, subject, session_id, refresh):
    now = int(datetime.now(timezone.utc).timestamp())
    settings = svc.settings
    access = jwt.encode({
        "sub": subject, "iss": settings.issuer, "aud": settings.audience,
        "iat": now, "exp": now + ACCESS_SECONDS, "capture_session": str(session_id),
    }, svc.signing_key, algorithm="RS256")
    return {"access_token": access, "refresh_token": refresh, "expires_in": ACCESS_SECONDS, "subject_id": subject}


def new_refresh(cur, session_id):
    refresh = secrets.token_urlsafe(32)
    cur.execute("INSERT INTO capture.auth_refresh_tokens (token_hash,session_id) VALUES (%s,%s)",
                (hashlib.sha256(refresh.encode("ascii")).digest(), session_id))
    return refresh


def auth_fields(keys):
    payload = data(max_bytes=4096)
    exact_keys(payload, keys)
    return payload


def valid_password(password):
    if not isinstance(password, str):
        return False
    try:
        return 1 <= len(password.encode("utf-8")) <= 1024
    except UnicodeError:
        return False


@bp.post("/login")
def login():
    svc = auth_service()
    payload = auth_fields(("username", "password"))
    username, password = payload["username"], payload["password"]
    if not isinstance(username, str) or not USERNAME.fullmatch(username) or not valid_password(password):
        raise denied()
    if not PASSWORD_SLOTS.acquire(blocking=False):
        raise unavailable()
    try:
        account, wait = reserve_login(svc, username)
        if wait is not None:
            raise Problem(429, "LOGIN_RATE_LIMITED", "登录尝试过多，请稍后重试",
                          {"retry_after": wait}, retryable=True)
        password_hash = account['password_hash'] if account else svc.dummy_password_hash
        try:
            PASSWORD_HASHER.verify(password_hash, password)
        except (VerificationError, InvalidHashError):
            raise denied() from None
        if account is None:
            raise denied()
        subject = account['subject_id']
        with svc.db.cursor() as cur:
            # Protect against a password change between checking it and creating the session.
            lock_account(cur, subject)
            cur.execute("""
                SELECT 1 FROM capture.auth_accounts a WHERE subject_id=%s AND password_hash=%s
                    AND COALESCE(a.login_name,a.subject_id)=%s
                    AND EXISTS (SELECT 1 FROM capture.members m WHERE m.subject_id=a.subject_id)
            """, (subject, password_hash, username))
            if cur.fetchone() is None:
                raise denied()
            session_id = uuid4()
            cur.execute("""
                INSERT INTO capture.auth_sessions (session_id,subject_id,expires_at)
                VALUES (%s,%s,clock_timestamp()+%s)
            """, (session_id, subject, SESSION_LIFETIME))
            refresh = new_refresh(cur, session_id)
            result = sign(svc, subject, session_id, refresh)
        return result
    finally:
        PASSWORD_SLOTS.release()


def presented_refresh():
    token = auth_fields(("refresh_token",))["refresh_token"]
    if not isinstance(token, str) or not REFRESH_TOKEN.fullmatch(token):
        raise expired()
    return hashlib.sha256(token.encode("ascii")).digest()


def lock_session(cur, presented):
    cur.execute("""
        SELECT s.session_id,s.subject_id,s.revoked_at,s.expires_at <= clock_timestamp() AS expired
        FROM capture.auth_sessions s JOIN capture.auth_refresh_tokens t USING (session_id)
        WHERE t.token_hash=%s FOR UPDATE OF s
    """, (presented,))
    return cur.fetchone()


def revoke(cur, session_id):
    cur.execute("""
        UPDATE capture.auth_sessions SET revoked_at=clock_timestamp() WHERE session_id=%s AND revoked_at IS NULL
    """, (session_id,))
    return cur.rowcount


@bp.post("/refresh")
def refresh():
    svc = auth_service()
    presented = presented_refresh()
    result = None
    with svc.db.cursor() as cur:
        session = lock_session(cur, presented)
        if session and not session["expired"] and session["revoked_at"] is None:
            session_id, subject = session["session_id"], session["subject_id"]
            cur.execute("""
                UPDATE capture.auth_refresh_tokens SET used_at=clock_timestamp()
                WHERE token_hash=%s AND used_at IS NULL
            """, (presented,))
            if cur.rowcount:
                result = sign(svc, subject, session_id, new_refresh(cur, session_id))
            else:
                revoke(cur, session_id)
    if result is None:
        raise expired()
    return result


@bp.post("/logout")
def logout():
    svc = auth_service()
    presented = presented_refresh()
    with svc.db.cursor() as cur:
        session = lock_session(cur, presented)
        if session:
            revoke(cur, session["session_id"])
    return "", 204


def lock_account(cur, subject):
    cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("capture-auth-password:" + subject,))


def set_account_password(cur, subject, password, login_name=None):
    if not USERNAME.fullmatch(subject) or (login_name is not None and not USERNAME.fullmatch(login_name)):
        raise ValueError("Invalid Capture username")
    if not valid_password(password):
        raise ValueError("Use a nonempty password of up to 1024 UTF-8 bytes")
    password_hash = PASSWORD_HASHER.hash(password)
    lock_account(cur, subject)
    cur.execute("SELECT 1 FROM capture.members WHERE subject_id=%s LIMIT 1", (subject,))
    if cur.fetchone() is None:
        raise ValueError("The subject must already have a dataset membership")
    cur.execute("""
        INSERT INTO capture.auth_accounts AS account (subject_id,password_hash,login_name) VALUES (%s,%s,%s)
        ON CONFLICT (subject_id) DO UPDATE
            SET password_hash=EXCLUDED.password_hash,changed_at=clock_timestamp(),
                login_name=COALESCE(EXCLUDED.login_name,account.login_name)
    """, (subject, password_hash, login_name))
    cur.execute("UPDATE capture.auth_sessions SET revoked_at=clock_timestamp() WHERE subject_id=%s AND revoked_at IS NULL",
                (subject,))
