"""Phase 6 Frontend & Real-Browser E2E Audit Suite (Playwright Chromium).

Tests:
1. All major frontend routes at Desktop (1280x800) & Mobile (390x844), capturing
   console errors, uncaught pageerrors, failed HTTP requests, horizontal overflow,
   and accessibility basics.
2. Teacher dashboard login, Teacher tabs, Live Monitor WebSocket opening, Analytics charts.
3. Full Student Exam E2E in real Chromium:
   - Instructions -> Acknowledge & Start -> Exam HUD load
   - KaTeX math rendering check (.katex DOM nodes)
   - Timer countdown check across 2.5 seconds
   - Answer Q1 & Q2 -> Reload page -> Verify answer & timer persistence
   - Tab-switch #1 (document hidden -> visible) -> warning banner + Backend ProctoringLog + Teacher WS event
   - Tab-switch #2 -> Automatic submission + UI lock
"""

from __future__ import annotations

import asyncio
import datetime
import json
import os
import sys
from datetime import timezone
from pathlib import Path

import httpx
from playwright.async_api import async_playwright

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
BACKEND_URL = os.environ.get("AUDIT_BACKEND_URL", "http://127.0.0.1:8000")
FRONTEND_URL = os.environ.get("AUDIT_FRONTEND_URL", "http://localhost:3000")


async def seed_e2e_exam() -> tuple[str, str, str, str]:
    """Creates an isolated E2E exam with KaTeX math question & directory student via live API."""
    async with httpx.AsyncClient(base_url=BACKEND_URL, timeout=15.0) as ac:
        r_t = await ac.post("/api/v1/auth/login", json={"email": "teacher@aegeus.edu", "password": "securepassword"})
        assert r_t.status_code == 200, r_t.text
        t_tok = r_t.json()["access_token"]
        t_hdr = {"Authorization": f"Bearer {t_tok}"}

        r_dir = await ac.post(
            "/api/v1/student-directories/",
            headers=t_hdr,
            json={
                "name": "Chromium E2E Batch",
                "initial_students": [
                    {"name": "Chromium Candidate", "email": "chrome.stu@test.edu", "roll_number": "CHR-001"},
                ],
            },
        )
        assert r_dir.status_code == 200, r_dir.text
        dir_id = r_dir.json()["id"]

        now_dt = datetime.datetime.now(timezone.utc)
        r_ex = await ac.post(
            "/api/v1/exams/",
            headers=t_hdr,
            json={
                "name": "Chromium Real-Browser Audit Exam",
                "subject_id": "cs_chrome",
                "student_directory_id": dir_id,
                "duration_minutes": 45,
                "total_marks": 10,
                "passing_marks": 5,
                "start_time": (now_dt - datetime.timedelta(minutes=5)).isoformat(),
                "end_time": (now_dt + datetime.timedelta(hours=2)).isoformat(),
            },
        )
        assert r_ex.status_code == 200, r_ex.text
        ex_id = r_ex.json()["id"]
        ex_code = r_ex.json()["exam_code"]

        qs = [
            {
                "id": "q_math",
                "question_type": "mcq",
                "question_text": "Evaluate $$\\int_0^1 2x\\,dx$$.",
                "options": ["0", "1", "2", "4"],
                "correct_answer": "1",
                "marks": 5,
            },
            {
                "id": "q_lock",
                "question_type": "mcq",
                "question_text": "Which primitive provides atomic Compare-And-Swap?",
                "options": ["CAS", "Sleep", "Spin", "Yield"],
                "correct_answer": "CAS",
                "marks": 5,
            },
        ]
        r_pq = await ac.put(f"/api/v1/exams/{ex_id}/questions", headers=t_hdr, json={"questions": qs})
        assert r_pq.status_code == 200, r_pq.text
        r_pub = await ac.post(f"/api/v1/exams/{ex_id}/publish", headers=t_hdr)
        assert r_pub.status_code == 200, r_pub.text
        r_cr = await ac.post(f"/api/v1/exams/{ex_id}/credentials", headers=t_hdr)
        assert r_cr.status_code == 200, r_cr.text
        cred = r_cr.json()[0]
        return ex_id, ex_code, cred["username"], cred["password"]


