"""The backup bucket: signed requests, uploads, downloads and clear errors (JOB-92)."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import httpx2 as httpx
import pytest
from pydantic import ValidationError

from jobops.bucket import EMPTY_SHA256, Bucket, BucketError, bucket_from, sign
from jobops.settings import Settings

ENDPOINT = "https://storage.example.com"
SECRET = "made-up-secret"  # noqa: S105 - not a real key
FULL = {
    "jobops_backup_endpoint": ENDPOINT,
    "jobops_backup_bucket": "backups",
    "jobops_backup_key_id": "made-up-id",
    "jobops_backup_secret_key": SECRET,
}


def bucket(handler: Callable[[httpx.Request], httpx.Response]) -> Bucket:
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return Bucket(ENDPOINT, "backups", "made-up-id", SECRET, client=client)


@pytest.mark.parametrize(
    ("params", "signature"),
    [
        ({"lifecycle": ""}, "fea454ca298b7da1c68078a5d1bdbfbbe0d65c699e0f91ac7a200a0136783543"),
        (
            {"prefix": "J", "max-keys": "2"},
            "34b48302e7b5fa45bde8084f4b7868a86f0a534bc59db6670ed5711ef69dc6f7",
        ),
    ],
)
def test_signatures_match_the_published_examples(params: dict[str, str], signature: str) -> None:
    """From the Amazon S3 documentation, "Signature Calculations for the Authorization Header"."""
    headers = sign(
        "GET",
        "https://examplebucket.s3.amazonaws.com/",
        params=params,
        payload_sha256=EMPTY_SHA256,
        key_id="AKIAIOSFODNN7EXAMPLE",  # gitleaks:allow - the documentation's example
        secret_key="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",  # noqa: S106  # gitleaks:allow
        region="us-east-1",
        now=datetime(2013, 5, 24, tzinfo=UTC),
    )
    assert headers["authorization"].endswith(f"Signature={signature}")


def test_an_upload_sends_the_file_with_its_checksum(tmp_path: Path) -> None:
    path = tmp_path / "a.dump"
    path.write_bytes(b"x" * 3_000_000)  # more than one chunk
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        request.read()
        seen.append(request)
        return httpx.Response(200)

    bucket(handler).upload(path, "a.dump")
    [request] = seen
    assert (request.method, str(request.url)) == ("PUT", f"{ENDPOINT}/backups/a.dump")
    assert request.content == path.read_bytes()
    assert request.headers["content-length"] == "3000000"
    assert "transfer-encoding" not in request.headers  # the storage needs the size up front
    assert request.headers["x-amz-content-sha256"] == hashlib.sha256(request.content).hexdigest()
    assert SECRET not in str(request.headers)


def test_long_lists_are_read_to_the_end() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["prefix"] == "jobops-"
        if "continuation-token" not in request.url.params:
            return httpx.Response(
                200, text="<Key>b</Key><NextContinuationToken>n+/=</NextContinuationToken>"
            )
        assert request.url.params["continuation-token"] == "n+/="
        return httpx.Response(200, text="<Key>a&amp;1</Key>")

    assert bucket(handler).names("jobops-") == ["a&1", "b"]


def test_a_download_that_stops_leaves_no_file(tmp_path: Path) -> None:
    class Cut(httpx.SyncByteStream):
        def __iter__(self):  # pyright: ignore[reportUnknownParameterType]
            yield b"half"
            raise httpx.ReadError("cut")

    with pytest.raises(BucketError, match=r"download of a\.dump stopped"):
        bucket(lambda _r: httpx.Response(200, stream=Cut())).download("a.dump", tmp_path / "a.dump")
    assert list(tmp_path.iterdir()) == []

    bucket(lambda _r: httpx.Response(200, content=b"whole")).download("a.dump", tmp_path / "a.dump")
    assert (tmp_path / "a.dump").read_bytes() == b"whole"


def test_a_refusal_says_why_without_the_keys() -> None:
    body = "<Error><Code>AccessDenied</Code></Error>"
    with pytest.raises(BucketError) as refused:
        bucket(lambda _r: httpx.Response(403, text=body)).delete("a.dump")
    assert str(refused.value) == "DELETE /backups/a.dump: 403 AccessDenied"

    def down(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route")

    with pytest.raises(BucketError, match="ConnectError: no route"):
        bucket(down).names("jobops-")
    assert SECRET not in repr(bucket(down))


def test_the_bucket_comes_from_the_settings() -> None:
    assert bucket_from(Settings()) is None
    found = bucket_from(Settings(**FULL | {"jobops_backup_endpoint": ENDPOINT + "/"}))  # pyright: ignore[reportArgumentType]
    assert found and (found.endpoint, found.name, found.region) == (ENDPOINT, "backups", "auto")


@pytest.mark.parametrize("name", list(FULL))
def test_half_set_bucket_settings_are_refused(name: str) -> None:
    rest = {k: v for k, v in FULL.items() if k != name}
    with pytest.raises(ValidationError, match=f"also need {name.upper()}"):
        Settings(**rest)  # pyright: ignore[reportArgumentType]
