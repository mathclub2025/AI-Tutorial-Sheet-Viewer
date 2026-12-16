"""Opt-in disposable live integration tests for Gemini API.

Runs only when RUN_LIVE_GEMINI_TESTS=true and GEMINI_API_KEY is configured.
Never prints or logs API keys or authorization headers.
"""

from __future__ import annotations

import math
import os
from pathlib import Path

import pytest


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
_RUN_LIVE = _ENV.get("RUN_LIVE_GEMINI_TESTS", "").lower() == "true"


@pytest.mark.skipif(not _RUN_LIVE, reason="Opt-in: set RUN_LIVE_GEMINI_TESTS=true to run live Gemini tests")
def test_live_gemini_embedding_generation():
    api_key = _ENV.get("GEMINI_API_KEY", "")
    if not api_key or api_key == "your_gemini_api_key_here":
        pytest.skip("Blocked: GEMINI_API_KEY is not configured")

    from google import genai

    model = _ENV.get("EMBEDDING_MODEL", "text-embedding-004")
    client = genai.Client(api_key=api_key)
    resp = client.models.embed_content(
        model=model,
        contents="Differentiate x^2 with respect to x.",
    )
    assert resp.embeddings
    values = list(resp.embeddings[0].values)
    assert len(values) > 0
    assert all(isinstance(v, (int, float)) and math.isfinite(v) for v in values)
