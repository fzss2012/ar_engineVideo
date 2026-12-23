import hashlib
import io
import json
import os
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from tempfile import TemporaryDirectory
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from scripts import validate_capture
from scripts.test_validate_capture import make_png

from . import catalog, validation
from .__main__ import conditional
from .app import create_app
from .core import Settings
from .maintenance import (audit_layout, cleanup_staging, expire, export_cards, export_info, reconcile_staging,
                          verify_originals)
from .storage import final_key
from .uploads import upload_by_id
from .worker import claim_upload, finalize, previews


@unittest.skipUnless(os.getenv("CAPTURE_TEST_DSN"), "requires isolated PostgreSQL and MinIO")
class Integration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.settings = Settings(
            os.environ["CAPTURE_TEST_DSN"], os.getenv("CAPTURE_TEST_S3", "http://127.0.0.1:59069"),
            "capture-test-" + uuid4().hex[:14], os.environ["CAPTURE_TEST_S3_KEY"],
            os.environ["CAPTURE_TEST_S3_SECRET"], "capture-test-issuer", "capture-test",
            cls.key.public_key().public_bytes(serialization.Encoding.PEM,
                                              serialization.PublicFormat.SubjectPublicKeyInfo).decode(),
            b"test-only-cursor-key-test-only-cursor-key", staging_grace=1,
        )
        cls.app = create_app(cls.settings)
        cls.svc = cls.app.extensions["capture"]
        cls.svc.storage.s3.create_bucket(Bucket=cls.settings.bucket)
        cls.slug = "test-" + uuid4().hex[:8]
        cls.dataset = uuid4()
        cls.subject = "manager-" + cls.slug
        cls.viewer = "viewer-" + cls.slug
        cls.outside = "outside-" + cls.slug
        with cls.svc.db.cursor() as cur:
            cur.execute("INSERT INTO capture.datasets (dataset_id,slug,title) VALUES (%s,%s,'Test captures')",
                        (cls.dataset, cls.slug))
            cur.execute("INSERT INTO capture.members (dataset_id,subject_id,role) VALUES (%s,%s,'manager'),(%s,%s,'viewer')",
                        (cls.dataset, cls.subject, cls.dataset, cls.viewer))
        cls.dataset_path = f"/v1/datasets/{cls.slug}"
        cls.samples = {p.parent.name.rsplit("_", 1)[1]: p.parent for p in Path("captures").glob("device_*/*/manifest.json")}

    @classmethod
    def tearDownClass(cls):
        # This bucket is uniquely created per test run and contains the only objects deleted here.
        for obj in list(cls.svc.storage.list("")):
            cls.svc.storage.s3.delete_object(Bucket=cls.settings.bucket, Key=obj["Key"])
        cls.svc.storage.s3.delete_bucket(Bucket=cls.settings.bucket)
        cls.svc.db.pool.closeall()

    def call(self, method, path, expected, subject=None, **kwargs):
        now = int(time.time())
        token = jwt.encode(dict(sub=subject or self.subject, exp=now + 600, iat=now, iss=self.settings.issuer,
                                aud=self.settings.audience), self.key, algorithm="RS256")
        headers = kwargs.pop("headers", {}) | {"Authorization": f"Bearer {token}"}
        with self.app.test_client() as client:
            response = client.open(path, method=method, headers=headers, **kwargs)
            self.assertEqual(response.status_code, expected, response.get_json(silent=True))
            if response.is_json:
                result = response.get_json()
                response.close()
                return result
            body = response.get_data()
            response.close()
            return body

    @staticmethod
    def payload(root):
        return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}

    def body(self, payload, purpose="archive", folder=None):
        return dict(client_upload_id=str(uuid4()), folder_id=folder, purpose=purpose,
                    files=[dict(path=path, size_bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
                           for path, data in payload.items()])

    def create(self, body, code=201):
        return self.call("POST", self.dataset_path + "/uploads", code, json=body)

    def folder(self, name, parent=None):
        return self.call("POST", self.dataset_path + "/folders", 201, json={"parent_id": parent, "name": name})

    def put(self, task, file, data, code=200):
        return self.call("PUT", f"/v1/uploads/{task['upload_id']}/files/{file['file_id']}", code,
                         data=data, content_type="application/octet-stream", environ_overrides={"CONTENT_LENGTH": str(len(data))})

    def upload(self, task, payload):
        for file in task["files"]:
            if not file["verified"]:
                self.put(task, file, payload[file["path"]])

    def test_round_trip_and_catalog(self):
        conditional(self.svc)
        folder = self.folder("Objects")
        payload = self.payload(self.samples["123116"])
        body = self.body(payload, folder=folder["folder_id"])
        task = self.create(body)
        upload = f"/v1/uploads/{task['upload_id']}"
        capture = f"/v1/captures/{task['capture_id']}"
        self.assertEqual(len(task["files"]), 44)
        self.assertEqual(task["total_bytes"], 18414529)
        first = task["files"][0]
        original = payload[first["path"]]
        first_progress = self.put(task, first, original)
        self.assertEqual(self.put(task, first, original), first_progress)
        self.put(task, first, b"x" * len(original), 422)
        self.assertEqual(self.create(body, 200)["files"][0]["verified"], True)
        self.assertEqual(self.create(body | {"folder_id": None}, 409)["code"], "IDEMPOTENCY_CONFLICT")
        self.assertEqual(len(self.call("POST", upload + "/complete", 409)["details"]["missing_file_ids"]), 43)
        self.call("GET", upload, 403, subject=self.viewer)
        self.call("GET", upload, 404, subject=self.outside)
        self.upload(self.call("GET", upload, 200), payload)
        self.call("GET", capture, 404)

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(list(pool.map(lambda _: self.call("POST", upload + "/complete", 202)["state"], range(2))),
                             ["finalizing", "finalizing"])
        self.put(task, first, original, 409)
        abandoned = claim_upload(self.svc)
        self.assertIsNotNone(abandoned)
        with self.svc.db.cursor() as cur:
            row = upload_by_id(cur, abandoned.identifier)
            cur.execute("UPDATE capture.uploads SET lease_until=clock_timestamp()-interval '1 second' WHERE upload_id=%s",
                        (abandoned.identifier,))
        self.svc.storage.put(final_key(row, first["path"]), original, content_type="application/json", create=True)
        # Simulate PostgreSQL publication failing after every final object was written.
        with patch("capture_api.worker.publish", side_effect=RuntimeError("injected commit failure")):
            with self.assertRaises(RuntimeError):
                finalize(self.svc)
        self.call("GET", capture, 404)
        with self.svc.db.cursor() as cur:
            cur.execute("UPDATE capture.uploads SET lease_until=clock_timestamp()-interval '1 second' WHERE upload_id=%s",
                        (abandoned.identifier,))
        self.assertTrue(finalize(self.svc))
        receipt = self.call("GET", upload, 200)["receipt"]
        self.assertEqual(receipt, self.call("POST", upload + "/complete", 200))
        self.assertEqual(receipt["file_count"], 44)
        self.assertEqual(receipt["total_bytes"], 18414529)
        self.call("GET", capture, 404, subject=self.outside)
        detail = self.call("GET", capture, 200, subject=self.viewer)
        self.assertEqual(detail["grade"], "C")
        self.assertEqual((detail["coverage"]["cells_hit"], detail["coverage"]["cells_total"]), (15, 36))
        self.assertEqual(detail["coverage"]["goal"], 36)
        self.assertEqual(detail["schema_version"], validate_capture.SCHEMA_V12)
        self.assertIs(detail["detail_started"], False)
        self.assertIsNone(detail["detail_ready"])
        self.assertEqual(detail["num_frames"], 41)
        frame = self.call("GET", capture + "/frames?limit=1", 200)
        self.assertTrue(frame["next_cursor"])
        self.assertIsInstance(frame["items"][0]["timestamp_ns"], str)
        self.assertEqual(self.call("GET", capture + "/frames?cursor=" + frame["next_cursor"], 200)["items"][0]["frame_id"], 1)
        self.assertTrue(previews(self.svc))
        self.assertTrue(self.call("GET", capture + "/cover", 200).startswith(b"\xff\xd8"))
        original_keys = {x["Key"] for x in self.svc.storage.list(final_key(row, ""))}
        zip_data = self.call("GET", capture + "/download", 200, subject=self.viewer)
        with ZipFile(io.BytesIO(zip_data)) as archive, TemporaryDirectory() as directory:
            self.assertEqual({name: archive.read(name) for name in archive.namelist()}, payload)
            archive.extractall(directory)
            self.assertTrue(validate_capture.validate(Path(directory), strict=True).ok())

        child = self.folder("Speaker", folder["folder_id"])
        folder_path = "/v1/folders/" + folder["folder_id"]
        self.call("PATCH", folder_path, 409, headers={"If-Match": "1"}, json={"parent_id": child["folder_id"]})
        self.call("DELETE", folder_path, 409, headers={"If-Match": "1"})
        siblings = [self.folder("Race A"), self.folder("Race B")]

        def move_pair(index):
            item, other = siblings[index], siblings[1 - index]
            try:
                return self.call("PATCH", f"/v1/folders/{item['folder_id']}", 200,
                                 headers={"If-Match": "1"}, json={"parent_id": other["folder_id"]}).get("folder_id")
            except AssertionError as exc:
                if "DIRECTORY_CYCLE" not in str(exc):
                    raise
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sum(result is not None for result in pool.map(move_pair, [0, 1])), 1)
        moved = self.call("PATCH", capture, 200, headers={"If-Match": str(detail["version"])},
                          json={"folder_id": child["folder_id"]})
        self.assertEqual(moved["breadcrumb"][-1]["name"], "Speaker")
        self.assertEqual({x["Key"] for x in self.svc.storage.list(final_key(row, ""))}, original_keys)
        self.call("DELETE", capture, 412, headers={"If-Match": str(detail["version"])})
        self.call("DELETE", capture, 204, headers={"If-Match": str(moved["version"])})
        self.call("GET", capture + "/download", 404)
        self.call("GET", capture, 404, subject=self.viewer)
        trashed = self.call("GET", capture, 200)
        self.call("POST", capture + "/restore", 200, headers={"If-Match": str(trashed["version"])})
        self.call("GET", capture + "/files/" + first["file_id"], 200)
        self.assertEqual(receipt, self.call("GET", upload, 200)["receipt"])

        stored_cover = f"datasets/{self.slug}/previews/{task['capture_id']}/cover.jpg"
        self.svc.storage.s3.delete_object(Bucket=self.settings.bucket, Key=stored_cover)
        self.call("GET", capture + "/cover", 404)
        self.assertEqual(self.call("GET", capture, 200)["preview_state"], "pending")
        self.assertTrue(previews(self.svc))
        self.call("GET", capture + "/cover", 200)

        key = final_key(row, first["path"])
        self.svc.storage.s3.delete_object(Bucket=self.settings.bucket, Key=key)
        self.call("GET", capture + "/download", 409)
        self.assertEqual(self.call("GET", capture, 200)["integrity_state"], "damaged")
        self.assertTrue(self.svc.storage.put(key, original, content_type="application/json", create=True))
        with self.svc.db.cursor() as cur:
            cur.execute("SELECT * FROM capture.sessions WHERE capture_id=%s", (task["capture_id"],))
            restored = cur.fetchone()
        self.assertTrue(verify_originals(self.svc, restored))
        self.assertEqual(self.call("GET", capture, 200)["integrity_state"], "verified")
        self.assertEqual(self.call("GET", upload, 200)["receipt"], receipt)
        audit_layout(self.svc)

    def test_v13_detail_round_trip(self):
        conditional(self.svc)
        from scripts.test_validate_capture import make_staged_bundle
        with TemporaryDirectory() as directory:
            bundle = make_staged_bundle(Path(directory), schema=validate_capture.SCHEMA_V13)
            payload = self.payload(bundle)
            manifest = json.loads(payload["manifest.json"])
        task = self.create(self.body(payload))
        upload = f"/v1/uploads/{task['upload_id']}"
        capture = f"/v1/captures/{task['capture_id']}"
        self.upload(task, payload)
        self.call("POST", upload + "/complete", 202)
        self.assertTrue(finalize(self.svc))
        landed = self.call("GET", upload, 200)
        self.assertEqual(landed["state"], "received", landed)
        item = self.call("GET", capture, 200)
        self.assertEqual(item["schema_version"], validate_capture.SCHEMA_V13)
        self.assertEqual(item["validation"]["kind"], "strict-v1-3")
        self.assertIs(item["validation"]["audit"]["training_ready"], False)
        self.assertIs(item["training_ready"], False)
        self.assertIs(item["detail_started"], True)
        self.assertEqual(item["detail_frames"], manifest["capture_phases"][1]["frames"])
        self.assertIs(item["detail_ready"], True)
        self.assertEqual(item["num_frames"], manifest["num_frames"])
        listed = self.call("GET", self.dataset_path + "/captures", 200)
        match = next(row for row in listed["items"] if row["capture_id"] == task["capture_id"])
        self.assertEqual(match["schema_version"], validate_capture.SCHEMA_V13)
        self.assertIs(match["detail_started"], True)
        self.assertIs(match["detail_ready"], True)
        self.assertEqual(match["detail_frames"], item["detail_frames"])

    def test_samples_rejection_and_reconciliation(self):
        for suffix, purpose, frames in (("115834", "archive", 18), ("122816", "diagnostic", 56),
                                        ("115655", "diagnostic", 0)):
            payload = self.payload(self.samples[suffix])
            task = self.create(self.body(payload, purpose))
            self.upload(task, payload)
            path, capture = f"/v1/uploads/{task['upload_id']}", f"/v1/captures/{task['capture_id']}"
            self.call("POST", path + "/complete", 202)
            self.assertTrue(finalize(self.svc))
            landed = self.call("GET", path, 200)
            self.assertEqual(landed["state"], "received", landed)
            item = self.call("GET", capture, 200)
            self.assertEqual(item["num_frames"], frames)
            self.assertEqual(item["schema_version"], validate_capture.SCHEMA_V12)
            self.assertIs(item["detail_started"], False)
            self.assertIsNone(item["detail_ready"])
            schema = json.loads(payload["manifest.json"])["schema_version"]
            expected_kind = (
                ("strict-v1-3" if schema == validate_capture.SCHEMA_V13 else "strict-v1-2")
                if purpose == "archive" else "diagnostic"
            )
            self.assertEqual(item["validation"]["kind"], expected_kind)
            if not frames:
                self.assertEqual(item["preview_state"], "none")
                self.call("GET", capture + "/cover", 404)
        interrupted = self.payload(self.samples["122816"])
        task = self.create(self.body(interrupted))
        self.upload(task, interrupted)
        upload = f"/v1/uploads/{task['upload_id']}"
        self.call("POST", upload + "/complete", 202)
        finalize(self.svc)
        self.assertEqual(self.call("GET", upload, 200)["state"], "failed")
        self.call("GET", f"/v1/captures/{task['capture_id']}", 404)

    def test_sidecars_and_rejected_input(self):
        source = self.payload(self.samples["122816"])
        manifest = json.loads(source["manifest.json"])
        manifest["num_frames"] = manifest["capture_stats"]["frames"] = 1
        manifest["depth_spec"].update(supported=True, enabled=True, present=True, width=1, height=1)
        frame = json.loads(source["frames.jsonl"].splitlines()[0])
        frame.update(depth_path="depth/frame_000000.png", confidence_path="confidence/frame_000000.png",
                     depth_wh=[1, 1], depth_timestamp_ns=9223372036854775807)
        payload = {
            "manifest.json": json.dumps(manifest).encode(),
            "frames.jsonl": json.dumps(frame).encode() + b"\n",
            frame["image_path"]: source[frame["image_path"]],
            frame["depth_path"]: make_png(1, 1, 16, [b"\x01\x90"]),
            frame["confidence_path"]: make_png(1, 1, 8, [b"\x80"]),
            "imu.csv": source["imu.csv"],
        }

        def publish_payload(contents):
            task = self.create(self.body(contents, "diagnostic"))
            self.upload(task, contents)
            self.call("POST", f"/v1/uploads/{task['upload_id']}/complete", 202)
            self.assertTrue(finalize(self.svc))
            return self.call("GET", f"/v1/uploads/{task['upload_id']}", 200)

        good = publish_payload(payload)
        self.assertEqual(good["state"], "received", good)
        path = f"/v1/captures/{good['capture_id']}"
        detail = self.call("GET", path, 200)
        self.assertTrue(detail["depth_present"])
        self.assertTrue(detail["imu_present"])
        files = self.call("GET", path + "/frames", 200)["items"][0]
        self.assertEqual(files["depth_timestamp_ns"], "9223372036854775807")
        with ZipFile(io.BytesIO(self.call("GET", path + "/download", 200))) as archive:
            self.assertEqual({name: archive.read(name) for name in archive.namelist()}, payload)

        missing_depth = payload.copy()
        missing_depth.pop(frame["depth_path"])
        missing_depth["frames.jsonl"] = json.dumps(frame | {"depth_path": None}).encode() + b"\n"
        for invalid in (missing_depth, payload | {"frames.jsonl": payload["frames.jsonl"][:-1]},
                        payload | {frame["image_path"]: b"not a JPEG"}):
            rejected = publish_payload(invalid)
            self.assertEqual(rejected["state"], "failed", rejected)
            self.assertEqual(rejected["last_error"]["code"], "INVALID_CAPTURE")
            self.assertIsNone(rejected["receipt"])
            self.call("GET", f"/v1/captures/{rejected['capture_id']}", 404)

    def test_invalid_and_staging_races(self):
        payload = self.payload(self.samples["115655"])
        body = self.body(payload, "diagnostic")
        self.create(body | {"files": body["files"] + body["files"][:1]}, 400)
        self.create(self.body(payload | {"../escape": b"x"}, "diagnostic"), 400)
        folder = self.folder("Temporary")
        task = self.create(self.body(payload, "diagnostic", folder["folder_id"]))
        path = f"/v1/uploads/{task['upload_id']}"
        item = task["files"][0]
        self.put(task, item, payload[item["path"]])
        with self.svc.db.cursor() as cur:
            cur.execute("SELECT staging_key FROM capture.files WHERE file_id=%s", (item["file_id"],))
            staging = cur.fetchone()["staging_key"]
        self.svc.storage.delete_staging(staging)
        reconcile_staging(self.svc)
        self.assertFalse(self.call("GET", path, 200)["files"][0]["verified"])
        self.put(task, item, payload[item["path"]])
        self.call("DELETE", f"/v1/folders/{folder['folder_id']}", 409, headers={"If-Match": "1"})
        self.call("POST", path + "/cancel", 200)
        self.call("POST", path + "/cancel", 200)
        self.put(task, item, payload[item["path"]], 409)
        self.call("DELETE", f"/v1/folders/{folder['folder_id']}", 204, headers={"If-Match": "1"})
        task2 = self.create(self.body(payload, "diagnostic"))
        with self.svc.db.cursor() as cur:
            cur.execute("UPDATE capture.uploads SET expires_at=clock_timestamp()-interval '1 minute' WHERE upload_id=%s",
                        (task2["upload_id"],))
        expire(self.svc)
        self.put(task2, task2["files"][0], payload[task2["files"][0]["path"]], 410)
        export_cards(self.svc)
        base = f"datasets/{self.slug}"
        self.assertTrue({base + "/README.md", base + "/meta/info.json"} <= {o["Key"] for o in self.svc.storage.list(base)})
        info_body = self.svc.storage.get(base + "/meta/info.json")["Body"]
        try:
            info = json.loads(info_body.read())
        finally:
            info_body.close()
        with self.svc.db.cursor() as cur:
            cur.execute(catalog.SCHEMA_VERSIONS, (self.dataset,))
            present = [row["schema_version"] for row in cur.fetchall()]
        latest, present = catalog.summarize_schema_versions(present)
        self.assertEqual(info["schema_version"], latest)
        self.assertEqual(info["schema_versions"], present)
        with self.svc.db.cursor() as cur:
            cur.execute("SELECT staging_key FROM capture.files WHERE file_id=%s", (item["file_id"],))
            canceled_key = cur.fetchone()["staging_key"]
        time.sleep(1.2)
        cleanup_staging(self.svc)
        self.assertNotIn(canceled_key, {obj["Key"] for obj in self.svc.storage.list("uploads/")})

        task3 = self.create(self.body(payload, "diagnostic"))
        pending_file = task3["files"][0]
        entered, release = threading.Event(), threading.Event()
        original_receive = self.svc.storage.receive
        attempts = []

        def delay_registration(key, stream, file):
            original_receive(key, stream, file)
            attempts.append(key)
            entered.set()
            if not release.wait(15):
                raise RuntimeError("test did not release the upload attempt")

        with patch.object(self.svc.storage, "receive", side_effect=delay_registration):
            with ThreadPoolExecutor(max_workers=1) as pool:
                in_flight = pool.submit(self.put, task3, pending_file, payload[pending_file["path"]], 409)
                try:
                    self.assertTrue(entered.wait(10))
                    time.sleep(1.2)
                    cleanup_staging(self.svc)
                    self.assertIn(attempts[0], {obj["Key"] for obj in self.svc.storage.list("uploads/")})
                    self.call("POST", f"/v1/uploads/{task3['upload_id']}/cancel", 200)
                finally:
                    release.set()
                self.assertEqual(in_flight.result()["code"], "UPLOAD_STATE_CONFLICT")
        cleanup_staging(self.svc)
        self.assertNotIn(attempts[0], {obj["Key"] for obj in self.svc.storage.list("uploads/")})


