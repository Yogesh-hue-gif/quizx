"""Phase 2 (RAG & AI Validation) + Additional Phase 1F Objective/Subjective Edge Checks.

Uses an isolated temporary database (/tmp/audit_p2.db) and isolated upload directory
(/tmp/audit_p2_uploads) so vector_store.json and quiz.db in the repo are never touched.
"""

from __future__ import annotations

import datetime
import json
import os
import sys
import time
from datetime import timezone
from pathlib import Path
from unittest.mock import patch

TMP_DB = "/tmp/audit_p2.db"
TMP_UPLOADS = "/tmp/audit_p2_uploads"
for s in ("", "-wal", "-shm"):
    p = Path(f"{TMP_DB}{s}")
    if p.exists():
        p.unlink()

os.environ["DATABASE_URL"] = f"sqlite:///{TMP_DB}"
os.environ["STORAGE_PATH"] = TMP_UPLOADS
os.environ["SMTP_PASSWORD"] = ""
os.environ["RESEND_API_KEY"] = ""
os.environ["ENVIRONMENT"] = "development"

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

from app.config import settings
from app.services.ai_service import AIService
from app.services.rag_service import RAGService

CORPUS = [
    {
        "doc_id": "doc_ds_1",
        "title": "Distributed Consensus & Raft",
        "subject_id": "cs_distributed",
        "workspace_id": "ws_alpha",
        "text": (
            "The Raft consensus algorithm decomposes consensus into leader election, log replication, and safety. "
            "Raft servers operate in one of three states: Leader, Follower, or Candidate. "
            "Every RPC contains a monotonically increasing term number. If a candidate receives votes from a majority "
            "quorum of N/2 + 1 servers in the cluster, it transitions to Leader state and sends periodic AppendEntries heartbeats."
        ),
    },
    {
        "doc_id": "doc_db_1",
        "title": "Concurrency Control & MVCC",
        "subject_id": "cs_databases",
        "workspace_id": "ws_alpha",
        "text": (
            "Optimistic Concurrency Control (OCC) assumes conflicts are rare and validates read-write sets only at commit time "
            "using monotonic version counters or timestamps. Strict Two-Phase Locking (Strict 2PL) holds all exclusive write locks "
            "until the transaction commits or aborts, eliminating cascading aborts. Compare-And-Swap (CAS) updates status atomically "
            "only when the observed state matches the expected precondition."
        ),
    },
    {
        "doc_id": "doc_bio_distractor",
        "title": "Plant Photosynthesis & Chlorophyll",
        "subject_id": "bio_botany",
        "workspace_id": "ws_beta",
        "text": (
            "Light-dependent reactions of photosynthesis occur within the thylakoid membranes of chloroplasts. "
            "Chlorophyll a and b absorb red and blue wavelengths to drive ATP synthase and NADPH reduction. "
            "The Calvin cycle fixes atmospheric carbon dioxide using RuBisCO inside the stroma."
        ),
    },
]

QUERIES = [
    {"q": "How does Raft elect a leader and what states can servers be in?", "expected_doc": "doc_ds_1", "subject_id": "cs_distributed", "ws": "ws_alpha"},
    {"q": "What is the role of AppendEntries heartbeats and term numbers?", "expected_doc": "doc_ds_1", "subject_id": "cs_distributed", "ws": "ws_alpha"},
    {"q": "How does Optimistic Concurrency Control validate transactions at commit time?", "expected_doc": "doc_db_1", "subject_id": "cs_databases", "ws": "ws_alpha"},
    {"q": "Why does Strict 2PL prevent cascading aborts?", "expected_doc": "doc_db_1", "subject_id": "cs_databases", "ws": "ws_alpha"},
    {"q": "Where do light-dependent reactions happen in chloroplasts?", "expected_doc": "doc_bio_distractor", "subject_id": "bio_botany", "ws": "ws_beta"},
    {"q": "Which enzyme fixes carbon dioxide in the Calvin cycle?", "expected_doc": "doc_bio_distractor", "subject_id": "bio_botany", "ws": "ws_beta"},
]


