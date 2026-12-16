"""Internal extraction bridge endpoints for asynchronous document jobs."""

from __future__ import annotations

import hmac
from concurrent.futures import ThreadPoolExecutor

from fastapi import APIRouter, Depends, Header, HTTPException, status
from fastapi.responses import JSONResponse

from app.domain.models import (
    AgentDocumentJobAck,
    AgentDocumentJobRequest,
    DocumentJobStatus,
)
from app.extraction.config import settings
from app.extraction.services.job_bridge import (
    DocumentJobRunner,
    ExtractionJobStore,
    JobConflictError,
    PostgresExtractionJobStore,
    create_job_store,
)

router = APIRouter(tags=["Internal Extraction Bridge"])

_store: ExtractionJobStore | PostgresExtractionJobStore | None = None
_runner: DocumentJobRunner | None = None
_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="extract-bridge")


def get_job_store() -> ExtractionJobStore | PostgresExtractionJobStore:
    global _store
    if _store is None:
        _store = create_job_store()
    return _store


def get_job_runner(
    store: ExtractionJobStore | PostgresExtractionJobStore = Depends(get_job_store),
) -> DocumentJobRunner:
    global _runner
    if _runner is None or _runner.store is not store:
        _runner = DocumentJobRunner(store)
    return _runner


def verify_internal_token(x_internal_token: str | None = Header(default=None)) -> None:
    expected = settings.AI_SERVICE_TOKEN
    if not expected:
        return
    if not x_internal_token or not hmac.compare_digest(x_internal_token, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing internal token",
        )


@router.post(
    "/internal/v1/document-jobs",
    response_model=AgentDocumentJobAck,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(verify_internal_token)],
)
def dispatch_document_job(
    payload: AgentDocumentJobRequest,
    store: ExtractionJobStore = Depends(get_job_store),
    runner: DocumentJobRunner = Depends(get_job_runner),
) -> AgentDocumentJobAck:
    try:
        ack, is_new = store.dispatch_job(payload)
    except JobConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if is_new:
        _executor.submit(runner.process_job, ack.job_id)
    return ack


@router.get(
    "/internal/v1/document-jobs/{job_id}",
    response_model=DocumentJobStatus,
    dependencies=[Depends(verify_internal_token)],
)
def get_document_job_status(
    job_id: str,
    store: ExtractionJobStore = Depends(get_job_store),
) -> DocumentJobStatus:
    job = store.get_job_status(job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")
    return job


@router.get(
    "/health/ready",
    dependencies=[Depends(verify_internal_token)],
)
def bridge_health_ready(store: ExtractionJobStore = Depends(get_job_store)) -> JSONResponse:
    if store.is_ready():
        return JSONResponse(status_code=status.HTTP_200_OK, content={"status": "ready"})
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content={"status": "unavailable"},
    )
