import os
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from .app import create_app
from .auth import set_account_password
from .core import Database, Settings


@unittest.skipUnless(os.getenv("CAPTURE_AUTH_TEST_DSN"), "requires an isolated PostgreSQL instance")
class PasswordAuth(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        private = cls.key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                        serialization.NoEncryption()).decode()
        public = cls.key.public_key().public_bytes(serialization.Encoding.PEM,
                                                  serialization.PublicFormat.SubjectPublicKeyInfo).decode()
        cls.settings = Settings(os.environ["CAPTURE_AUTH_TEST_DSN"], "http://127.0.0.1", "unused", "unused", "unused",
                                "auth-test", "auth-test", public, b"auth-test" * 8, signing_key=private)
        cls.app = create_app(cls.settings, storage=object())
        from dataclasses import replace
        cls.db = Database(replace(cls.settings, dsn=os.environ.get("CAPTURE_AUTH_TEST_ADMIN_DSN", cls.settings.dsn)))

    @classmethod
    def tearDownClass(cls):
        cls.db.pool.closeall()
        cls.app.extensions["capture"].db.pool.closeall()

    def account(self, password="A unique test login phrase"):
        subject = f"u-{uuid4().hex}"
        dataset = uuid4()
        with self.db.cursor() as cur:
            cur.execute("INSERT INTO capture.datasets (dataset_id,slug,title) VALUES (%s,%s,'Auth Test')",
                        (dataset, subject))
            cur.execute("INSERT INTO capture.members VALUES (%s,%s,'uploader')", (dataset, subject))
            set_account_password(cur, subject, password)
        return subject, password

    def call(self, path, status, *, body=None, token=None):
        headers = {"Authorization": "Bearer " + token} if token else {}
        with self.app.test_client() as client:
            response = (client.post(path, json=body, headers=headers) if body is not None
                        else client.get(path, headers=headers))
            self.assertEqual(response.status_code, status, response.get_json(silent=True))
            self.assertEqual(response.headers["Cache-Control"], "private, no-store")
            return response.get_json(silent=True)

    def login(self, subject, password, status=200):
        return self.call("/v1/auth/login", status, body={"username": subject, "password": password})

    def renewed(self, grant, status=200):
        return self.call("/v1/auth/refresh", status, body={"refresh_token": grant["refresh_token"]})

    def test_rotation_replay_is_device_local(self):
        subject, password = self.account()
        one, other = self.login(subject, password), self.login(subject, password)
        self.assertEqual(self.call("/v1/me", 200, token=one["access_token"])["subject_id"], subject)
        self.assertEqual(self.call("/v1/datasets", 200, token=one["access_token"])["items"][0]["role"], "uploader")
        rotated = self.renewed(one)
        self.assertNotEqual(rotated["refresh_token"], one["refresh_token"])
        self.renewed(one, 401)
        self.call("/v1/me", 401, token=rotated["access_token"])
        self.renewed(rotated, 401)
        self.call("/v1/me", 200, token=other["access_token"])

    def test_concurrent_rotation_detects_reuse(self):
        subject, password = self.account()
        grant = self.login(subject, password)

        def rotate(_):
            with self.app.test_client() as client:
                response = client.post("/v1/auth/refresh", json={"refresh_token": grant["refresh_token"]})
                return response.status_code, response.get_json()

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(rotate, range(2)))
        self.assertEqual(sorted(code for code, _ in results), [200, 401])
        winning = next(body for code, body in results if code == 200)
        self.call("/v1/me", 401, token=winning["access_token"])

    def test_logout_password_reset_and_token_compatibility(self):
        subject, password = self.account()
        one = self.login(subject, password)
        self.call("/v1/auth/logout", 204, body={"refresh_token": one["refresh_token"]})
        self.call("/v1/me", 401, token=one["access_token"])
        self.renewed(one, 401)
        two = self.login(subject, password)
        replacement = "A different password for regression"
        with self.db.cursor() as cur:
            set_account_password(cur, subject, replacement)
        self.call("/v1/me", 401, token=two["access_token"])
        self.login(subject, password, 401)
        self.login(subject, replacement)
        issued = int(time.time())
        legacy = jwt.encode(dict(sub=subject, iss=self.settings.issuer, aud=self.settings.audience,
                                 iat=issued, exp=issued + 300), self.key, algorithm="RS256")
        self.call("/v1/me", 200, token=legacy)

    def test_short_password_and_login_rename_keep_identity(self):
        subject, initial = self.account()
        prior = self.login(subject, initial)
        new_login = "new-" + uuid4().hex
        short_password = "t3stpass"
        with self.db.cursor() as cur:
            set_account_password(cur, subject, short_password, login_name=new_login)
        self.login(subject, initial, 401)
        self.login(subject, short_password, 401)
        self.call("/v1/me", 401, token=prior["access_token"])
        renamed = self.login(new_login, short_password)
        self.assertEqual(self.call("/v1/me", 200, token=renamed["access_token"])["subject_id"], subject)
        self.assertEqual(self.call("/v1/datasets", 200, token=renamed["access_token"])["items"][0]["role"], "uploader")

    def test_login_throttles_and_reports_generic_failures(self):
        subject, _ = self.account()
        miss = self.login("unknown-" + uuid4().hex, "wrong", 401)
        first = self.login(subject, "wrong", 401)
        self.assertEqual((miss["code"], miss["message"]), (first["code"], first["message"]))
        for _ in range(9):
            self.login(subject, "wrong", 401)
        limited = self.login(subject, "wrong", 429)
        self.assertGreater(limited["details"]["retry_after"], 0)


if __name__ == "__main__":
    unittest.main()
