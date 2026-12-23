import argparse
import concurrent.futures
import getpass
import sys
import logging
import signal
import threading
import time
from uuid import UUID, uuid4

import psycopg2

from .app import create_app
from .core import SLUG, Problem
from .maintenance import (audit_layout, audit_published, cleanup_staging, expire, export_cards,
                          reconcile_staging, verify_originals)
from .worker import finalize, previews

log = logging.getLogger("capture")


def worker(svc):
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    next_expiry = next_audit = next_batch = next_export = 0
    position = None
    while not stop.is_set():
        active = False
        now = time.monotonic()
        for job in (finalize, previews):
            active = guarded(job, svc) or active
        if now >= next_expiry:
            guarded(expire, svc)
            next_expiry = now + 10
        if now >= next_export:
            guarded(export_cards, svc)
            next_export = now + 10
        if now >= next_audit:
            for job in (reconcile_staging, cleanup_staging, audit_layout):
                guarded(job, svc)
            next_audit = now + svc.settings.audit_interval
        if now >= next_batch:
            position = guarded(audit_published, svc, position)
            next_batch = now + (5 if position else svc.settings.audit_interval)
        if not active:
            stop.wait(1)


def guarded(job, svc, *args):
    try:
        return job(svc, *args)
    except (Problem, psycopg2.Error, OSError) as exc:
        log.warning("stage=%s code=%s", job.__name__, getattr(exc, "code", "DEPENDENCY_UNAVAILABLE"))
    except Exception as exc:
        log.error("stage=%s code=INTERNAL error_type=%s", job.__name__, type(exc).__name__)
    return None


def conditional(svc):
    key = "/".join(["uploads", *(str(uuid4()) for _ in range(3))])
    candidates = [b"first", b"second"]
    barrier = threading.Barrier(2)

    def race(payload):
        barrier.wait()
        return svc.storage.put(key, payload, content_type="application/octet-stream", create=True)

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(race, candidates))
        if results.count(True) != 1:
            raise ValueError("Conditional write did not elect exactly one writer")
        response = svc.storage.get(key)
        try:
            actual = response["Body"].read()
        finally:
            response["Body"].close()
        if actual != candidates[results.index(True)]:
            raise ValueError("Conditional write overwrote the winner")
        print("Concurrent conditional writes verified")
    finally:
        svc.storage.delete_staging(key)


def password_admin(parser, args):
    from .auth import revoke, set_account_password

    try:
        with psycopg2.connect(args.dsn, connect_timeout=5) as connection, connection.cursor() as cur:
            if args.command == "set-password":
                if sys.stdin.isatty():
                    password = getpass.getpass("Capture password: ")
                    if password != getpass.getpass("Repeat password: "):
                        raise ValueError("Passwords do not match")
                else:
                    password = sys.stdin.readline(4098).rstrip("\r\n")
                set_account_password(cur, args.subject, password, login_name=args.username)
            elif args.command == "revoke-session":
                if not revoke(cur, UUID(args.session_id)):
                    raise ValueError("No active session with that ID")
            else:
                cur.execute("""
                    SELECT session_id,expires_at FROM capture.auth_sessions WHERE subject_id=%s
                        AND revoked_at IS NULL AND expires_at > clock_timestamp() ORDER BY expires_at DESC
                """, (args.subject,))
                for identifier, ends in cur:
                    print(identifier, ends.isoformat())
    except psycopg2.errors.UniqueViolation:
        parser.error("Capture username is already in use")
    except ValueError as exc:
        parser.error(str(exc))
    if args.command == "set-password":
        print("Capture password updated")
    elif args.command == "revoke-session":
        print("Capture session revoked")


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("worker")
    commands.add_parser("dev")
    commands.add_parser("check-conditional-write")
    bootstrap = commands.add_parser("bootstrap")
    bootstrap.add_argument("--slug", default="arengine-objects")
    bootstrap.add_argument("--title", default="物体采集")
    bootstrap.add_argument("--manager", required=True)
    check = commands.add_parser("verify")
    check.add_argument("capture_id")
    for name, argument in (("set-password", "subject"), ("list-sessions", "subject"), ("revoke-session", "session_id")):
        command = commands.add_parser(name)
        command.add_argument(argument)
        if name == "set-password":
            command.add_argument("--username", help="Change the login name while keeping the same Capture subject")
        command.add_argument("--dsn", default="dbname=usd user=postgres host=/var/run/postgresql")
    args = parser.parse_args()
    if args.command in ("set-password", "list-sessions", "revoke-session"):
        password_admin(parser, args)
        return
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    app = create_app()
    svc = app.extensions["capture"]
    if args.command == "worker":
        worker(svc)
    elif args.command == "dev":
        app.run(host="127.0.0.1", port=svc.settings.port)
    elif args.command == "check-conditional-write":
        conditional(svc)
    elif args.command == "verify":
        with svc.db.cursor() as cur:
            cur.execute("SELECT * FROM capture.sessions WHERE capture_id=%s AND published_at IS NOT NULL",
                        (args.capture_id,))
            row = cur.fetchone()
        if row is None or not verify_originals(svc, row):
            raise SystemExit(1)
        print("Originals verified")
    else:
        if not SLUG.fullmatch(args.slug) or not args.title.strip() or not args.manager.strip() or len(args.manager) > 255:
            parser.error("Invalid dataset slug, title or manager subject")
        with svc.db.cursor() as cur:
            cur.execute("""
                INSERT INTO capture.datasets (dataset_id,slug,title) VALUES (%s,%s,%s)
                ON CONFLICT (slug) DO NOTHING RETURNING dataset_id
            """, (uuid4(), args.slug, args.title.strip()))
            row = cur.fetchone()
            if row is None:
                parser.error("Dataset already exists")
            cur.execute("INSERT INTO capture.members (dataset_id,subject_id,role) VALUES (%s,%s,'manager')",
                        (row["dataset_id"], args.manager))
        print("Dataset and first manager created")


if __name__ == "__main__":
    main()
