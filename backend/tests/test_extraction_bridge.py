"""Tests for the durable asynchronous extraction bridge."""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from app.domain.models import AgentDocumentJobRequest, SourceType
from app.extraction.api.v1.endpoints import document_jobs
from app.extraction.config import settings
from app.extraction.main import create_app
from app.extraction.services.extractor import GeminiConfigurationError
from app.extraction.services.job_bridge import (
    DocumentJobRunner,
    DocumentVersionConflictError,
    ExtractionJobStore,
    NoQuestionsExtractedError,
    map_exception_to_failure_code,
)


@pytest.fixture
def bridge_store(tmp_path):
    return ExtractionJobStore(tmp_path / "jobs.sqlite3")


@pytest.fixture
def bridge_client(bridge_store, monkeypatch):
    monkeypatch.setattr(settings, "AI_SERVICE_TOKEN", "test-ai-token")
    monkeypatch.setattr(document_jobs, "_store", bridge_store)
    monkeypatch.setattr(document_jobs, "_runner", DocumentJobRunner(bridge_store))
    # Prevent background thread from hitting real network in endpoint unit tests
    monkeypatch.setattr(document_jobs._executor, "submit", lambda *a, **kw: None)
    app = create_app()
    return TestClient(app)


def test_bridge_auth_and_health_ready(bridge_client):
    assert bridge_client.get("/health/ready").status_code == 401
    resp = bridge_client.get("/health/ready", headers={"X-Internal-Token": "test-ai-token"})
    assert resp.status_code == 200
    assert resp.json() == {"status": "ready"}


def test_bridge_idempotency_and_conflict(bridge_client):
    payload = {
        "document_id": "doc-1",
        "document_version": "v1",
        "source_type": "tutorial",
        "client_job_key": "key-abc-1234",
        "request_id": "req-1",
    }
    headers = {"X-Internal-Token": "test-ai-token"}
    r1 = bridge_client.post("/internal/v1/document-jobs", json=payload, headers=headers)
    assert r1.status_code == 202
    job_id = r1.json()["job_id"]
    assert r1.json()["status"] == "queued"

    r2 = bridge_client.post("/internal/v1/document-jobs", json=payload, headers=headers)
    assert r2.status_code == 202
    assert r2.json()["job_id"] == job_id

    conflict_payload = {**payload, "document_version": "v2"}
    r3 = bridge_client.post("/internal/v1/document-jobs", json=conflict_payload, headers=headers)
    assert r3.status_code == 409


def test_bridge_persistence_across_restart(tmp_path):
    db_file = tmp_path / "persist.sqlite3"
    store1 = ExtractionJobStore(db_file)
    req = AgentDocumentJobRequest(
        document_id="doc-99",
        document_version="v1",
        source_type=SourceType.PYQ,
        client_job_key="persist-key-1",
        request_id="req-99",
    )
    ack1, is_new1 = store1.dispatch_job(req)
    assert is_new1 is True

    store2 = ExtractionJobStore(db_file)
    ack2, is_new2 = store2.dispatch_job(req)
    assert is_new2 is False
    assert ack2.job_id == ack1.job_id
    status = store2.get_job_status(ack1.job_id)
    assert status is not None
    assert status.status == "queued"


def test_bridge_failure_mapping():
    assert map_exception_to_failure_code(NoQuestionsExtractedError("empty")) == "NO_QUESTIONS_EXTRACTED"
    assert map_exception_to_failure_code(DocumentVersionConflictError("409")) == "DOCUMENT_VERSION_CONFLICT"
    assert map_exception_to_failure_code(GeminiConfigurationError("no key")) == "MODEL_NOT_CONFIGURED"
    assert map_exception_to_failure_code(RuntimeError("boom")) == "EXTRACTION_INTERNAL_ERROR"


def test_bridge_runner_completion_and_callback_retry(bridge_store, monkeypatch):
    monkeypatch.setattr(settings, "DATA_SERVICE_BASE_URL", "http://data.local")
    monkeypatch.setattr(settings, "GATEWAY_BASE_URL", "http://gateway.local")
    monkeypatch.setattr(settings, "AI_DATA_TOKEN", "data-tok")
    monkeypatch.setattr(settings, "AI_CALLBACK_TOKEN", "cb-tok")
    monkeypatch.setattr(settings, "CALLBACK_MAX_RETRIES", 2)

    req = AgentDocumentJobRequest(
        document_id="doc-2",
        document_version="v1",
        source_type=SourceType.TUTORIAL,
        client_job_key="key-run-1234",
        request_id="req-2",
    )
    ack, _ = bridge_store.dispatch_job(req)

    callback_attempts = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/result"):
            callback_attempts.append(request.json() if hasattr(request, "json") else request.content)
            if len(callback_attempts) == 1:
                return httpx.Response(503, json={"detail": "retry"})
            return httpx.Response(200, json={"accepted": True})
        return httpx.Response(404)

    runner = DocumentJobRunner(
        bridge_store,
        http_client_factory=lambda: httpx.Client(transport=httpx.MockTransport(handler)),
    )
    monkeypatch.setattr(
        runner,
        "_download_document",
        lambda doc_id, ver: ({"title": "Sheet 1", "subject": "Math", "module": "M1", "year": 2025}, b"%PDF", "application/pdf"),
    )
    monkeypatch.setattr(
        runner,
        "_run_pipeline",
        lambda b, ct, fn: [
            SimpleNamespace(
                question_text="Prove x^2 >= 0",
                page_number=1,
                question_number="1",
                has_explicit_answer=True,
                answer="Trivial",
                confidence_score=0.95,
                needs_human_review=False,
            )
        ],
    )

    runner.process_job(ack.job_id)
    status = bridge_store.get_job_status(ack.job_id)
    assert status is not None
    assert status.status == "completed"
    assert status.progress == 100
    assert status.extracted_count == 1
    assert len(callback_attempts) == 2


def test_bridge_crash_recovery(bridge_store, monkeypatch):
    monkeypatch.setattr(settings, "JOB_TIMEOUT_SECONDS", 0)
    monkeypatch.setattr(settings, "GATEWAY_BASE_URL", "")
    req = AgentDocumentJobRequest(
        document_id="doc-crash",
        document_version="v1",
        source_type=SourceType.TUTORIAL,
        client_job_key="key-crash-1234",
        request_id="req-crash",
    )
    ack, _ = bridge_store.dispatch_job(req)
    bridge_store.mark_processing(ack.job_id)

    runner = DocumentJobRunner(bridge_store)
    recovered = runner.recover_stale_jobs()
    assert recovered == 1
    status = bridge_store.get_job_status(ack.job_id)
    assert status is not None
    assert status.status == "failed"
    assert status.error is not None
    assert status.error.code == "EXTRACTOR_CRASHED"
