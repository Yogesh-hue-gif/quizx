"""Generate publication-grade figures (300 DPI PDF + PNG) for quix_research_paper.tex.

Reads empirical benchmark results from:
  - backend/tests/load_test_results.json
  - backend/tests/research_load_test_results.json
  - backend/tests/research_extra_metrics.json

Outputs (saved in paper/figures/):
  1. fig_architecture.{pdf,png}
  2. fig_load_latency.{pdf,png}
  3. fig_throughput_errors.{pdf,png}
  4. fig_proctoring_fsm.{pdf,png}
"""

from __future__ import annotations

import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Circle, FancyArrowPatch, FancyBboxPatch
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
TESTS_DIR = ROOT / "backend" / "tests"
OUT_DIR = ROOT / "paper" / "figures"

# Springer Nature clean academic typography & Okabe-Ito-inspired palette
plt.rcParams.update(
    {
        "font.family": "serif",
        "font.serif": ["DejaVu Serif", "Times New Roman", "Times"],
        "font.sans-serif": ["DejaVu Sans", "Arial", "Helvetica"],
        "mathtext.fontset": "stix",
        "font.size": 9.5,
        "axes.titlesize": 10.5,
        "axes.titleweight": "bold",
        "axes.labelsize": 9.5,
        "xtick.labelsize": 8.5,
        "ytick.labelsize": 8.5,
        "legend.fontsize": 8.2,
        "figure.dpi": 300,
        "savefig.dpi": 300,
        "axes.spines.top": False,
        "axes.spines.right": False,
    }
)

NAVY = "#1B365D"
BLUE = "#2B6CB0"
TEAL = "#0F766E"
AMBER = "#D97706"
RED = "#B91C1C"
SLATE = "#475569"
LIGHT_BG = "#F8FAFC"


def _save_both(fig: plt.Figure, stem: str) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    pdf_path = OUT_DIR / f"{stem}.pdf"
    png_path = OUT_DIR / f"{stem}.png"
    fig.savefig(pdf_path, format="pdf", bbox_inches="tight", pad_inches=0.08)
    fig.savefig(png_path, format="png", dpi=300, bbox_inches="tight", pad_inches=0.08)
    plt.close(fig)