class ValidationAdmission(unittest.TestCase):
    """Admission checks that need neither PostgreSQL nor MinIO."""

    @staticmethod
    def settings():
        return SimpleNamespace(max_files=3000, max_pixels=20_000_000)

    @staticmethod
    def make_bundle(root, schema):
        from scripts.test_validate_capture import make_staged_bundle
        return make_staged_bundle(root, schema=schema)

    @staticmethod
    def inventory(bundle):
        return [
            {"path": path.relative_to(bundle).as_posix()}
            for path in bundle.rglob("*") if path.is_file()
        ]

    def test_archive_validation_kind_follows_schema(self):
        for schema, kind in (
            (validate_capture.SCHEMA_V12, "strict-v1-2"),
            (validate_capture.SCHEMA_V13, "strict-v1-3"),
        ):
            with TemporaryDirectory() as directory:
                bundle = self.make_bundle(Path(directory), schema)
                manifest, captured, frames, summary = validation.validate(
                    bundle, self.inventory(bundle), "archive", self.settings()
                )
                self.assertEqual(manifest["schema_version"], schema)
                self.assertEqual(summary["kind"], kind)
                self.assertEqual(summary["result"], "passed")
                # The KPI audit is advisory metadata computed from the bundle.
                self.assertIs(summary["training_ready"], False)
                audit = summary["audit"]
                self.assertIs(audit["training_ready"], False)
                self.assertIn("camera_lock", audit["must_fail"])
                self.assertGreaterEqual(audit["summary"]["must_fail"], 1)
                self.assertTrue(audit["reasons"])

    def test_diagnostic_validation_kind(self):
        with TemporaryDirectory() as directory:
            bundle = self.make_bundle(Path(directory), validate_capture.SCHEMA_V13)
            manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
            manifest.update(status="aborted", error="test abort")
            (bundle / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            _, _, _, summary = validation.validate(
                bundle, self.inventory(bundle), "diagnostic", self.settings()
            )
            self.assertEqual(summary["kind"], "diagnostic")

    def test_failure_kind_follows_schema(self):
        with TemporaryDirectory() as directory:
            bundle = self.make_bundle(Path(directory), validate_capture.SCHEMA_V13)
            manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
            manifest["capture_phases"] = manifest["capture_phases"][:1]
            (bundle / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            with self.assertRaises(validation.Rejected) as caught:
                validation.validate(bundle, self.inventory(bundle), "archive", self.settings())
            self.assertEqual(caught.exception.validation_kind, "strict-v1-3")
            self.assertTrue(caught.exception.details["errors"])

    def test_other_schema_versions_rejected(self):
        with TemporaryDirectory() as directory:
            bundle = self.make_bundle(Path(directory), validate_capture.SCHEMA_V12)
            manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
            manifest["schema_version"] = validate_capture.SCHEMA_V11
            (bundle / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            with self.assertRaises(validation.Rejected) as caught:
                validation.validate(bundle, self.inventory(bundle), "archive", self.settings())
            self.assertEqual(caught.exception.status, 422)
            self.assertEqual(caught.exception.validation_kind, "unknown")

    def test_validation_kind_classification(self):
        self.assertEqual(validation.validation_kind("archive", validate_capture.SCHEMA_V12), "strict-v1-2")
        self.assertEqual(validation.validation_kind("archive", validate_capture.SCHEMA_V13), "strict-v1-3")
        for schema in (validate_capture.SCHEMA_V11, "gsplat_arengine_capture_v1.4", None, ""):
            self.assertEqual(validation.validation_kind("archive", schema), "unknown")
        for schema in (validate_capture.SCHEMA_V13, validate_capture.SCHEMA_V12, None):
            self.assertEqual(validation.validation_kind("diagnostic", schema), "diagnostic")

    def test_unexpected_failure_kind_follows_schema(self):
        for schema, kind in (
            (validate_capture.SCHEMA_V12, "strict-v1-2"),
            (validate_capture.SCHEMA_V13, "strict-v1-3"),
        ):
            with TemporaryDirectory() as directory:
                bundle = self.make_bundle(Path(directory), schema)
                error = validation.unexpected_failure("archive", bundle)
                self.assertIsInstance(error, validation.Rejected)
                self.assertEqual(error.code, "INVALID_CAPTURE")
                self.assertEqual(error.validation_kind, kind)
                self.assertEqual(validation.unexpected_failure("diagnostic", bundle).validation_kind, "diagnostic")
        with TemporaryDirectory() as directory:
            bundle = Path(directory)
            (bundle / "manifest.json").write_text("{not json", encoding="utf-8")
            self.assertEqual(validation.unexpected_failure("archive", bundle).validation_kind, "unknown")
            self.assertEqual(validation.unexpected_failure("archive", bundle / "missing").validation_kind, "unknown")

    def test_recorded_kind_defaults_to_unknown(self):
        untagged = validation.Rejected("x")
        self.assertEqual(validation.recorded_kind("archive", untagged), "unknown")
        self.assertEqual(validation.recorded_kind("diagnostic", untagged), "diagnostic")
        tagged = validation.Rejected("x")
        tagged.validation_kind = "strict-v1-3"
        self.assertEqual(validation.recorded_kind("archive", tagged), "strict-v1-3")

    def test_audit_failure_is_advisory(self):
        with TemporaryDirectory() as directory:
            bundle = Path(directory)
            (bundle / "manifest.json").write_text("{}", encoding="utf-8")
            broken = validation.audit_summary(bundle)
            self.assertIs(broken["training_ready"], False)
            with patch.object(validation.kpi_audit, "audit_bundle", side_effect=RuntimeError("boom")):
                failed = validation.audit_summary(bundle)
            self.assertEqual(failed, {
                "training_ready": False, "summary": {}, "reasons": ["audit failed"],
                "must_fail": [], "must_unknown": [],
            })

    def test_zero_detail_v13_archive_passes_strict_but_catalog_reports_not_ready(self):
        from scripts.test_validate_capture import make_staged_bundle
        with TemporaryDirectory() as directory:
            bundle = make_staged_bundle(Path(directory), schema=validate_capture.SCHEMA_V13, detail_plan=[])
            manifest, _, _, summary = validation.validate(
                bundle, self.inventory(bundle), "archive", self.settings()
            )
            self.assertEqual(summary["kind"], "strict-v1-3")
            self.assertEqual(summary["result"], "passed")
            detail = catalog.detail_phase_summary(manifest)
            self.assertEqual(detail["schema_version"], validate_capture.SCHEMA_V13)
            self.assertTrue(detail["detail_started"])
            self.assertEqual(detail["detail_frames"], 0)
            self.assertIs(detail["detail_ready"], False)
            self.assertEqual(detail["detail_cells_hit"], 0)
            self.assertEqual(detail["detail_cells_total"], 16)


class CatalogMetadata(unittest.TestCase):
    """Pure projections used by catalog responses and dataset export."""

    @staticmethod
    def v13_manifest(frames=45, ready=True, cells_hit=16, sectors=8, layers=2):
        return {
            "schema_version": validate_capture.SCHEMA_V13,
            "capture_phases": [
                {"phase": "overall", "index": 0, "frames": 72},
                {"phase": "detail", "index": 1, "frames": frames, "ready": ready,
                 "mode_config": {"min_frames_for_report": 20, "target_frames": 45, "max_frames": 64,
                                 "coverage_goal": {"azimuth_deg": 180.0, "elevation_layers": layers,
                                                   "sector_count": sectors}},
                 "coverage": {"cells_hit": cells_hit, "sectors_total": sectors, "layers_total": layers}},
            ],
        }

    def test_detail_phase_summary_v12_defaults(self):
        summary = catalog.detail_phase_summary({"schema_version": validate_capture.SCHEMA_V12})
        self.assertEqual(summary, {
            "schema_version": validate_capture.SCHEMA_V12, "detail_started": False,
            "detail_frames": None, "detail_target_frames": None, "detail_max_frames": None,
            "detail_ready": None, "detail_cells_hit": None, "detail_cells_total": None,
        })
        missing = catalog.detail_phase_summary(None)
        self.assertIsNone(missing["schema_version"])
        self.assertFalse(missing["detail_started"])
        self.assertIsNone(missing["detail_ready"])

    def test_detail_phase_summary_v13(self):
        summary = catalog.detail_phase_summary(self.v13_manifest())
        self.assertEqual(summary, {
            "schema_version": validate_capture.SCHEMA_V13, "detail_started": True,
            "detail_frames": 45, "detail_target_frames": 45, "detail_max_frames": 64,
            "detail_ready": True, "detail_cells_hit": 16, "detail_cells_total": 16,
        })

    def test_detail_phase_summary_zero_detail(self):
        summary = catalog.detail_phase_summary(self.v13_manifest(frames=0, ready=False, cells_hit=0))
        self.assertTrue(summary["detail_started"])
        self.assertEqual(summary["detail_frames"], 0)
        self.assertIs(summary["detail_ready"], False)
        self.assertEqual(summary["detail_cells_hit"], 0)
        self.assertEqual(summary["detail_cells_total"], 16)

    def test_detail_phase_summary_is_defensive(self):
        manifest = self.v13_manifest()
        del manifest["capture_phases"][1]["coverage"]
        manifest["capture_phases"][1]["ready"] = "yes"
        del manifest["capture_phases"][1]["mode_config"]["max_frames"]
        summary = catalog.detail_phase_summary(manifest)
        self.assertIs(summary["detail_ready"], False)
        self.assertIsNone(summary["detail_cells_hit"])
        self.assertEqual(summary["detail_cells_total"], 16)
        self.assertEqual(summary["detail_target_frames"], 45)
        self.assertIsNone(summary["detail_max_frames"])
        self.assertEqual(catalog.detail_phase_summary({"capture_phases": "bad"})["detail_started"], False)

    def test_coverage_goal_cells(self):
        self.assertEqual(catalog.coverage_goal_cells({"sector_count": 12, "elevation_layers": 3}), 36)
        self.assertEqual(catalog.coverage_goal_cells({"sector_count": 8, "elevation_layers": 2}), 16)
        self.assertEqual(catalog.coverage_goal_cells(
            {"cells_required": 40, "sector_count": 12, "elevation_layers": 3}), 40)
        self.assertEqual(catalog.coverage_goal_cells(
            {"azimuth_deg": 330.0, "elevation_layers": 3, "sector_count": 12}), 36)
        self.assertIsNone(catalog.coverage_goal_cells(None))
        self.assertIsNone(catalog.coverage_goal_cells({"sector_count": 12}))
        self.assertIsNone(catalog.coverage_goal_cells({"sector_count": True, "elevation_layers": 2}))

    def test_training_readiness_projection(self):
        self.assertEqual(catalog.training_readiness(None),
                         {"training_ready": None, "audit_reasons": []})
        self.assertEqual(catalog.training_readiness({}),
                         {"training_ready": None, "audit_reasons": []})
        projected = catalog.training_readiness({
            "kind": "strict-v1-2",
            "audit": {"training_ready": False,
                      "reasons": ["MUST 未通过: camera_lock", 7, "x" * 500]},
        })
        self.assertIs(projected["training_ready"], False)
        self.assertEqual(projected["audit_reasons"],
                         ["MUST 未通过: camera_lock", "x" * 200])
        self.assertEqual(catalog.training_readiness({"audit": {"training_ready": "yes"}}),
                         {"training_ready": None, "audit_reasons": []})
        self.assertEqual(catalog.training_readiness({
            "audit": {"training_ready": True, "reasons": "bad"}}),
            {"training_ready": True, "audit_reasons": []})

    def test_schema_version_summary(self):
        v11, v12, v13 = (validate_capture.SCHEMA_V11, validate_capture.SCHEMA_V12, validate_capture.SCHEMA_V13)
        self.assertEqual(catalog.summarize_schema_versions([]), (None, []))
        self.assertEqual(catalog.summarize_schema_versions([v12]), (v12, [v12]))
        self.assertEqual(catalog.summarize_schema_versions([v13, v12, v13]), (v13, [v12, v13]))
        self.assertEqual(catalog.summarize_schema_versions([v12, v11]), (v12, [v11, v12]))
        self.assertEqual(catalog.summarize_schema_versions([v13, "gsplat_arengine_capture_v1.4"]),
                         ("gsplat_arengine_capture_v1.4", [v13, "gsplat_arengine_capture_v1.4"]))
        self.assertEqual(catalog.summarize_schema_versions([None, "", 3]), (None, []))

    def test_export_info_uses_dataset_schema_stats(self):
        v12, v13 = validate_capture.SCHEMA_V12, validate_capture.SCHEMA_V13
        ds = {"slug": "arengine-objects", "title": "物体采集"}
        stats = {"capture_count": 2, "frame_count": 120, "total_bytes": 10, "diagnostic_count": 3,
                 "latest_received_at": None}
        info = export_info(ds, stats, [v13, v12, v13])
        self.assertEqual(info["schema_version"], v13)
        self.assertEqual(info["schema_versions"], [v12, v13])
        self.assertEqual(info["capture_profile"], "single_source_v2")
        self.assertEqual(info["layout_version"], 1)
        self.assertEqual((info["slug"], info["title"]), ("arengine-objects", "物体采集"))
        self.assertNotIn("diagnostic_count", info["stats"])
        self.assertEqual(info["stats"]["capture_count"], 2)
        self.assertIn("T", info["generated_at"])
        empty = export_info(ds, stats, [])
        self.assertIsNone(empty["schema_version"])
        self.assertEqual(empty["schema_versions"], [])
        only_v12 = export_info(ds, stats, [v12])
        self.assertEqual(only_v12["schema_version"], v12)
        self.assertEqual(only_v12["schema_versions"], [v12])


if __name__ == "__main__":
    unittest.main()
