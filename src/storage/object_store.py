"""
Private object storage abstraction for AutoBot resumes and application evidence.

Supports:
- local: Private filesystem directory (`AUTOBOT_OBJECT_DIR`, mode 0700/0600).
- s3: Cloudflare R2, AWS S3, OCI Object Storage S3-compatible API, or MinIO
  signed with pure-Python AWS Signature V4 (no extra runtime dependency needed).
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Protocol
from urllib.parse import quote, urlsplit

import httpx

SAFE_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,511}$")


def validate_object_key(key: str) -> str:
    cleaned = str(key or "").strip().lstrip("/")
    if not cleaned or ".." in cleaned.split("/") or not SAFE_KEY_RE.fullmatch(cleaned):
        raise ValueError("Invalid object key.")
    return cleaned


class ObjectStore(Protocol):
    backend_name: str

    def put_bytes(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> str: ...
    def get_bytes(self, key: str) -> bytes | None: ...
    def delete(self, key: str) -> bool: ...
    def exists(self, key: str) -> bool: ...
    def health_check(self) -> dict[str, object]: ...


class LocalObjectStore:
    """Private filesystem object store with 0700/0600 permissions and traversal guards."""

    backend_name = "local"

    def __init__(self, root: Path | str | None = None):
        base = root or os.getenv("AUTOBOT_OBJECT_DIR") or (Path(os.getenv("AUTOBOT_DATA_DIR", "data")) / "objects")
        self.root = Path(base).resolve()

    def _path(self, key: str) -> Path:
        safe = validate_object_key(key)
        target = (self.root / safe).resolve()
        if target != self.root and self.root not in target.parents:
            raise ValueError("Object key escapes storage root.")
        return target

    def put_bytes(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> str:
        safe = validate_object_key(key)
        target = self._path(safe)
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with target.open("wb") as handle:
            try:
                os.fchmod(handle.fileno(), 0o600)
            except OSError:
                pass
            handle.write(data)
        return safe

    def get_bytes(self, key: str) -> bytes | None:
        target = self._path(key)
        if target.is_symlink() or not target.is_file():
            return None
        return target.read_bytes()

    def delete(self, key: str) -> bool:
        target = self._path(key)
        if target.is_symlink() or not target.is_file():
            return False
        target.unlink()
        return True

    def exists(self, key: str) -> bool:
        target = self._path(key)
        return not target.is_symlink() and target.is_file()

    def health_check(self) -> dict[str, object]:
        try:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            probe = self.root / ".healthcheck"
            probe.write_bytes(b"ok")
            probe.unlink(missing_ok=True)
            return {"ok": True, "backend": self.backend_name, "root": str(self.root)}
        except OSError as exc:
            return {"ok": False, "backend": self.backend_name, "error": type(exc).__name__}


class S3ObjectStore:
    """Private S3-compatible (Cloudflare R2, OCI Object Storage, AWS S3) object store."""

    backend_name = "s3"

    def __init__(
        self,
        *,
        endpoint: str = "",
        bucket: str = "",
        access_key: str = "",
        secret_key: str = "",
        region: str = "",
    ):
        self.endpoint = (endpoint or os.getenv("AUTOBOT_OBJECT_STORE_ENDPOINT") or "").strip().rstrip("/")
        self.bucket = (bucket or os.getenv("AUTOBOT_OBJECT_STORE_BUCKET") or "").strip()
        self.access_key = (access_key or os.getenv("AUTOBOT_OBJECT_STORE_ACCESS_KEY") or "").strip()
        self.secret_key = (secret_key or os.getenv("AUTOBOT_OBJECT_STORE_SECRET_KEY") or "").strip()
        self.region = (region or os.getenv("AUTOBOT_OBJECT_STORE_REGION") or "auto").strip()
        if not (self.endpoint and self.bucket and self.access_key and self.secret_key):
            raise ValueError("S3/R2 object storage requires endpoint, bucket, access_key, and secret_key.")
        if not self.endpoint.startswith("https://") and not os.getenv("AUTOBOT_ALLOW_INSECURE_OBJECT_STORE") == "1":
            raise ValueError("AUTOBOT_OBJECT_STORE_ENDPOINT must use HTTPS.")

    def _signed_request(self, method: str, key: str, body: bytes = b"", content_type: str = "") -> httpx.Response:
        safe = validate_object_key(key)
        parsed = urlsplit(self.endpoint)
        host = parsed.netloc
        encoded_key = quote(safe, safe="/-_.~")
        canonical_uri = f"/{self.bucket}/{encoded_key}"
        url = f"{self.endpoint}{canonical_uri}"

        now = datetime.now(timezone.utc)
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = now.strftime("%Y%m%d")
        payload_hash = hashlib.sha256(body).hexdigest()

        headers_map = {
            "host": host,
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": amz_date,
        }
        if content_type:
            headers_map["content-type"] = content_type

        signed_headers = ";".join(sorted(headers_map))
        canonical_headers = "".join(f"{k}:{headers_map[k]}\n" for k in sorted(headers_map))
        canonical_req = "\n".join([method, canonical_uri, "", canonical_headers, signed_headers, payload_hash])
        scope = f"{date_stamp}/{self.region}/s3/aws4_request"
        string_to_sign = "\n".join(
            ["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical_req.encode("utf-8")).hexdigest()]
        )

        def _sign(k: bytes, msg: str) -> bytes:
            return hmac.new(k, msg.encode("utf-8"), hashlib.sha256).digest()

        k_date = _sign(("AWS4" + self.secret_key).encode("utf-8"), date_stamp)
        k_region = _sign(k_date, self.region)
        k_service = _sign(k_region, "s3")
        k_signing = _sign(k_service, "aws4_request")
        signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

        req_headers = {
            "x-amz-date": amz_date,
            "x-amz-content-sha256": payload_hash,
            "Authorization": (
                f"AWS4-HMAC-SHA256 Credential={self.access_key}/{scope}, "
                f"SignedHeaders={signed_headers}, Signature={signature}"
            ),
        }
        if content_type:
            req_headers["Content-Type"] = content_type

        with httpx.Client(timeout=15.0) as client:
            return client.request(method, url, headers=req_headers, content=body if method == "PUT" else None)

    def put_bytes(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> str:
        safe = validate_object_key(key)
        resp = self._signed_request("PUT", safe, data, content_type=content_type)
        if resp.status_code not in (200, 201, 204):
            raise RuntimeError(f"Object store PUT failed ({resp.status_code}).")
        return safe

    def get_bytes(self, key: str) -> bytes | None:
        resp = self._signed_request("GET", key)
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise RuntimeError(f"Object store GET failed ({resp.status_code}).")
        return resp.content

    def delete(self, key: str) -> bool:
        resp = self._signed_request("DELETE", key)
        return resp.status_code in (200, 204)

    def exists(self, key: str) -> bool:
        resp = self._signed_request("HEAD", key)
        return resp.status_code == 200

    def health_check(self) -> dict[str, object]:
        try:
            key = "healthchecks/probe.txt"
            self.put_bytes(key, b"ok", content_type="text/plain")
            self.delete(key)
            return {"ok": True, "backend": self.backend_name, "bucket": self.bucket}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "backend": self.backend_name, "error": type(exc).__name__}


def get_object_store() -> ObjectStore:
    backend = (os.getenv("AUTOBOT_OBJECT_STORE_BACKEND") or "").strip().lower()
    if not backend:
        backend = "s3" if os.getenv("AUTOBOT_OBJECT_STORE_BUCKET") and os.getenv("AUTOBOT_OBJECT_STORE_ENDPOINT") else "local"
    if backend == "s3":
        return S3ObjectStore()
    return LocalObjectStore()


@contextmanager
def materialize_object(
    *,
    local_path: str | Path | None = None,
    object_key: str = "",
    expected_sha256: str = "",
    suffix: str = ".pdf",
) -> Iterator[Path]:
    """
    Resolve an accessible local file path for Playwright uploads from local disk or private object storage.
    Verifies expected_sha256 when provided.
    """
    if local_path:
        p = Path(local_path)
        if p.is_file():
            data = p.read_bytes()
            if expected_sha256 and hashlib.sha256(data).hexdigest() != expected_sha256:
                raise ValueError("Resume file hash mismatch on disk.")
            yield p
            return

    if not object_key:
        raise FileNotFoundError("Resume file is missing from both local path and private object store.")

    data = get_object_store().get_bytes(object_key)
    if data is None:
        raise FileNotFoundError("Resume object not found in private storage.")
    if expected_sha256 and hashlib.sha256(data).hexdigest() != expected_sha256:
        raise ValueError("Resume file hash mismatch in private object storage.")

    fd, tmp_name = tempfile.mkstemp(suffix=suffix, prefix="autobot_obj_")
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, data)
        os.close(fd)
        yield tmp_path
    finally:
        tmp_path.unlink(missing_ok=True)