def generate_architecture_diagram() -> None:
    fig, ax = plt.subplots(figsize=(11.2, 7.6))
    ax.set_xlim(0, 100)
    ax.set_ylim(0, 82)
    ax.axis("off")

    def draw_band(x: float, y: float, w: float, h: float, title: str, edge: str, fill: str) -> None:
        box = FancyBboxPatch(
            (x, y),
            w,
            h,
            boxstyle="round,pad=0.5,rounding_size=1.3",
            linewidth=1.5,
            edgecolor=edge,
            facecolor=fill,
            zorder=1,
        )
        ax.add_patch(box)
        ax.text(
            x + 1.5,
            y + h - 1.4,
            title,
            fontsize=9.4,
            fontweight="bold",
            color=edge,
            va="top",
            ha="left",
            family="sans-serif",
            zorder=3,
        )

    def draw_pill(x: float, y: float, w: float, h: float, title: str, subtitle: str, edge: str, fill: str = "#FFFFFF") -> None:
        box = FancyBboxPatch(
            (x, y),
            w,
            h,
            boxstyle="round,pad=0.3,rounding_size=0.8",
            linewidth=1.1,
            edgecolor=edge,
            facecolor=fill,
            zorder=2,
        )
        ax.add_patch(box)
        ax.text(
            x + w / 2,
            y + h * 0.65,
            title,
            fontsize=8.0,
            fontweight="bold",
            color="#0F172A",
            ha="center",
            va="center",
            family="sans-serif",
            zorder=3,
        )
        if subtitle:
            ax.text(
                x + w / 2,
                y + h * 0.27,
                subtitle,
                fontsize=6.9,
                color=SLATE,
                ha="center",
                va="center",
                family="sans-serif",
                zorder=3,
            )

    def draw_arrow(x1: float, y1: float, x2: float, y2: float, label: str = "", dx: float = 0.0) -> None:
        arr = FancyArrowPatch(
            (x1, y1),
            (x2, y2),
            arrowstyle="-|>,head_length=5,head_width=3.2",
            linewidth=1.35,
            color=SLATE,
            zorder=4,
        )
        ax.add_patch(arr)
        if label:
            ax.text(
                (x1 + x2) / 2 + dx,
                (y1 + y2) / 2,
                label,
                fontsize=7.2,
                color=NAVY,
                ha="center",
                va="center",
                family="sans-serif",
                bbox=dict(boxstyle="round,pad=0.20", facecolor="#FFFFFF", edgecolor="#CBD5E1", linewidth=0.7),
                zorder=5,
            )

    # Layer 1: Presentation
    draw_band(2, 63.5, 96, 15.0, "1. Presentation Layer — Next.js 15 App Router, React 19, TypeScript & Tailwind CSS", BLUE, "#EFF6FF")
    draw_pill(4.0, 64.9, 29.2, 8.6, "Student Exam HUD", "ExamHeaderHUD, QuestionPalette\nMathText (KaTeX) & Calculator", BLUE)
    draw_pill(35.4, 64.9, 29.2, 8.6, "Client Telemetry & Store", "Zustand (authStore, examStore)\n500 ms Debounce & 12 s Heartbeat", BLUE)
    draw_pill(66.8, 64.9, 29.2, 8.6, "Teacher Command Center", "Paper Studio, KB Manager\nLiveProctoringModal & Gradebook", BLUE)

    # Layer 2: API Routers
    draw_band(2, 43.0, 96, 15.0, "2. Application & API Gateway — FastAPI / Uvicorn ASGI + Auth, Rate Limit & Lock Middleware", TEAL, "#F0FDFA")
    draw_pill(4.0, 44.4, 17.8, 8.6, "auth & workspaces", "JWT, OAuth2, Bcrypt\nTenant Isolation", TEAL)
    draw_pill(23.1, 44.4, 17.5, 8.6, "exams.py & kb.py", "Exam Lifecycle, O(1)\n7-Query Live Monitor", TEAL)
    draw_pill(41.9, 44.4, 21.8, 8.6, "attempts.py & WS Relay", "OCC Autosave, 2-Strike Lock\nAtomic CAS Submit, /ws/{id}", TEAL)
    draw_pill(65.0, 44.4, 14.5, 8.6, "reports.py", "Gradebook, CSV\nHTML/PDF Cards", TEAL)
    draw_pill(80.8, 44.4, 15.2, 8.6, "students & dirs", "Roster Sync &\nBulk CSV/XLSX", TEAL)

    # Layer 3: Services
    draw_band(2, 22.5, 96, 15.0, "3. Domain Service Layer — AI/RAG Authoring, Eligibility, Validation & Messaging", AMBER, "#FFFBEB")
    draw_pill(4.0, 23.9, 22.0, 8.6, "ai_service.py", "Gemini Question Synthesis\n& Subjective Evaluation", AMBER)
    draw_pill(27.5, 23.9, 22.8, 8.6, "rag_service.py", "Chunking, Embeddings &\nThread-Safe Index (os.replace)", AMBER)
    draw_pill(51.8, 23.9, 21.6, 8.6, "eligibility_service.py", "ENROLLED_ONLY Gate,\nSnapshots & Reattempt Policy", AMBER)
    draw_pill(74.9, 23.9, 21.1, 8.6, "storage & notifications", "Magic-Byte Sanitizer\n& SMTP / Alert Dispatch", AMBER)

    # Layer 4: Persistence
    draw_band(2, 2.0, 96, 15.0, "4. Persistence & Schema Evolution — Relational ORM (PostgreSQL / SQLite WAL) + Alembic", NAVY, "#F1F5F9")
    draw_pill(4.0, 3.4, 30.0, 8.6, "Multi-Tenant Core Tables", "institutions, workspaces,\nusers, student_directories", NAVY)
    draw_pill(35.6, 3.4, 31.2, 8.6, "Assessment & Proctoring Invariants", "uq_exam_credential_candidate,\nuq_submission_candidate_attempt", NAVY)
    draw_pill(68.4, 3.4, 27.6, 8.6, "Alembic Schema History", "5 Reversible Migrations\n(585de10d3e0e -> 935d1e2f4a5b)", NAVY)

    # Arrows between layers
    draw_arrow(24, 63.0, 24, 58.5, "HTTPS REST / JSON", dx=0)
    draw_arrow(53, 63.0, 53, 58.5, "WSS (?token=...)", dx=0)
    draw_arrow(81, 63.0, 81, 58.5, "Monitor Poll / PDF", dx=0)

    draw_arrow(24, 42.5, 24, 38.0)
    draw_arrow(50, 42.5, 50, 38.0)
    draw_arrow(80, 42.5, 80, 38.0)

    draw_arrow(24, 22.0, 24, 17.5, "ORM Pool (10+20)")
    draw_arrow(51, 22.0, 51, 17.5, "Atomic CAS / Locks")
    draw_arrow(82, 22.0, 82, 17.5, "Vector Index / Files")

    ax.set_title("Quix Decoupled Multi-Tenant Architecture & Concurrency Control Stack", fontsize=11.5, fontweight="bold", pad=6, color=NAVY)
    _save_both(fig, "fig_architecture")


