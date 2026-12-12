"""Minimal S3-compatible Cloudflare R2 client.

Only PUT/GET/DELETE are needed. Requests are signed with AWS Signature V4 using the standard
library; no extra dependency and no credentials in logs or exceptions.

This module never chooses keys itself. Every key comes from app.storage.keys, which builds
keys exclusively from server-generated UUIDs and fixed file names.
"""
import hashlib
import hmac
import logging
import time
from datetime import datetime, timezone
from urllib.parse import quote, urlsplit

import httpx

from app.config import Settings
from app.storage.keys import validate_key

logger = logging.getLogger("documind")


class ObjectStoreError(Exception):
    """A storage operation failed. Never contains credentials or object contents."""

    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class ObjectNotFound(ObjectStoreError):
    def __init__(self) -> None:
        super().__init__("The requested object does not exist.", 404)


def _sha256(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _hmac(key: bytes, value: str) -> bytes:
    return hmac.new(key, value.encode("utf-8"), hashlib.sha256).digest()


class R2Client:
    """Low-level signed HTTP client. `client` can be replaced in unit tests."""

    def __init__(self, settings: Settings, client: httpx.Client | None = None):
        self._account_id = settings.r2_account_id
        self._access_key = settings.r2_access_key_id
        self._secret_key = settings.r2_secret_access_key
        self._bucket = settings.r2_bucket
        self._region = settings.r2_region or "auto"
        self._timeout = settings.r2_request_timeout_seconds
        explicit_endpoint = settings.r2_endpoint.strip().rstrip("/")
        endpoint = explicit_endpoint
        if not endpoint:
            endpoint = f"https://{self._account_id}.r2.cloudflarestorage.com"
        self._explicit_endpoint = bool(explicit_endpoint)
        self._endpoint = endpoint
        parsed = urlsplit(endpoint)
        self._host = parsed.netloc
        if parsed.scheme != "https" or not self._host:
            raise ObjectStoreError("R2_ENDPOINT must be an https:// URL.")
        self._client = client or httpx.Client(timeout=self._timeout)

    @staticmethod
    def _configured(*values: str) -> bool:
        return all(value.strip() for value in values)

    def require_configured(self) -> None:
        # An explicit endpoint (Filebase, B2, MinIO, ...) does not need an account ID;
        # the account ID is only used to derive Cloudflare's R2 endpoint.
        required = [self._access_key, self._secret_key, self._bucket]
        if not self._explicit_endpoint:
            required.append(self._account_id)
        if not self._configured(*required):
            raise ObjectStoreError("R2 credentials are not configured.")

    def _url(self, key: str) -> str:
        validate_key(key)
        return f"{self._endpoint}/{quote(self._bucket, safe='')}/{quote(key, safe='/')}"

    def _headers(self, method: str, url: str, payload: bytes) -> dict[str, str]:
        now = datetime.now(timezone.utc)
        stamp = now.strftime("%Y%m%dT%H%M%SZ")
        date = now.strftime("%Y%m%d")
        payload_hash = _sha256(payload)
        parsed = urlsplit(url)
        canonical_uri = parsed.path or "/"
        headers = {
            "host": self._host,
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": stamp,
        }
        canonical_headers = "".join(f"{name}:{headers[name].strip()}\n" for name in sorted(headers))
        signed_headers = ";".join(sorted(headers))
        canonical_request = "\n".join(
            [method, canonical_uri, "", canonical_headers, signed_headers, payload_hash]
        )
        scope = f"{date}/{self._region}/s3/aws4_request"
        string_to_sign = "\n".join(
            [
                "AWS4-HMAC-SHA256",
                stamp,
                scope,
                _sha256(canonical_request.encode("utf-8")),
            ]
        )
        signing = _hmac(
            _hmac(_hmac(_hmac(("AWS4" + self._secret_key).encode("utf-8"), date), self._region), "s3"),
            "aws4_request",
        )
        signature = hmac.new(signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
        return {
            "Host": self._host,
            "X-Amz-Content-Sha256": payload_hash,
            "X-Amz-Date": stamp,
            "Authorization": (
                f"AWS4-HMAC-SHA256 Credential={self._access_key}/{scope}, "
                f"SignedHeaders={signed_headers}, Signature={signature}"
            ),
        }

    _RETRYABLE_STATUS = (429, 500, 502, 503, 504)
    _IDEMPOTENT_METHODS = frozenset({"GET", "DELETE"})
    _MAX_RETRIES = 2
    _BACKOFF_BASE_SECONDS = 0.2

    def _request(self, method: str, key: str, payload: bytes = b"") -> httpx.Response:
        self.require_configured()
        url = self._url(key)
        attempts = (self._MAX_RETRIES + 1) if method in self._IDEMPOTENT_METHODS else 1
        for attempt in range(attempts):
            try:
                response = self._client.request(
                    method,
                    url,
                    headers=self._headers(method, url, payload),
                    content=payload,
                    timeout=self._timeout,
                )
                if (
                    response.status_code in self._RETRYABLE_STATUS
                    and attempt < attempts - 1
                ):
                    time.sleep(self._BACKOFF_BASE_SECONDS * (2**attempt))
                    continue
                return response
            except httpx.HTTPError:
                if attempt < attempts - 1:
                    time.sleep(self._BACKOFF_BASE_SECONDS * (2**attempt))
                    continue
                logger.warning("R2 request failed (details withheld).")
                raise ObjectStoreError("The object store could not be reached.") from None
        raise ObjectStoreError("The object store could not be reached.")  # pragma: no cover

    def put(self, key: str, data: bytes) -> None:
        response = self._request("PUT", key, data)
        if response.status_code not in (200, 201, 204):
            logger.warning("R2 PUT failed with status %s.", response.status_code)
            raise ObjectStoreError("The object could not be stored.", response.status_code)

    def get(self, key: str) -> bytes:
        response = self._request("GET", key)
        if response.status_code == 404:
            raise ObjectNotFound()
        if response.status_code != 200:
            logger.warning("R2 GET failed with status %s.", response.status_code)
            raise ObjectStoreError("The object could not be read.", response.status_code)
        return response.content

    def delete(self, key: str) -> None:
        response = self._request("DELETE", key)
        # S3/R2 DELETE is idempotent: a missing object is already in the desired state.
        if response.status_code not in (200, 202, 204, 404):
            logger.warning("R2 DELETE failed with status %s.", response.status_code)
            raise ObjectStoreError("The object could not be deleted.", response.status_code)

    # Fixed, non-existent key used only by the opt-in availability probe. The
    # probe performs exactly one signed GET (never PUT/DELETE/HEAD/LIST), does
    # not retry, and returns a coarse status enum -- no endpoint, bucket, key,
    # credential, or response body ever leaves this method.
    _PROBE_KEY = "probe/healthcheck-missing"

    def probe(self, timeout_seconds: float) -> str:
        """Return "ok" | "auth_failed" | "unavailable" | "misconfigured"."""
        try:
            self.require_configured()
            url = self._url(self._PROBE_KEY)
        except Exception:
            return "misconfigured"
        try:
            response = self._client.request(
                "GET",
                url,
                headers=self._headers("GET", url, b""),
                content=b"",
                timeout=timeout_seconds,
            )
        except httpx.HTTPError:
            return "unavailable"
        if response.status_code == 404:
            return "ok"
        if response.status_code in (401, 403):
            return "auth_failed"
        return "unavailable"
