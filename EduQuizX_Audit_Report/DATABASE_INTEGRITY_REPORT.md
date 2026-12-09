# Phase 5 — Database & Data Integrity Report

**Evidence Sources:** [database.py](file:///Users/meet/Desktop/quiz_application/backend/app/database.py), [candidate.py](file:///Users/meet/Desktop/quiz_application/backend/app/models/candidate.py), [exam.py](file:///Users/meet/Desktop/quiz_application/backend/app/models/exam.py), [main.py](file:///Users/meet/Desktop/quiz_application/backend/app/main.py), [phase1_3_5_audit.json](file:///Users/meet/Desktop/quiz_application/EduQuizX_Audit_Report/data/phase1_3_5_audit.json), [phase4_load_results.json](file:///Users/meet/Desktop/quiz_application/EduQuizX_Audit_Report/data/phase4_load_results.json).

---

## 1. Schema Architecture, Migrations & Dialect Support

- **Models Inspected**: `Institution`, `Department`, `Course`, `Subject`, `Semester`, `Division`, `AcademicYear`, `Workspace`, `WorkspaceMember`, `User`, `Student`, `AcademicSession`, `Cohort`, `StudentCohortMembership`, `SubjectOffering`, `StudentSubjectEnrollment`, `AssessmentGroup`, `AssessmentGroupStudent`, `ExamTarget`, `ExamStudentOverride`, `StudentDirectory`, `DirectoryStudent`, `Document`, `DocumentChunk`, `Question`, `Exam`, `ExamCandidate`, `ExamCredential`, `ExamSubmission`, `ProctoringLog`, `AuditLog`, `Notification`.
- **Alembic Migration Chain**: All 5 migrations (`585de10d3e0e` $\rightarrow$ `602a8b9c1d2e` $\rightarrow$ `713b9c0d2e3f` $\rightarrow$ `824c0d1e3f4a` $\rightarrow$ `935d1e2f4a5b`) executed cleanly on fresh SQLite startup (`task-593` / `task-631`). `test_timezone_standardization.py` and `test_tab_switch_auto_submit.py` compile PostgreSQL DDL statically (`VERIFIED`), while **live PostgreSQL runtime execution is `NOT TESTED`** (neither `postgres` nor `psql` is installed on the audit host).
- **Production Guardrail**: `database.py:58-60` explicitly raises `RuntimeError` if SQLite is configured or remote PostgreSQL fails when `ENVIRONMENT="production"`.

---

## 2. Integrity & Concurrency Verification Results

| Integrity Check | Status | Observed Evidence |
| :--- | :---: | :--- |
| SQLite `PRAGMA foreign_keys=ON` | **VERIFIED** | `sqlite_foreign_keys_pragma: 1` (`phase1_3_5_audit.json`). |
| Foreign-key violation & transaction rollback | **VERIFIED** | Direct SQL `INSERT` referencing invalid `exam_id`/`credential_id` failed with FK error and rolled back cleanly (`foreign_key_insert_rejected_and_rolled_back: true`). |
| Unique constraint enforcement (`uq_exam_credential_candidate`, `uq_submission_candidate_attempt`, `uq_proctor_log_sub_client_event`) | **VERIFIED** | Zero duplicate `ExamSubmission` rows observed across `N = 1, 10, 25, 60, 100` load stages (`duplicate_submissions: 0` in `phase4_load_results.json`). |
| Simultaneous submission corruption guard | **VERIFIED** | Dual submit CAS locks + `db.refresh(sub)` preserved identical scores across concurrent callers (`test_security_audit.py`, `test_audit_repairs.py`, `phase1_3_5_audit.json`). |
| Cross-student answer/result isolation | **VERIFIED** | `GET /api/v1/reports/submission-detail/{sub1_id}` blocked for other students (`cross_student_submission_detail_blocked: true`). |
| Live-monitor `O(1)` SQL query efficiency | **VERIFIED** | Constant 7 SQL queries across cohorts up to $N=200$ (`research_extra_metrics.json`). |
| PostgreSQL live concurrency & pool behavior | **NOT TESTED** | Blocked by missing local PostgreSQL instance. |

---

## 3. Defects Identified in Database & Session Lifecycle

1. **WebSocket Long-Lived Session Pinning (`attempts.py:1765-1824`) — Critical Reliability Risk**:  
   `websocket_student_endpoint` opens `db = SessionLocal()` once and holds it across the entire `while True` receive loop. On PostgreSQL (`pool_size=10, max_overflow=20`, ceiling = 30), >30 concurrent connected WebSocket students will trigger `sqlalchemy.exc.TimeoutError: QueuePool limit of size 10 overflow 20 reached` even when idle. Short-lived `SessionLocal()` context managers per WebSocket DB event are required.
2. **Uncommitted Seed Record (`main.py:173-178`)**:  
   `seed_initial_data()` instantiates `membership = StudentCohortMembership(...)` without `db.add(membership)` or `db.commit()`, leaving the seeded default student unlinked from the seeded `CE-3-A` cohort.
3. **Uncommitted `quiz.db` Binary State**:  
   Root `quiz.db` (`3.35 MB`) and `test_unified.db` (`1.17 MB`) exist locally; automated audit isolation used exclusively `/tmp/*.db` so zero workspace databases were altered. No automated database backup/restore script exists in the repository (`NOT IMPLEMENTED`).
