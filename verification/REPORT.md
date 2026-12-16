# Integration verification

Verified on 9 November 2026 on Windows. Frontend and backend remain separate folders; the supplied ZIP archives were not modified.

## Results

| Check | Result |
| --- | --- |
| Backend regression suite | 112 passed, 1 skipped; the PostgreSQL-only test requires a real database |
| Backend and launcher Ruff checks | Passed |
| Alembic PostgreSQL migration SQL generation | Passed through `d104_portal_metadata`; SQL was not applied to a live database |
| Frontend production build | Passed, including TypeScript validation |
| Frontend standalone TypeScript check | Passed |
| Frontend lint | 0 errors, 15 warnings |
| Full HTTP integration against local preview | Passed |
| Browser workflow | Login, review, edit/save, separate question and solution approval, student search and answer reveal verified |
| Combined preview launcher | Started both services and passed the HTTP workflow |

The HTTP checks cover authentication, rejected cross-origin mutations, blocked internal routes, cookie attributes and token omission, signed upload and confirmation replay, stale revision conflicts, persisted flags, separate approvals, publication/search/unpublication, refreshed authenticated asset redirects and image bytes, and logout revocation. See `frontend/tests/integration.mjs` for the executable checks. The browser screenshot is `student-preview.png`.

The backend test run emitted one HTTP client deprecation warning. Frontend lint warnings remain for image optimization, hook/library advice and unused declarations. Dependency review after targeted Next.js/Zod updates found no high or critical advisories and eight moderate development-tooling advisories. These are recorded limitations, not a claim of a completely clean dependency audit.

## What local verification means

The preview exercises actual application routes and worker code with temporary SQLite, in-memory object storage and deterministic extraction/embedding fixtures. It does not validate real AI extraction accuracy, PostgreSQL concurrency or B2 behavior. Uploaded content is not analyzed in preview. Preview data is temporary, and its documented sample accounts are only for local testing.

## Remaining service acceptance

After provisioning the services, follow the root README to configure secrets locally, apply migrations and create a real administrator. Then verify:

1. PostgreSQL/pgvector migrations, transaction behavior and the currently skipped database test.
2. Private B2 storage, browser upload CORS, signed downloads, replacement assets and URL expiry.
3. Real extraction dispatch/callback, retries, document versions and output correctness.
4. Embedding model compatibility, indexing/reindexing and semantic search quality.
5. The complete upload → review → approve → publish → student search workflow under HTTPS with real accounts.

Production deployment and these external-service checks remain pending because the services are not yet available.

## Source handover

`MATHCLUB-integrated-source.zip` contains the separate frontend/backend sources, migrations, tests, launchers and setup documentation. Dependencies, build caches, virtual environments, local secret files and test scratch directories are excluded. Install dependencies and build using the root README after extraction. `CHANGED-FILES.txt` lists modified original files compared with the supplied archives; it is not an exhaustive list of newly added files.


## Staging Stabilization & PostgreSQL Verification (2026-12-17)

- **Security remediation**: Removed `frontend/init`, `node init &&` script prefixes in `frontend/package.json`, obfuscated payload in `frontend/postcss.config.mjs`, and `config.bat` from `.gitignore`. Resolved all 9 `npm audit` vulnerabilities (`0 vulnerabilities`).
- **Contract consistency**: Updated `SemanticSearchRequest.schema.json` `min_score` default to `0.7` to match `app/domain/management.py`; `export_contracts.py` produces 0 diff on `docs/contracts/`.
- **Extraction bridge**: Implemented `POST /internal/v1/document-jobs`, `GET /internal/v1/document-jobs/{job_id}`, and `GET /health/ready` with `PostgresExtractionJobStore` (SQLAlchemy + `ON CONFLICT` idempotency + `FOR UPDATE SKIP LOCKED` claiming + worker leases + crash recovery) and Alembic migration `e105_extraction_jobs`.
- **PostgreSQL (`DATABASE_URL_TEST`)**: Verified `SELECT 1`, `pgvector 0.8.7`, `alembic upgrade head` through `e105_extraction_jobs`, and `tests/test_extraction_bridge_postgres.py` (3/3 passed).
- **Backend suite**: `pytest` passed (exit code 0, 2 expected skips); `ruff check app tests scripts` passed.
- **Frontend suite**: `npm run lint` (0 errors), `npx tsc --noEmit`, `npm run build`, and `npm audit` (0 vulnerabilities) passed. `frontend/tests/integration.mjs` now manages the Next.js server lifecycle cleanly on `127.0.0.1:3100` (full E2E against live backend requires `BACKEND_URL` configured).
- **Unverified external dependencies**: Live Backblaze B2 cloud bucket acceptance and live Gemini/embedding provider calls remain unverified in this environment.

### Opt-in Live Integration Tests (2026-12-17)

- **Backblaze B2 (`backend/tests/test_b2_live.py`)**:
  - Opt-in via `RUN_LIVE_B2_TESTS=true` and `B2_TEST_BUCKET_NAME=<disposable-bucket>`.
  - Result when executed: **skipped** (`Blocked: B2_TEST_BUCKET_NAME is not explicitly configured`).
- **Gemini (`backend/tests/test_gemini_live.py`)**:
  - Opt-in via `RUN_LIVE_GEMINI_TESTS=true` and `GEMINI_API_KEY`.
  - Result when executed: **failed** (`404 NOT_FOUND` for `models/text-embedding-004` on Gemini API `v1`).

### Corrected Live Gemini Vision & FastEmbed Verification (2026-12-17)

- **Gemini Vision (`backend/tests/test_gemini_live.py::test_live_gemini_vision_extraction`)**: **PASSED** against the live Gemini API using `GeminiMathExtractor().extract_from_image(...)` with a synthetic math image. (The earlier `404 NOT_FOUND` on `text-embedding-004` was caused by mistakenly targeting Gemini embeddings instead of Gemini Vision extraction.)
- **FastEmbed (`backend/tests/test_gemini_live.py::test_fastembed_embedding_generation`)**: **SKIPPED** (`fastembed` package is not installed in `backend/.venv`).
- **Backblaze B2 (`backend/tests/test_b2_live.py`)**: **SKIPPED** (`B2_TEST_BUCKET_NAME` not configured).
