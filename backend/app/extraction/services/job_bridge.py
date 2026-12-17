"""Durable asynchronous extraction bridge for internal document-job contracts."""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import httpx
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from app.domain.models import (
    AgentDocumentJobAck,
    AgentDocumentJobRequest,
    DocumentJobStatus,
    DocumentResult,
    ExtractedQuestion,
    JobFailure,
    SourceReference,
    SourceType,
)
from app.extraction.config import settings
from app.extraction.services.extractor import (
    EmptyModelResponseError,
    ExtractionTimeoutError,
    GeminiConfigurationError,
    GeminiMathExtractor,
    MalformedModelOutputError,
    ProviderAPIError,
    RateLimitExceededError,
    UpstreamServiceUnavailableError,
)
from app.extraction.services.pdf_processor import (
    CorruptPDFError,
    EncryptedPDFError,
    InvalidPDFPageError,
    OversizedPDFError,
    PDFPageLimitExceededError,
    PDFProcessingError,
    PDFProcessor,
)
from app.extraction.services.preprocessor import (
    CorruptImageError,
    ImagePreprocessor,
    InvalidImageError,
    OversizedImageError,
    UnsupportedFormatError,
)

logger = logging.getLogger(__name__)


class JobConflictError(Exception):
    """Raised when a client_job_key is reused with a different document identity."""


class DocumentVersionConflictError(Exception):
    """Raised when the data service reports a 409 version conflict."""


class NoQuestionsExtractedError(Exception):
    """Raised when extraction yields zero questions."""


