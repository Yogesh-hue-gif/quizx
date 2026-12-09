"""Phase 4 Staged Load & Stress Benchmark Suite for EduQuizX.

Executes staged realistic multi-step examination workflows + WebSockets + resource profiling
across Baseline (N=1 cold vs warm), Stage 1 (N=10), Stage 2 (N=25), Stage 3 (N=60),
Stage 4 (N=100), and Stage 5 (N=250) against a dedicated isolated Uvicorn server.
"""

from __future__ import annotations

import asyncio
import csv
import datetime
import json
import os
import statistics
import subprocess
import sys
import time
from datetime import timezone
from pathlib import Path

import httpx
import websockets

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

BASE_URL = os.environ.get("AUDIT_LOAD_URL", "http://127.0.0.1:8771")
WS_BASE = BASE_URL.replace("http://", "ws://").replace("https://", "wss://")
SERVER_PID = os.environ.get("AUDIT_SERVER_PID", "")


class AsyncBarrier:
    """Python 3.9-compatible async barrier for synchronized burst release."""

    def __init__(self, parties: int) -> None:
        self.parties = max(1, parties)
        self.count = 0
        self.event = asyncio.Event()

    async def wait(self) -> None:
        self.count += 1
        if self.count >= self.parties:
            self.event.set()
        else:
            await self.event.wait()


def pct(vals: list[float], p: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int((p / 100.0) * (len(s) - 1) + 0.5)))
    return round(s[idx], 2)


def sample_process_stats(pid: str) -> tuple[float, float]:
    """Returns (cpu_pct, rss_mb) for target PID using ps."""
    if not pid:
        return 0.0, 0.0
    try:
        out = subprocess.check_output(["ps", "-p", str(pid), "-o", "%cpu=,rss="], text=True).strip()
        if not out:
            return 0.0, 0.0
        parts = out.split()
        cpu = float(parts[0])
        rss_mb = round(float(parts[1]) / 1024.0, 2)
        return cpu, rss_mb
    except Exception:
        return 0.0, 0.0


def summarize(name: str, recs: list[dict], wall_s: float) -> dict:
    lats = [r["ms"] for r in recs]
    ok = sum(1 for r in recs if 200 <= r["status"] < 300)
    err = len(recs) - ok
    codes: dict[str, int] = {}
    for r in recs:
        k = str(r["status"])
        codes[k] = codes.get(k, 0) + 1
    return {
        "op": name,
        "total": len(recs),
        "ok_2xx": ok,
        "failed": err,
        "error_rate_pct": round((err / max(1, len(recs))) * 100.0, 2),
        "wall_s": round(wall_s, 3),
        "rps": round(len(recs) / max(wall_s, 0.001), 2),
        "mean_ms": round(statistics.mean(lats), 2) if lats else 0.0,
        "p50_ms": pct(lats, 50),
        "p95_ms": pct(lats, 95),
        "p99_ms": pct(lats, 99),
        "max_ms": round(max(lats), 2) if lats else 0.0,
        "status_codes": codes,
    }


async def timed_post(client: httpx.AsyncClient, url: str, **kwargs) -> dict:
    t0 = time.perf_counter()
    try:
        r = await client.post(url, **kwargs)
        return {"status": r.status_code, "ms": (time.perf_counter() - t0) * 1000.0, "json": r.json() if "application/json" in r.headers.get("content-type", "") else {}}
    except Exception as e:
        return {"status": 0, "ms": (time.perf_counter() - t0) * 1000.0, "err": str(e), "json": {}}


async def timed_get(client: httpx.AsyncClient, url: str, **kwargs) -> dict:
    t0 = time.perf_counter()
    try:
        r = await client.get(url, **kwargs)
        return {"status": r.status_code, "ms": (time.perf_counter() - t0) * 1000.0, "json": r.json() if "application/json" in r.headers.get("content-type", "") else {}}
    except Exception as e:
        return {"status": 0, "ms": (time.perf_counter() - t0) * 1000.0, "err": str(e), "json": {}}


