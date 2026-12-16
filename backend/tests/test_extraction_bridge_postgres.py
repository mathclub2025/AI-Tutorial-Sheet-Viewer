"""PostgreSQL integration tests for PostgresExtractionJobStore."""

from __future__ import annotations

import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from sqlalchemy import text

from app.domain.models import AgentDocumentJobRequest, SourceType
from app.extraction.services.job_bridge import (
    DocumentJobRunner,
    InvalidStateTransitionError,
    JobConflictError,
    PostgresExtractionJobStore,
)


def _load_test_db_url() -> str:
    url = os.environ.get("DATABASE_URL_TEST", "")
    if url:
        return url
    env_file = Path(__file__).resolve().parents[1] / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if line.startswith("DATABASE_URL_TEST="):
                return line.split("=", 1)[1].strip()
    return ""


@pytest.fixture
def pg_store():
    url = _load_test_db_url()
    if not url:
        pytest.skip("DATABASE_URL_TEST not configured")
    store = PostgresExtractionJobStore(url)
    assert store.is_ready() is True
    with store._engine.begin() as conn:
        conn.execute(text("DELETE FROM extraction_jobs"))
    yield store
    with store._engine.begin() as conn:
        conn.execute(text("DELETE FROM extraction_jobs"))


def test_pg_idempotency_conflict_and_concurrency(pg_store):
    key = f"pg-key-{uuid.uuid4().hex[:8]}"
    req = AgentDocumentJobRequest(
        document_id="doc-pg-1",
        document_version="v1",
        source_type=SourceType.TUTORIAL,
        client_job_key=key,
        request_id="req-pg-1",
    )

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: pg_store.dispatch_job(req), range(4)))

    job_ids = {ack.job_id for ack, _ in results}
    assert len(job_ids) == 1
    assert sum(1 for _, is_new in results if is_new) == 1

    conflict = AgentDocumentJobRequest(
        document_id="doc-pg-1",
        document_version="v2",
        source_type=SourceType.TUTORIAL,
        client_job_key=key,
        request_id="req-pg-2",
    )
    with pytest.raises(JobConflictError):
        pg_store.dispatch_job(conflict)


def test_pg_atomic_claim_and_state_transitions(pg_store):
    req = AgentDocumentJobRequest(
        document_id="doc-pg-2",
        document_version="v1",
        source_type=SourceType.PYQ,
        client_job_key=f"pg-claim-{uuid.uuid4().hex[:8]}",
        request_id="req-pg-claim",
    )
    ack, _ = pg_store.dispatch_job(req)

    claimed_1 = pg_store.claim_next_job("worker-1")
    claimed_2 = pg_store.claim_next_job("worker-2")
    assert claimed_1 == ack.job_id
    assert claimed_2 is None

    pg_store.mark_completed(ack.job_id, 3, "evt-1", "a" * 64)
    status = pg_store.get_job_status(ack.job_id)
    assert status is not None
    assert status.status == "completed"
    assert status.extracted_count == 3

    with pytest.raises(InvalidStateTransitionError):
        pg_store.mark_processing(ack.job_id, "worker-3")


def test_pg_lease_expiry_and_crash_recovery(pg_store):
    req = AgentDocumentJobRequest(
        document_id="doc-pg-crash",
        document_version="v1",
        source_type=SourceType.TUTORIAL,
        client_job_key=f"pg-crash-{uuid.uuid4().hex[:8]}",
        request_id="req-pg-crash",
    )
    ack, _ = pg_store.dispatch_job(req)
    claimed = pg_store.claim_next_job("worker-dead", lease_seconds=-1)
    assert claimed == ack.job_id

    runner = DocumentJobRunner(pg_store)
    recovered = runner.recover_stale_jobs()
    assert recovered == 1

    status = pg_store.get_job_status(ack.job_id)
    assert status is not None
    assert status.status == "failed"
    assert status.error is not None
    assert status.error.code == "EXTRACTOR_CRASHED"
