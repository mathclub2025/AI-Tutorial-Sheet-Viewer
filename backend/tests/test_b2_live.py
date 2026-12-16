"""Opt-in disposable live integration tests for Backblaze B2 storage.

Runs only when RUN_LIVE_B2_TESTS=true and B2_TEST_BUCKET_NAME is explicitly set.
Never prints or logs credentials.
"""

from __future__ import annotations

import hashlib
import os
import uuid
from pathlib import Path

import httpx
import pytest

from app.storage.b2 import B2Settings, B2Storage


def _load_env_silently() -> dict[str, str]:
    env = dict(os.environ)
    env_file = Path(__file__).resolve().parents[1] / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                env.setdefault(k.strip(), v.strip())
    return env


_ENV = _load_env_silently()
_RUN_LIVE = _ENV.get("RUN_LIVE_B2_TESTS", "").lower() == "true"
_TEST_BUCKET = _ENV.get("B2_TEST_BUCKET_NAME", "")


@pytest.mark.skipif(not _RUN_LIVE, reason="Opt-in: set RUN_LIVE_B2_TESTS=true to run live B2 tests")
def test_live_b2_disposable_upload_download_delete():
    if not _TEST_BUCKET:
        pytest.skip("Blocked: B2_TEST_BUCKET_NAME is not explicitly configured")

    endpoint = _ENV.get("B2_ENDPOINT_URL", "")
    key_id = _ENV.get("B2_ACCESS_KEY_ID", "")
    app_key = _ENV.get("B2_APPLICATION_KEY", "")
    if not (endpoint and key_id and app_key):
        pytest.skip("Blocked: B2 credentials are not configured")

    settings = B2Settings(
        endpoint_url=endpoint,
        bucket_name=_TEST_BUCKET,
        access_key_id=key_id,
        secret_access_key=app_key,
        signed_url_expiry_seconds=120,
    )
    storage = B2Storage(settings)

    run_id = uuid.uuid4().hex[:12]
    object_key = f"integration-tests/{run_id}/disposable.txt"
    payload = f"disposable-b2-test-{run_id}\n".encode("utf-8")
    expected_sha = hashlib.sha256(payload).hexdigest()

    created_keys: list[str] = []
    try:
        signed_put = storage.create_signed_upload(
            object_key=object_key,
            content_type="text/plain",
            size_bytes=len(payload),
            sha256_hex=expected_sha,
        )
        created_keys.append(object_key)

        put_resp = httpx.put(
            signed_put.url,
            content=payload,
            headers=signed_put.required_headers,
            timeout=20.0,
        )
        assert put_resp.status_code in (200, 201), f"Upload failed with status {put_resp.status_code}"

        meta = storage.head_object(object_key)
        assert meta.size_bytes == len(payload)

        signed_get = storage.create_signed_download(object_key=object_key)
        get_resp = httpx.get(signed_get.url, timeout=20.0)
        assert get_resp.status_code == 200
        assert get_resp.content == payload
    finally:
        for key in created_keys:
            try:
                storage.delete_object(key)
            except Exception as exc:
                pytest.fail(f"Cleanup failed for disposable object {key}: {type(exc).__name__}")

    with pytest.raises(Exception):
        storage.head_object(object_key)