def generate_latency_figure(load_data: dict, research_data: dict) -> None:
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(11.5, 4.5), gridspec_kw={"wspace": 0.25})

    # Panel (a): load_test_results.json (Full-workflow 100-student cohort run)
    ep_keys = ["login", "exam_load", "autosave", "heartbeat", "proctoring", "submission"]
    ep_labels = [
        "Login\n(n=100)",
        "Exam Info\n(n=100)",
        "Autosave\n(n=515)",
        "Heartbeat\n(n=100)",
        "Violation\n(n=9)",
        "Submit\n(n=98)",
    ]
    p50_vals = [load_data[k]["p50"] for k in ep_keys]
    p95_vals = [load_data[k]["p95"] for k in ep_keys]
    p99_vals = [load_data[k]["p99"] for k in ep_keys]

    x = np.arange(len(ep_labels))
    w = 0.25
    b1 = ax1.bar(x - w, p50_vals, w, label="p50 (Median)", color=BLUE, edgecolor="white", linewidth=0.5)
    b2 = ax1.bar(x, p95_vals, w, label="p95", color=AMBER, edgecolor="white", linewidth=0.5)
    b3 = ax1.bar(x + w, p99_vals, w, label="p99", color=RED, edgecolor="white", linewidth=0.5)

    for bars in (b1, b2, b3):
        for bar in bars:
            h = bar.get_height()
            ax1.text(
                bar.get_x() + bar.get_width() / 2,
                h + 45,
                f"{h:.0f}",
                ha="center",
                va="bottom",
                fontsize=6.5,
                rotation=90,
                color="#1E293B",
            )

    ax1.set_xticks(x)
    ax1.set_xticklabels(ep_labels, fontsize=7.8)
    ax1.set_ylabel("Latency (ms)")
    ax1.set_ylim(0, max(p99_vals) * 1.25)
    ax1.grid(axis="y", linestyle="--", alpha=0.35)
    ax1.legend(frameon=False, loc="upper right", ncol=3)
    ax1.set_title("(a) 100-Student Realistic Cohort Simulation")

    # Panel (b): research_load_test_results.json (N=100 synchronized barrier burst)
    tier_100 = next(t for t in research_data["scaling_tiers"] if t["n_users"] == 100)
    r_keys = ["login", "start_exam", "exam_info", "save_progress", "heartbeat", "submit"]
    r_labels = [
        "Login\n(n=100)",
        "Start Exam\n(n=100)",
        "Exam Info\n(n=100)",
        "Autosave\n(n=100)",
        "Heartbeat\n(n=100)",
        "Submit\n(n=100)",
    ]
    mean_vals = [tier_100[k]["mean_ms"] for k in r_keys]
    rp95_vals = [tier_100[k]["p95_ms"] for k in r_keys]
    rp99_vals = [tier_100[k]["p99_ms"] for k in r_keys]

    x2 = np.arange(len(r_labels))
    c1 = ax2.bar(x2 - w, mean_vals, w, label="Mean", color=TEAL, edgecolor="white", linewidth=0.5)
    c2 = ax2.bar(x2, rp95_vals, w, label="p95", color=AMBER, edgecolor="white", linewidth=0.5)
    c3 = ax2.bar(x2 + w, rp99_vals, w, label="p99", color=RED, edgecolor="white", linewidth=0.5)

    for bars in (c1, c2, c3):
        for bar in bars:
            h = bar.get_height()
            ax2.text(
                bar.get_x() + bar.get_width() / 2,
                h + 12,
                f"{h:.0f}",
                ha="center",
                va="bottom",
                fontsize=6.6,
                rotation=90,
                color="#1E293B",
            )

    ax2.set_xticks(x2)
    ax2.set_xticklabels(r_labels, fontsize=7.8)
    ax2.set_ylabel("Latency (ms)")
    ax2.set_ylim(0, max(rp99_vals) * 1.25)
    ax2.grid(axis="y", linestyle="--", alpha=0.35)
    ax2.legend(frameon=False, loc="upper right", ncol=3)
    ax2.set_title("(b) Isolated Synchronized Burst (N = 100 Users)")

    fig.suptitle("Endpoint Latency Distribution Under 100-Student Concurrent Load (SQLite WAL, 1 Uvicorn Worker)", fontsize=11, fontweight="bold", y=1.03, color=NAVY)
    _save_both(fig, "fig_load_latency")


