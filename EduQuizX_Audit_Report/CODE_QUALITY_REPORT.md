# Phase 7 & 8 — Code Quality, Testing & Deployment Reliability Report

**Evidence Sources:** [pytest_native_venv.log](file:///Users/meet/Desktop/quiz_application/EduQuizX_Audit_Report/logs/pytest_native_venv.log), [frontend_tsc.log](file:///Users/meet/Desktop/quiz_application/EduQuizX_Audit_Report/logs/frontend_tsc.log), [frontend_build.log](file:///Users/meet/Desktop/quiz_application/EduQuizX_Audit_Report/logs/frontend_build.log), [frontend_lint.log](file:///Users/meet/Desktop/quiz_application/EduQuizX_Audit_Report/logs/frontend_lint.log), [render.yaml](file:///Users/meet/Desktop/quiz_application/render.yaml), [Procfile](file:///Users/meet/Desktop/quiz_application/Procfile).

---

## 1. Automated Verification Summary

| Suite / Tool | Command & Environment | Observed Result |
| :--- | :--- | :--- |
| Backend Pytest (Native `venv`, Python `3.9.6`) | `GEMINI_API_KEY="" venv/bin/python -m pytest tests/test_*.py -v` | **141 passed, 0 failed, 5 warnings in 85.06s** (`tests/test_*.py`, 17 files). |
| Frontend TypeScript Check | `npx tsc --noEmit` | **Exit 0** (`0` type errors). |
| Frontend Next.js 15 Production Build | `npm run build` (`Next.js 15.5.22`) | **Exit 0**, **12/12 routes** compiled (`standalone` output). |
| Frontend ESLint | `npm run lint` (`next lint`) | **FAILED / UNCONFIGURED** — prompts interactively to initialize ESLint; `next.config.mjs` sets `eslint: { ignoreDuringBuilds: true }`. |
| Frontend Unit / Component Tests | `frontend/` inspection | **NOT APPLICABLE** — zero frontend unit/component test suites exist. |

---

## 2. Code Quality & Maintainability Audit

1. **Git State Separation (Critical Transparency Note)**:
   - Committed `HEAD` (`546ee23`) contained pre-existing concurrency, auth, frontend heartbeat storm, and IDOR issues documented prior to this validation.
   - Working tree currently holds uncommitted modifications (`git status -s`) across 6 backend routers, 3 services, 7 frontend components/pages, updated test suites, plus newly audited reports/scripts. All Phase 1–8 tests executed against this **current working tree state**.
2. **Oversized Monolithic Modules (`wc -l`)**:
   - `backend/app/api/exams.py`: **2,518 lines**
   - `frontend/app/dashboard/teacher/page.tsx`: **2,484 lines**
   - `backend/app/api/attempts.py`: **1,824 lines**
   - `backend/app/api/reports.py`: **1,554 lines**
   - `frontend/app/exam/[exam_code]/page.tsx`: **1,270 lines**
   - `frontend/app/dashboard/student/page.tsx`: **1,017 lines**  
   Splitting business logic out of giant route files and extracting React custom hooks/services is strongly advised for long-term maintainability.
3. **Runtime & Dependency Hygiene**:
   - Native `venv` uses Python **3.9.6** (EOL), triggering 5 deprecation/EOL warnings on startup (`google.api_core`, `google.auth`, `google.oauth2`, `urllib3` + LibreSSL `2.8.3`, `pypdf` ARC4).
   - `google-generativeai==0.4.1` is officially deprecated in favor of `google-genai`.
   - `backend/requirements.txt` uses loose `>=` ranges rather than pinned hashes, and `gunicorn` listed in `requirements.txt` is **NOT INSTALLED** inside native `venv`!

---

## 3. Deployment Configuration Discrepancies (Phase 8)

| Area | Local Dev Observation | Render / Cloud Config (`render.yaml`, `Procfile`) | Risk / Gap |
| :--- | :--- | :--- | :--- |
| Process Manager & Workers | `uvicorn ... --port 8000` (1 worker) | `render.yaml:7` runs `uvicorn app.main:app` (1 worker); `Procfile` runs `gunicorn -w 2` (incompatible with missing `gunicorn` in `venv` and `InMemoryRateLimiter`/local locks if scaled >1 worker). | Single worker hits CPU saturation at ~100 users; >1 worker breaks in-memory rate limits, refresh revocations, and local WS broadcast without `REDIS_URL`. |
| Database Engine | SQLite WAL (`quiz.db`) | `render.yaml` provisions managed PostgreSQL (`free` tier) and `database.py` enforces PostgreSQL in production. | Live PostgreSQL migrations/pooling `NOT TESTED` locally (`postgres`/`psql` unavailable). |
| Email Delivery | SMTP fails offline (`nodename nor servname`) or without creds | `RENDER_DEPLOYMENT.md` warns Render free tier blocks SMTP ports `25/465/587`; recommends `RESEND_API_KEY`. | `HAS_RESEND_API_KEY: False` in `.env` -> cloud deployments on Render free tier will fail credential emails unless `RESEND_API_KEY` is added. |
| Persistent Storage | Local `backend/uploads/` + `vector_store.json` | `render.yaml:10-13` mounts 10 GB disk at `/var/data/uploads` via `STORAGE_PATH`. | Local JSON vector store cannot scale horizontally across multiple compute instances. |
| Frontend Build/Start | `next.config.mjs` sets `output: 'standalone'` | `render.yaml:49` executes `npm run start -- -p $PORT` (Next.js warns `next start` does not support `output: 'standalone'`). | Production Render start command should run `node .next/standalone/server.js` (with `.next/static` and `public` copied) or remove `output: 'standalone'`. |