def eval_retrieval(rag: RAGService, filtered_by_subject_ws: bool) -> dict:
    p_at_1 = []
    p_at_2 = []
    r_at_2 = []
    mrr_list = []
    latencies_ms = []
    contamination_count = 0
    per_query = []

    for item in QUERIES:
        t0 = time.perf_counter()
        res = rag.search_similarity(
            item["q"],
            limit=2,
            subject_id=item["subject_id"] if filtered_by_subject_ws else None,
            workspace_id=item["ws"] if filtered_by_subject_ws else None,
        )
        dt = (time.perf_counter() - t0) * 1000.0
        latencies_ms.append(dt)
        doc_ids = [r["document_id"] for r in res]
        hit1 = 1.0 if (doc_ids and doc_ids[0] == item["expected_doc"]) else 0.0
        hits_in_2 = sum(1 for d in doc_ids[:2] if d == item["expected_doc"])
        rr = 0.0
        for idx, d in enumerate(doc_ids, start=1):
            if d == item["expected_doc"]:
                rr = 1.0 / idx
                break
        if filtered_by_subject_ws and any(d != item["expected_doc"] for d in doc_ids):
            contamination_count += 1
        p_at_1.append(hit1)
        p_at_2.append(hits_in_2 / max(1, len(doc_ids[:2])))
        r_at_2.append(1.0 if hits_in_2 >= 1 else 0.0)
        mrr_list.append(rr)
        per_query.append({
            "query": item["q"],
            "expected": item["expected_doc"],
            "retrieved_docs": doc_ids,
            "scores": [round(r["score"], 4) for r in res],
            "latency_ms": round(dt, 2),
        })

    return {
        "precision_at_1": round(sum(p_at_1) / len(p_at_1), 4),
        "precision_at_2": round(sum(p_at_2) / len(p_at_2), 4),
        "recall_at_2": round(sum(r_at_2) / len(r_at_2), 4),
        "mrr": round(sum(mrr_list) / len(mrr_list), 4),
        "avg_latency_ms": round(sum(latencies_ms) / len(latencies_ms), 2),
        "cross_subject_contamination": contamination_count,
        "queries": per_query,
    }