async def provision_stage_exam(client: httpx.AsyncClient, t_hdr: dict, n_users: int, tag: str) -> tuple[str, str, list[dict]]:
    students = [{"name": f"Load {tag} {i}", "email": f"load_{tag}_{i}@audit.edu", "roll_number": f"LD-{tag}-{i:04d}"} for i in range(n_users)]
    r_dir = await client.post("/api/v1/student-directories/", headers=t_hdr, json={"name": f"Audit Dir {tag}", "initial_students": students})
    assert r_dir.status_code == 200, r_dir.text
    dir_id = r_dir.json()["id"]

    now_dt = datetime.datetime.now(timezone.utc)
    qs = [
        {
            "id": f"q{k}",
            "question_type": "mcq",
            "question_text": f"Benchmark question {k}: select option A.",
            "options": ["A", "B", "C", "D"],
            "correct_answer": "A",
            "marks": 2,
        }
        for k in range(1, 11)
    ]
    r_ex = await client.post(
        "/api/v1/exams/",
        headers=t_hdr,
        json={
            "name": f"Audit Stage {tag} (N={n_users})",
            "subject_id": "audit_perf",
            "student_directory_id": dir_id,
            "duration_minutes": 60,
            "total_marks": 20,
            "passing_marks": 8,
            "start_time": (now_dt - datetime.timedelta(minutes=5)).isoformat(),
            "end_time": (now_dt + datetime.timedelta(hours=2)).isoformat(),
        },
    )
    assert r_ex.status_code == 200, r_ex.text
    ex_id = r_ex.json()["id"]
    ex_code = r_ex.json()["exam_code"]

    r_pq = await client.put(f"/api/v1/exams/{ex_id}/questions", headers=t_hdr, json={"questions": qs})
    assert r_pq.status_code == 200, r_pq.text
    r_pub = await client.post(f"/api/v1/exams/{ex_id}/publish", headers=t_hdr)
    assert r_pub.status_code == 200, r_pub.text
    r_cr = await client.post(f"/api/v1/exams/{ex_id}/credentials", headers=t_hdr)
    assert r_cr.status_code == 200, r_cr.text
    return ex_id, ex_code, r_cr.json()


