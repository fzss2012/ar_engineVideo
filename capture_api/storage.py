from hashlib import sha256

import boto3
import requests
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from werkzeug.exceptions import ClientDisconnected

from .core import CHUNK, Problem, unavailable


class MissingObject(Exception):
    pass


class ChangedObject(Exception):
    pass


class Body:
    def __init__(self, stream, size):
        self.stream, self.size = stream, size
        self.count = 0
        self.digest = sha256()
        self.truncated = False

    def __len__(self):
        return self.size

    def read(self, amount=CHUNK):
        amount = min(amount if amount >= 0 else CHUNK, self.size - self.count, CHUNK)
        if amount <= 0:
            return b""
        try:
            data = self.stream.read(amount)
        except ClientDisconnected:
            self.truncated = True
            raise
        if not data:
            self.truncated = True
            raise ClientDisconnected()
        self.count += len(data)
        self.digest.update(data)
        return data


class Storage:
    def __init__(self, settings):
        self.bucket = settings.bucket
        self.verify = settings.ca_bundle or True
        self.s3 = boto3.client(
            "s3", endpoint_url=settings.endpoint, aws_access_key_id=settings.access_key,
            aws_secret_access_key=settings.secret_key, verify=self.verify, region_name="us-east-1",
            config=Config(signature_version="s3v4", s3={"addressing_style": "path"},
                          connect_timeout=5, read_timeout=25,
                          request_checksum_calculation="when_required",
                          response_checksum_validation="when_required"),
        )

    def receive(self, key, stream, file):
        body = Body(stream, file["size_bytes"])
        mismatch = Problem(422, "FILE_MISMATCH", "File length or SHA-256 differs from inventory",
                           {"path": file["path"]})
        if body.size == 0:
            if body.digest.hexdigest() != file["sha256"]:
                raise mismatch
            self.put(key, b"", content_type="application/octet-stream")
            return
        try:
            # This server-to-server URL signs a single fresh key and never leaves the API.
            url = self.s3.generate_presigned_url("put_object", Params={"Bucket": self.bucket, "Key": key},
                                                ExpiresIn=300)
            with requests.Session() as session:
                session.trust_env = False
                with session.put(url, data=body, headers={"Content-Length": str(body.size)},
                                 verify=self.verify, timeout=(5, 25), allow_redirects=False) as response:
                    if not 200 <= response.status_code < 300:
                        raise unavailable()
        except ClientDisconnected:
            raise mismatch from None
        except (BotoCoreError, requests.RequestException, OSError):
            if body.truncated:
                raise mismatch from None
            raise unavailable() from None
        if body.count != body.size or body.digest.hexdigest() != file["sha256"]:
            raise mismatch

    def put(self, key, body, *, content_type, create=False):
        kwargs = {"IfNoneMatch": "*"} if create else {}
        try:
            self.s3.put_object(Bucket=self.bucket, Key=key, Body=body, ContentType=content_type, **kwargs)
        except ClientError as exc:
            if create and exc.response["ResponseMetadata"]["HTTPStatusCode"] == 412:
                return False
            raise unavailable() from None
        except BotoCoreError:
            raise unavailable() from None
        return True

    def get(self, key):
        try:
            return self.s3.get_object(Bucket=self.bucket, Key=key)
        except ClientError as exc:
            if exc.response["Error"]["Code"] in ("NoSuchKey", "NotFound", "404"):
                raise MissingObject from None
            raise unavailable() from None
        except BotoCoreError:
            raise unavailable() from None

    def verify_file(self, key, file, output=None):
        response = self.get(key)
        digest = sha256()
        size = 0
        body = response["Body"]
        try:
            if response["ContentLength"] != file["size_bytes"]:
                raise ChangedObject
            for data in body.iter_chunks(CHUNK):
                size += len(data)
                if size > file["size_bytes"]:
                    raise ChangedObject
                digest.update(data)
                if output is not None:
                    output.write(data)
        except (BotoCoreError, OSError):
            raise unavailable() from None
        finally:
            body.close()
        if size != file["size_bytes"] or digest.hexdigest() != file["sha256"]:
            raise ChangedObject

    def list(self, prefix):
        try:
            pages = self.s3.get_paginator("list_objects_v2")
            for page in pages.paginate(Bucket=self.bucket, Prefix=prefix):
                yield from page.get("Contents", [])
        except (BotoCoreError, ClientError):
            raise unavailable() from None

    def delete_staging(self, key):
        if not key.startswith("uploads/"):
            raise ValueError("Only staging objects can be removed")
        try:
            self.s3.delete_object(Bucket=self.bucket, Key=key)
        except (BotoCoreError, ClientError):
            raise unavailable() from None


def mime(kind):
    return {
        "image": "image/jpeg", "depth": "image/png", "confidence": "image/png",
        "manifest": "application/json", "journal": "application/x-ndjson", "imu": "text/csv",
    }[kind]


def final_key(upload, relative):
    area = "data" if upload["purpose"] == "archive" else "diagnostics"
    return f"datasets/{upload['slug']}/{area}/{upload['capture_id']}/{relative}"


def preview_base(item):
    return f"datasets/{item['slug']}/previews/{item['capture_id']}"