class InvalidStateTransitionError(Exception):
    """Raised when an invalid job state transition is attempted."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def map_exception_to_failure_code(exc: Exception) -> str:
    """Map pipeline and bridge exceptions to documented JobFailure codes."""
    if isinstance(exc, DocumentVersionConflictError):
        return "DOCUMENT_VERSION_CONFLICT"
    if isinstance(exc, NoQuestionsExtractedError):
        return "NO_QUESTIONS_EXTRACTED"
    if isinstance(exc, (OversizedPDFError, OversizedImageError, PDFPageLimitExceededError)):
        return "DOCUMENT_TOO_LARGE"
    if isinstance(exc, (CorruptPDFError, EncryptedPDFError, InvalidPDFPageError, PDFProcessingError)):
        return "DOCUMENT_UNREADABLE"
    if isinstance(exc, (UnsupportedFormatError, InvalidImageError, CorruptImageError)):
        return "UNSUPPORTED_FORMAT"
    if isinstance(exc, ExtractionTimeoutError):
        return "EXTRACTION_TIMEOUT"
    if isinstance(exc, (EmptyModelResponseError, MalformedModelOutputError)):
        return "MODEL_OUTPUT_INVALID"
    if isinstance(exc, RateLimitExceededError):
        return "MODEL_RATE_LIMITED"
    if isinstance(exc, (ProviderAPIError, UpstreamServiceUnavailableError)):
        return "MODEL_PROVIDER_UNAVAILABLE"
    if isinstance(exc, GeminiConfigurationError):
        return "MODEL_NOT_CONFIGURED"
    return "EXTRACTION_INTERNAL_ERROR"


def map_extraction_result_to_questions(
        questions: list[Any],
        *,
        document_id: str,
        source_type: SourceType,
        document_title: str,
        subject: str | None,
        module: str | None,
        year: int | None,
) -> list[ExtractedQuestion]:
    """Map PaperExtractionResult.questions to gateway ExtractedQuestion items."""
    normalized_subject = (subject or "").strip()[:100] or "General"
    mapped: list[ExtractedQuestion] = []
    for idx, item in enumerate(questions[:100], start=1):
        raw_text = (getattr(item, "question_text", "") or "").strip()
        subquestions = getattr(item, "subquestions", None) or []
        sub_parts: list[str] = []
        sub_answers: list[str] = []
        for sq in subquestions:
            sq_label = (getattr(sq, "subquestion_label", "") or "").strip()
            sq_text = (getattr(sq, "question_text", "") or "").strip()
            if sq_text:
                sub_parts.append(f"{sq_label} {sq_text}".strip() if sq_label else sq_text)
            if getattr(sq, "has_explicit_answer", False):
                sq_ans = (getattr(sq, "answer", None) or "").strip()
                if sq_ans:
                    sub_answers.append(f"{sq_label} {sq_ans}".strip() if sq_label else sq_ans)

        if sub_parts:
            combined_subs = "\n".join(sub_parts)
            raw_text = f"{raw_text}\n{combined_subs}" if raw_text else combined_subs

        if len(raw_text) > 15000:
            raw_text = raw_text[:15000]
            needs_review = True
        else:
            needs_review = bool(getattr(item, "needs_human_review", True))

        page_num = getattr(item, "page_number", None)
        if page_num is not None and page_num < 1:
            page_num = None

        has_answer = bool(getattr(item, "has_explicit_answer", False))
        answer_text = getattr(item, "answer", None) if has_answer else None
        if answer_text is not None:
            answer_text = answer_text.strip() or None
        if sub_answers:
            joined_sub_answers = "\n".join(sub_answers)
            answer_text = f"{answer_text}\n{joined_sub_answers}" if answer_text else joined_sub_answers
        if answer_text and len(answer_text) > 30000:
            answer_text = answer_text[:30000]

        mapped.append(
            ExtractedQuestion(
                extraction_id=f"q{idx}",
                text=raw_text or "Question text unavailable",
                subject=normalized_subject,
                module=module,
                topic=None,
                source=SourceReference(
                    source_type=source_type,
                    document_id=document_id,
                    document_title=document_title,
                    page_number=page_num,
                    question_number=getattr(item, "question_number", None),
                    year=year,
                ),
                official_solution=answer_text,
                confidence=getattr(item, "confidence_score", None),
                needs_review=needs_review,
                question_asset_id=None,
                solution_asset_id=None,
            )
        )
    return mapped


class ExtractionJobStore:
    """SQLite-backed durable store for extraction bridge jobs."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self._db_path = str(db_path or settings.JOB_STORE_PATH)
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS extraction_jobs (
                                                               id TEXT PRIMARY KEY,
                                                               job_id TEXT UNIQUE NOT NULL,
                                                               client_job_key TEXT UNIQUE NOT NULL,
                                                               document_id TEXT NOT NULL,
                                                               document_version TEXT NOT NULL,
                                                               source_type TEXT NOT NULL,
                                                               request_id TEXT NOT NULL,
                                                               status TEXT NOT NULL,
                                                               progress INTEGER NOT NULL,
                                                               extracted_count INTEGER,
                                                               error_code TEXT,
                                                               error_message TEXT,
                                                               event_id TEXT,
                                                               result_sha256 TEXT,
                                                               attempts INTEGER NOT NULL DEFAULT 0,
                                                               started_at TEXT,
                                                               finished_at TEXT,
                                                               updated_at TEXT NOT NULL
                )
                """
            )
            conn.commit()

    def is_ready(self) -> bool:
        try:
            with self._lock, self._connect() as conn:
                conn.execute("SELECT 1").fetchone()
            return True
        except Exception:
            return False

    def dispatch_job(self, req: AgentDocumentJobRequest) -> tuple[AgentDocumentJobAck, bool]:
        """Create or return an existing job idempotently; raise JobConflictError on mismatch."""
        now = _utc_now_iso()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM extraction_jobs WHERE client_job_key = ?",
                (req.client_job_key,),
            ).fetchone()
            if row is not None:
                if (
                        row["document_id"] != req.document_id
                        or row["document_version"] != req.document_version
                        or row["source_type"] != req.source_type.value
                ):
                    raise JobConflictError(
                        f"client_job_key '{req.client_job_key}' already bound to a different document"
                    )
                return AgentDocumentJobAck(status="queued", job_id=row["job_id"]), False

            job_id = f"job-{uuid.uuid4().hex[:16]}"
            row_id = str(uuid.uuid4())
            conn.execute(
                """
                INSERT INTO extraction_jobs (
                    id, job_id, client_job_key, document_id, document_version,
                    source_type, request_id, status, progress, attempts, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', 0, 0, ?)
                """,
                (
                    row_id,
                    job_id,
                    req.client_job_key,
                    req.document_id,
                    req.document_version,
                    req.source_type.value,
                    req.request_id,
                    now,
                ),
            )
            conn.commit()
            return AgentDocumentJobAck(status="queued", job_id=job_id), True

    def get_job_status(self, job_id: str) -> DocumentJobStatus | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM extraction_jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
        if row is None:
            return None
        error = None
        if row["status"] == "failed":
            error = JobFailure(
                code=row["error_code"] or "EXTRACTION_INTERNAL_ERROR",
                message=row["error_message"] or "Extraction failed",
            )
        return DocumentJobStatus(
            job_id=row["job_id"],
            status=row["status"],
            document_id=row["document_id"],
            document_version=row["document_version"],
            client_job_key=row["client_job_key"],
            source_type=SourceType(row["source_type"]),
            progress=row["progress"],
            extracted_count=row["extracted_count"],
            error=error,
        )

    def mark_processing(self, job_id: str) -> None:
        now = _utc_now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE extraction_jobs
                SET status = 'processing', progress = 10, started_at = COALESCE(started_at, ?), updated_at = ?
                WHERE job_id = ? AND status = 'queued'
                """,
                (now, now, job_id),
            )
            conn.commit()

    def mark_completed(self, job_id: str, extracted_count: int, event_id: str, result_sha256: str) -> None:
        now = _utc_now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE extraction_jobs
                SET status = 'completed', progress = 100, extracted_count = ?,
                    error_code = NULL, error_message = NULL,
                    event_id = ?, result_sha256 = ?, finished_at = ?, updated_at = ?
                WHERE job_id = ?
                """,
                (extracted_count, event_id, result_sha256, now, now, job_id),
            )
            conn.commit()

    def mark_failed(self, job_id: str, code: str, message: str, event_id: str, result_sha256: str) -> None:
        now = _utc_now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE extraction_jobs
                SET status = 'failed', progress = 100, extracted_count = NULL,
                    error_code = ?, error_message = ?,
                    event_id = ?, result_sha256 = ?, finished_at = ?, updated_at = ?
                WHERE job_id = ?
                """,
                (code, message[:500], event_id, result_sha256, now, now, job_id),
            )
            conn.commit()

    def increment_attempts(self, job_id: str) -> int:
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE extraction_jobs SET attempts = attempts + 1, updated_at = ? WHERE job_id = ?",
                (_utc_now_iso(), job_id),
            )
            conn.commit()
            row = conn.execute("SELECT attempts FROM extraction_jobs WHERE job_id = ?", (job_id,)).fetchone()
            return int(row["attempts"]) if row else 0

    def list_stale_processing_jobs(self, timeout_seconds: int) -> list[dict[str, Any]]:
        now = datetime.now(timezone.utc)
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM extraction_jobs WHERE status = 'processing'"
            ).fetchall()
        stale: list[dict[str, Any]] = []
        for row in rows:
            started_raw = row["started_at"] or row["updated_at"]
            try:
                started = datetime.fromisoformat(started_raw)
            except ValueError:
                stale.append(dict(row))
                continue
            if (now - started).total_seconds() >= timeout_seconds:
                stale.append(dict(row))
        return stale

    def list_queued_jobs(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM extraction_jobs WHERE status = 'queued'").fetchall()
        return [dict(r) for r in rows]


class DocumentJobRunner:
    """Executes extraction jobs, downloads source documents, and delivers callbacks."""

    def __init__(
            self,
            store: ExtractionJobStore,
            *,
            http_client_factory: Callable[[], httpx.Client] | None = None,
    ) -> None:
        self.store = store
        self._http_client_factory = http_client_factory or (lambda: httpx.Client(timeout=30.0))

    def _download_document(self, document_id: str, document_version: str) -> tuple[dict[str, Any], bytes, str]:
        base = settings.DATA_SERVICE_BASE_URL.rstrip("/")
        url = f"{base}/internal/v1/ingestion/documents/{document_id}"
        with self._http_client_factory() as client:
            resp = client.get(
                url,
                params={"document_version": document_version},
                headers={"X-Internal-Token": settings.AI_DATA_TOKEN},
            )
            if resp.status_code == 409:
                raise DocumentVersionConflictError(
                    f"Document {document_id} version {document_version} is no longer current"
                )
            resp.raise_for_status()
            payload = resp.json()
            download_url = payload["download_url"]
            doc_meta = payload["document"]
            dl_resp = client.get(download_url)
            dl_resp.raise_for_status()
            content_type = dl_resp.headers.get("content-type", "application/pdf")
            return doc_meta, dl_resp.content, content_type

    def _run_pipeline(self, file_bytes: bytes, content_type: str, filename: str) -> list[Any]:
        extractor = GeminiMathExtractor()
        preprocessor = ImagePreprocessor()
        if content_type == "application/pdf" or filename.lower().endswith(".pdf"):
            processor = PDFProcessor()
            rendered_pages = processor.process_pdf(file_bytes)
            preprocessed_pages = [
                (page.page_number, preprocessor.preprocess(page.image_bytes))
                for page in rendered_pages
            ]
            result = extractor.extract_from_pdf_pages(preprocessed_pages)
        else:
            processed = preprocessor.preprocess(file_bytes)
            result = extractor.extract_from_image(processed)
        return list(getattr(result, "questions", []) or [])

    def _send_callback(self, job_id: str, result: DocumentResult) -> None:
        base = settings.GATEWAY_BASE_URL.rstrip("/")
        url = f"{base}/internal/v1/document-jobs/{job_id}/result"
        body = result.model_dump(mode="json")
        max_retries = max(1, settings.CALLBACK_MAX_RETRIES)
        for attempt in range(1, max_retries + 1):
            self.store.increment_attempts(job_id)
            try:
                with self._http_client_factory() as client:
                    resp = client.post(
                        url,
                        json=body,
                        headers={"X-Internal-Token": settings.AI_CALLBACK_TOKEN},
                    )
                if resp.status_code < 500:
                    resp.raise_for_status()
                    return
            except httpx.HTTPError as exc:
                logger.warning("Callback attempt %s/%s failed for %s: %s", attempt, max_retries, job_id, exc)
                if attempt < max_retries:
                    time.sleep(min(2.0 ** (attempt - 1), 4.0))
                else:
                    raise

    def process_job(self, job_id: str) -> None:
        status = self.store.get_job_status(job_id)
        if status is None or status.status in ("completed", "failed"):
            return

        self.store.mark_processing(job_id)
        event_id = f"evt-{uuid.uuid4().hex[:16]}"
        try:
            doc_meta, file_bytes, content_type = self._download_document(
                status.document_id, status.document_version
            )
            raw_questions = self._run_pipeline(
                file_bytes,
                content_type,
                doc_meta.get("original_filename", "document.pdf"),
            )
            if not raw_questions:
                raise NoQuestionsExtractedError("Pipeline extracted zero questions")

            questions = map_extraction_result_to_questions(
                raw_questions,
                document_id=status.document_id,
                source_type=status.source_type,
                document_title=doc_meta.get("title", status.document_id),
                subject=doc_meta.get("subject"),
                module=doc_meta.get("module"),
                year=doc_meta.get("year"),
            )
            result = DocumentResult(
                event_id=event_id,
                document_id=status.document_id,
                document_version=status.document_version,
                client_job_key=status.client_job_key,
                source_type=status.source_type,
                status="completed",
                questions=questions,
                error=None,
            )
            sha = hashlib.sha256(json.dumps(result.model_dump(mode="json"), sort_keys=True).encode()).hexdigest()
            self.store.mark_completed(job_id, len(questions), event_id, sha)
            self._send_callback(job_id, result)
        except Exception as exc:
            code = map_exception_to_failure_code(exc)
            logger.exception("Extraction job %s failed with code %s", job_id, code)
            message = str(exc) or code
            result = DocumentResult(
                event_id=event_id,
                document_id=status.document_id,
                document_version=status.document_version,
                client_job_key=status.client_job_key,
                source_type=status.source_type,
                status="failed",
                questions=[],
                error=JobFailure(code=code, message=message[:500]),
            )
            sha = hashlib.sha256(json.dumps(result.model_dump(mode="json"), sort_keys=True).encode()).hexdigest()
            self.store.mark_failed(job_id, code, message, event_id, sha)
            if settings.GATEWAY_BASE_URL:
                try:
                    self._send_callback(job_id, result)
                except Exception:
                    logger.exception("Failed to deliver failure callback for %s", job_id)

    def recover_stale_jobs(self) -> int:
        stale = self.store.list_stale_processing_jobs(settings.JOB_TIMEOUT_SECONDS)
        for row in stale:
            job_id = row["job_id"]
            event_id = f"evt-{uuid.uuid4().hex[:16]}"
            result = DocumentResult(
                event_id=event_id,
                document_id=row["document_id"],
                document_version=row["document_version"],
                client_job_key=row["client_job_key"],
                source_type=SourceType(row["source_type"]),
                status="failed",
                questions=[],
                error=JobFailure(code="EXTRACTOR_CRASHED", message="Job timed out or worker crashed"),
            )
            sha = hashlib.sha256(json.dumps(result.model_dump(mode="json"), sort_keys=True).encode()).hexdigest()
            self.store.mark_failed(job_id, "EXTRACTOR_CRASHED", "Job timed out or worker crashed", event_id, sha)
            if settings.GATEWAY_BASE_URL:
                try:
                    self._send_callback(job_id, result)
                except Exception:
                    logger.exception("Failed to deliver crash-recovery callback for %s", job_id)
        return len(stale)


class PostgresExtractionJobStore:
    """PostgreSQL-backed durable store for extraction bridge jobs with atomic claiming and leases."""

    def __init__(self, database_url: str, *, engine: Engine | None = None) -> None:
        self._engine = engine or create_engine(database_url, pool_pre_ping=True)

    def is_ready(self) -> bool:
        try:
            with self._engine.connect() as conn:
                conn.execute(text("SELECT 1")).fetchone()
            return True
        except Exception:
            return False

    def dispatch_job(self, req: AgentDocumentJobRequest) -> tuple[AgentDocumentJobAck, bool]:
        now = datetime.now(timezone.utc)
        job_id = f"job-{uuid.uuid4().hex[:16]}"
        row_id = str(uuid.uuid4())
        with self._engine.begin() as conn:
            inserted = conn.execute(
                text(
                    """
                    INSERT INTO extraction_jobs (
                        id, job_id, client_job_key, document_id, document_version,
                        source_type, request_id, status, progress, attempts, updated_at
                    ) VALUES (
                                 :id, :job_id, :client_job_key, :document_id, :document_version,
                                 :source_type, :request_id, 'queued', 0, 0, :updated_at
                             )
                    ON CONFLICT (client_job_key) DO NOTHING
                    RETURNING job_id
                    """
                ),
                {
                    "id": row_id,
                    "job_id": job_id,
                    "client_job_key": req.client_job_key,
                    "document_id": req.document_id,
                    "document_version": req.document_version,
                    "source_type": req.source_type.value,
                    "request_id": req.request_id,
                    "updated_at": now,
                },
            ).fetchone()
            if inserted is not None:
                return AgentDocumentJobAck(status="queued", job_id=inserted[0]), True

            existing = conn.execute(
                text(
                    """
                    SELECT job_id, document_id, document_version, source_type
                    FROM extraction_jobs
                    WHERE client_job_key = :client_job_key
                    """
                ),
                {"client_job_key": req.client_job_key},
            ).mappings().fetchone()
            if existing is None:
                raise RuntimeError("Concurrent insert conflict without existing row")
            if (
                    existing["document_id"] != req.document_id
                    or existing["document_version"] != req.document_version
                    or existing["source_type"] != req.source_type.value
            ):
                raise JobConflictError(
                    f"client_job_key '{req.client_job_key}' already bound to a different document"
                )
            return AgentDocumentJobAck(status="queued", job_id=existing["job_id"]), False

    def get_job_status(self, job_id: str) -> DocumentJobStatus | None:
        with self._engine.connect() as conn:
            row = conn.execute(
                text("SELECT * FROM extraction_jobs WHERE job_id = :job_id"),
                {"job_id": job_id},
            ).mappings().fetchone()
        if row is None:
            return None
        error = None
        if row["status"] == "failed":
            error = JobFailure(
                code=row["error_code"] or "EXTRACTION_INTERNAL_ERROR",
                message=row["error_message"] or "Extraction failed",
            )
        return DocumentJobStatus(
            job_id=row["job_id"],
            status=row["status"],
            document_id=row["document_id"],
            document_version=row["document_version"],
            client_job_key=row["client_job_key"],
            source_type=SourceType(row["source_type"]),
            progress=row["progress"],
            extracted_count=row["extracted_count"],
            error=error,
        )

    def claim_next_job(self, worker_id: str, lease_seconds: int = 1800) -> str | None:
        now = datetime.now(timezone.utc)
        lease_expires_at = now + timedelta(seconds=lease_seconds)
        with self._engine.begin() as conn:
            row = conn.execute(
                text(
                    """
                    SELECT job_id FROM extraction_jobs
                    WHERE status = 'queued'
                    ORDER BY updated_at ASC
                        FOR UPDATE SKIP LOCKED
                    LIMIT 1
                    """
                )
            ).fetchone()
            if row is None:
                return None
            job_id = row[0]
            conn.execute(
                text(
                    """
                    UPDATE extraction_jobs
                    SET status = 'processing',
                        progress = 10,
                        worker_id = :worker_id,
                        lease_expires_at = :lease_expires_at,
                        started_at = COALESCE(started_at, :now),
                        updated_at = :now
                    WHERE job_id = :job_id
                    """
                ),
                {
                    "worker_id": worker_id,
                    "lease_expires_at": lease_expires_at,
                    "now": now,
                    "job_id": job_id,
                },
            )
            return job_id

    def mark_processing(self, job_id: str, worker_id: str = "worker-local", lease_seconds: int = 1800) -> None:
        now = datetime.now(timezone.utc)
        lease_expires_at = now + timedelta(seconds=lease_seconds)
        with self._engine.begin() as conn:
            res = conn.execute(
                text(
                    """
                    UPDATE extraction_jobs
                    SET status = 'processing',
                        progress = 10,
                        worker_id = :worker_id,
                        lease_expires_at = :lease_expires_at,
                        started_at = COALESCE(started_at, :now),
                        updated_at = :now
                    WHERE job_id = :job_id AND status = 'queued'
                    """
                ),
                {
                    "worker_id": worker_id,
                    "lease_expires_at": lease_expires_at,
                    "now": now,
                    "job_id": job_id,
                },
            )
            if res.rowcount == 0:
                raise InvalidStateTransitionError(f"Cannot transition job {job_id} to processing")

    def mark_completed(self, job_id: str, extracted_count: int, event_id: str, result_sha256: str) -> None:
        now = datetime.now(timezone.utc)
        with self._engine.begin() as conn:
            res = conn.execute(
                text(
                    """
                    UPDATE extraction_jobs
                    SET status = 'completed',
                        progress = 100,
                        extracted_count = :extracted_count,
                        error_code = NULL,
                        error_message = NULL,
                        event_id = :event_id,
                        result_sha256 = :result_sha256,
                        lease_expires_at = NULL,
                        finished_at = :now,
                        updated_at = :now
                    WHERE job_id = :job_id AND status IN ('queued', 'processing')
                    """
                ),
                {
                    "extracted_count": extracted_count,
                    "event_id": event_id,
                    "result_sha256": result_sha256,
                    "now": now,
                    "job_id": job_id,
                },
            )
            if res.rowcount == 0:
                raise InvalidStateTransitionError(f"Cannot transition job {job_id} to completed")

    def mark_failed(self, job_id: str, code: str, message: str, event_id: str, result_sha256: str) -> None:
        now = datetime.now(timezone.utc)
        with self._engine.begin() as conn:
            res = conn.execute(
                text(
                    """
                    UPDATE extraction_jobs
                    SET status = 'failed',
                        progress = 100,
                        extracted_count = NULL,
                        error_code = :code,
                        error_message = :message,
                        event_id = :event_id,
                        result_sha256 = :result_sha256,
                        lease_expires_at = NULL,
                        finished_at = :now,
                        updated_at = :now
                    WHERE job_id = :job_id AND status IN ('queued', 'processing')
                    """
                ),
                {
                    "code": code,
                    "message": message[:500],
                    "event_id": event_id,
                    "result_sha256": result_sha256,
                    "now": now,
                    "job_id": job_id,
                },
            )
            if res.rowcount == 0:
                raise InvalidStateTransitionError(f"Cannot transition job {job_id} to failed")

    def increment_attempts(self, job_id: str) -> int:
        now = datetime.now(timezone.utc)
        with self._engine.begin() as conn:
            row = conn.execute(
                text(
                    """
                    UPDATE extraction_jobs
                    SET attempts = attempts + 1, updated_at = :now
                    WHERE job_id = :job_id
                    RETURNING attempts
                    """
                ),
                {"now": now, "job_id": job_id},
            ).fetchone()
            return int(row[0]) if row else 0

    def list_stale_processing_jobs(self, timeout_seconds: int) -> list[dict[str, Any]]:
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=timeout_seconds)
        with self._engine.connect() as conn:
            rows = conn.execute(
                text(
                    """
                    SELECT * FROM extraction_jobs
                    WHERE status = 'processing'
                      AND (
                        (lease_expires_at IS NOT NULL AND lease_expires_at <= :now)
                            OR (lease_expires_at IS NULL AND COALESCE(started_at, updated_at) <= :cutoff)
                        )
                    """
                ),
                {"now": datetime.now(timezone.utc), "cutoff": cutoff},
            ).mappings().fetchall()
        return [dict(r) for r in rows]

    def list_queued_jobs(self) -> list[dict[str, Any]]:
        with self._engine.connect() as conn:
            rows = conn.execute(
                text("SELECT * FROM extraction_jobs WHERE status = 'queued' ORDER BY updated_at ASC")
            ).mappings().fetchall()
        return [dict(r) for r in rows]


def create_job_store() -> ExtractionJobStore | PostgresExtractionJobStore:
    """Create the configured extraction job store (PostgreSQL in production, SQLite fallback for local/unit)."""
    if settings.DATABASE_URL:
        return PostgresExtractionJobStore(settings.DATABASE_URL)
    return ExtractionJobStore()
