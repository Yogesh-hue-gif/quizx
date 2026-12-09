# Phase 4 — Performance & Concurrent Load Testing Report

**Target Server:** Single-worker Uvicorn (`uvicorn app.main:app --host 127.0.0.1 --port 8771`) backed by isolated SQLite WAL (`/tmp/audit_load.db`, `GEMINI_API_KEY=""`, `SMTP_PASSWORD=""`).  
**Evidence Sources:** [phase4_load_results.json](file:///Users/meet/Desktop/quiz_application/EduQuizX_Audit_Report/data/phase4_load_results.json), [phase4_load_stages.csv](file:///Users/meet/Desktop/quiz_application/EduQuizX_Audit_Report/data/phase4_load_stages.csv), [phase4_load.log](file:///Users/meet/Desktop/quiz_application/EduQuizX_Audit_Report/logs/phase4_load.log).

---

## 1. Test Protocol & Realism Design

Each stage (`N = 1 cold`, `1 warm`, `10`, `25`, `60`, `100`, `250`) executed two isolated phases:
1. **Login Burst**: `AsyncBarrier`-synchronized simultaneous `POST /api/v1/attempts/login` with unique per-student `X-Forwarded-For` headers (modeling multi-location logins; shared NAT rate-limit exposure noted in `SECURITY_AUDIT.md`).
2. **Sustained Realistic Multi-Step Exam Workflow** (8 HTTP calls + live WebSockets per student):  
   `instructions-info` $\rightarrow$ `start-exam (acknowledged=true)` $\rightarrow$ `exam-info` $\rightarrow$ `WS /ws/student/{id}` connect + send heartbeat $\rightarrow$ `save-progress` wave 1 (5 questions) $\rightarrow$ `proctor-alert` / `heartbeat` $\rightarrow$ `save-progress` wave 2 (all 10 questions) $\rightarrow$ `WS close` $\rightarrow$ `submit` $\rightarrow$ `exam-status`, monitored concurrently by an open Teacher `WS /ws/teacher/{exam_id}` and followed by `/live-monitor` and `/analytics` polls.

---

## 2. Staged Summary Table

| Stage | Users ($N$) | Login Burst RPS | Login p95 (ms) | Workflow Reqs | Workflow Err (%) | Workflow RPS | Autosave p95 (ms) | Submit p95 (ms) | Monitor (ms) | WS Connected / Fail | DB Integrity | Peak CPU (%) / RSS (MB) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `baseline_cold` | 1 | 112.75 | 8.74 | 8 | **0.0%** | 294.02 | 3.30 | 5.13 | 5.66 | 1 / 0 | **PASS** (1/1) | 57.6% / 196.38 |
| `baseline_warm` | 1 | 198.34 | 4.88 | 8 | **0.0%** | 335.05 | 2.93 | 4.45 | 4.32 | 1 / 0 | **PASS** (1/1) | 30.2% / 197.27 |
| `stage1_10` | 10 | 236.58 | 41.55 | 80 | **0.0%** | 414.56 | 12.40 | 16.94 | 4.97 | 10 / 0 | **PASS** (10/10) | 66.6% / 203.45 |
| `stage2_25` | 25 | 237.19 | 100.20 | 200 | **0.0%** | 304.59 | 172.55 | 144.89 | 7.13 | 25 / 0 | **PASS** (25/25) | 63.8% / 212.09 |
| `stage3_60` | **60** | **209.75** | **271.86** | **480** | **0.0%** | **111.36** | **1592.38** | **799.81** | **12.93** | **60 / 0** | **PASS (60/60)** | **97.1% / 224.92** |
| `stage4_100` | 100 | 251.72 | 367.24 | 800 | **0.12%**\* | 88.96 | 2189.90 | 1615.16 | 17.39 | 100 / 0 | **PASS** (100/100) | 106.9% / 237.00 |
| `stage5_250` | **250** | 128.68 | 1754.39 | 2000 | **95.85%** | 8.18 | 30055.65 | 30048.43 | 30005.97 | 7 / **4** | **FAIL** (0/250 graded) | 61.2% / 254.58 |

*\*In `stage4_100`, 799/800 HTTP calls succeeded; `1` `start_exam` request timed out at `4.60 s` (`status: 0`), while `100/100` submissions finalized cleanly with `0` lost answers and `0` duplicates.*

---

## 3. Performance Visualizations

![Phase 4 Staged Latency & Error Curve](charts/phase4_latency_scaling.png)

![Phase 4 Throughput & Memory Footprint](charts/phase4_throughput_resources.png)

---

## 4. Breaking Point & Root-Cause Analysis

1. **Identified Breaking Point**: Between **100 and 250 simultaneous workflow + WebSocket users** on 1 Uvicorn worker + SQLite WAL.
   - Note that isolated HTTP-only burst benchmarks without 250 persistent open WebSockets (`test_250_student_simulation` in-process, `N=200` HTTP-only in `research_load_test_results.json`) succeeded earlier, whereas adding **real concurrent WebSocket connections** exposed a critical architectural bottleneck at `N=250` (and earlier `N=100` timeout tail).
2. **Primary Bottlenecks Verified in Source**:
   - **WebSocket Long-Lived DB Session Leak (`attempts.py:1765-1824`)**: `websocket_student_endpoint` opens `db = SessionLocal()` before entering `while True: await websocket.receive_text()` and keeps that SQLAlchemy session pinned for the **entire exam duration**, while executing synchronous `db.commit()` directly inside the async event loop. Under PostgreSQL (`pool_size=10, max_overflow=20`), **>30 simultaneous WebSocket students will exhaust the entire DB pool**; under SQLite WAL at `N=250`, 250 concurrent WS + HTTP write transactions stalled the single event loop past the `30 s` HTTP timeout (`submit p95 = 30,048.43 ms`).
   - **Single-Worker Uvicorn Event Loop Saturation (`render.yaml:7`)**: CPU hit `97.1%` at `N=60` and `106.9%` at `N=100` (`stage4_100`).
   - **SQLite Single-Writer Lock**: `BEGIN IMMEDIATE` write serialization on concurrent `start-exam` + `save-progress` + `submit` bursts creates superlinear latency growth above `N=60`.
3. **Post-Load Recovery Verification**: Immediately after `stage5_250` concluded, probing `GET http://127.0.0.1:8771/health` returned `200 {"status":"healthy","database":"ok",...}` with server CPU settling back to `0.1%` (`RSS = 240.1 MB`). The process did not crash or leak unboundedly after load drained.
4. **Test Limitations**: Live Gemini API latency (`1.5–3.5 s`) was mocked offline (`GEMINI_API_KEY=""`), and live PostgreSQL (`psycopg` pool behavior under `N=60..250`) was `NOT TESTED` due to missing `postgres`/`psql` locally.
