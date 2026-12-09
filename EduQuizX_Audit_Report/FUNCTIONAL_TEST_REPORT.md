# Phase 1 — Functional Test Report

**Evidence Sources:** [phase1_3_5_audit.json](file:///Users/meet/Desktop/quiz_application/EduQuizX_Audit_Report/data/phase1_3_5_audit.json), [phase6_frontend_qa.json](file:///Users/meet/Desktop/quiz_application/EduQuizX_Audit_Report/data/phase6_frontend_qa.json), [pytest_native_venv.log](file:///Users/meet/Desktop/quiz_application/EduQuizX_Audit_Report/logs/pytest_native_venv.log).

---

## Classification Legend
- **VERIFIED**: Executed end-to-end and passed against running code.
- **PARTIALLY VERIFIED**: Primary happy path works, but specific edge cases or sub-features failed or could not be executed.
- **FAILED**: Executed and observed broken/incorrect behavior.
- **NOT TESTED**: No execution evidence due to environment/credential blockers.
- **NOT APPLICABLE**: Capability does not exist in the codebase.

---

## 1A. Authentication & Authorization

| Capability | Status | Observed Evidence |
| :--- | :---: | :--- |
| Teacher & student login + JWT issuance | **VERIFIED** | `POST /api/v1/auth/login` returns `200`, `access_token`, `refresh_token`, and workspace metadata. |
| Registration role escalation prevention | **VERIFIED** | Registering with `role="super_admin"` safely demoted user to `teacher` (`phase1_3_5_audit.json`). |
| Invalid credential rejection | **VERIFIED** | Wrong password returns HTTP `400` (`"Incorrect email, username, or password"`). |
| Expired JWT rejection | **VERIFIED** | Backdated JWT rejected with HTTP `401` on `/api/v1/auth/me`. |
| Refresh token rotation & replay defense | **VERIFIED** | `POST /api/v1/auth/refresh` rotated refresh token; replaying the old refresh token returned `401`. |
| Logout session invalidation | **FAILED** | Access token remained accepted (`HTTP 200` on `/api/v1/auth/me`) after `POST /api/v1/auth/logout`. |
| Teacher vs. Student RBAC across all routers | **FAILED** | Blocked on `/exams/` (`403` for `POST`), but `GET /api/v1/exams/` returned `200 []` to a student, and students accessed `/institutions/departments` (`DELETE -> 200`), `/academic/cohorts/{id}/students` (`200`), and `/assessment-groups/{id}/students` (`200`). |
| Google OAuth live token sign-in | **NOT TESTED** | Localhost `http://localhost:3000` rejected by Google GSI origin policy (`HTTP 403` from `accounts.google.com/gsi/button`). |

---

## 1B. Document Management

| Capability | Status | Observed Evidence |
| :--- | :---: | :--- |
| Valid `.txt`, `.docx`, `.pptx` uploads & table/slide extraction | **VERIFIED** | `POST /api/v1/kb/upload` returned `200` cleanly on all three formats (`docx`, `pptx`, `txt` with math symbols). |
| Empty (`0 B`), corrupted/spoofed magic bytes (`MZ...pdf`), unsupported (`.exe`, `.doc`), >15 MB rejection | **VERIFIED** | All rejected deterministically with HTTP `400` (`storage_service.py`). |
| Duplicate filename/upload handling | **VERIFIED** | Duplicate upload inside same workspace/subject rejected with HTTP `400`. |
| Scanned / image-only PDF OCR | **FAILED** | Scanned empty-text `.pdf` returned HTTP `200` (`scanned.pdf`), extracting **0 chunks** (`pypdf` has no PDF OCR fallback; OCR only runs on `.png`/`.jpg`/`.jpeg`/`.webp` via deprecated `gemini-1.5-flash`). |

---

## 1C. Question Studio

| Capability | Status | Observed Evidence |
| :--- | :---: | :--- |
| Manual creation, editing, deletion, saving & publishing | **VERIFIED** | `POST /exams/`, `PUT /exams/{id}/questions`, `POST /exams/{id}/publish` returned HTTP `200`. |
| Math notation preservation (`$\int_0^1 2x\,dx$`) | **VERIFIED** | Stored verbatim in DB and rendered cleanly via KaTeX `.katex` in Chromium (`katex_elements_rendered: 1`). |
| Single-question AI reroll preserving unchanged items | **VERIFIED** | Comparing `BEFORE_REROLL` vs `AFTER_REROLL` confirmed `q0`, `q2`, and `q3` retained identical IDs, text, options, and marks while only index `1` changed. |
| Question type (`multiple_correct`), per-question `topic`, `difficulty`, and per-question `negative_marks` persistence | **FAILED** | `PUT /api/v1/exams/{id}/questions` stripped `difficulty` and per-question `negative_marks`, reset `topic` to `"General"`, and coerced `"multiple_correct"` -> `"mcq"`. |

---

## 1D & 1E. Examination Workflow & Live Proctoring

| Capability | Status | Observed Evidence |
| :--- | :---: | :--- |
| Instructions gate -> Start Exam -> Exam HUD | **VERIFIED** | Verified in Chromium (`audit_phase6_frontend.py`) & `test_pre_exam_instructions.py` (`21/21` passed). |
| Timer tick & page-reload answer recovery | **VERIFIED** | Chromium verified timer mutated over `2.5 s`, reload retained active exam URL (`reload_recovered_session: true`), and `exam-info` restored autosaved answers (`autosave_reloaded_after_refresh: true`). |
| Duplicate submission & concurrent submit protection | **VERIFIED** | Re-submitting returned identical score (`duplicate_submit_idempotent: true`); `dual_submit_cas_race` (`40/40` 200 OK, 25 rows). |
| 2-strike tab-switch auto-submission (`Browser -> FastAPI -> DB`) | **VERIFIED** | Chromium visibility dispatch triggered Strike #1 warning banner and Strike #2 immediate `AUTO_SUBMITTED` lock (`strike1_warning_visible: true`, `strike2_auto_submit_ui_locked: true`). |
| Live Teacher WebSocket alert delivery | **PARTIALLY VERIFIED** | Backend WS relay verified end-to-end (`2.65 ms` round-trip in `research_extra_metrics.json`, 60–100 concurrent WSs in Phase 4); Chromium UI modal selector missed the Assessments tab click in automated Phase 6 run (`teacher_dashboard_saw_candidate: false`). |

---

## 1F. Evaluation & 1G. Analytics / Reports

| Capability | Status | Observed Evidence |
| :--- | :---: | :--- |
| Objective MCQ positive & exam-level negative marking (`-0.5 * marks`) | **VERIFIED** | `q_mcq_pos` (`+2.5`), `q_mcq_neg` (`-0.5 * 4.0 = -2.0`), total clamped safely at `>= 0.0` (`0.0`). |
| Partial / multiple-correct scoring | **FAILED** | Exact string match only (`attempts.py:735`); partial `["2"]` against `["2", "3"]` penalized `-2.0` instead of partial credit. |
| Subjective AI evaluation (offline mock vs API error) | **FAILED / PARTIALLY VERIFIED** | API errors cleanly set `PENDING_MANUAL_REVIEW` (`score: null`), **but** offline mode (`GEMINI_API_KEY=""`) blindly awards `4.0/5.0` even for empty `""` answers (`ai_service.py:268-269`). Live Gemini grading `NOT TESTED` (key returned HTTP `401`). |
| Analytics summary (`average`, `highest`, `lowest`, `pass_rate`, `distribution`, `CSV`) | **VERIFIED** | Matches underlying SQL records (`phase1_3_5_audit.json`), **except** `median_score` is **NOT IMPLEMENTED** (`analytics_has_median: false`) and `topic_analytics` emits negative accuracy (`-25.0%`) when negative marking outweighs earned marks. |
