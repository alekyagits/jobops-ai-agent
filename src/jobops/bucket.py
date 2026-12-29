"""A small client for one bucket on S3-compatible storage (JOB-92).

Backups need four requests: upload, download, list and delete. Cloudflare R2 and Backblaze B2
both answer them, so this signs them itself (AWS Signature Version 4) with the HTTP client the
app already has.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from html import unescape
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx2 as httpx

from jobops.settings import Settings

CHUNK = 2**20
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
#: Uploading a few hundred MB on a home connection takes minutes, but each write is quick.
TIMEOUT = httpx.Timeout(60.0, connect=15.0)


class BucketError(Exception):
    """The storage refused a request or could not be reached."""


def sha256_of(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def sign(
    method: str,
    url: str,
    *,
    params: Mapping[str, str],
    payload_sha256: str,
    key_id: str,
    secret_key: str,
    region: str,
    now: datetime,
    service: str = "s3",
) -> dict[str, str]:
    """The headers that prove who sends the request, without sending the secret key."""
    stamp = now.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    parts = urlsplit(url)
    headers = {"host": parts.netloc, "x-amz-content-sha256": payload_sha256, "x-amz-date": stamp}
    names = ";".join(sorted(headers))
    request = "\n".join(
        [
            method,
            parts.path or "/",
            query_string(params),
            *(f"{name}:{headers[name]}" for name in sorted(headers)),
            "",
            names,
            payload_sha256,
        ]
    )
    scope = f"{stamp[:8]}/{region}/{service}/aws4_request"
    digest = hashlib.sha256(request.encode()).hexdigest()
    to_sign = f"AWS4-HMAC-SHA256\n{stamp}\n{scope}\n{digest}"
    key = f"AWS4{secret_key}".encode()
    for part in (stamp[:8], region, service, "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    return headers | {
        "authorization": f"AWS4-HMAC-SHA256 Credential={key_id}/{scope}, "
        f"SignedHeaders={names}, Signature={signature}"
    }


def query_string(params: Mapping[str, str]) -> str:
    return "&".join(f"{quote(k, safe='')}={quote(v, safe='')}" for k, v in sorted(params.items()))


@dataclass(frozen=True)
class Bucket:
    endpoint: str
    name: str
    key_id: str
    secret_key: str = field(repr=False)
    region: str = "auto"
    client: httpx.Client = field(default_factory=lambda: httpx.Client(timeout=TIMEOUT), repr=False)

    def upload(self, path: Path, key: str) -> None:
        """The storage checks the content against its SHA-256, so a damaged copy is refused."""

        def content() -> Iterator[bytes]:
            with path.open("rb") as f:
                while chunk := f.read(CHUNK):
                    yield chunk

        size = {"content-length": str(path.stat().st_size)}
        request = self._request("PUT", key, sha256=sha256_of(path), content=content(), extra=size)
        self._send(request).close()

    def put(self, key: str, body: bytes, content_type: str) -> None:
        """A small file from memory, for a bucket that a web page reads (JOB-153)."""
        extra = {
            "content-length": str(len(body)),
            "content-type": content_type,
            "cache-control": "public, max-age=300",
        }
        sha256 = hashlib.sha256(body).hexdigest()
        self._send(
            self._request("PUT", key, sha256=sha256, content=iter([body]), extra=extra)
        ).close()

    def download(self, key: str, path: Path) -> None:
        """Written next to ``path`` first, so a broken download never looks like a backup."""
        part = path.with_name(path.name + ".part")
        response = self._send(self._request("GET", key))
        try:
            with part.open("wb") as f:
                for chunk in response.iter_bytes(CHUNK):
                    f.write(chunk)
            part.replace(path)
        except httpx.HTTPError as err:
            raise BucketError(f"download of {key} stopped: {type(err).__name__}") from err
        finally:
            response.close()
            part.unlink(missing_ok=True)

    def names(self, prefix: str) -> list[str]:
        """Names that start with ``prefix``, in order."""
        found: list[str] = []
        params = {"list-type": "2", "prefix": prefix}
        while True:
            response = self._send(self._request("GET", "", params=params))
            text = response.read().decode()
            found += [unescape(k) for k in re.findall(r"<Key>([^<]*)</Key>", text)]
            more = re.search(r"<NextContinuationToken>([^<]+)</NextContinuationToken>", text)
            if not more:
                return sorted(found)
            params["continuation-token"] = unescape(more[1])

    def delete(self, key: str) -> None:
        self._send(self._request("DELETE", key)).close()

    def _request(
        self,
        method: str,
        key: str,
        *,
        params: Mapping[str, str] | None = None,
        sha256: str = EMPTY_SHA256,
        content: Iterator[bytes] | None = None,
        extra: Mapping[str, str] | None = None,
    ) -> httpx.Request:
        url = f"{self.endpoint}/{quote(self.name)}" + (f"/{quote(key)}" if key else "")
        headers = sign(
            method,
            url,
            params=params or {},
            payload_sha256=sha256,
            key_id=self.key_id,
            secret_key=self.secret_key,
            region=self.region,
            now=datetime.now(UTC),
        )
        query = query_string(params or {})
        return self.client.build_request(
            method,
            f"{url}?{query}" if query else url,
            headers=headers | dict(extra or {}),
            content=content,
        )

    def _send(self, request: httpx.Request) -> httpx.Response:
        what = f"{request.method} {request.url.path}"
        try:
            response = self.client.send(request, stream=True)
            if response.is_success:
                return response
            body = response.read().decode(errors="replace")
            response.close()
        except httpx.HTTPError as err:
            raise BucketError(f"{what}: {type(err).__name__}: {err}") from err
        code = re.search(r"<Code>([^<]+)</Code>", body)
        raise BucketError(f"{what}: {response.status_code} {code[1] if code else ''}".rstrip())


def bucket_from(settings: Settings) -> Bucket | None:
    """The backup bucket, or None while its settings are empty."""
    if not settings.jobops_backup_bucket:
        return None
    return Bucket(
        endpoint=settings.jobops_backup_endpoint.rstrip("/"),
        name=settings.jobops_backup_bucket,
        key_id=settings.jobops_backup_key_id,
        secret_key=settings.jobops_backup_secret_key.get_secret_value(),
        region=settings.jobops_backup_region,
    )