def generate_throughput_errors_figure(load_data: dict, research_data: dict) -> None:
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(11.5, 4.5), gridspec_kw={"wspace": 0.34})

    # Panel (a): Dual-axis throughput vs success rate for 100-student load_test_results.json
    ep_keys = ["login", "exam_load", "autosave", "heartbeat", "submission"]
    ep_labels = ["/login", "/exam-info", "/save-prog", "/heartbeat", "/submit"]
    rps_vals = [load_data[k]["rps"] for k in ep_keys]
    succ_rates = [(load_data[k]["success_2xx"] / load_data[k]["total"]) * 100.0 for k in ep_keys]
    err_5xx_rates = [(load_data[k]["server_err_5xx"] / load_data[k]["total"]) * 100.0 for k in ep_keys]

    x = np.arange(len(ep_labels))
    bars = ax1.bar(x, rps_vals, width=0.50, color=BLUE, alpha=0.88, label="Throughput (req/s)")
    ax1.set_xticks(x)
    ax1.set_xticklabels(ep_labels, fontsize=8.3)
    ax1.set_ylabel("Throughput (req/s)", color=BLUE)
    ax1.tick_params(axis="y", labelcolor=BLUE)
    ax1.set_ylim(0, max(rps_vals) * 1.25)
    ax1.grid(axis="y", linestyle="--", alpha=0.32)

    for bar, rps in zip(bars, rps_vals):
        ax1.text(
            bar.get_x() + bar.get_width() / 2,
            rps + 4,
            f"{rps:.1f}",
            ha="center",
            va="bottom",
            fontsize=7.6,
            fontweight="bold",
            color=NAVY,
        )

    ax1_r = ax1.twinx()
    ax1_r.spines["top"].set_visible(False)
    ax1_r.plot(x, succ_rates, marker="o", linewidth=2.0, color=TEAL, label="2xx Success (%)")
    ax1_r.plot(x, err_5xx_rates, marker="s", linestyle="--", linewidth=1.6, color=RED, label="5xx Error (%)")
    ax1_r.set_ylabel("Response Outcome (%)", color=TEAL)
    ax1_r.set_ylim(-5, 114)
    ax1_r.tick_params(axis="y", labelcolor=TEAL)

    ax1_r.annotate(
        "99.81% 2xx\n(1 expected 400\npost-submit guard)",
        xy=(2, succ_rates[2]),
        xytext=(2.1, 72),
        fontsize=6.9,
        color="#0F172A",
        ha="center",
        bbox=dict(boxstyle="round,pad=0.22", facecolor="#FEF3C7", edgecolor=AMBER, linewidth=0.8),
        arrowprops=dict(arrowstyle="->", color=AMBER, lw=1.0),
    )

    h1, l1 = ax1.get_legend_handles_labels()
    h2, l2 = ax1_r.get_legend_handles_labels()
    ax1.legend(h1 + h2, l1 + l2, loc="center right", bbox_to_anchor=(0.99, 0.42), frameon=True, facecolor="white", framealpha=0.92, fontsize=7.4)
    ax1.set_title("(a) 100-Student Cohort Throughput & Reliability")

    # Panel (b): Progressive cohort scaling (N=10..200) from research_load_test_results.json
    tiers = research_data["scaling_tiers"]
    ns = [t["n_users"] for t in tiers]
    login_rps = [t["login"]["rps"] for t in tiers]
    save_rps = [t["save_progress"]["rps"] for t in tiers]
    submit_rps = [t["submit"]["rps"] for t in tiers]
    submit_p95 = [t["submit"]["p95_ms"] for t in tiers]

    ax2.plot(ns, login_rps, marker="o", linewidth=1.9, color=BLUE, label="/login RPS")
    ax2.plot(ns, save_rps, marker="^", linewidth=1.9, color=TEAL, label="/save-progress RPS")
    ax2.plot(ns, submit_rps, marker="s", linewidth=1.9, color=NAVY, label="/submit RPS")
    ax2.set_xlabel("Concurrent Students (N)")
    ax2.set_ylabel("Throughput (req/s)", color=NAVY)
    ax2.set_xticks(ns)
    ax2.set_ylim(0, 445)
    ax2.grid(True, linestyle="--", alpha=0.32)

    ax2_r = ax2.twinx()
    ax2_r.spines["top"].set_visible(False)
    ax2_r.plot(ns, submit_p95, marker="D", linestyle=":", linewidth=2.0, color=RED, label="/submit p95 (ms)")
    ax2_r.set_ylabel("/submit p95 Latency (ms)", color=RED)
    ax2_r.tick_params(axis="y", labelcolor=RED)
    ax2_r.set_ylim(0, 1950)

    ax2.text(
        92,
        405,
        "0.0% 4xx/5xx Errors & 100% Integrity (N=10..200)",
        fontsize=7.3,
        fontweight="bold",
        color=TEAL,
        ha="center",
        bbox=dict(boxstyle="round,pad=0.25", facecolor="#ECFDF5", edgecolor=TEAL, linewidth=0.8),
    )

    h3, l3 = ax2.get_legend_handles_labels()
    h4, l4 = ax2_r.get_legend_handles_labels()
    ax2.legend(h3 + h4, l3 + l4, loc="upper right", bbox_to_anchor=(0.99, 0.88), frameon=True, facecolor="white", framealpha=0.92, fontsize=7.4)
    ax2.set_title("(b) Progressive Scaling (N = 10 to 200 Users)")

    fig.suptitle("Throughput, Error Rates, and Cohort Scalability Under Concurrent Load", fontsize=11, fontweight="bold", y=1.03, color=NAVY)
    _save_both(fig, "fig_throughput_errors")


