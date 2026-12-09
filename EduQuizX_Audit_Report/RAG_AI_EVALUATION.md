# Phase 2 — RAG & AI Evaluation Report

**Evidence Sources:** [phase2_rag_ai_eval.json](file:///Users/meet/Desktop/quiz_application/EduQuizX_Audit_Report/data/phase2_rag_ai_eval.json), [rag_service.py](file:///Users/meet/Desktop/quiz_application/backend/app/services/rag_service.py), [ai_service.py](file:///Users/meet/Desktop/quiz_application/backend/app/services/ai_service.py).

---

## 1. Test Methodology & Blocker Disclosure

- **Controlled Dataset**: 3 synthetic curriculum documents spanning 2 tenants and 3 subjects (`doc_ds_1`: Distributed Consensus & Raft [`cs_distributed`, `ws_alpha`]; `doc_db_1`: Concurrency Control & MVCC [`cs_databases`, `ws_alpha`]; `doc_bio_distractor`: Plant Photosynthesis [`bio_botany`, `ws_beta`]) evaluated across 6 known-answer queries.
- **Credential Blocker Observed**: Running against the configured `GEMINI_API_KEY` failed all live Google API calls (`EmbedContent`, `ListModels`, and `GenerateContent`) with **HTTP `401 API key not valid` (`ACCESS_TOKEN_TYPE_UNSUPPORTED`)**. Consequently:
  - Live semantic embedding quality, live Gemini question quality, and live human-vs-AI subjective grading correlation are **BLOCKED / NOT TESTED** with a valid model key.
  - Because `ENVIRONMENT="development"` was active, calling `RAGService` / `AIService` with that invalid key revealed exact **silent degradation behavior** under real API failure.

---

## 2. Document Ingestion Audit (`rag_service.py`)

| Ingestion Stage | Implementation Detail | Empirical Finding |
| :--- | :--- | :--- |
| Text Extraction | `pypdf` (`.pdf`), `python-docx` (`.docx` paras + tables), `python-pptx` (slides + tables + notes), `pandas` (Excel), UTF-8 text readers. | **Defect**: Zero OCR fallback for scanned PDFs (`pypdf` returns empty pages -> 0 chunks, HTTP `200`). Legacy `.doc` fails (`ALLOWED_EXTENSIONS` mismatch + unsupported by `python-docx`). Image OCR calls deprecated `models/gemini-1.5-flash`. |
| Chunking Strategy | Word-count sliding window (`chunk_size = 800`, `overlap = 150` words) per page (`rag_service.py:177-216`). | Preserves page number and deterministic chunk index; ignores structural heading boundaries. |
| Vector Storage | In-memory Python list persisted to JSON (`vector_store.json`) guarded by `threading.Lock()` + `os.replace`. | Linear `O(N*D)` pure-Python cosine loop (`_cosine_similarity`); local JSON file does not sync across horizontal workers. |
| Tenant Filtering | `search_similarity` filters `workspace_id`, `subject_id`, `document_ids`. | **Leak risk (`rag_service.py:397`)**: `if not v.get("workspace_id") or v.get("workspace_id") == workspace_id` allows legacy un-scoped vectors (`workspace_id=None`) to appear in any tenant's results. |
| Deletion Sync | `remove_document_from_index(doc_id)` filters out chunks and saves atomically. | **VERIFIED** (`deletion_sync_removed_all_chunks: true`). |

---

## 3. Measured Retrieval Quality (`phase2_rag_ai_eval.json`)

| Mode | Scope | Precision@1 | Precision@2 | Recall@2 | MRR | Avg Latency (ms) | Cross-Subject Contamination |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| Offline Fallback (`GEMINI_API_KEY=""`) | Unfiltered (all 3 docs) | **0.5000** | **0.4167** | **0.8333** | **0.6667** | 0.20 | 50% top-1 wrong subject |
| Offline Fallback (`GEMINI_API_KEY=""`) | Subject + Workspace Filtered | **1.0000**\* | **1.0000**\* | **1.0000**\* | **1.0000**\* | 0.10 | 0 |
| Invalid Key (`401`) -> Hash Fallback | Unfiltered (all 3 docs) | **0.5000** | **0.4167** | **0.8333** | **0.6667** | **580.45** | Same as offline hash |
| Invalid Key (`401`) -> Hash Fallback | Subject + Workspace Filtered | **1.0000**\* | **1.0000**\* | **1.0000**\* | **1.0000**\* | **499.23** | 0 |
| Valid Live Gemini Embeddings | Semantic Vector Search | `NOT TESTED` | `NOT TESTED` | `NOT TESTED` | `NOT TESTED` | `N/A` | Requires valid `GEMINI_API_KEY` |

*\*Note: Filtered metrics hit 1.00 solely because each filtered `(workspace_id, subject_id)` partition contained only 1 document.*

**Failure Example Observed (Unfiltered Hash Vectors)**:  
Query `"Where do light-dependent reactions happen in chloroplasts?"` (expected `doc_bio_distractor`) retrieved **`["doc_db_1", "doc_ds_1"]`** (top scores `0.7731`, `0.7628`) — **zero relevant chunks retrieved**, proving SHA-256 fallback vectors (`hashlib.sha256` repeated to 768 dims) are cryptographically pseudo-random and unsuitable for semantic similarity.

---

## 4. Question Generation & Subjective Grading Reliability

1. **Latency Amplification & Silent Heuristic Contamination on API Failure**:
   - In `audit_phase2_rag.py`, 3 generation calls against the `401`-failing key required **`52,673.15 ms` (52.7 seconds)** exhausting retries/fallbacks (`3 retries x 6 candidates`) and then **silently returned synthetic heuristic fallback questions** (`_mock_questions`) instead of surfacing an error.
   - **Observed Broken Output Examples** (from `phase2_rag_ai_eval.json`):
     - `"What is the primary operational role of Every contains?"` (`confidence_score: "0.95"`)
     - `"How is Candidate receives defined in Raft Consensus?"` with generic distractors (`"It serves as a secondary fallback model."`, `"It is constrained to baseline standard parameters."`).
2. **Failure-Mode Handling Matrix (`ai_service.py`)**:
   - **Malformed JSON response (mocked)**: Subjective grader safely caught `JSONDecodeError` and returned `score: null` (`"AI evaluation unavailable; pending manual instructor grading."`). Question generator silently fell back to `_mock_questions` (`2` synthetic items).
   - **Network timeout (`TimeoutError`)**: Subjective grader safely returned `score: null` (`PENDING_MANUAL_REVIEW`); generator fell back to `_mock_questions`.
   - **Empty `GEMINI_API_KEY=""` in Dev Mode**: **Defect** — `evaluate_subjective_answer(..., student_answer="", ...)` returned hardcoded **`score: 4.0 / 5.0`** (`"Good attempt (mocked review)."`).

---

## 5. Recommendations to Unblock Live Phase 2 Evaluation

1. Supply a valid active Google AI Studio / Gemini API key in `.env` (`GEMINI_API_KEY`) and rerun `EduQuizX_Audit_Report/scripts/audit_phase2_rag.py` to measure true Gemini embedding `Precision@K`/`MRR` and blind subjective grading MAE against the 6 human reference marks (`5.0, 2.5, 4.5, 3.5, 0.0, 0.0`).
2. Disable silent `_mock_questions` synthesis when live Gemini API errors occur; return an explicit `503 Service Unavailable` / user warning rather than publishing syntactically broken stems labeled `confidence_score: 0.95`.
3. Never award `4.0/5.0` in offline mock grading when `student_answer.strip() == ""`.
4. Migrate from deprecated `google-generativeai==0.4.1` and `gemini-1.5-flash` OCR model ID to the current `google-genai` SDK.
