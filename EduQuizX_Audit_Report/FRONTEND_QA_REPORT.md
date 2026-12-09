# Phase 6 — Frontend & UX Quality Assurance Report

**Target:** Next.js `15.5.22` (`npm run dev -p 3000`) + isolated Uvicorn (`127.0.0.1:8000`, `/tmp/audit_p6.db`) driven by headless Playwright Chromium `148.0.7778.96`.  
**Evidence Sources:** [phase6_frontend_qa.json](file:///Users/meet/Desktop/quiz_application/EduQuizX_Audit_Report/data/phase6_frontend_qa.json), [frontend_tsc.log](file:///Users/meet/Desktop/quiz_application/EduQuizX_Audit_Report/logs/frontend_tsc.log), [frontend_build.log](file:///Users/meet/Desktop/quiz_application/EduQuizX_Audit_Report/logs/frontend_build.log), [frontend_lint.log](file:///Users/meet/Desktop/quiz_application/EduQuizX_Audit_Report/logs/frontend_lint.log).

---

## 1. Route Matrix (Desktop `1280x800` & Mobile `390x844`)

| Route | Desktop Overflow | Mobile Overflow | Missing `img[alt]` | Server 5xx | Console / Page Errors |
| :--- | :---: | :---: | :---: | :---: | :--- |
| `/` | `false` | `false` | 0 | 0 | None |
| `/login` | `false` | `false` | 0 | 0 | Google GSI `403` (`origin not allowed for client ID` on `localhost:3000`); `0` app pageerrors |
| `/register` | `false` | `false` | 0 | 0 | Same Google GSI `403` on `localhost:3000`; `0` app pageerrors |
| `/guide` | `false` | `false` | 0 | 0 | None (redirects to `/#platform-guide`) |
| `/portal` | `false` | `false` | 0 | 0 | None (redirects to `/`) |
| `/reset-password` | `false` | `false` | 0 | 0 | None |
| `/verify-student` | `false` | `false` | 0 | 0 | None |
| `/dashboard/teacher` | Checked (`1280x800`) | `NOT TESTED` | — | 0 | Same Google GSI `403` warning; `0` pageerrors |
| `/dashboard/student` | Checked (`1280x800`) | `NOT TESTED` | — | 0 | `0` pageerrors |
| `/exam/[code]/instructions` | Verified in E2E | `NOT TESTED` | — | 0 | `0` console/pageerrors |
| `/exam/[code]` | Verified in E2E | `NOT TESTED` | — | 0 | `0` console/pageerrors |

---

## 2. Live Exam HUD, KaTeX & Real-Browser Proctoring Verification

Verified directly in real Chromium (`audit_phase6_frontend.py`):
- **Pre-Exam Gate (`/instructions`)**: Navigating unstarted session redirected cleanly (`landed_on_instructions: true`); "Start Examination" remained properly disabled until all 7 checklist boxes and master acknowledgement were checked.
- **KaTeX Mathematical Notation**: `$$\int_0^1 2x\,dx$$` rendered DOM `.katex` nodes (`katex_elements_rendered: 1`).
- **Timer Countdown & Reload Recovery**: Header countdown visibly decremented across `2.5 s` (`timer_text_changed_over_2_5s: true`); full browser `page.reload()` resumed directly into the active examination (`reload_recovered_session: true`) without redirecting back to `/instructions` or losing progress.
- **Heartbeat Cadence Stability**: Only `0` heartbeats fired within a 3-second idle window (`heartbeats_in_3s_window: 0`), confirming the previous 1-second dependency storm is resolved.
- **Tab-Switch Proctoring Enforcement**:
  - Strike 1 (`document.visibilityState -> hidden -> visible`): Warning banner displayed (`strike1_warning_visible: true`).
  - Strike 2: Exam immediately locked with `"Exam automatically submitted due to tab switching."` (`strike2_auto_submit_ui_locked: true`).
- **UI Gap Observed**: Automated teacher dashboard check did not auto-navigate from the initial dashboard view into the live monitor modal (`live_monitor_opened: false`, `teacher_dashboard_saw_candidate: false`); real-time WebSocket relay latency (`2.65 ms`) is verified at protocol level (`research_extra_metrics.json`), while the teacher dashboard UI modal flow itself remains `PARTIALLY VERIFIED` in headless automation.

---

## 3. Frontend Technical & UX Issues Found

1. **ESLint Unconfigured & Bypassed (`frontend/next.config.mjs:5-7`, `frontend_lint.log`)**: `npm run lint` prompts interactively to configure ESLint and fails non-interactively; `next.config.mjs` suppresses lint errors during builds (`ignoreDuringBuilds: true`).
2. **Hardcoded Fallback URL Mismatch (`frontend/lib/api.ts:12`)**: `getFrontendBaseUrl()` falls back to `"https://eduquizx-f.onrender.com"`, conflicting with `render.yaml:28` (`"https://eduquizx-frontend.onrender.com"`).
3. **Google Identity Services Origin Error on Localhost**: `https://accounts.google.com/gsi/button` returns HTTP `403` on `http://localhost:3000` (`[GSI_LOGGER]: The given origin is not allowed for the given client ID.`), showing broken/blocked Google One-Tap iframe console errors in local dev.
4. **`localStorage` Token Storage (`authStore.ts`)**: Tokens are accessible to JavaScript rather than stored in `HttpOnly` cookies.
5. **No Frontend Automated Tests**: Zero Jest, Vitest, or React Testing Library specs exist in `frontend/`.
