"""Focused tests for Gemini JSON reliability, truncation detection, repair, and page isolation."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.extraction.services.extractor import (
    GeminiMathExtractor,
    MalformedModelOutputError,
    TruncatedModelOutputError,
)
from app.extraction.services.preprocessor import PreprocessedImageResult


def _make_image() -> PreprocessedImageResult:
    return PreprocessedImageResult(
        processed_bytes=b"fake-png-bytes",
        original_bytes=b"fake-png-bytes",
        mime_type="image/png",
        format="PNG",
        original_dimensions=(800, 1000),
        processed_dimensions=(800, 1000),
        was_resized=False,
        exif_rotation_applied=False,
        is_preprocessed=True,
    )


def _make_response(text: str, finish_reason: str = "STOP") -> SimpleNamespace:
    return SimpleNamespace(
        text=text,
        candidates=[SimpleNamespace(finish_reason=finish_reason)],
    )


def _valid_payload(question_number: str = "1", text: str = "Solve $x^2 = 4$.") -> dict:
    return {
        "paper_title": "Test Exam",
        "total_pages_detected": 1,
        "questions": [
            {
                "question_number": question_number,
                "question_text": text,
                "subquestions": [],
                "answer": None,
                "has_explicit_answer": False,
                "confidence_score": 0.95,
                "needs_human_review": False,
                "review_reasons": [],
            }
        ],
        "raw_blocks": [],
        "notes": None,
    }


class TestGeminiJsonReliability:
    def test_valid_gemini_json_response(self) -> None:
        extractor = GeminiMathExtractor(api_key="test-key")
        mock_client = MagicMock()
        mock_client.models.generate_content.return_value = _make_response(
            json.dumps(_valid_payload("1", "Find $x$."))
        )
        with patch.object(extractor, "_ensure_client", return_value=mock_client):
            result = extractor.extract_from_image(_make_image())

        assert len(result.questions) == 1
        assert result.questions[0].question_number == "1"
        assert result.questions[0].question_text == "Find $x$."

    def test_truncated_response_raises_without_repair(self) -> None:
        extractor = GeminiMathExtractor(api_key="test-key")
        # Truncated JSON that could otherwise be bracket-closed
        truncated_json = '{"paper_title": "Test", "total_pages_detected": 1, "questions": [{"question_number": "1"'
        mock_client = MagicMock()
        mock_client.models.generate_content.return_value = _make_response(
            truncated_json, finish_reason="MAX_TOKENS"
        )
        with patch.object(extractor, "_ensure_client", return_value=mock_client):
            with pytest.raises(TruncatedModelOutputError):
                extractor.extract_from_image(_make_image())

    def test_json_repair_success_for_invalid_latex_escape_and_trailing_comma(self) -> None:
        extractor = GeminiMathExtractor(api_key="test-key")
        # Invalid \s escape in \sqrt and trailing comma before }
        malformed = (
            '{"paper_title": "Test", "total_pages_detected": 1, "questions": ['
            '{"question_number": "1", "question_text": "Compute \\sqrt{16}", '
            '"subquestions": [], "answer": null, "has_explicit_answer": false, '
            '"confidence_score": 0.9, "needs_human_review": false, "review_reasons": [],}'
            '], "raw_blocks": [], "notes": null}'
        )
        mock_client = MagicMock()
        mock_client.models.generate_content.return_value = _make_response(malformed)
        with patch.object(extractor, "_ensure_client", return_value=mock_client):
            result = extractor.extract_from_image(_make_image())

        assert len(result.questions) == 1
        assert "\\sqrt{16}" in result.questions[0].question_text

    def test_malformed_json_repair_failure_raises(self) -> None:
        extractor = GeminiMathExtractor(api_key="test-key")
        unrecoverable = '{"paper_title": "Test", "questions": [not valid json at all'
        mock_client = MagicMock()
        mock_client.models.generate_content.return_value = _make_response(unrecoverable)
        with patch.object(extractor, "_ensure_client", return_value=mock_client):
            with pytest.raises(MalformedModelOutputError):
                extractor.extract_from_image(_make_image())

    def test_schema_validation_failure_raises_without_fabrication(self) -> None:
        extractor = GeminiMathExtractor(api_key="test-key")
        # Valid JSON syntax, but missing required fields / wrong types
        schema_invalid = json.dumps({"questions": [{"question_number": 123, "bad_field": True}]})
        mock_client = MagicMock()
        mock_client.models.generate_content.return_value = _make_response(schema_invalid)
        with patch.object(extractor, "_ensure_client", return_value=mock_client):
            with pytest.raises(MalformedModelOutputError):
                extractor.extract_from_image(_make_image())

    def test_multipage_pdf_isolates_malformed_page_and_preserves_other_pages(self) -> None:
        extractor = GeminiMathExtractor(api_key="test-key")
        mock_client = MagicMock()
        mock_client.models.generate_content.side_effect = [
            _make_response(json.dumps(_valid_payload("1", "Page 1 question"))),
            _make_response('{"questions": [{"broken": ', finish_reason="STOP"),
            _make_response(json.dumps(_valid_payload("3", "Page 3 question"))),
        ]
        pages = [(1, _make_image()), (2, _make_image()), (3, _make_image())]

        with patch.object(extractor, "_ensure_client", return_value=mock_client):
            result = extractor.extract_from_pdf_pages(pages, use_reconciliation_model=False)

        assert [q.question_number for q in result.questions] == ["1", "3"]
        assert result.questions[0].page_number == 1
        assert result.questions[0].page_numbers == [1]
        assert result.questions[1].page_number == 3
        assert result.questions[1].page_numbers == [3]
        assert any("page_2_extraction_failed" in r for r in result.review_reasons)