def main() -> None:
    report: dict = {"has_gemini_key": bool(settings.GEMINI_API_KEY)}

    # 1. Offline SHA-256 fallback RAG evaluation
    old_key = settings.GEMINI_API_KEY
    settings.GEMINI_API_KEY = ""
    rag_off = RAGService()
    rag_off.vector_store_path = f"{TMP_UPLOADS}/vs_offline.json"
    rag_off.vectors = []
    for doc in CORPUS:
        chunks = rag_off.chunk_text([{"page_number": 1, "text": doc["text"]}], chunk_size=800, overlap=150)
        rag_off.add_document_to_index(doc["doc_id"], doc["title"], chunks, doc["subject_id"], doc["workspace_id"])

    report["offline_hash_rag_unfiltered"] = eval_retrieval(rag_off, filtered_by_subject_ws=False)
    report["offline_hash_rag_filtered"] = eval_retrieval(rag_off, filtered_by_subject_ws=True)

    # Deletion sync check
    rag_off.remove_document_from_index("doc_bio_distractor")
    report["deletion_sync_removed_all_chunks"] = all(v["document_id"] != "doc_bio_distractor" for v in rag_off.vectors)

    # 2. AI Reliability & Failure Modes (missing key, malformed JSON, API exception)
    ai_off = AIService()
    rel = {}
    rel["missing_key_generate_falls_back_to_mock"] = len(
        ai_off.generate_questions([{"chunk_id": "c1", "content": "Raft uses leader election and quorum."}], "mcq", "medium", 2, "Raft")
    ) == 2
    rel["missing_key_subjective_empty_answer_score"] = ai_off.evaluate_subjective_answer("Explain CAS", "", "CAS atomic compare and swap")

    settings.GEMINI_API_KEY = old_key
    ai_live = AIService()
    with patch.object(ai_live, "_call_gemini", return_value="{bad malformed json"):
        fb_qs = ai_live.generate_questions([{"chunk_id": "c1", "content": "Strict 2PL holds locks until commit."}], "mcq", "easy", 2, "2PL")
        fb_subj = ai_live.evaluate_subjective_answer("Explain 2PL", "Holds locks until commit", "Holds exclusive locks until commit")
        rel["malformed_json_generate_fallback_count"] = len(fb_qs)
        rel["malformed_json_subjective_pending_review"] = fb_subj

    with patch.object(ai_live, "_call_gemini", side_effect=TimeoutError("Simulated Gemini timeout")):
        t_qs = ai_live.generate_questions([{"chunk_id": "c1", "content": "CAS compares and swaps atomically."}], "mcq", "easy", 1, "CAS")
        t_subj = ai_live.evaluate_subjective_answer("Explain CAS", "Atomic", "Atomic compare and swap")
        rel["timeout_generate_fallback_count"] = len(t_qs)
        rel["timeout_subjective_safe_dict"] = t_subj

    report["ai_reliability"] = rel

    # 3. Live Gemini RAG + Generation + Blind Subjective Evaluation (small controlled probe)
    if old_key:
        try:
            rag_live = RAGService()
            rag_live.vector_store_path = f"{TMP_UPLOADS}/vs_live.json"
            rag_live.vectors = []
            for doc in CORPUS:
                chunks = rag_live.chunk_text([{"page_number": 1, "text": doc["text"]}], chunk_size=800, overlap=150)
                rag_live.add_document_to_index(doc["doc_id"], doc["title"], chunks, doc["subject_id"], doc["workspace_id"])

            report["live_gemini_rag_unfiltered"] = eval_retrieval(rag_live, filtered_by_subject_ws=False)
            report["live_gemini_rag_filtered"] = eval_retrieval(rag_live, filtered_by_subject_ws=True)

            # Live question generation sample (3 MCQs + 1 subjective + 1 T/F from DS & DB chunks)
            ds_ctx = rag_live.search_similarity("Raft leader election quorum", limit=1, subject_id="cs_distributed", workspace_id="ws_alpha")
            db_ctx = rag_live.search_similarity("Optimistic concurrency control Strict 2PL", limit=1, subject_id="cs_databases", workspace_id="ws_alpha")
            t0 = time.perf_counter()
            gen_mcq = ai_live.generate_questions(ds_ctx, "mcq", "medium", 2, "Raft Consensus")
            gen_tf = ai_live.generate_questions(db_ctx, "true_false", "easy", 1, "Concurrency Control")
            gen_subj = ai_live.generate_questions(db_ctx, "short_answer", "hard", 1, "CAS Atomicity")
            gen_ms = (time.perf_counter() - t0) * 1000.0
            report["live_gemini_generation"] = {
                "total_gen_ms": round(gen_ms, 2),
                "mcq_sample": gen_mcq,
                "tf_sample": gen_tf,
                "subj_sample": gen_subj,
            }

            # Live Subjective Blind Grading Calibration (6 responses against human reference marks out of 5.0)
            q_prompt = "Explain how Optimistic Concurrency Control (OCC) and Compare-And-Swap (CAS) avoid lost updates."
            rubric = (
                "Full 5.0 marks requires: (1) OCC validates version/timestamp at commit without long read locks, "
                "(2) CAS atomically checks expected current state before swapping, and (3) rejecting stale versions prevents overwriting concurrent edits."
            )
            calibration_cases = [
                {"label": "fully_correct", "human_ref": 5.0, "ans": "OCC checks monotonic version numbers or timestamps before commit to detect conflicts without locking reads, while CAS atomically verifies that the stored status matches the expected value before updating, rejecting stale writes to prevent lost updates."},
                {"label": "partially_correct", "human_ref": 2.5, "ans": "OCC uses version checks at commit time so concurrent edits do not silently overwrite each other, though it retries if versions clash."},
                {"label": "alternative_valid", "human_ref": 4.5, "ans": "By deferring conflict detection to transaction validation via version/timestamp comparisons and performing atomic conditional state swaps (compare-and-set), concurrent writers cannot clobber already-committed updates."},
                {"label": "math_notation_typos", "human_ref": 3.5, "ans": "OCC cheks version v_{new} >= v_{old} at commit and CAS performs atomic UPDATE WHERE status = expected; stale writes with v < v_{db} are rejcted."},
                {"label": "incorrect_answer", "human_ref": 0.0, "ans": "OCC locks the entire database table when a student opens the login page and deletes older rows randomly."},
                {"label": "empty_answer", "human_ref": 0.0, "ans": ""},
            ]
            subj_eval_rows = []
            for case in calibration_cases:
                t1 = time.perf_counter()
                ev = ai_live.evaluate_subjective_answer(q_prompt, case["ans"], rubric)
                lat = (time.perf_counter() - t1) * 1000.0
                ai_score = ev.get("score")
                subj_eval_rows.append({
                    "label": case["label"],
                    "human_ref": case["human_ref"],
                    "ai_score": ai_score,
                    "abs_err": round(abs(ai_score - case["human_ref"]), 2) if isinstance(ai_score, (int, float)) else None,
                    "hallucination_detected": ev.get("hallucination_detected"),
                    "feedback": ev.get("feedback"),
                    "latency_ms": round(lat, 2),
                })
            report["live_gemini_subjective_calibration"] = subj_eval_rows
        except Exception as e:
            report["live_gemini_error"] = f"{type(e).__name__}: {e}"

    out = REPO_ROOT / "EduQuizX_Audit_Report" / "data" / "phase2_rag_ai_eval.json"
    out.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    print(json.dumps(report, indent=2, default=str)[:3500])
    print("FULL_SAVED_TO:", out)


if __name__ == "__main__":
    main()
