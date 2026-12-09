# Phase 10 — Prioritized Improvement Roadmap

Items are ordered strictly by impact observed during execution (`P0` blockers first, followed by functional, scalability, and maintainability upgrades).

---

## Priority P0 — Critical Security & Reliability Blockers (Fix Before Demo/Deploy)

1. **Enforce RBAC & Institution Ownership on Institutional/Academic Routers (`SEC-03`, `SEC-04`, `SEC-05`, `SEC-02`)**:
   - Add `RoleChecker` (`teacher`, `inst_admin`, `super_admin`) and `institution_id` scoping to `institutions.py` (`create_department`, `delete_department`, `get_institutions`), `academic.py` (`get_cohort_students`, `get_subject_offerings`), and `assessment_groups.py` (`get_group_students`), plus `teacher_required` on `GET /api/v1/exams/`.
2. **Eliminate Persistent DB Session Pinning in Student WebSockets (`attempts.py:1765-1824`)**:
   - Do not hold `db = SessionLocal()` open across the WebSocket `while True` loop. Acquire and close a short-lived `SessionLocal()` inside a `with` block *only* when persisting an incoming event (via `run_in_threadpool` or async DB calls) so idle connected students hold **0** DB pool connections.
3. **Replace Invalid `GEMINI_API_KEY` & Remove Silent AI Degradation (`ai_service.py`, `rag_service.py`)**:
   - Provision a valid active Gemini key (`ACCESS_TOKEN_TYPE_UNSUPPORTED` 401 fix) and migrate from deprecated `google-generativeai` to `google-genai` (and update `gemini-1.5-flash` OCR model).
   - Disable silent `_mock_questions` fabrication when Gemini errors occur; never award `4.0/5.0` for blank (`""`) subjective answers in offline mode.
   - Require strict `workspace_id` matching in `rag_service.search_similarity` (remove `not v.get("workspace_id")` fallback) so legacy chunks cannot bleed across tenants.

---

## Priority P1 — High-Impact Functional & Security Hardening

4. **Revoke Access JWTs on Logout & Fix `global_exception_handler` CORS (`SEC-01`, `SEC-07`)**:
   - Include a `jti` on access tokens and validate against a Redis/DB revocation store in `get_current_user`.
   - Restrict `global_exception_handler` (`main.py:290-291`) to whitelisted `ALLOWED_ORIGINS` (never echo arbitrary `Origin` with `Allow-Credentials: true`).
5. **Preserve Question Studio Types & Metadata (`PUT /exams/{id}/questions`) & Analytics Precision**:
   - Fix `PUT /exams/{id}/questions` so `topic`, `difficulty`, per-question `negative_marks`, and `question_type: "multiple_correct"` are preserved rather than overwritten (`"General"`, `"mcq"`).
   - Add partial/set-based scoring for `multiple_correct`, clamp `topic_analytics` accuracy at `>= 0%` (or report raw net score % clearly), and add `median_score` to `get_exam_analytics`.
6. **Add Scanned PDF OCR Fallback**:
   - When `pypdf` extracts 0 characters on a `.pdf` page, render page images (`pypdfium2`/`pdf2image`) and run OCR—or explicitly reject scanned image PDFs with HTTP `400` rather than returning `200` with 0 chunks.
7. **Fix `X-Forwarded-For` Spoofing & Per-Account Lockouts (`SEC-06`)**:
   - Configure `ProxyHeadersMiddleware` with explicit trusted proxy CIDRs and add per-account exponential lockout tracking in Redis.

---

## Priority P2 — Scalability to 250+ Users & Deployment Alignment

8. **Horizontal Multi-Worker Architecture (`Procfile`, `render.yaml`, `config.py`)**:
   - Provision Redis (`REDIS_URL`) for cross-worker rate limiting (`RedisRateLimiter`), WebSocket pub/sub broadcast, and distributed locks; install `gunicorn` cleanly in Python 3.11+ production images.
   - Offload subjective AI grading from synchronous HTTP `/submit` into an asynchronous task queue (ARQ/Celery) to avoid 40-thread AnyIO starvation under live LLM latencies.
   - Align `render.yaml` frontend `startCommand` (`output: 'standalone'`) and fix `frontend/lib/api.ts:12` fallback URL (`eduquizx-frontend.onrender.com`), plus fix `seed_initial_data()` missing `db.add(membership)` (`main.py:173`).

---

## Priority P3 — Code Quality, Testing & UX Polish

9. **Refactor Monolithic Files & Configure ESLint**:
   - Configure ESLint cleanly in `frontend/`, remove `ignoreDuringBuilds: true` from `next.config.mjs`, and decompose `exams.py` (2,518 LOC), `teacher/page.tsx` (2,484 LOC), `attempts.py` (1,824 LOC), and `reports.py` (1,554 LOC).
10. **Upgrade Python Runtime & Add Frontend Component/Live-Postgres CI Tests**:
    - Standardize runtime on Python 3.11+ (eliminating 3.9.6 EOL warnings), whitelist `http://localhost:3000` in Google Cloud OAuth Console (clearing the GSI `403` error), add React Testing Library/Vitest frontend unit tests, and run live PostgreSQL (`docker`/`managed staging`) + live Gemini benchmark suites before academic publication.