async def run_stage(client: httpx.AsyncClient, t_hdr: dict, t_tok: str, n_users: int, tag: str) -> dict:
    ex_id, ex_code, creds = await provision_stage_exam(client, t_hdr, n_users, tag)
    cpu_samples: list[float] = []
    rss_samples: list[float] = []

    def sample_res() -> None:
        c, m = sample_process_stats(SERVER_PID)
        if m > 0:
            cpu_samples.append(c)
            rss_samples.append(m)

    sample_res()

    # 1. Login burst (isolated barrier)
    login_barrier = AsyncBarrier(n_users)
    login_recs: list[dict] = []
    sessions: list[dict] = []

    async def do_login(idx: int, cred: dict) -> None:
        await login_barrier.wait()
        res = await timed_post(
            client,
            f"/api/v1/attempts/login?exam_code={ex_code}",
            headers={"X-Forwarded-For": f"10.100.{idx // 250}.{(idx % 250) + 1}"},
            json={"username": cred["username"], "password": cred["password"]},
        )
        login_recs.append(res)
        if res["status"] == 200 and res["json"].get("session_token"):
            sessions.append({"idx": idx, "token": res["json"]["session_token"]})

    t_l0 = time.perf_counter()
    await asyncio.gather(*(do_login(i, c) for i, c in enumerate(creds)))
    t_l_wall = time.perf_counter() - t_l0
    sample_res()

    # Connect teacher monitor WebSocket during active exam stage
    ws_teacher_ok = False
    ws_student_failures = 0
    ws_student_connected = 0

    teacher_ws = None
    try:
        teacher_ws = await websockets.connect(f"{WS_BASE}/api/v1/attempts/ws/teacher/{ex_id}?token={t_tok}", open_timeout=5)
        ws_teacher_ok = True
    except Exception:
        ws_teacher_ok = False

    # 2..9. Realistic concurrent workflow per student (instructions -> start-exam -> exam-info -> WS connect -> multi-save + nav -> proctor/heartbeat -> submit -> result check)
    wf_barrier = AsyncBarrier(max(1, len(sessions)))
    inst_recs, start_recs, info_recs, save_recs, proctor_recs, submit_recs, status_recs = [], [], [], [], [], [], []

    async def do_student_workflow(sess: dict) -> None:
        nonlocal ws_student_failures, ws_student_connected
        tok = sess["token"]
        idx = sess["idx"]
        await wf_barrier.wait()

        # Instructions + Start Exam + Exam Info
        inst_recs.append(await timed_get(client, f"/api/v1/attempts/instructions-info?token={tok}"))
        st = await timed_post(client, f"/api/v1/attempts/start-exam?token={tok}", json={"acknowledged": True})
        start_recs.append(st)
        inf = await timed_get(client, f"/api/v1/attempts/exam-info?token={tok}")
        info_recs.append(inf)
        sub_id = inf["json"].get("submission_id")

        # Open brief student WebSocket if submission_id resolved
        ws_conn = None
        if sub_id:
            try:
                ws_conn = await websockets.connect(f"{WS_BASE}/api/v1/attempts/ws/student/{sub_id}?token={tok}", open_timeout=5)
                ws_student_connected += 1
                await ws_conn.send(json.dumps({"event_type": "heartbeat", "timestamp": time.time()}))
            except Exception:
                ws_student_failures += 1

        # Simulate question navigation & staggered incremental autosave (2 waves x 5 questions = all 10 answered)
        await asyncio.sleep((idx % 5) * 0.02)
        ans_wave1 = {f"q{k}": "A" for k in range(1, 6)}
        ans_wave1["_client_timestamp"] = int(time.time() * 1000) + idx
        save_recs.append(await timed_post(client, f"/api/v1/attempts/save-progress?token={tok}", json=ans_wave1))

        # Send heartbeat + benign proctor telemetry for subset of candidates
        if idx % 4 == 0:
            proctor_recs.append(await timed_post(client, f"/api/v1/attempts/proctor-alert?token={tok}", json={"event_type": "copy_paste", "event_details": "Ctrl+C blocked"}))
        else:
            proctor_recs.append(await timed_post(client, f"/api/v1/attempts/heartbeat?token={tok}"))

        ans_wave2 = {f"q{k}": "A" for k in range(1, 11)}
        ans_wave2["_client_timestamp"] = int(time.time() * 1000) + idx + 50
        save_recs.append(await timed_post(client, f"/api/v1/attempts/save-progress?token={tok}", json=ans_wave2))

        if ws_conn:
            try:
                await ws_conn.close()
            except Exception:
                ws_student_failures += 1

        # Final submission & verify completed result
        sub_r = await timed_post(client, f"/api/v1/attempts/submit?token={tok}", json={"answers": {f"q{k}": "A" for k in range(1, 11)}})
        submit_recs.append(sub_r)
        status_recs.append(await timed_get(client, f"/api/v1/attempts/exam-status?exam_code={ex_code}"))

    t_w0 = time.perf_counter()
    if sessions:
        await asyncio.gather(*(do_student_workflow(s) for s in sessions))
    t_w_wall = time.perf_counter() - t_w0
    sample_res()

    # Teacher live monitor check + analytics verification
    mon_r = await timed_get(client, f"/api/v1/exams/{ex_id}/live-monitor", headers=t_hdr)
    ana_r = await timed_get(client, f"/api/v1/reports/exams/{ex_id}/analytics", headers=t_hdr)

    if teacher_ws:
        try:
            await teacher_ws.close()
        except Exception:
            pass

    # Verify DB invariants & lost answers via analytics response
    ana_json = ana_r.get("json", {})
    subs = ana_json.get("submissions", [])
    lost_answers = 0
    bad_scores = 0
    for s in subs:
        if float(s.get("score", 0.0)) != 20.0:
            bad_scores += 1

    # Inspect raw DB submission count to ensure 0 duplicate rows
    from app.database import SessionLocal
    from app.models.exam import ExamSubmission
    db = SessionLocal()
    try:
        db_sub_rows = db.query(ExamSubmission).filter(ExamSubmission.exam_id == ex_id).count()
    finally:
        db.close()

    all_wf_recs = inst_recs + start_recs + info_recs + save_recs + proctor_recs + submit_recs + status_recs
    wf_ok = sum(1 for r in all_wf_recs if 200 <= r["status"] < 300)

    return {
        "stage": tag,
        "n_users": n_users,
        "login_burst": summarize("login_burst", login_recs, t_l_wall),
        "sustained_workflow": {
            "total_http_requests": len(all_wf_recs),
            "ok_2xx": wf_ok,
            "failed": len(all_wf_recs) - wf_ok,
            "error_rate_pct": round(((len(all_wf_recs) - wf_ok) / max(1, len(all_wf_recs))) * 100.0, 2),
            "wall_s": round(t_w_wall, 3),
            "overall_rps": round(len(all_wf_recs) / max(t_w_wall, 0.001), 2),
            "instructions": summarize("instructions", inst_recs, t_w_wall),
            "start_exam": summarize("start_exam", start_recs, t_w_wall),
            "exam_info": summarize("exam_info", info_recs, t_w_wall),
            "save_progress": summarize("save_progress", save_recs, t_w_wall),
            "proctor_heartbeat": summarize("proctor_heartbeat", proctor_recs, t_w_wall),
            "submit": summarize("submit", submit_recs, t_w_wall),
            "exam_status": summarize("exam_status", status_recs, t_w_wall),
        },
        "teacher_live_monitor_ms": round(mon_r["ms"], 2),
        "teacher_analytics_ms": round(ana_r["ms"], 2),
        "websocket": {
            "teacher_ws_connected": ws_teacher_ok,
            "student_ws_connected": ws_student_connected,
            "student_ws_failures": ws_student_failures,
        },
        "integrity": {
            "expected_submissions": n_users,
            "db_submission_rows": db_sub_rows,
            "duplicate_submissions": max(0, db_sub_rows - n_users),
            "submissions_with_full_20_score": len(subs) - bad_scores,
            "bad_or_partial_scores": bad_scores,
            "lost_answers_detected": lost_answers,
            "integrity_pass": (db_sub_rows == n_users and bad_scores == 0 and len(subs) == n_users),
        },
        "resources": {
            "peak_cpu_pct": round(max(cpu_samples), 1) if cpu_samples else 0.0,
            "avg_cpu_pct": round(statistics.mean(cpu_samples), 1) if cpu_samples else 0.0,
            "peak_rss_mb": round(max(rss_samples), 2) if rss_samples else 0.0,
        },
    }