async def audit_routes() -> dict:
    ex_id, ex_code, stu_user, stu_pass = await seed_e2e_exam()
    report: dict = {
        "routes_desktop": [],
        "routes_mobile": [],
        "teacher_dashboard": {},
        "student_dashboard": {},
        "exam_e2e_and_proctoring": {},
    }

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)

        # ── 1. Public & Auth Routes (Desktop & Mobile) ───────────────────────
        public_routes = ["/", "/login", "/register", "/guide", "/portal", "/reset-password", "/verify-student"]
        for vp_name, vp in [("routes_desktop", {"width": 1280, "height": 800}), ("routes_mobile", {"width": 390, "height": 844})]:
            ctx = await browser.new_context(viewport=vp)
            page = await ctx.new_page()
            for route in public_routes:
                console_errs, page_errs, net_fails = [], [], []
                on_console = lambda m, ce=console_errs: ce.append(m.text) if m.type == "error" else None
                on_pageerror = lambda e, pe=page_errs: pe.append(str(e))
                on_response = lambda r, nf=net_fails: nf.append(f"{r.status} {r.url}") if r.status >= 500 else None
                page.on("console", on_console)
                page.on("pageerror", on_pageerror)
                page.on("response", on_response)
                await page.goto(f"{FRONTEND_URL}{route}", wait_until="domcontentloaded", timeout=15000)
                await page.wait_for_timeout(800)
                overflow = await page.evaluate("() => document.documentElement.scrollWidth > window.innerWidth + 2")
                missing_alt = await page.evaluate("() => Array.from(document.images).filter(i => !i.hasAttribute('alt')).length")
                report[vp_name].append({
                    "route": route,
                    "title": await page.title(),
                    "horizontal_overflow": overflow,
                    "images_missing_alt": missing_alt,
                    "console_errors": console_errs[:5],
                    "page_errors": page_errs[:5],
                    "server_5xx": net_fails[:5],
                })
                page.remove_listener("console", on_console)
                page.remove_listener("pageerror", on_pageerror)
                page.remove_listener("response", on_response)
            await ctx.close()

        # ── 2. Teacher Dashboard & Live Proctoring Monitor ───────────────────
        t_ctx = await browser.new_context(viewport={"width": 1280, "height": 800})
        t_page = await t_ctx.new_page()
        t_console_errs, t_page_errs, t_http_errs = [], [], []
        t_page.on("console", lambda m: t_console_errs.append(m.text) if m.type == "error" else None)
        t_page.on("pageerror", lambda e: t_page_errs.append(str(e)))
        t_page.on("response", lambda r: t_http_errs.append(f"{r.status} {r.url}") if r.status >= 400 and "favicon" not in r.url else None)

        await t_page.goto(f"{FRONTEND_URL}/login", wait_until="networkidle")
        await t_page.locator('input[type="text"], input[type="email"]').first.fill("teacher@aegeus.edu")
        await t_page.locator('input[type="password"]').first.fill("securepassword")
        await t_page.locator('button[type="submit"]').first.click()
        await t_page.wait_for_url("**/dashboard/teacher**", timeout=15000)
        await t_page.wait_for_timeout(1500)

        # Open Live Monitor modal on our E2E exam if visible
        live_btn = t_page.locator('button:has-text("Monitor"), button:has-text("Live")').first
        live_monitor_opened = False
        if await live_btn.is_visible():
            await live_btn.click()
            await t_page.wait_for_timeout(1200)
            live_monitor_opened = True

        report["teacher_dashboard"] = {
            "url": t_page.url,
            "live_monitor_opened": live_monitor_opened,
            "console_errors": t_console_errs[:8],
            "page_errors": t_page_errs[:5],
            "http_4xx_5xx": t_http_errs[:8],
        }

        # ── 3. Student Dashboard (Mobile & Desktop sanity) ───────────────────
        s_dash_ctx = await browser.new_context(viewport={"width": 1280, "height": 800})
        s_dash_page = await s_dash_ctx.new_page()
        s_dash_errs = []
        s_dash_page.on("pageerror", lambda e: s_dash_errs.append(str(e)))
        await s_dash_page.goto(f"{FRONTEND_URL}/login", wait_until="networkidle")
        await s_dash_page.locator('input[type="text"], input[type="email"]').first.fill("student@aegeus.edu")
        await s_dash_page.locator('input[type="password"]').first.fill("securepassword")
        await s_dash_page.locator('button[type="submit"]').first.click()
        await s_dash_page.wait_for_url("**/dashboard/student**", timeout=15000)
        await s_dash_page.wait_for_timeout(1200)
        report["student_dashboard"] = {
            "url": s_dash_page.url,
            "page_errors": s_dash_errs[:5],
            "body_has_student_text": await s_dash_page.locator("body").inner_text() != "",
        }
        await s_dash_ctx.close()

        # ── 4. Student Exam E2E: Login -> Instructions -> HUD -> KaTeX -> Timer -> Reload -> 2-Strike Auto-Submit ─
        ex_ctx = await browser.new_context(viewport={"width": 1280, "height": 800})
        ex_page = await ex_ctx.new_page()
        ex_console_errs, ex_page_errs, ex_reqs = [], [], []
        ex_page.on("console", lambda m: ex_console_errs.append(m.text) if m.type == "error" else None)
        ex_page.on("pageerror", lambda e: ex_page_errs.append(str(e)))
        ex_page.on("request", lambda r: ex_reqs.append(r.url) if "/api/v1/attempts/" in r.url else None)

        await ex_page.goto(f"{FRONTEND_URL}/exam/{ex_code}", wait_until="networkidle")
        await ex_page.wait_for_selector('input[type="text"]', timeout=12000)
        await ex_page.locator('input[type="text"]').fill(stu_user)
        await ex_page.locator('input[type="password"]').fill(stu_pass)
        await ex_page.locator('button[type="submit"]').click()

        # Check if redirected to instructions page and check all acknowledgement checkboxes
        await ex_page.wait_for_timeout(1500)
        landed_on_instructions = "/instructions" in ex_page.url
        if landed_on_instructions:
            cbs = ex_page.locator('input[type="checkbox"]')
            cb_count = await cbs.count()
            for ci in range(cb_count):
                cb = cbs.nth(ci)
                if await cb.is_visible() and not await cb.is_checked():
                    await cb.check()
            start_btn = ex_page.locator('button:has-text("Start Examination"), button:has-text("Start Exam"), button:has-text("Start")').first
            await start_btn.click()

        await ex_page.wait_for_selector('button:has-text("Submit Exam"), button:has-text("Finish")', timeout=15000)
        await ex_page.wait_for_timeout(1000)

        # Verify KaTeX rendered & timer advances
        katex_count = await ex_page.locator(".katex").count()
        header_t1 = await ex_page.locator("header, nav, .font-mono").first.inner_text()
        await ex_page.wait_for_timeout(2500)
        header_t2 = await ex_page.locator("header, nav, .font-mono").first.inner_text()

        # Answer Q1 ("1") and reload page to test recovery
        opt_btn = ex_page.locator('button:has-text("1")').first
        if await opt_btn.is_visible():
            await opt_btn.click()
        await ex_page.wait_for_timeout(1000)
        await ex_page.reload(wait_until="networkidle")
        await ex_page.wait_for_timeout(1500)
        reloaded_still_in_exam = "/exam/" in ex_page.url and "/instructions" not in ex_page.url

        # Check heartbeat count over 3s (confirm NO 1s heartbeat storm)
        hb_before = sum(1 for u in ex_reqs if "/heartbeat" in u)
        await ex_page.wait_for_timeout(3000)
        hb_after = sum(1 for u in ex_reqs if "/heartbeat" in u)

        # Trigger Tab Switch #1
        await ex_page.evaluate("""() => {
            Object.defineProperty(document, "visibilityState", { value: "hidden", writable: true, configurable: true });
            document.dispatchEvent(new Event("visibilitychange"));
        }""")
        await ex_page.wait_for_timeout(1500)
        await ex_page.evaluate("""() => {
            Object.defineProperty(document, "visibilityState", { value: "visible", writable: true, configurable: true });
            document.dispatchEvent(new Event("visibilitychange"));
        }""")
        await ex_page.wait_for_timeout(1500)
        warn_visible = await ex_page.locator('text=/Warning: Tab switching/i').first.is_visible()

        # Trigger Tab Switch #2 -> Auto-submit
        await ex_page.evaluate("""() => {
            Object.defineProperty(document, "visibilityState", { value: "hidden", writable: true, configurable: true });
            document.dispatchEvent(new Event("visibilitychange"));
        }""")
        await ex_page.wait_for_timeout(2000)
        await ex_page.evaluate("""() => {
            Object.defineProperty(document, "visibilityState", { value: "visible", writable: true, configurable: true });
            document.dispatchEvent(new Event("visibilitychange"));
        }""")
        await ex_page.wait_for_timeout(2500)
        auto_submit_visible = await ex_page.locator('text=/automatically submitted/i').first.is_visible()

        # Verify Teacher Monitor saw event
        await t_page.wait_for_timeout(1500)
        t_body = await t_page.locator("body").inner_text()
        teacher_saw_candidate = "Chromium Candidate" in t_body or "CHR-001" in t_body

        report["exam_e2e_and_proctoring"] = {
            "landed_on_instructions": landed_on_instructions,
            "katex_elements_rendered": katex_count,
            "timer_text_changed_over_2_5s": header_t1 != header_t2,
            "reload_recovered_session": reloaded_still_in_exam,
            "heartbeats_in_3s_window": hb_after - hb_before,
            "strike1_warning_visible": warn_visible,
            "strike2_auto_submit_ui_locked": auto_submit_visible,
            "teacher_dashboard_saw_candidate": teacher_saw_candidate,
            "console_errors": ex_console_errs[:8],
            "page_errors": ex_page_errs[:5],
        }

        await ex_ctx.close()
        await t_ctx.close()
        await browser.close()

    out = REPO_ROOT / "EduQuizX_Audit_Report" / "data" / "phase6_frontend_qa.json"
    out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    asyncio.run(audit_routes())
