"""Opt-in live integration test for Gemini Vision extraction and FastEmbed semantic embeddings.

- Gemini Vision test runs only when RUN_LIVE_GEMINI_TESTS=true and GEMINI_API_KEY is configured.
- FastEmbed test exercises the configured 384-dimensional embedding model without requiring GEMINI_API_KEY.
"""

from __future__ import annotations

import math
import os
from pathlib import Path

import pytest

from app.extraction.config import settings
from app.extraction.services.extractor import GeminiMathExtractor
from app.extraction.services.preprocessor import ImagePreprocessor
from tests.extraction.test_preprocessor import create_synthetic_image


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
_RUN_LIVE_GEMINI = _ENV.get("RUN_LIVE_GEMINI_TESTS", "").lower() == "true"


@pytest.mark.skipif(not _RUN_LIVE_GEMINI, reason="Opt-in: set RUN_LIVE_GEMINI_TESTS=true to run live Gemini tests")
def test_live_gemini_vision_extraction():
    api_key = _ENV.get("GEMINI_API_KEY", "") or settings.GEMINI_API_KEY
    if not api_key or api_key == "your_gemini_api_key_here":
        pytest.skip("Blocked: GEMINI_API_KEY is not configured")

    raw_bytes = create_synthetic_image("PNG", width=400, height=300, with_math_strokes=True)
    preprocessed = ImagePreprocessor().preprocess(raw_bytes)
    extractor = GeminiMathExtractor()
    result = extractor.extract_from_image(preprocessed)

    assert hasattr(result, "questions")
    assert hasattr(result, "total_questions_detected")
    assert hasattr(result, "requires_human_review")


def test_fastembed_embedding_generation():
    fastembed = pytest.importorskip("fastembed", reason="fastembed package not installed in this environment")
    model_name = _ENV.get("EMBEDDING_MODEL", "BAAI/bge-small-en-v1.5")
    model = fastembed.TextEmbedding(model_name=model_name)
    vectors = list(model.embed(["Differentiate x^2 with respect to x."]))
    assert len(vectors) == 1
    vec = list(vectors[0])
    assert len(vec) == 384
    assert all(isinstance(float(v), float) and math.isfinite(float(v)) for v in vec)