def generate_proctoring_fsm() -> None:
    fig, ax = plt.subplots(figsize=(11.2, 6.2))
    ax.set_xlim(0, 102)
    ax.set_ylim(0, 62)
    ax.axis("off")

    def state_box(cx: float, cy: float, w: float, h: float, title: str, subtitle: str, edge: str, fill: str) -> None:
        box = FancyBboxPatch(
            (cx - w / 2, cy - h / 2),
            w,
            h,
            boxstyle="round,pad=0.45,rounding_size=1.8",
            linewidth=1.8,
            edgecolor=edge,
            facecolor=fill,
            zorder=3,
        )
        ax.add_patch(box)
        ax.text(cx, cy + h * 0.16, title, fontsize=8.8, fontweight="bold", color=edge, ha="center", va="center", family="sans-serif", zorder=4)
        ax.text(cx, cy - h * 0.21, subtitle, fontsize=7.1, color="#1E293B", ha="center", va="center", family="sans-serif", zorder=4)

    def edge(p1: tuple[float, float], p2: tuple[float, float], label: str, rad: float = 0.0, lx: float = 0.0, ly: float = 0.0, color: str = SLATE) -> None:
        arr = FancyArrowPatch(
            p1,
            p2,
            connectionstyle=f"arc3,rad={rad}",
            arrowstyle="-|>,head_length=5.5,head_width=3.4",
            linewidth=1.5,
            color=color,
            zorder=2,
        )
        ax.add_patch(arr)
        if label:
            mx = (p1[0] + p2[0]) / 2 + lx
            my = (p1[1] + p2[1]) / 2 + ly
            ax.text(
                mx,
                my,
                label,
                fontsize=7.2,
                color="#0F172A",
                ha="center",
                va="center",
                family="sans-serif",
                bbox=dict(boxstyle="round,pad=0.22", facecolor="#FFFFFF", edgecolor="#CBD5E1", linewidth=0.8),
                zorder=5,
            )

    # Initial node
    start_dot = Circle((4.5, 34), 1.35, facecolor=NAVY, edgecolor=NAVY, zorder=4)
    ax.add_patch(start_dot)

    # States
    state_box(18.5, 34, 18.0, 9.4, "NOT_STARTED", "Credential verified;\nsnapshot frozen", SLATE, "#F8FAFC")
    state_box(48.0, 34, 21.0, 10.6, "IN_PROGRESS", "started / in_progress\n$V_c < T_{max}$, OCC autosave", BLUE, "#EFF6FF")
    state_box(85.5, 49.5, 22.0, 9.4, "SUBMITTED", "Manual CAS submit\n& instant/AI grading", TEAL, "#F0FDFA")
    state_box(85.5, 21.0, 22.0, 9.8, "AUTO_SUBMITTED", "Locked state; reason:\nTAB_SWITCH or TIME_EXPIRED", RED, "#FEF2F2")
    state_box(48.0, 7.5, 27.5, 9.4, "REATTEMPT_AUTHORIZED", "Attempt k+1 ($V_c=0$); Attempt k\narchived + AuditLog created", AMBER, "#FFFBEB")

    # Edges
    edge((5.9, 34), (9.0, 34), "", color=NAVY)
    edge((28.0, 34), (37.0, 34), "/start-exam\n(Idempotent)", ly=4.5, color=NAVY)

    # Self-loop warning on IN_PROGRESS (top)
    loop = FancyArrowPatch(
        (43.0, 39.8),
        (53.0, 39.8),
        connectionstyle="arc3,rad=-1.15",
        arrowstyle="-|>,head_length=5.0,head_width=3.2",
        linewidth=1.4,
        color=AMBER,
        zorder=2,
    )
    ax.add_patch(loop)
    ax.text(
        48.0,
        52.5,
        "Tab Switch / Blur ($V_c = V_c + 1 < T_{max}$)\nPersist ProctoringLog + WS Alert + Strike Warning",
        fontsize=7.1,
        color="#78350F",
        ha="center",
        va="center",
        family="sans-serif",
        bbox=dict(boxstyle="round,pad=0.25", facecolor="#FEF3C7", edgecolor=AMBER, linewidth=0.8),
        zorder=5,
    )

    # IN_PROGRESS -> SUBMITTED
    edge((59.0, 36.8), (74.0, 48.2), "/submit (CAS Lock)\n& $t < t_{end}$", rad=-0.12, lx=-2.2, ly=3.6, color=TEAL)

    # IN_PROGRESS -> AUTO_SUBMITTED
    edge((59.0, 31.2), (74.0, 22.5), "Violation Lock ($V_c \\geq T_{max}$)\nor Timer Sweep ($t \\geq t_{end}$)", rad=0.10, lx=2.0, ly=2.8, color=RED)

    # AUTO_SUBMITTED -> REATTEMPT_AUTHORIZED
    edge((80.0, 15.6), (62.2, 8.8), "Teacher Authorization\n(/reattempt + AuditLog)", rad=0.14, lx=6.0, ly=-3.2, color=AMBER)

    # REATTEMPT_AUTHORIZED -> IN_PROGRESS
    edge((48.0, 12.6), (48.0, 28.2), "Student Relogin Launches\nAttempt k+1 (/select-result-attempt)", lx=-11.8, ly=0.0, color=NAVY)

    ax.set_title("Quix Proctoring, CAS Auto-Submission, and Controlled Reattempt State Machine", fontsize=11.5, fontweight="bold", pad=6, color=NAVY)
    _save_both(fig, "fig_proctoring_fsm")


def main() -> None:
    with (TESTS_DIR / "load_test_results.json").open("r", encoding="utf-8") as f:
        load_data = json.load(f)
    with (TESTS_DIR / "research_load_test_results.json").open("r", encoding="utf-8") as f:
        research_data = json.load(f)

    generate_architecture_diagram()
    generate_latency_figure(load_data, research_data)
    generate_throughput_errors_figure(load_data, research_data)
    generate_proctoring_fsm()
    print(f"Generated 4 PDF/PNG figures cleanly in {OUT_DIR}")


if __name__ == "__main__":
    main()