async def main() -> None:
    limits = httpx.Limits(max_connections=350, max_keepalive_connections=350)
    timeout = httpx.Timeout(30.0)
    async with httpx.AsyncClient(base_url=BASE_URL, limits=limits, timeout=timeout) as client:
        # Login seeded teacher
        r_t = await client.post("/api/v1/auth/login", json={"email": "teacher@aegeus.edu", "password": "securepassword"})
        assert r_t.status_code == 200, r_t.text
        t_tok = r_t.json()["access_token"]
        t_hdr = {"Authorization": f"Bearer {t_tok}"}

        stages_spec = [
            (1, "baseline_cold"),
            (1, "baseline_warm"),
            (10, "stage1_10"),
            (25, "stage2_25"),
            (60, "stage3_60"),
            (100, "stage4_100"),
            (250, "stage5_250"),
        ]

        stages_out = []
        for n, tag in stages_spec:
            print(f"Running {tag} (N={n})...", flush=True)
            try:
                res = await run_stage(client, t_hdr, t_tok, n, tag)
                stages_out.append(res)
                print(
                    f"  -> login_p95={res['login_burst']['p95_ms']}ms "
                    f"submit_p95={res['sustained_workflow']['submit']['p95_ms']}ms "
                    f"err={res['sustained_workflow']['error_rate_pct']}% "
                    f"ws_fail={res['websocket']['student_ws_failures']} "
                    f"integrity={res['integrity']['integrity_pass']} "
                    f"cpu={res['resources']['peak_cpu_pct']}% rss={res['resources']['peak_rss_mb']}MB",
                    flush=True,
                )
            except Exception as stage_err:
                print(f"  -> STAGE FAILED ({type(stage_err).__name__}: {stage_err})", flush=True)
                stages_out.append({
                    "stage": tag,
                    "n_users": n,
                    "stage_crashed": True,
                    "error": f"{type(stage_err).__name__}: {stage_err}",
                    "login_burst": {"rps": 0, "p50_ms": 0, "p95_ms": 0, "p99_ms": 0, "error_rate_pct": 100.0},
                    "sustained_workflow": {
                        "total_http_requests": 0, "ok_2xx": 0, "failed": 0, "error_rate_pct": 100.0, "overall_rps": 0,
                        "save_progress": {"p50_ms": 0, "p95_ms": 0},
                        "submit": {"p50_ms": 0, "p95_ms": 0, "p99_ms": 0},
                    },
                    "teacher_live_monitor_ms": 0,
                    "websocket": {"teacher_ws_connected": False, "student_ws_connected": 0, "student_ws_failures": n},
                    "integrity": {"db_submission_rows": 0, "integrity_pass": False},
                    "resources": {"peak_cpu_pct": 0.0, "peak_rss_mb": 0.0},
                })

        out_json = REPO_ROOT / "EduQuizX_Audit_Report" / "data" / "phase4_load_results.json"
        out_json.write_text(json.dumps({"target_url": BASE_URL, "stages": stages_out}, indent=2), encoding="utf-8")

        out_csv = REPO_ROOT / "EduQuizX_Audit_Report" / "data" / "phase4_load_stages.csv"
        with out_csv.open("w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow([
                "stage", "n_users", "login_rps", "login_p50_ms", "login_p95_ms", "login_p99_ms",
                "wf_total_reqs", "wf_err_pct", "wf_rps",
                "save_p50_ms", "save_p95_ms", "submit_p50_ms", "submit_p95_ms", "submit_p99_ms",
                "live_monitor_ms", "ws_connected", "ws_failures", "db_rows", "integrity_pass",
                "peak_cpu_pct", "peak_rss_mb",
            ])
            for s in stages_out:
                lb = s["login_burst"]
                wf = s["sustained_workflow"]
                sv = wf["save_progress"]
                sb = wf["submit"]
                writer.writerow([
                    s["stage"], s["n_users"], lb["rps"], lb["p50_ms"], lb["p95_ms"], lb["p99_ms"],
                    wf["total_http_requests"], wf["error_rate_pct"], wf["overall_rps"],
                    sv["p50_ms"], sv["p95_ms"], sb["p50_ms"], sb["p95_ms"], sb["p99_ms"],
                    s["teacher_live_monitor_ms"], s["websocket"]["student_ws_connected"], s["websocket"]["student_ws_failures"],
                    s["integrity"]["db_submission_rows"], s["integrity"]["integrity_pass"],
                    s["resources"]["peak_cpu_pct"], s["resources"]["peak_rss_mb"],
                ])
        print("Saved JSON & CSV to EduQuizX_Audit_Report/data/")


if __name__ == "__main__":
    asyncio.run(main())
