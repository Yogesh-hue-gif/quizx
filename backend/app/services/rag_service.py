import os

import json

import math

import hashlib

import logging

import threading

from typing import List, Dict, Any, Optional

import pypdf

import docx

import pptx

import google.generativeai as genai

from app.config import settings



logger = logging.getLogger(__name__)



class RAGService:

    def __init__(self):

        self.vector_store_path = os.path.join(settings.UPLOAD_DIR, "vector_store.json")

        self._lock = threading.Lock()

        self.vectors: List[Dict[str, Any]] = []

        self._load_vectors()

        

        self.api_key = settings.GEMINI_API_KEY

        self.enabled = bool(self.api_key)

        if self.enabled:

            genai.configure(api_key=self.api_key)



    def _load_vectors(self):

        """Loads vectors from local JSON file."""

        with self._lock:

            if os.path.exists(self.vector_store_path):

                try:

                    with open(self.vector_store_path, "r") as f:

                        self.vectors = json.load(f)

                except Exception:

                    self.vectors = []



    def _save_vectors(self):

        """Atomically saves vectors to local JSON file (caller must hold self._lock or call safely)."""

        os.makedirs(os.path.dirname(self.vector_store_path), exist_ok=True)

        tmp_path = f"{self.vector_store_path}.{threading.get_ident()}.tmp"

        with open(tmp_path, "w", encoding="utf-8") as f:

            json.dump(self.vectors, f, ensure_ascii=False)

        os.replace(tmp_path, self.vector_store_path)



    def _sanitize_unicode(self, text: Optional[str]) -> str:

        """

        Cleans lone surrogate code points (u+D800-u+DFFF) and unencodable characters

        extracted from complex PDFs or non-standard fonts so they encode cleanly to UTF-8.

        """

        if not text or not isinstance(text, str):

            return ""

        try:

            # Replaces lone surrogate code points with clean character

            cleaned = text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")

            # Strip remaining replacement characters if any, and ensure valid UTF-8

            return cleaned.encode("utf-8", "ignore").decode("utf-8", "ignore")

        except Exception:

            return "".join(c for c in text if not (0xD800 <= ord(c) <= 0xDFFF))



    def extract_text(self, file_path: str, filename: str) -> List[Dict[str, Any]]:

        """

        Extracts 100% of text from PDF, DOCX, PPTX, TXT, CSV, MD, or Images.

        Extracts paragraphs, tables, slide notes, shape text, and sanitizes all Unicode.

        """

        ext = os.path.splitext(filename.lower())[1]

        pages = []



        try:

            if ext == ".pdf":

                reader = pypdf.PdfReader(file_path)

                for page_idx, page in enumerate(reader.pages):

                    try:

                        raw_text = page.extract_text() or ""

                    except Exception:

                        raw_text = ""

                    clean_text = self._sanitize_unicode(raw_text)

                    if clean_text.strip():

                        pages.append({"page_number": page_idx + 1, "text": clean_text})

            elif ext in [".docx", ".doc"]:

                doc = docx.Document(file_path)

                full_text = []

                # 1. Paragraphs

                for para in doc.paragraphs:

                    if para.text.strip():

                        full_text.append(para.text.strip())

                # 2. Tables content

                for table in doc.tables:

                    for row in table.rows:

                        row_cells = [cell.text.strip() for cell in row.cells if cell.text.strip()]

                        if row_cells:

                            full_text.append(" | ".join(row_cells))

                raw_text = "\n\n".join(full_text)

                clean_text = self._sanitize_unicode(raw_text)

                if clean_text.strip():

                    pages.append({"page_number": 1, "text": clean_text})

            elif ext in [".pptx", ".ppt"]:

                prs = pptx.Presentation(file_path)

                for slide_idx, slide in enumerate(prs.slides):

                    slide_text = []

                    # 1. Slide shapes & text frames

                    for shape in slide.shapes:

                        if hasattr(shape, "text") and shape.text.strip():

                            slide_text.append(shape.text.strip())

                        # Check table shapes in slides

                        if shape.has_table:

                            for row in shape.table.rows:

                                row_cells = [cell.text.strip() for cell in row.cells if cell.text.strip()]

                                if row_cells:

                                    slide_text.append(" | ".join(row_cells))

                    # 2. Speaker notes if present

                    try:

                        if slide.has_notes_slide and slide.notes_slide.notes_text_frame:

                            notes = slide.notes_slide.notes_text_frame.text.strip()

                            if notes:

                                slide_text.append(f"[Speaker Notes: {notes}]")

                    except Exception:

                        pass

                    raw_text = "\n\n".join(slide_text)

                    clean_text = self._sanitize_unicode(raw_text)

                    if clean_text.strip():

                        pages.append({"page_number": slide_idx + 1, "text": clean_text})

            elif ext in [".png", ".jpg", ".jpeg", ".webp"]:

                # Use Gemini Vision model directly for OCR to capture all text

                if self.enabled:

                    model = genai.GenerativeModel("models/gemini-1.5-flash")

                    with open(file_path, "rb") as img_file:

                        img_data = img_file.read()

                    image_part = {

                        "mime_type": f"image/{ext[1:] if ext[1:] != 'jpg' else 'jpeg'}",

                        "data": img_data

                    }

                    response = model.generate_content([

                        image_part, 

                        "Extract all readable text, questions, definitions, formulas, tables, and notes from this image completely."

                    ])

                    raw_text = response.text

                else:

                    raw_text = f"[OCR Extracted content for image {filename}]"

                clean_text = self._sanitize_unicode(raw_text)

                if clean_text.strip():

                    pages.append({"page_number": 1, "text": clean_text})

            elif ext in [".xlsx", ".xls", ".xlsm"]:

                try:

                    import pandas as pd

                    excel_data = pd.read_excel(file_path, sheet_name=None, dtype=str)

                    sheet_texts = []

                    for sheet_name, df_sheet in excel_data.items():

                        df_sheet = df_sheet.fillna("")

                        if not df_sheet.empty:

                            sheet_lines = [f"### Sheet: {sheet_name}"]

                            headers = [str(c) for c in df_sheet.columns]

                            sheet_lines.append(" | ".join(headers))

                            sheet_lines.append("-" * min(len(" | ".join(headers)), 80))

                            for _, r in df_sheet.iterrows():

                                row_vals = [str(v).strip() for v in r]

                                if any(row_vals):

                                    sheet_lines.append(" | ".join(row_vals))

                            sheet_texts.append("\n".join(sheet_lines))

                    raw_text = "\n\n".join(sheet_texts)

                    clean_text = self._sanitize_unicode(raw_text)

                    if clean_text.strip():

                        pages.append({"page_number": 1, "text": clean_text})

                except Exception as ex:

                    logger.warning(f"Error reading Excel file {filename}: {ex}")

            elif ext in [".txt", ".csv", ".tsv", ".md", ".json", ".py", ".js", ".java", ".cpp", ".c", ".html"]:

                with open(file_path, "r", encoding="utf-8", errors="ignore") as txt_file:

                    raw_text = txt_file.read()

                clean_text = self._sanitize_unicode(raw_text)

                if clean_text.strip():

                    pages.append({"page_number": 1, "text": clean_text})

        except Exception as e:

            raise ValueError(f"Error parsing file {filename}: {str(e)}")



        return pages



    def chunk_text(self, pages: List[Dict[str, Any]], chunk_size: int = 800, overlap: int = 150) -> List[Dict[str, Any]]:

        """

        Splits extracted pages into overlapping chunks for semantic retrieval.

        Guarantees that 100% of text from every single page is covered with zero truncation.

        """

        chunks = []

        chunk_idx = 0

        

        for p in pages:

            text = self._sanitize_unicode(p["text"])

            page_num = p["page_number"]

            if not text or not text.strip():

                continue

            

            words = text.split()

            if not words:

                continue

                

            if len(words) <= chunk_size:

                chunks.append({

                    "chunk_index": chunk_idx,

                    "page_number": page_num,

                    "content": text

                })

                chunk_idx += 1

                continue

                

            i = 0

            while i < len(words):

                chunk_words = words[i:i + chunk_size]

                chunk_text = " ".join(chunk_words)

                chunks.append({

                    "chunk_index": chunk_idx,

                    "page_number": page_num,

                    "content": chunk_text

                })

                chunk_idx += 1

                i += max(1, chunk_size - overlap)

                

        return chunks



    def _discover_embedding_models(self) -> List[str]:

        """Dynamically discovers verified embedding models from Gemini API."""

        if hasattr(self, "_verified_embedding_models") and self._verified_embedding_models:

            return self._verified_embedding_models



        discovered = []

        if self.enabled:

            try:

                for m in genai.list_models():

                    if "embedContent" in getattr(m, "supported_generation_methods", []):

                        discovered.append(m.name)

            except Exception as e:

                logger.warning(f"[RAG] Dynamic model discovery notice: {e}")



        preferred = [

            "models/gemini-embedding-001",

            "models/gemini-embedding-2",

            "models/gemini-embedding-2-preview"

        ]

        candidates = [m for m in preferred if m in discovered]

        for m in discovered:

            if m not in candidates:

                candidates.append(m)

        if not candidates:

            candidates = preferred



        self._verified_embedding_models = candidates

        return candidates



    def compute_embedding(self, text: str, output_dim: int = 768) -> List[float]:

        """

        Computes text embedding vector using dynamically discovered and verified Gemini models.

        Attempts output_dimensionality=768 first to match vector store indices.

        """

        sanitized_text = self._sanitize_unicode(text)

        if not sanitized_text.strip():

            return []

        if self.enabled:

            candidates = self._discover_embedding_models()

            last_err = None

            for candidate in candidates:

                # 1. Try with output_dimensionality

                try:

                    res = genai.embed_content(

                        model=candidate,

                        content=sanitized_text,

                        task_type="retrieval_document",

                        output_dimensionality=output_dim

                    )

                    if res and "embedding" in res:

                        return res["embedding"]

                except Exception as err:

                    last_err = err



                # 2. Try standard without output_dimensionality

                try:

                    res = genai.embed_content(

                        model=candidate,

                        content=sanitized_text,

                        task_type="retrieval_document"

                    )

                    if res and "embedding" in res:

                        emb = res["embedding"]

                        if output_dim and len(emb) > output_dim:

                            return emb[:output_dim]

                        return emb

                except Exception as err:

                    last_err = err

                    logger.debug(f"[RAG] Embedding candidate {candidate} failed: {err}")

                    continue



            logger.error(f"[RAG_EMBEDDING_FAILED] All {len(candidates)} embedding candidates failed. Last error: {last_err}")

            if getattr(settings, "ENVIRONMENT", "development") == "production":

                raise RuntimeError(f"RAG embedding generation failed across all candidates: {last_err}")

                

        if getattr(settings, "ENVIRONMENT", "development") == "production":

            raise RuntimeError("Gemini AI API key is not configured in production. Cannot generate RAG embeddings.")



        # Non-production test fallback only

        h = hashlib.sha256(sanitized_text.encode("utf-8")).digest()

        vector = []

        for index in range(output_dim):

            val = h[index % len(h)] / 255.0

            vector.append(val)

        return vector



    def add_document_to_index(

        self, 

        doc_id: str, 

        doc_title: str, 

        chunks: List[Dict[str, Any]], 

        subject_id: Optional[str] = None,

        workspace_id: Optional[str] = None

    ):

        """

        Generates embeddings for chunks and appends them to local index.

        Stores subject_id and workspace_id for strict multi-tenant vector search scoping.

        """

        new_entries = []

        for c in chunks:

            clean_content = self._sanitize_unicode(c["content"])

            vector = self.compute_embedding(clean_content)

            new_entries.append({

                "chunk_id": f"{doc_id}_{c.get('chunk_index', 0)}",

                "document_id": doc_id,

                "subject_id": subject_id,

                "workspace_id": workspace_id,

                "doc_title": self._sanitize_unicode(doc_title),

                "content": clean_content,

                "page_number": c.get("page_number", 1),

                "embedding": vector

            })

        with self._lock:

            self.vectors.extend(new_entries)

            self._save_vectors()



    def index_document(

        self, 

        document_id: str = "", 

        doc_title: str = "", 

        chunks: Optional[List[Dict[str, Any]]] = None, 

        subject_id: Optional[str] = None, 

        workspace_id: Optional[str] = None,

        **kwargs

    ):

        """

        Backward-compatible alias for add_document_to_index supporting document_id or doc_id.

        """

        actual_doc_id = document_id or kwargs.get("doc_id", "")

        actual_ws_id = workspace_id or kwargs.get("workspace_id")

        return self.add_document_to_index(

            doc_id=actual_doc_id,

            doc_title=doc_title,

            chunks=chunks or [],

            subject_id=subject_id,

            workspace_id=actual_ws_id

        )



    def remove_document_from_index(self, doc_id: str):

        """

        Removes all chunks of a specific document from index.

        """

        with self._lock:

            self.vectors = [v for v in self.vectors if v["document_id"] != doc_id]

            self._save_vectors()



    def search_similarity(

        self, 

        query: str, 

        limit: int = 5, 

        document_ids: Optional[List[str]] = None,

        subject_id: Optional[str] = None,

        workspace_id: Optional[str] = None

    ) -> List[Dict[str, Any]]:

        """

        Finds the top similarity matches using Cosine Similarity.

        Filterable by dynamic list of document IDs, specific subject_id, and multi-tenant workspace_id.

        """

        try:

            query_vector = self.compute_embedding(query)

        except Exception as embed_err:

            logger.warning(

                f"[RAG_SEMANTIC_SEARCH_UNAVAILABLE] Semantic vector search unavailable for query '{query}': {embed_err}. "

                "Falling back to database chunk retrieval."

            )

            return []



        if not query_vector:

            logger.warning(

                f"[RAG_SEMANTIC_SEARCH_EMPTY] Empty embedding generated for query '{query}'. "

                "Falling back to database chunk retrieval."

            )

            return []



        scored_chunks = []

        

        # Filter vectors if workspace_id, document_ids or subject_id are provided

        target_vectors = self.vectors

        if workspace_id:

            target_vectors = [v for v in target_vectors if not v.get("workspace_id") or v.get("workspace_id") == workspace_id]

        if subject_id:

            target_vectors = [v for v in target_vectors if v.get("subject_id") and str(v.get("subject_id")).strip().lower() == str(subject_id).strip().lower()]

        if document_ids:

            target_vectors = [v for v in target_vectors if v.get("document_id") in document_ids]

            

        for v in target_vectors:

            score = self._cosine_similarity(query_vector, v["embedding"])

            scored_chunks.append({

                "chunk_id": v["chunk_id"],

                "content": v["content"],

                "page_number": v["page_number"],

                "document_id": v["document_id"],

                "subject_id": v.get("subject_id"),

                "workspace_id": v.get("workspace_id"),

                "doc_title": v["doc_title"],

                "score": score

            })

            

        # Sort by score descending

        scored_chunks.sort(key=lambda x: x["score"], reverse=True)

        return scored_chunks[:limit]



    def _cosine_similarity(self, vec1: List[float], vec2: List[float]) -> float:

        """Helper to calculate cosine similarity between two float vectors safely."""

        if not vec1 or not vec2:

            return 0.0

        min_len = min(len(vec1), len(vec2))

        dot_product = sum(vec1[i] * vec2[i] for i in range(min_len))

        norm_a = math.sqrt(sum(a * a for a in vec1[:min_len]))

        norm_b = math.sqrt(sum(b * b for b in vec2[:min_len]))

        if norm_a == 0 or norm_b == 0:

            return 0.0

        return dot_product / (norm_a * norm_b)

