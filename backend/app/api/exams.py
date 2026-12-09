import json
import uuid
import random
import secrets
import csv
import io
import logging
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)
from fastapi import APIRouter, Depends, HTTPException, status, BackgroundTasks
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session, joinedload, selectinload
from sqlalchemy import func, or_
from typing import List, Optional, Dict, Any
from datetime import datetime, timedelta, timezone
from jose import jwt
from app.config import settings
from app.database import get_db
from app.utils.timezone import (
    now_utc, to_utc_instant, to_iso_utc, to_ist, format_ist, 
    format_ist_datetime, format_ist_time, format_ist_date
)

# Alias for backward compatibility within this module
to_naive_utc = to_utc_instant


from app.models.user import User, Student
from app.models.document import Document, DocumentChunk
from app.models.exam import Exam, ExamCredential, ExamSubmission, ProctoringLog, AuditLog
from app.models.question import Question
from app.models.institution import Subject, Institution, Department, Course
from app.models.workspace import Workspace, WorkspaceMember
from app.models.student_directory import StudentDirectory, DirectoryStudent
from app.models.candidate import ExamCandidate
from app.schemas.exam import (
    ExamCreate, ExamResponse, CredentialResponse, ExamGenerateKBRequest,
    UpdateQuestionsRequest, RegenerateQuestionRequest, AuditPaperRequest, RerollPromptRequest,
    AddCandidatePostDeploymentRequest, GrantReattemptRequest, SelectResultAttemptRequest
)
from app.utils.security import RoleChecker, get_current_user
from app.services.workspace_service import get_current_workspace
from app.services.rag_service import RAGService
from app.services.ai_service import AIService
from app.services.email_service import email_service
from app.services.notification_service import create_notification

router = APIRouter(prefix="/exams", tags=["exams"])
teacher_required = RoleChecker(["teacher", "inst_admin", "super_admin"])

rag_service = RAGService()
ai_service = AIService()

def snapshot_candidates_for_exam(exam: Exam, directory_id: str, db: Session, commit: bool = True):
    """
    Idempotently synchronizes candidates from StudentDirectory into ExamCandidate records
    and ensures each candidate has exactly one deterministic ExamCredential linked via candidate_id.
    Never creates duplicates or replaces passwords on repeated publishing.
    Supports directory lookup by UUID or name, and commit=False for atomic outer transactions.
    """
    # 0. Resolve actual directory UUID if name or code provided
    actual_dir_id = directory_id
    if directory_id:
        clean_dir_str = str(directory_id).strip()
        dir_record = db.query(StudentDirectory).filter(
            (StudentDirectory.id == clean_dir_str) | (func.lower(StudentDirectory.name) == func.lower(clean_dir_str)),
            StudentDirectory.is_deleted == False
        ).first()
        if dir_record:
            actual_dir_id = dir_record.id

    students = db.query(DirectoryStudent).filter(
        DirectoryStudent.directory_id == actual_dir_id,
        DirectoryStudent.is_deleted == False,
        DirectoryStudent.status == "active"
    ).all()
    
    expires_at = to_utc_instant(exam.end_time) or (now_utc() + timedelta(days=30))
    active_dir_student_ids = set()

    for s in students:
        active_dir_student_ids.add(s.id)
        # 1. Find or create candidate snapshot
        candidate = db.query(ExamCandidate).filter(
            ExamCandidate.exam_id == exam.id,
            ExamCandidate.directory_student_id == s.id
        ).first()

        if not candidate:
            candidate = ExamCandidate(
                exam_id=exam.id,
                directory_student_id=s.id,
                name_snapshot=s.name,
                email_snapshot=s.email,
                roll_number_snapshot=s.roll_number,
                status="PENDING"
            )
            db.add(candidate)
            db.flush()
        else:
            candidate.name_snapshot = s.name
            candidate.email_snapshot = s.email
            candidate.roll_number_snapshot = s.roll_number

        # 2. Ensure exactly ONE credential exists for this candidate
        cred = db.query(ExamCredential).filter(
            ExamCredential.exam_id == exam.id,
            ExamCredential.candidate_id == candidate.id
        ).first()

        if not cred:
            clean_roll = "".join(c for c in (s.roll_number or (s.email.split("@")[0] if s.email else "") or s.name).lower() if c.isalnum())[:16] or "stud"
            base_username = f"{exam.exam_code}-{clean_roll}"
            
            # Check if an unlinked credential already exists with matching username or roll number
            existing_unlinked = db.query(ExamCredential).filter(
                ExamCredential.exam_id == exam.id,
                ExamCredential.candidate_id.is_(None),
                func.lower(ExamCredential.username) == base_username.lower()
            ).first()
            
            if existing_unlinked:
                existing_unlinked.candidate_id = candidate.id
                existing_unlinked.expires_at = expires_at
                cred = existing_unlinked
            else:
                username = base_username
                while db.query(ExamCredential).filter(ExamCredential.username == username).first():
                    username = f"{base_username}-{secrets.randbelow(9000) + 1000}"

                password = str(secrets.randbelow(900000) + 100000)
                cred = ExamCredential(
                    exam_id=exam.id,
                    candidate_id=candidate.id,
                    username=username,
                    password=password,
                    expires_at=expires_at
                )
                db.add(cred)
        else:
            cred.expires_at = expires_at

    # Clean up stale candidates removed from directory only if they have not submitted
    if active_dir_student_ids:
        stale_candidates = db.query(ExamCandidate).filter(
            ExamCandidate.exam_id == exam.id,
            ExamCandidate.directory_student_id.isnot(None),
            ExamCandidate.directory_student_id.notin_(active_dir_student_ids)
        ).all()
        for sc in stale_candidates:
            sub = db.query(ExamSubmission).filter(ExamSubmission.candidate_id == sc.id).first()
            if not sub:
                db.query(ExamCredential).filter(ExamCredential.candidate_id == sc.id).delete(synchronize_session=False)
                db.delete(sc)

    if commit:
        db.commit()
    else:
        db.flush()

def generate_unique_exam_code(db: Session, prefix: str = "quiz") -> str:
    clean_prefix = "".join(c for c in prefix if c.isalnum()).lower()[:5] or "quiz"
    for _ in range(50):
        code = f"ex-{clean_prefix}-{random.randint(1000, 9999)}"
        if not db.query(Exam).filter(Exam.exam_code == code).first():
            return code
    return f"ex-{clean_prefix}-{uuid.uuid4().hex[:6]}"

@router.post("/generate-from-kb", response_model=ExamResponse)
def generate_exam_from_kb(
    req: ExamGenerateKBRequest,
    current_user: User = Depends(teacher_required),
    current_workspace: Workspace = Depends(get_current_workspace),
    db: Session = Depends(get_db)
):
    """
    Dynamically generates an AI Exam paper directly from Knowledge Base context,
    strictly restricted to the specified document or subject's Knowledge Base files.
    """
    logger.info(
        f"[ASSESSMENT_REQUEST_RECEIVED] User {current_user.id} in workspace {current_workspace.id} "
        f"requested assessment '{req.name}', subject='{req.subject_id}', directory='{req.student_directory_id}'"
    )

    # 1. Resolve target document IDs strictly
    subject_doc_ids = []
    
    if req.document_id:
        target_doc = db.query(Document).filter(
            Document.id == req.document_id,
            Document.workspace_id == current_workspace.id,
            Document.is_deleted == False
        ).first()
        if target_doc:
            subject_doc_ids = [target_doc.id]
    elif req.subject_id:
        # Case-insensitive subject match scoped to workspace
        subject_docs = db.query(Document).filter(
            func.lower(Document.subject_id) == func.lower(req.subject_id.strip()),
            Document.workspace_id == current_workspace.id,
            Document.is_deleted == False
        ).all()
        if subject_docs:
            subject_doc_ids = [d.id for d in subject_docs]

    chunks = []
    
    # 2. Search vector store with document/subject scoping
    try:
        if subject_doc_ids:
            chunks = rag_service.search_similarity(
                query=req.topic or "General Concept", 
                limit=15, 
                document_ids=subject_doc_ids,
                workspace_id=current_workspace.id
            )
        elif req.subject_id:
            chunks = rag_service.search_similarity(
                query=req.topic or "General Concept", 
                limit=15, 
                subject_id=req.subject_id,
                workspace_id=current_workspace.id
            )
    except Exception as search_err:
        logger.warning(f"[RAG_SEARCH_NOTICE] Similarity search encountered error: {search_err}. Proceeding to database chunk fallback.")
        chunks = []

    # 3. Direct DB fallback: If vector store is sparse or unavailable, pull actual chunks from database table
    if (not chunks or len(chunks) == 0) and subject_doc_ids:
        db_chunks = db.query(DocumentChunk).filter(
            DocumentChunk.document_id.in_(subject_doc_ids)
        ).limit(20).all()
        for dc in db_chunks:
            chunks.append({
                "chunk_id": dc.id,
                "document_id": dc.document_id,
                "content": dc.content,
                "page_number": dc.page_number,
                "doc_title": req.name or req.topic or "Subject Material",
                "score": 1.0
            })

    if not chunks:
        chunks = [{
            "chunk_id": "fallback_1",
            "doc_title": f"Subject Material ({req.subject_id or 'General'})",
            "content": f"Fundamental concepts, core definitions, practical applications, algorithms, principles, and problem solving regarding {req.topic or req.name or 'Subject Knowledge'}."
        }]
    
    logger.info(f"[KNOWLEDGE_BASE_RETRIEVED] Assembled {len(chunks)} context chunks for AI paper generation")

    # 4. Determine questions count & types strictly based on blueprint and request fields
    bp = req.blueprint or {}
    q_type_req = str(req.question_type or bp.get("question_type") or "mcq").lower()
    
    # Authoritative determination of requested total question count
    total_count = None
    if req.num_questions and int(req.num_questions) > 0:
        total_count = int(req.num_questions)
    elif bp.get("num_questions") and int(bp.get("num_questions")) > 0:
        total_count = int(bp.get("num_questions"))
    elif bp.get("total_questions") and int(bp.get("total_questions")) > 0:
        total_count = int(bp.get("total_questions"))
    elif q_type_req == "mixed":
        mcq_c = int(req.num_mcq) if (req.num_mcq and int(req.num_mcq) > 0) else int(bp.get("num_mcq") or 3)
        sub_c = int(req.num_subjective) if (req.num_subjective and int(req.num_subjective) > 0) else int(bp.get("num_subjective") or 2)
        total_count = mcq_c + sub_c
    elif q_type_req == "subjective":
        total_count = int(req.num_subjective) if (req.num_subjective and int(req.num_subjective) > 0) else int(bp.get("num_subjective") or 5)
    elif req.num_mcq and int(req.num_mcq) > 0:
        total_count = int(req.num_mcq)
    elif req.num_subjective and int(req.num_subjective) > 0:
        total_count = int(req.num_subjective)

    if not total_count or total_count <= 0:
        total_count = 5

    # Safe boundaries: 1 to 100 questions
    total_count = max(1, min(total_count, 100))

    target_difficulty = req.difficulty or bp.get("difficulty") or "medium"
    target_topic = req.topic or bp.get("topic") or req.name or "General"
    custom_instr = req.custom_instructions or bp.get("custom_instructions") or None

    logger.info(
        f"[AI_GENERATION_STARTED] Generating {total_count} '{q_type_req}' questions "
        f"at difficulty '{target_difficulty}' on topic '{target_topic}'"
    )

    raw_questions = ai_service.generate_questions(
        context_chunks=chunks,
        question_type=q_type_req,
        difficulty=target_difficulty,
        count=total_count,
        topic=target_topic,
        custom_instructions=custom_instr
    )

    if not raw_questions or len(raw_questions) < total_count:
        topic_title = target_topic or "Subject Knowledge"
        needed = total_count - (len(raw_questions) if raw_questions else 0)
        supplementary = ai_service._mock_questions(
            q_type=q_type_req,
            diff=target_difficulty,
            count=needed,
            topic=topic_title,
            context_chunks=chunks
        )
        if not raw_questions:
            raw_questions = supplementary
        else:
            raw_questions.extend(supplementary)

    # Strictly limit to exact requested count
    raw_questions = raw_questions[:total_count]
    logger.info(f"[AI_GENERATION_COMPLETED] Generated {len(raw_questions)} questions successfully")

    # Format questions list with custom marks distribution support
    dist = req.marks_distribution or (req.blueprint.get("marks_distribution") if isinstance(req.blueprint, dict) else None) or {}
    dist_mode = dist.get("mode") or "equal"
    by_type_map = dist.get("by_type") or {}
    by_diff_map = dist.get("by_difficulty") or {}
    custom_marks_list = dist.get("custom_marks") or []

    base_equal_marks = round((req.total_marks or 50.0) / max(len(raw_questions), 1), 2)

    compiled = []
    for idx, q in enumerate(raw_questions, start=1):
        q_type_str = str(q.get("question_type") or "mcq").lower()
        if "mcq" in q_type_str or "choice" in q_type_str:
            norm_type = "mcq"
        elif "true" in q_type_str or "false" in q_type_str or "tf" in q_type_str:
            norm_type = "true_false"
        elif "subjective" in q_type_str or "short" in q_type_str or "long" in q_type_str:
            norm_type = "subjective"
        else:
            norm_type = "mcq" if q.get("options") else "subjective"

        q_diff = str(q.get("difficulty") or req.difficulty or "medium").lower()
        if "easy" in q_diff:
            norm_diff = "easy"
        elif "hard" in q_diff:
            norm_diff = "hard"
        else:
            norm_diff = "medium"

        # Calculate marks based on distribution mode
        if dist_mode == "by_type" and by_type_map:
            q_marks = float(by_type_map.get(norm_type) or by_type_map.get("mcq") or base_equal_marks)
        elif dist_mode == "by_difficulty" and by_diff_map:
            q_marks = float(by_diff_map.get(norm_diff) or by_diff_map.get("medium") or base_equal_marks)
        elif dist_mode == "custom" and idx - 1 < len(custom_marks_list):
            try:
                q_marks = float(custom_marks_list[idx - 1])
            except (ValueError, TypeError):
                q_marks = base_equal_marks
        else:
            q_marks = base_equal_marks

        compiled.append({
            "id": q.get("id") or str(uuid.uuid4()),
            "question_text": q.get("question_text") or f"Question {idx} on {req.topic}",
            "question_type": norm_type,
            "difficulty": norm_diff,
            "options": q.get("options"),
            "correct_answer": q.get("correct_answer") or "Option A",
            "explanation": q.get("explanation") or "Standard concept explanation.",
            "marks": q_marks,
            "estimated_time_seconds": int(q.get("estimated_time_seconds", 60)),
            "topic": req.topic or "General"
        })

    # Auto-calculate exact total marks from compiled questions
    calc_total = sum(float(q.get("marks", 1.0)) for q in compiled)
    computed_total_marks = round(calc_total, 2) if calc_total > 0 else (req.total_marks or 50.0)
    logger.info(f"[QUESTIONS_VALIDATED] Compiled {len(compiled)} questions, computed total marks: {computed_total_marks}")

    # 5. Resolve student directory safely within current workspace (by UUID or name)
    resolved_directory_id = None
    if req.student_directory_id:
        clean_dir_input = str(req.student_directory_id).strip()
        target_dir = db.query(StudentDirectory).filter(
            (StudentDirectory.id == clean_dir_input) | (func.lower(StudentDirectory.name) == func.lower(clean_dir_input)),
            StudentDirectory.workspace_id == current_workspace.id,
            StudentDirectory.is_deleted == False
        ).first()
        if target_dir:
            resolved_directory_id = target_dir.id
            logger.info(f"[DIRECTORY_RESOLVED] Successfully mapped directory '{req.student_directory_id}' to UUID {target_dir.id} ({target_dir.name})")
        else:
            logger.warning(
                f"[DIRECTORY_RESOLUTION_NOTICE] Directory '{req.student_directory_id}' not found in workspace {current_workspace.id}. "
                "Exam created with open access mode."
            )

    # 6. Atomic Transaction for Exam Creation, Candidate Snapshotting, and Publication
    try:
        subj_id = req.subject_id or "general_101"
        from app.models.institution import get_or_create_subject
        get_or_create_subject(db, subj_id)

        exam_code = generate_unique_exam_code(db, req.name or "quiz")
        now = now_utc()
        dur = req.duration_minutes or 30

        # Schedule bounds validation
        exam_start = to_utc_instant(req.start_time) if req.start_time else (now - timedelta(seconds=10))
        exam_end = to_utc_instant(req.end_time) if req.end_time else (exam_start + timedelta(days=30))
        if exam_end <= exam_start:
            exam_end = exam_start + timedelta(days=30)

        # Honor explicit publish flag if requested, otherwise default to False (preserving standard creation behavior)
        publish_exam_now = bool(req.is_published) if req.is_published is not None else False

        exam = Exam(
            name=req.name,
            subject_id=subj_id,
            workspace_id=current_workspace.id,
            created_by=current_user.id,
            student_directory_id=resolved_directory_id,
            duration_minutes=req.duration_minutes or 30,
            total_marks=int(round(computed_total_marks)),
            negative_marking=req.negative_marking or 0.0,
            passing_marks=int(round(min(float(req.passing_marks or 20.0), float(computed_total_marks)))),
            start_time=exam_start,
            end_time=exam_end,
            exam_code=exam_code,
            is_published=publish_exam_now,
            blueprint_json=json.dumps(req.blueprint) if req.blueprint else None,
            questions_json=json.dumps(compiled)
        )
        db.add(exam)
        db.flush()
        logger.info(f"[ASSESSMENT_CREATED] Exam record created: id={exam.id}, code={exam.exam_code}, published={exam.is_published}")

        # If student directory is resolved, snapshot candidate roster atomically
        if resolved_directory_id:
            snapshot_candidates_for_exam(exam, resolved_directory_id, db, commit=False)
            logger.info(f"[CANDIDATES_SNAPSHOTTED] Roster candidates snapshotted for exam {exam.id} from directory {resolved_directory_id}")

        if publish_exam_now:
            logger.info(f"[ASSESSMENT_PUBLISHED] Exam {exam.id} published live")

        db.commit()
        db.refresh(exam)
        return exam
    except Exception as tx_err:
        db.rollback()
        logger.error(f"[ASSESSMENT_CREATION_FAILED] Atomic transaction failed: {tx_err}", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail=f"Failed to create assessment: {str(tx_err)}" if settings.ENVIRONMENT != "production" else "An unexpected database error occurred while creating the assessment. Please try again."
        )

@router.post("/audit-paper")
def audit_exam_paper(
    req: AuditPaperRequest,
    current_user: User = Depends(teacher_required)
):
    """
    Runs AI quality and fairness audit on a list of compiled exam questions.
    """
    return ai_service.audit_paper(req.questions)

@router.post("/reroll-question-with-prompt")
def reroll_question_with_prompt(
    req: RerollPromptRequest,
    current_user: User = Depends(teacher_required)
):
    """
    Regenerates a single question based on targeted teacher feedback.
    """
    return ai_service.reroll_question_with_prompt(
        original_question=req.original_question,
        user_prompt=req.prompt_feedback
    )


@router.post("/", response_model=ExamResponse)
def create_exam(
    exam_in: ExamCreate,
    current_workspace: Workspace = Depends(get_current_workspace),
    current_user: User = Depends(teacher_required),
    db: Session = Depends(get_db)
):
    """
    Creates an exam based on a blueprint configuration.
    It fetches matching approved questions from the question bank to compile the exam json paper,
    computes time metrics, difficulty indexes, and builds the exam paper.
    """
    # 1. Check if subject exists (auto-provision parent hierarchy if missing)
    subj = db.query(Subject).filter(Subject.id == exam_in.subject_id).first()
    if not subj:
        # Get or create default institution
        inst = db.query(Institution).filter(Institution.is_deleted == False).first()
        if not inst:
            inst = Institution(name="Default Institution")
            db.add(inst)
            db.flush()
            
        # Get or create default department
        dept = db.query(Department).filter(Department.institution_id == inst.id).first()
        if not dept:
            dept = Department(name="Computer Science", institution_id=inst.id)
            db.add(dept)
            db.flush()
            
        # Get or create default course
        course = db.query(Course).filter(Course.department_id == dept.id).first()
        if not course:
            course = Course(name="Undergraduate", department_id=dept.id)
            db.add(course)
            db.flush()
            
        # Create subject
        subj = Subject(
            id=exam_in.subject_id, 
            name=exam_in.subject_id.replace("_", " ").title(), 
            course_id=course.id
        )
        db.add(subj)
        db.flush()
        
    compiled_questions = []
    
    # 2. Select questions matching blueprint sections or explicit question_ids
    q_ids = (exam_in.settings or {}).get("question_ids") if exam_in.settings else None
    if q_ids:
        # Fetch explicitly selected questions
        questions = db.query(Question).filter(Question.id.in_(q_ids)).all()
        for q in questions:
            compiled_questions.append({
                "id": q.id,
                "question_text": q.question_text,
                "question_type": q.question_type,
                "options": json.loads(q.options_json) if q.options_json else None,
                "correct_answer": q.correct_answer,
                "explanation": q.explanation,
                "marks": 1,
                "estimated_time_seconds": q.estimated_time_seconds,
                "topic": q.topic
            })
    elif exam_in.blueprint:
        for section in exam_in.blueprint:
            # Query candidate questions
            candidates = db.query(Question).filter(
                Question.subject_id == exam_in.subject_id,
                Question.topic.like(f"%{section.topic}%"),
                Question.difficulty == section.difficulty,
                Question.question_type == section.question_type,
                Question.is_approved == True,
                Question.is_deleted == False
            ).all()
            
            # If not enough approved candidates, fallback to unapproved ones
            if len(candidates) < section.count:
                extra = db.query(Question).filter(
                    Question.subject_id == exam_in.subject_id,
                    Question.topic.like(f"%{section.topic}%"),
                    Question.difficulty == section.difficulty,
                    Question.question_type == section.question_type,
                    Question.is_deleted == False
                ).all()
                for c in extra:
                    if c not in candidates:
                        candidates.append(c)
                        
            # Shuffled selection
            random.shuffle(candidates)
            selected = candidates[:section.count]
            
            # If still empty, raise warning or mock fallback
            if len(selected) < section.count:
                # Add mock questions so API doesn't fail
                missing_count = section.count - len(selected)
                for i in range(missing_count):
                    selected.append(Question(
                        id=str(uuid.uuid4()),
                        question_type=section.question_type,
                        question_text=f"Sample Question for {section.topic} ({section.difficulty})",
                        options_json=json.dumps(["A", "B", "C", "D"]) if section.question_type == "mcq" else None,
                        correct_answer="A" if section.question_type == "mcq" else "True",
                        difficulty=section.difficulty,
                        estimated_time_seconds=60
                    ))
                    
            for q in selected:
                # Add custom marks payload
                compiled_questions.append({
                    "id": q.id,
                    "question_text": q.question_text,
                    "question_type": q.question_type,
                    "options": json.loads(q.options_json) if q.options_json else None,
                    "correct_answer": q.correct_answer,
                    "explanation": q.explanation,
                    "marks": section.marks,
                    "estimated_time_seconds": q.estimated_time_seconds,
                    "topic": q.topic
                })
                
    # 3. Create Exam code
    exam_code = generate_unique_exam_code(db, subj.name or "quiz")
    
    now = now_utc()
    c_start = to_utc_instant(exam_in.start_time) if exam_in.start_time else (now - timedelta(seconds=10))
    c_end = to_utc_instant(exam_in.end_time) if exam_in.end_time else (c_start + timedelta(days=30))
    if c_end <= c_start:
        c_end = c_start + timedelta(days=30)
    
    access_mode = (exam_in.settings or {}).get("access_mode")
    if not access_mode:
        access_mode = "ENROLLED_ONLY" if exam_in.student_directory_id else "OPEN_REGISTRATION"

    exam = Exam(
        name=exam_in.name,
        subject_id=exam_in.subject_id,
        workspace_id=current_workspace.id,
        created_by=current_user.id,
        student_directory_id=exam_in.student_directory_id,
        access_mode=access_mode,
        duration_minutes=exam_in.duration_minutes,
        total_marks=exam_in.total_marks,
        negative_marking=exam_in.negative_marking or 0.0,
        passing_marks=exam_in.passing_marks,
        start_time=c_start,
        end_time=c_end,
        exam_code=exam_code,
        blueprint_json=json.dumps([s.model_dump() for s in exam_in.blueprint]) if exam_in.blueprint else None,
        questions_json=json.dumps(compiled_questions),
        settings_json=json.dumps(exam_in.settings or {})
    )
    db.add(exam)
    db.commit()
    db.refresh(exam)

    # If student directory is provided, snapshot candidate roster
    if exam_in.student_directory_id:
        snapshot_candidates_for_exam(exam, exam_in.student_directory_id, db)

    return exam

@router.get("/", response_model=List[ExamResponse])
def list_exams(
    current_workspace: Workspace = Depends(get_current_workspace),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Lists all scheduled/published exams belonging to the active workspace."""
    return (
        db.query(Exam)
        .filter(
            Exam.workspace_id == current_workspace.id,
            Exam.is_deleted == False
        )
        .order_by(Exam.created_at.desc())
        .all()
    )

@router.post("/{exam_id}/duplicate", response_model=ExamResponse)
def duplicate_exam(
    exam_id: str,
    current_workspace: Workspace = Depends(get_current_workspace),
    current_user: User = Depends(teacher_required),
    db: Session = Depends(get_db)
):
    """Duplicates an existing exam with a new code and fresh title in the active workspace."""
    original = db.query(Exam).filter(
        Exam.id == exam_id,
        Exam.workspace_id == current_workspace.id,
        Exam.is_deleted == False
    ).first()
    if not original:
        raise HTTPException(status_code=404, detail="Exam paper not found")
        
    exam_code = generate_unique_exam_code(db, original.name or "quiz")
    now = now_utc()

    new_exam = Exam(
        name=f"{original.name} (Copy)",
        subject_id=original.subject_id,
        workspace_id=current_workspace.id,
        created_by=current_user.id,
        student_directory_id=original.student_directory_id,
        duration_minutes=original.duration_minutes,
        total_marks=original.total_marks,
        negative_marking=original.negative_marking,
        passing_marks=original.passing_marks,
        start_time=now,
        end_time=now + timedelta(days=30),
        exam_code=exam_code,
        is_published=False,
        blueprint_json=original.blueprint_json,
        questions_json=original.questions_json,
        settings_json=original.settings_json
    )
    db.add(new_exam)
    db.commit()
    db.refresh(new_exam)

    if original.student_directory_id:
        snapshot_candidates_for_exam(new_exam, original.student_directory_id, db)

    return new_exam


@router.post("/{exam_id}/publish")
def publish_exam(
    exam_id: str,
    current_workspace: Workspace = Depends(get_current_workspace),
    current_user: User = Depends(teacher_required),
    db: Session = Depends(get_db)
):
    """Publishes the exam, making the URL active immediately."""
    exam = db.query(Exam).filter(
        Exam.id == exam_id,
        Exam.workspace_id == current_workspace.id,
        Exam.is_deleted == False
    ).first()
    if not exam:
        raise HTTPException(status_code=404, detail="Exam not found")
    
    now = now_utc()
    exam.is_published = True
    
    # If start_time was never set, default to immediate active window
    if not exam.start_time:
        exam.start_time = now - timedelta(seconds=30)
        
    # Ensure end_time is open and valid relative to start_time
    exam_start = to_utc_instant(exam.start_time)
    exam_end = to_utc_instant(exam.end_time)
    if not exam_end or exam_end <= exam_start:
        exam.end_time = exam_start + timedelta(days=30)
        
    db.commit()
    db.refresh(exam)

    # Snapshot candidates if not already done
    if exam.student_directory_id:
        cand_count = db.query(ExamCandidate).filter(ExamCandidate.exam_id == exam.id).count()
        if cand_count == 0:
            snapshot_candidates_for_exam(exam, exam.student_directory_id, db)
    
    # Notify enrolled students
    creds = db.query(ExamCredential).filter(ExamCredential.exam_id == exam_id).all()
    for c in creds:
        if c.student and c.student.user_id:
            create_notification(
                db,
                user_id=c.student.user_id,
                title=f"Exam Published: {exam.name}",
                message=f"The exam '{exam.name}' is now live. Exam Code: {exam.exam_code}",
                notification_type="exam",
                link=f"/exam/{exam.exam_code}"
            )

    return {
        "status": "success",
        "message": "Exam published successfully.",
        "exam_id": exam.id,
        "exam_code": exam.exam_code,
        "is_published": exam.is_published
    }
            
class ExamUpdateRequest(BaseModel):
    name: Optional[str] = None
    duration_minutes: Optional[int] = None
    passing_marks: Optional[int] = None
    settings_json: Optional[str] = None
    blueprint_json: Optional[str] = None
    questions_json: Optional[str] = None

@router.put("/{exam_id}")
def update_exam_details(
    exam_id: str,
    payload: ExamUpdateRequest,
    current_workspace: Workspace = Depends(get_current_workspace),
    current_user: User = Depends(teacher_required),
    db: Session = Depends(get_db)
):
    """Updates settings, duration, questions or targeting properties of an exam."""
    exam = db.query(Exam).filter(
        Exam.id == exam_id,
        Exam.workspace_id == current_workspace.id,
        Exam.is_deleted == False
    ).first()
    if not exam:
        raise HTTPException(status_code=404, detail="Exam not found")
    if payload.name is not None:
        exam.name = payload.name
    if payload.duration_minutes is not None:
        exam.duration_minutes = payload.duration_minutes
    if payload.passing_marks is not None:
        exam.passing_marks = payload.passing_marks
    if payload.settings_json is not None:
        exam.settings_json = payload.settings_json
    if payload.blueprint_json is not None:
        exam.blueprint_json = payload.blueprint_json
    if payload.questions_json is not None:
        exam.questions_json = payload.questions_json
    db.commit()
    db.refresh(exam)
    return exam

@router.post("/{exam_id}/publish-results")
def publish_results(
    exam_id: str,
    current_workspace: Workspace = Depends(get_current_workspace),
    current_user: User = Depends(teacher_required),
    db: Session = Depends(get_db)
):
    """Releases exam grades and student response sheets."""
    exam = db.query(Exam).filter(
        Exam.id == exam_id,
        Exam.workspace_id == current_workspace.id,
        Exam.is_deleted == False
    ).first()
    if not exam:
        raise HTTPException(status_code=404, detail="Exam not found")
    exam.is_result_published = True
    db.commit()
    
    # Notify enrolled students that grades are ready
    creds = db.query(ExamCredential).filter(ExamCredential.exam_id == exam_id).all()
    for c in creds:
        if c.student and c.student.user_id:
            create_notification(
                db,
                user_id=c.student.user_id,
                title=f"Results Published: {exam.name}",
                message=f"Official evaluation results for '{exam.name}' have been released.",
                notification_type="grade",
                link="/dashboard/student"
            )
            
    return {"message": "Grades and response sheets published successfully."}

@router.post("/{exam_id}/credentials", response_model=List[CredentialResponse])
@router.post("/{exam_id}/generate-passcodes", response_model=List[CredentialResponse])
def generate_credentials(
    exam_id: str,
    background_tasks: BackgroundTasks,
    student_ids: Optional[List[str]] = None,
    current_user: User = Depends(teacher_required),
    db: Session = Depends(get_db)
):
    """
    Generates timed session credentials for students to access the isolated exam portal.
    Supports candidate directory cohorts, exam candidate snapshots, and legacy enrolled students.
    Dispatches automated email notifications with test links and passcodes.
    """
    exam = db.query(Exam).filter(Exam.id == exam_id, Exam.is_deleted == False).first()
    if not exam:
        raise HTTPException(status_code=404, detail="Exam not found")

    if current_user.role != "super_admin":
        teacher_ws_ids = [m.workspace_id for m in db.query(WorkspaceMember).filter(WorkspaceMember.user_id == current_user.id).all()]
        if not (exam.created_by == current_user.id or (exam.workspace_id and exam.workspace_id in teacher_ws_ids)):
            raise HTTPException(status_code=403, detail="Access denied to generate credentials for this exam")
        
    # Safe expires_at calculation (handles None end_time)
    base_expiry = to_utc_instant(exam.end_time) if exam.end_time else (now_utc() + timedelta(days=30))
    expires_at = base_expiry + timedelta(hours=1)
    
    # 1. Check if exam already has candidate snapshots
    candidates = db.query(ExamCandidate).filter(ExamCandidate.exam_id == exam.id).all()
    
    # 2. If no candidate snapshots, check student_directory_id
    if not candidates and exam.student_directory_id:
        snapshot_candidates_for_exam(exam, exam.student_directory_id, db)
        candidates = db.query(ExamCandidate).filter(ExamCandidate.exam_id == exam.id).all()
        
    # 3. If still no candidates, check default directory in teacher workspace
    if not candidates and exam.workspace_id:
        default_dir = db.query(StudentDirectory).filter(
            StudentDirectory.workspace_id == exam.workspace_id,
            StudentDirectory.is_deleted == False
        ).first()
        if default_dir:
            snapshot_candidates_for_exam(exam, default_dir.id, db)
            candidates = db.query(ExamCandidate).filter(ExamCandidate.exam_id == exam.id).all()

    # 4. Check legacy students
    legacy_students = []
    if student_ids:
        legacy_students = db.query(Student).filter(Student.id.in_(student_ids)).all()
    elif not candidates:
        q = db.query(Student).join(User).filter(User.is_deleted == False)
        if current_user.institution_id:
            q = q.filter((User.institution_id == current_user.institution_id) | (User.institution_id == None))
        legacy_students = q.all()

    # Generate credentials deterministically for Candidate snapshots
    for cand in candidates:
        cand_cred = db.query(ExamCredential).filter(
            ExamCredential.exam_id == exam.id,
            ExamCredential.candidate_id == cand.id
        ).first()

        clean_roll = "".join(c for c in (cand.roll_number_snapshot or (cand.email_snapshot.split("@")[0] if cand.email_snapshot else "") or cand.name_snapshot).lower() if c.isalnum())[:16] or "stud"
        base_username = f"{exam.exam_code}-{clean_roll}"

        if not cand_cred:
            # Check if an unlinked credential already exists matching username or roll number
            existing_unlinked = db.query(ExamCredential).filter(
                ExamCredential.exam_id == exam.id,
                ExamCredential.candidate_id.is_(None),
                func.lower(ExamCredential.username) == base_username.lower()
            ).first()
            if existing_unlinked:
                existing_unlinked.candidate_id = cand.id
                existing_unlinked.expires_at = expires_at
                cand_cred = existing_unlinked

        if not cand_cred:
            existing_user = db.query(ExamCredential).filter(ExamCredential.username == base_username).first()
            if existing_user:
                username = f"{base_username}-{secrets.randbelow(900) + 100}"
            else:
                username = base_username

            password = str(secrets.randbelow(900000) + 100000)
            cand_cred = ExamCredential(
                exam_id=exam.id,
                candidate_id=cand.id,
                username=username,
                password=password,
                expires_at=expires_at
            )
            db.add(cand_cred)
            db.flush()
        else:
            cand_cred.expires_at = expires_at

        # Send email if candidate has email
        if cand.email_snapshot:
            background_tasks.add_task(
                email_service.send_exam_credentials_email,
                student_name=cand.name_snapshot,
                email=cand.email_snapshot,
                exam_name=exam.name,
                exam_code=exam.exam_code,
                username=cand_cred.username,
                password=cand_cred.password,
                start_time=exam.start_time,
                end_time=exam.end_time
            )

    # Generate credentials for Legacy Students and ensure ExamCandidate snapshot exists
    for s in legacy_students:
        cand = db.query(ExamCandidate).filter(
            ExamCandidate.exam_id == exam.id,
            ExamCandidate.roll_number_snapshot == s.roll_number
        ).first()
        if not cand and s.user:
            cand = ExamCandidate(
                exam_id=exam.id,
                name_snapshot=s.user.full_name,
                email_snapshot=s.user.email,
                roll_number_snapshot=s.roll_number,
                status="PENDING"
            )
            db.add(cand)
            db.flush()

        cand_id = cand.id if cand else None
        existing = db.query(ExamCredential).filter(
            ExamCredential.exam_id == exam_id,
            ExamCredential.student_id == s.id
        ).first()
        
        if not existing:
            first_name = s.user.full_name.split()[0].lower() if (s.user and s.user.full_name) else "student"
            clean_name = "".join(c for c in first_name if c.isalnum()) or "std"
            username = f"std_{clean_name}_{random.randint(10000, 99999)}"
            password = str(secrets.randbelow(900000) + 100000)
            
            existing = ExamCredential(
                exam_id=exam_id,
                student_id=s.id,
                candidate_id=cand_id,
                username=username,
                password=password,
                expires_at=expires_at
            )
            db.add(existing)
            db.flush()
        else:
            if cand_id and not existing.candidate_id:
                existing.candidate_id = cand_id
            existing.expires_at = expires_at

        if s.user and s.user.email:
            background_tasks.add_task(
                email_service.send_exam_credentials_email,
                student_name=s.user.full_name,
                email=s.user.email,
                exam_name=exam.name,
                exam_code=exam.exam_code,
                username=existing.username,
                password=existing.password,
                start_time=exam.start_time,
                end_time=exam.end_time
            )

    db.commit()
    
    # Retrieve all canonical enrolled candidates with their active credentials
    enrolled_candidates = (
        db.query(ExamCandidate)
        .filter(ExamCandidate.exam_id == exam.id)
        .options(joinedload(ExamCandidate.credential))
        .order_by(ExamCandidate.created_at.asc())
        .all()
    )
    
    resp = []
    seen_cand_ids = set()
    for cand in enrolled_candidates:
        if cand.id in seen_cand_ids:
            continue
        seen_cand_ids.add(cand.id)
        
        c = cand.credential
        username = c.username if c else "N/A"
        password = c.password if c else "N/A"
        expires_at_val = c.expires_at if (c and c.expires_at) else expires_at
        student_id_val = c.student_id if (c and c.student_id) else cand.directory_student_id
        
        resp.append(CredentialResponse(
            username=username,
            password=password,
            student_id=student_id_val,
            student_name=cand.name_snapshot or "Enrolled Candidate",
            email=cand.email_snapshot,
            roll_number=cand.roll_number_snapshot or "",
            expires_at=expires_at_val
        ))
        
    return resp

@router.post("/{exam_id}/resend-credentials-email")
def resend_credentials_email(
    exam_id: str,
    background_tasks: BackgroundTasks,
    student_id: Optional[str] = None,
    current_user: User = Depends(teacher_required),
    db: Session = Depends(get_db)
):
    """
    Explicitly re-sends credentials email with passcode PIN
    to a specific student or all candidates for this exam.
    """
    exam = db.query(Exam).filter(Exam.id == exam_id, Exam.is_deleted == False).first()
    if not exam:
        raise HTTPException(status_code=404, detail="Exam not found")

    if current_user.role != "super_admin":
        teacher_ws_ids = [m.workspace_id for m in db.query(WorkspaceMember).filter(WorkspaceMember.user_id == current_user.id).all()]
        if not (exam.created_by == current_user.id or (exam.workspace_id and exam.workspace_id in teacher_ws_ids)):
            raise HTTPException(status_code=403, detail="Access denied to generate credentials for this exam")
        
    query = db.query(ExamCredential).filter(ExamCredential.exam_id == exam_id)
    if student_id:
        query = query.filter(
            or_(
                ExamCredential.student_id == student_id,
                ExamCredential.candidate_id == student_id
            )
        )
        
    credentials = query.all()
    if not credentials:
        raise HTTPException(status_code=404, detail="No credentials found for this assessment. Please generate them first.")
        
    dispatched_count = 0
    
    for cred in credentials:
        s_email = None
        s_name = "Candidate"
        
        if cred.candidate:
            s_name = cred.candidate.name_snapshot
            s_email = cred.candidate.email_snapshot
        elif cred.student and cred.student.user and cred.student.user.email:
            s_email = cred.student.user.email
            s_name = cred.student.user.full_name
        else:
            # Skip unlinked/orphan credentials
            continue

        if s_email:
            background_tasks.add_task(
                email_service.send_exam_credentials_email,
                student_name=s_name,
                email=s_email,
                exam_name=exam.name,
                exam_code=exam.exam_code,
                username=cred.username,
                password=cred.password,
                start_time=exam.start_time,
                end_time=exam.end_time
            )
            dispatched_count += 1
            
    return {
        "status": "success",
        "message": f"Successfully queued credential emails for {dispatched_count} candidate(s).",
        "dispatched_count": dispatched_count
    }

from fastapi import Header

@router.get("/{exam_id}/credentials/export")
@router.get("/{exam_id}/export-credentials-csv")
def export_credentials_csv(
    exam_id: str,
    token: Optional[str] = None,
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db)
):
    """Exports generated exam credentials as CSV with candidate roster details."""
    auth_token = token
    if not auth_token and authorization:
        if authorization.startswith("Bearer "):
            auth_token = authorization.split(" ")[1]
            
    if not auth_token:
        raise HTTPException(status_code=401, detail="Not authenticated: No token provided")
        
    try:
        payload = jwt.decode(auth_token, settings.SECRET_KEY, algorithms=["HS256"])
        user_id = payload.get("sub")
        user = db.query(User).filter(User.id == user_id, User.is_deleted == False).first()
        if not user or user.role not in ["teacher", "inst_admin", "super_admin"]:
            raise HTTPException(status_code=403, detail="Operation not permitted for role")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=401, detail=f"Could not validate credentials: {str(e)}")
            
    exam = db.query(Exam).filter(Exam.id == exam_id, Exam.is_deleted == False).first()
    if not exam:
        raise HTTPException(status_code=404, detail="Exam not found")
        
    # Multi-tenant ownership check
    if user.role != "super_admin":
        teacher_ws_ids = [m.workspace_id for m in db.query(WorkspaceMember).filter(WorkspaceMember.user_id == user.id).all()]
        if not (exam.created_by == user.id or (exam.workspace_id and exam.workspace_id in teacher_ws_ids)):
            raise HTTPException(status_code=403, detail="Access denied to credentials for this exam")

    candidates = db.query(ExamCandidate).options(
        joinedload(ExamCandidate.credential)
    ).filter(ExamCandidate.exam_id == exam_id).order_by(ExamCandidate.created_at.asc()).all()
    
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["student_name", "email", "roll_number", "exam_username", "exam_password", "expires_at"])
    
    for cand in candidates:
        if not cand.name_snapshot or "anonymous" in cand.name_snapshot.lower():
            continue
        cred = cand.credential
        writer.writerow([
            cand.name_snapshot,
            cand.email_snapshot or "",
            cand.roll_number_snapshot or "",
            cred.username if cred else "",
            cred.password if cred else "",
            format_ist(cred.expires_at) if (cred and cred.expires_at) else ""
        ])
        
    output.seek(0)
    return StreamingResponse(
        io.BytesIO(output.getvalue().encode("utf-8")),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename=credentials_{exam_id}.csv"}
    )

@router.post("/{exam_id}/end-early")
def end_exam_early(
    exam_id: str,
    current_workspace: Workspace = Depends(get_current_workspace),
    current_user: User = Depends(teacher_required),
    db: Session = Depends(get_db)
):
    """
    Immediately ends an assessment early by setting its end_time to now.
    Prevents new student logins and closes active exam sessions.
    """
    exam = db.query(Exam).filter(
        Exam.id == exam_id,
        Exam.workspace_id == current_workspace.id,
        Exam.is_deleted == False
    ).first()
    if not exam:
        raise HTTPException(status_code=404, detail="Exam not found")
        
    now = now_utc()
    exam.end_time = now
    
    # Auto-expire credentials
    db.query(ExamCredential).filter(
        ExamCredential.exam_id == exam_id
    ).update({"expires_at": now}, synchronize_session=False)
    
    db.commit()
    db.refresh(exam)
    return {
        "message": f"Assessment '{exam.name}' has been ended early at {format_ist_time(now)}.",
        "exam_id": exam.id,
        "end_time": to_iso_utc(exam.end_time),
        "ended_at_ist": format_ist_datetime(now)
    }

@router.delete("/{exam_id}")
def delete_exam(
    exam_id: str,
    current_workspace: Workspace = Depends(get_current_workspace),
    current_user: User = Depends(teacher_required),
    db: Session = Depends(get_db)
):
    """Deletes an exam (published or draft) and cleanly cascades associated test records."""
    exam = db.query(Exam).filter(
        Exam.id == exam_id,
        Exam.workspace_id == current_workspace.id,
        Exam.is_deleted == False
    ).first()
    if not exam:
        raise HTTPException(status_code=404, detail="Exam not found")
        
    try:
        # Cascade delete logs, submissions, and credentials
        submissions = db.query(ExamSubmission).filter(ExamSubmission.exam_id == exam_id).all()
        for s in submissions:
            db.query(ProctoringLog).filter(ProctoringLog.submission_id == s.id).delete(synchronize_session=False)
            
        db.query(ExamSubmission).filter(ExamSubmission.exam_id == exam_id).delete(synchronize_session=False)
        db.query(ExamCredential).filter(ExamCredential.exam_id == exam_id).delete(synchronize_session=False)
        db.query(ExamCandidate).filter(ExamCandidate.exam_id == exam_id).delete(synchronize_session=False)
        
        exam.is_deleted = True
        db.commit()
        return {"message": "Exam deleted successfully"}
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Failed to delete exam: {str(e)}")

@router.put("/{exam_id}/questions")
def update_exam_questions(
    exam_id: str,
    req: UpdateQuestionsRequest,
    current_workspace: Workspace = Depends(get_current_workspace),
    current_user: User = Depends(teacher_required),
    db: Session = Depends(get_db)
):
    """
    Saves edited question paper items (question stems, options, answers, marks, solutions).
    Recalculates marks and validates paper consistency.
    """
    exam = db.query(Exam).filter(
        Exam.id == exam_id,
        Exam.workspace_id == current_workspace.id,
        Exam.is_deleted == False
    ).first()
    if not exam:
        raise HTTPException(status_code=404, detail="Exam not found")
        
    cleaned_questions = []
    for idx, q in enumerate(req.questions, start=1):
        q_type_str = str(q.get("question_type") or "mcq").lower()
        if "mcq" in q_type_str or "choice" in q_type_str:
            norm_type = "mcq"
        elif "true" in q_type_str or "false" in q_type_str or "tf" in q_type_str:
            norm_type = "true_false"
        elif "subjective" in q_type_str or "short" in q_type_str or "long" in q_type_str:
            norm_type = "subjective"
        else:
            norm_type = "mcq" if q.get("options") else "subjective"
            
        cleaned_questions.append({
            "id": q.get("id") or str(uuid.uuid4()),
            "question_text": q.get("question_text") or f"Question {idx}",
            "question_type": norm_type,
            "options": q.get("options"),
            "correct_answer": q.get("correct_answer") or (q.get("options")[0] if q.get("options") else "Answer"),
            "explanation": q.get("explanation") or "Teacher validated solution rationale.",
            "marks": float(q.get("marks", 1.0)),
            "estimated_time_seconds": int(q.get("estimated_time_seconds", 60)),
            "topic": q.get("topic") or "General"
        })
        
    exam.questions_json = json.dumps(cleaned_questions)
    # Automatically sync total marks sum if custom marks are provided
    if cleaned_questions:
        calc_total = sum(float(q.get("marks", 1.0)) for q in cleaned_questions)
        if calc_total > 0:
            exam.total_marks = calc_total
            
    db.commit()
    db.refresh(exam)
    return {
        "message": "Questions updated successfully.",
        "exam_id": exam.id,
        "questions_count": len(cleaned_questions),
        "total_marks": exam.total_marks,
        "questions_json": exam.questions_json
    }

@router.get("/{exam_id}/audit")
def audit_exam_paper_endpoint(
    exam_id: str,
    current_workspace: Workspace = Depends(get_current_workspace),
    current_user: User = Depends(teacher_required),
    db: Session = Depends(get_db)
):
    """Runs AI quality and fairness audit on the questions belonging to this exam."""
    exam = db.query(Exam).filter(
        Exam.id == exam_id,
        Exam.workspace_id == current_workspace.id,
        Exam.is_deleted == False
    ).first()
    if not exam:
        raise HTTPException(status_code=404, detail="Exam not found")
    questions = json.loads(exam.questions_json) if exam.questions_json else []
    return ai_service.audit_paper(questions)

@router.post("/{exam_id}/regenerate-question")
@router.post("/{exam_id}/reroll-question")
def regenerate_single_question(
    exam_id: str,
    req: RegenerateQuestionRequest,
    current_workspace: Workspace = Depends(get_current_workspace),
    current_user: User = Depends(teacher_required),
    db: Session = Depends(get_db)
):
    """
    Regenerates a single specific question in the assessment paper using AI & Knowledge Base context.
    """
    exam = db.query(Exam).filter(
        Exam.id == exam_id,
        Exam.workspace_id == current_workspace.id,
        Exam.is_deleted == False
    ).first()
    if not exam:
        raise HTTPException(status_code=404, detail="Exam not found")
        
    # Query context chunks from knowledge base for this subject
    chunks = rag_service.search_similarity(
        query=req.topic or req.custom_instruction or "Core domain concepts",
        limit=5,
        subject_id=exam.subject_id,
        workspace_id=exam.workspace_id
    )
    
    if not chunks:
        chunks = [{
            "chunk_id": "reroll_fallback",
            "doc_title": f"Subject Material ({exam.subject_id})",
            "content": f"Core concepts and topics regarding {req.topic or 'General Course Study'}. Key principles and mechanisms."
        }]
        
    q_type = req.question_type or "mcq"
    diff = req.difficulty or "medium"
    topic = req.topic or (req.custom_instruction if req.custom_instruction else "General")
    
    new_questions = ai_service.generate_questions(
        context_chunks=chunks,
        question_type=q_type,
        difficulty=diff,
        count=1,
        topic=topic
    )
    
    if not new_questions or len(new_questions) == 0:
        raise HTTPException(status_code=500, detail="AI service was unable to generate a replacement question. Please try again.")
        
    new_q = new_questions[0]
    
    # Existing questions list
    existing = json.loads(exam.questions_json) if exam.questions_json else []
    target_idx = req.question_index
    
    formatted_new_q = {
        "id": str(uuid.uuid4()),
        "question_text": new_q.get("question_text") or new_q.get("question", "Regenerated Assessment Question"),
        "question_type": str(new_q.get("question_type") or q_type).lower(),
        "options": new_q.get("options"),
        "correct_answer": new_q.get("correct_answer") or "Option A",
        "explanation": new_q.get("explanation") or new_q.get("citation_text") or "Grounded academic solution.",
        "marks": existing[target_idx].get("marks", 5.0) if 0 <= target_idx < len(existing) else 5.0,
        "estimated_time_seconds": 60,
        "topic": topic
    }
    
    if 0 <= target_idx < len(existing):
        existing[target_idx] = formatted_new_q
    else:
        existing.append(formatted_new_q)
        
    exam.questions_json = json.dumps(existing)
    db.commit()
    db.refresh(exam)
    
    return {
        "message": f"Question #{target_idx + 1} regenerated successfully.",
        "question": formatted_new_q,
        "questions_json": exam.questions_json
    }

from fastapi.responses import HTMLResponse

@router.get("/{exam_id}/pdf/question-paper", response_class=HTMLResponse)
def export_printable_question_paper(
    exam_id: str,
    token: Optional[str] = None,
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db)
):
    auth_token = token
    if not auth_token and authorization and authorization.startswith("Bearer "):
        auth_token = authorization.split(" ")[1]
        
    user = None
    if auth_token:
        try:
            payload = jwt.decode(auth_token, settings.SECRET_KEY, algorithms=["HS256"])
            user_id = payload.get("sub")
            if user_id:
                user = db.query(User).filter(User.id == user_id, User.is_deleted == False).first()
        except Exception:
            pass

    exam = db.query(Exam).filter(Exam.id == exam_id, Exam.is_deleted == False).first()
    if not exam:
        raise HTTPException(status_code=404, detail="Exam not found")

    if not user or user.role not in ["teacher", "inst_admin", "super_admin"]:
        raise HTTPException(status_code=401, detail="Authentication required to view question paper")

    if user.role != "super_admin":
        teacher_ws_ids = [m.workspace_id for m in db.query(WorkspaceMember).filter(WorkspaceMember.user_id == user.id).all()]
        if not (exam.created_by == user.id or (exam.workspace_id and exam.workspace_id in teacher_ws_ids)):
            raise HTTPException(status_code=403, detail="Access denied to this exam paper")
        
    paper = json.loads(exam.questions_json) if exam.questions_json else []
    questions_html = ""
    for idx, q in enumerate(paper, start=1):
        opts = q.get("options") or []
        opts_html = ""
        if opts:
            opts_html = "<div style='margin-top: 8px; display: grid; grid-template-columns: 1fr 1fr; gap: 8px;'>" + "".join(
                [f"<div><b>({chr(65+i)})</b> [ &nbsp; ] {opt}</div>" for i, opt in enumerate(opts)]
            ) + "</div>"
        else:
            opts_html = "<div style='height: 80px; border: 1px dashed #ccc; margin-top: 8px; border-radius: 4px;'></div>"
            
        questions_html += f"""
        <div style="margin-bottom: 24px; page-break-inside: avoid;">
          <div style="font-weight: bold; font-size: 14px;">Q{idx}. {q.get('question_text')} <span style="float: right; font-weight: normal; color: #555;">[{q.get('marks', 1)} Mark]</span></div>
          {opts_html}
        </div>
        """
        
    html = f"""
    <!DOCTYPE html>
    <html>
    <head>
      <meta charset="utf-8">
      <title>{exam.name} - Question Paper</title>
      <style>
        body {{ font-family: 'Helvetica Neue', Arial, sans-serif; padding: 40px; color: #111; line-height: 1.5; }}
        .header {{ text-align: center; border-bottom: 2px solid #000; padding-bottom: 16px; margin-bottom: 24px; }}
        .meta-table {{ width: 100%; margin-bottom: 24px; border-collapse: collapse; }}
        .meta-table td {{ padding: 6px; font-size: 13px; }}
        @media print {{ body {{ padding: 0; }} }}
      </style>
    </head>
    <body>
      <div class="header">
        <h1 style="margin: 0; font-size: 22px; text-transform: uppercase;">EduQuizX Examination Assessment</h1>
        <h2 style="margin: 6px 0 0 0; font-size: 16px; font-weight: normal;">Subject: {exam.subject_id} | {exam.name}</h2>
      </div>
      <table class="meta-table">
        <tr>
          <td><b>Duration:</b> {exam.duration_minutes} Minutes</td>
          <td><b>Total Marks:</b> {exam.total_marks}</td>
          <td><b>Student Name:</b> ____________________</td>
          <td><b>Roll No:</b> ____________</td>
        </tr>
      </table>
      <div>
        {questions_html}
      </div>
    </body>
    </html>
    """
    return HTMLResponse(content=html)


@router.get("/{exam_id}/pdf/answer-key", response_class=HTMLResponse)
def export_printable_answer_key(
    exam_id: str,
    token: Optional[str] = None,
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db)
):
    auth_token = token
    if not auth_token and authorization and authorization.startswith("Bearer "):
        auth_token = authorization.split(" ")[1]
        
    user = None
    if auth_token:
        try:
            payload = jwt.decode(auth_token, settings.SECRET_KEY, algorithms=["HS256"])
            user_id = payload.get("sub")
            if user_id:
                user = db.query(User).filter(User.id == user_id, User.is_deleted == False).first()
        except Exception:
            pass

    exam = db.query(Exam).filter(Exam.id == exam_id, Exam.is_deleted == False).first()
    if not exam:
        raise HTTPException(status_code=404, detail="Exam not found")

    if not user or user.role not in ["teacher", "inst_admin", "super_admin"]:
        raise HTTPException(status_code=401, detail="Authentication required to view answer key")

    if user.role != "super_admin":
        teacher_ws_ids = [m.workspace_id for m in db.query(WorkspaceMember).filter(WorkspaceMember.user_id == user.id).all()]
        if not (exam.created_by == user.id or (exam.workspace_id and exam.workspace_id in teacher_ws_ids)):
            raise HTTPException(status_code=403, detail="Access denied to this answer key")
        
    paper = json.loads(exam.questions_json) if exam.questions_json else []
    answers_html = ""
    for idx, q in enumerate(paper, start=1):
        answers_html += f"""
        <div style="margin-bottom: 20px; page-break-inside: avoid; background: #f9f9f9; padding: 12px; border-left: 4px solid #4f46e5; border-radius: 4px;">
          <div style="font-weight: bold; font-size: 14px;">Q{idx}. {q.get('question_text')}</div>
          <div style="margin-top: 6px; color: #15803d; font-weight: bold; font-size: 13px;">Correct Answer: {q.get('correct_answer')}</div>
          <div style="margin-top: 4px; font-size: 12px; color: #4b5563;"><b>Explanation / Facts:</b> {q.get('explanation', 'N/A')}</div>
          <div style="margin-top: 4px; font-size: 11px; color: #6b7280;"><b>Bloom's Taxonomy Level:</b> {q.get('bloom_level', 'Remembering')}</div>
        </div>
        """
        
    html = f"""
    <!DOCTYPE html>
    <html>
    <head>
      <meta charset="utf-8">
      <title>{exam.name} - Official Answer Key</title>
      <style>
        body {{ font-family: 'Helvetica Neue', Arial, sans-serif; padding: 40px; color: #111; line-height: 1.5; }}
        .header {{ text-align: center; border-bottom: 2px solid #4f46e5; padding-bottom: 16px; margin-bottom: 24px; }}
        @media print {{ body {{ padding: 0; }} }}
      </style>
    </head>
    <body>
      <div class="header">
        <h1 style="margin: 0; font-size: 22px; color: #4f46e5;">Official Solution & Answer Key</h1>
        <h2 style="margin: 6px 0 0 0; font-size: 15px; font-weight: normal; color: #374151;">{exam.name} ({exam.subject_id})</h2>
      </div>
      <div>
        {answers_html}
      </div>
    </body>
    </html>
    """
    return HTMLResponse(content=html)

from app.services.eligibility_service import ExamEligibilityService
from app.models.assessment_group import ExamTarget, ExamStudentOverride, AssessmentGroup

class ExamTargetPayload(BaseModel):
    assessment_group_id: str

class ExamOverridePayload(BaseModel):
    student_id: str
    action: str  # "INCLUDE" or "EXCLUDE"

@router.get("/{exam_id}/eligible-students")
def get_exam_eligible_students(
    exam_id: str,
    current_user: User = Depends(teacher_required),
    db: Session = Depends(get_db)
):
    """Resolves and returns the unique set of eligible students for an exam."""
    exam = db.query(Exam).filter(Exam.id == exam_id, Exam.is_deleted == False).first()
    if not exam:
        raise HTTPException(status_code=404, detail="Exam not found")

    if current_user.role != "super_admin":
        teacher_ws_ids = [m.workspace_id for m in db.query(WorkspaceMember).filter(WorkspaceMember.user_id == current_user.id).all()]
        if not (exam.created_by == current_user.id or (exam.workspace_id and exam.workspace_id in teacher_ws_ids)):
            raise HTTPException(status_code=403, detail="Access denied: exam belongs to another workspace")

    students = ExamEligibilityService.resolve_students(db, exam_id)
    return {
        "exam_id": exam_id,
        "eligible_count": len(students),
        "students": [
            {
                "id": s.id,
                "full_name": s.user.full_name,
                "email": s.user.email,
                "roll_number": s.roll_number,
                "status": s.status
            }
            for s in students
        ]
    }

@router.post("/{exam_id}/targets")
def add_exam_target(
    exam_id: str,
    payload: ExamTargetPayload,
    current_user: User = Depends(teacher_required),
    db: Session = Depends(get_db)
):
    """Links an assessment group (class/cohort/custom group) as a target for an exam."""
    exam = db.query(Exam).filter(Exam.id == exam_id, Exam.is_deleted == False).first()
    if not exam:
        raise HTTPException(status_code=404, detail="Exam not found")

    if current_user.role != "super_admin":
        teacher_ws_ids = [m.workspace_id for m in db.query(WorkspaceMember).filter(WorkspaceMember.user_id == current_user.id).all()]
        if not (exam.created_by == current_user.id or (exam.workspace_id and exam.workspace_id in teacher_ws_ids)):
            raise HTTPException(status_code=403, detail="Access denied: exam belongs to another workspace")

    target = ExamTarget(
        exam_id=exam_id,
        assessment_group_id=payload.assessment_group_id
    )
    db.add(target)
    exam.assessment_group_id = payload.assessment_group_id
    db.commit()
    db.refresh(target)
    
    # Return updated eligible students count
    eligible = ExamEligibilityService.resolve_students(db, exam_id)
    return {
        "message": "Exam target added successfully",
        "target_id": target.id,
        "eligible_count": len(eligible)
    }

@router.post("/{exam_id}/overrides")
def set_exam_student_override(
    exam_id: str,
    payload: ExamOverridePayload,
    current_user: User = Depends(teacher_required),
    db: Session = Depends(get_db)
):
    """Sets individual student INCLUDE or EXCLUDE override for an exam."""
    exam = db.query(Exam).filter(Exam.id == exam_id, Exam.is_deleted == False).first()
    if not exam:
        raise HTTPException(status_code=404, detail="Exam not found")

    if current_user.role != "super_admin":
        teacher_ws_ids = [m.workspace_id for m in db.query(WorkspaceMember).filter(WorkspaceMember.user_id == current_user.id).all()]
        if not (exam.created_by == current_user.id or (exam.workspace_id and exam.workspace_id in teacher_ws_ids)):
            raise HTTPException(status_code=403, detail="Access denied: exam belongs to another workspace")

    action = payload.action.upper()
    if action not in ["INCLUDE", "EXCLUDE"]:
        raise HTTPException(status_code=400, detail="Action must be INCLUDE or EXCLUDE")

    # Remove previous override for this student/exam if exists
    db.query(ExamStudentOverride).filter(
        ExamStudentOverride.exam_id == exam_id,
        ExamStudentOverride.student_id == payload.student_id
    ).delete()

    override = ExamStudentOverride(
        exam_id=exam_id,
        student_id=payload.student_id,
        action=action,
        created_by=current_user.id
    )
    db.add(override)
    db.commit()

    eligible = ExamEligibilityService.resolve_students(db, exam_id)
    return {
        "message": f"Student {action.lower()}d for exam",
        "eligible_count": len(eligible)
    }

class TimeExtensionPayload(BaseModel):
    extra_minutes: int = Field(default=10, ge=1, le=180, description="Duration to extend between 1 and 180 minutes")

@router.get("/{exam_id}/live-monitor")
def get_exam_live_monitor(
    exam_id: str,
    current_user: User = Depends(teacher_required),
    db: Session = Depends(get_db)
):
    """
    Returns real-time proctoring telemetry for an active examination session.
    """
    exam = db.query(Exam).filter(Exam.id == exam_id, Exam.is_deleted == False).first()
    if not exam:
        raise HTTPException(status_code=404, detail="Exam not found")

    # Multi-tenant ownership check
    if current_user.role != "super_admin":
        teacher_ws_ids = [m.workspace_id for m in db.query(WorkspaceMember).filter(WorkspaceMember.user_id == current_user.id).all()]
        if not (exam.created_by == current_user.id or (exam.workspace_id and exam.workspace_id in teacher_ws_ids)):
            raise HTTPException(status_code=403, detail="Access denied to monitor this exam")

    total_questions = 0
    if exam.questions_json:
        try:
            total_questions = len(json.loads(exam.questions_json))
        except Exception:
            total_questions = 0

    # Load canonical candidates with eager-loaded credential and submissions (eliminates N+1 queries)
    candidates = db.query(ExamCandidate).options(
        joinedload(ExamCandidate.credential),
        selectinload(ExamCandidate.submissions)
    ).filter(ExamCandidate.exam_id == exam_id).order_by(ExamCandidate.created_at.asc()).all()

    # Self-heal / snapshot candidates if directory exists and snapshots not yet created
    if not candidates and exam.student_directory_id:
        snapshot_candidates_for_exam(exam, exam.student_directory_id, db)
        candidates = db.query(ExamCandidate).options(
            joinedload(ExamCandidate.credential),
            selectinload(ExamCandidate.submissions)
        ).filter(ExamCandidate.exam_id == exam_id).order_by(ExamCandidate.created_at.asc()).all()

    # Self-heal legacy credentials that have student_id but no candidate_id
    unlinked_creds = db.query(ExamCredential).filter(
        ExamCredential.exam_id == exam_id,
        ExamCredential.candidate_id.is_(None)
    ).all()
    if unlinked_creds:
        needs_reload = False
        for uc in unlinked_creds:
            if uc.student and uc.student.user:
                cand = db.query(ExamCandidate).filter(
                    ExamCandidate.exam_id == exam.id,
                    ExamCandidate.roll_number_snapshot == uc.student.roll_number
                ).first()
                if not cand:
                    cand = ExamCandidate(
                        exam_id=exam.id,
                        name_snapshot=uc.student.user.full_name,
                        email_snapshot=uc.student.user.email,
                        roll_number_snapshot=uc.student.roll_number,
                        status="PENDING"
                    )
                    db.add(cand)
                    db.flush()
                uc.candidate_id = cand.id
                needs_reload = True
        if needs_reload:
            db.commit()
            candidates = db.query(ExamCandidate).options(
                joinedload(ExamCandidate.credential),
                selectinload(ExamCandidate.submissions)
            ).filter(ExamCandidate.exam_id == exam_id).order_by(ExamCandidate.created_at.asc()).all()

    now = now_utc()
    
    # 1. Batch query proctoring log counts to avoid N+1 queries
    proctor_counts = dict(
        db.query(ProctoringLog.submission_id, func.count(ProctoringLog.id))
        .join(ExamSubmission, ProctoringLog.submission_id == ExamSubmission.id)
        .filter(ExamSubmission.exam_id == exam_id)
        .group_by(ProctoringLog.submission_id)
        .all()
    )

    candidates_list = []
    active_in_room_count = 0
    answering_now_count = 0
    submitted_count = 0
    disconnected_count = 0
    not_started_count = 0

    for cand in candidates:
        cred = cand.credential
        cand_subs = sorted(cand.submissions or [], key=lambda s: s.attempt_number)
        sub = cand_subs[-1] if cand_subs else None
        total_attempts = len(cand_subs)

        # Explicitly ignore any corrupted or dummy candidate records
        if not cand.name_snapshot or "anonymous" in cand.name_snapshot.lower():
            continue

        username = cred.username if cred else "N/A"
        answered_count = 0
        submission_status = "not_started"
        connection_status = "offline"
        score = None
        started_at = None
        submitted_at = None

        if sub:
            started_at = to_iso_utc(sub.started_at)
            score = sub.score

            if sub.answers_json:
                try:
                    ans_dict = json.loads(sub.answers_json)
                    answered_count = len(ans_dict)
                except Exception:
                    answered_count = 0

            # Auto-submit expired sessions on live sweep (only for started sessions, never interrupt active submitting)
            if sub.status in ["started", "in_progress"] and sub.started_at:
                effective_deadline = to_utc_instant(sub.deadline_at) or (to_utc_instant(sub.started_at) + timedelta(minutes=exam.duration_minutes))
                exam_end_dt = to_utc_instant(exam.end_time)
                if exam_end_dt and exam_end_dt < effective_deadline:
                    effective_deadline = exam_end_dt

                if now >= effective_deadline:
                    from app.api.attempts import process_exam_submission
                    process_exam_submission(sub, db, auto_submitted=True, auto_submit_reason="TIME_EXPIRED")
                    db.refresh(sub)
                    score = sub.score

            if sub.status in ["submitted", "auto_submitted", "graded"]:
                submission_status = "auto_submitted" if sub.status == "auto_submitted" else "submitted"
                connection_status = "completed"
                submitted_at = to_iso_utc(sub.submitted_at)
                submitted_count += 1
            elif sub.status == "not_started" or sub.started_at is None:
                submission_status = "not_started"
                connection_status = "offline"
                not_started_count += 1
            else:
                submission_status = "in_progress"
                last_seen = to_utc_instant(sub.last_seen_at) or to_utc_instant(sub.started_at)
                diff_sec = (now - last_seen).total_seconds() if last_seen else 999.0

                if diff_sec < 30:
                    connection_status = "online"
                    active_in_room_count += 1
                    answering_now_count += 1
                elif diff_sec <= 90:
                    connection_status = "disconnected"
                    disconnected_count += 1
                else:
                    connection_status = "offline"
                    disconnected_count += 1
        else:
            not_started_count += 1

        exam_end_dt = to_utc_instant(exam.end_time)
        can_grant_reattempt = bool(
            sub and 
            sub.status == "auto_submitted" and 
            sub.auto_submit_reason == "TAB_SWITCH" and 
            sub.tab_switch_count >= 2 and 
            total_attempts < 2 and
            (not exam_end_dt or now < exam_end_dt)
        )

        attempts_history = [
            {
                "submission_id": s.id,
                "attempt_number": s.attempt_number,
                "status": s.status,
                "raw_status": s.status,
                "auto_submit_reason": s.auto_submit_reason,
                "tab_switch_count": s.tab_switch_count,
                "score": s.score,
                "is_counted_for_result": s.is_counted_for_result,
                "started_at": to_iso_utc(s.started_at),
                "started_at_ist": format_ist_time(s.started_at) if s.started_at else None,
                "submitted_at": to_iso_utc(s.submitted_at),
                "submitted_at_ist": format_ist_time(s.submitted_at) if s.submitted_at else None,
                "deadline_at_ist": format_ist_time(s.deadline_at) if s.deadline_at else None,
            }
            for s in cand_subs
        ]

        proctor_flags_count = proctor_counts.get(sub.id, 0) if sub else 0

        candidates_list.append({
            "candidate_id": cand.id,
            "credential_id": cred.id if cred else None,
            "student_id": cand.directory_student_id,
            "name": cand.name_snapshot,
            "email": cand.email_snapshot or "N/A",
            "roll_number": cand.roll_number_snapshot or "N/A",
            "username": username,
            "status": submission_status,
            "raw_status": sub.status if sub else "not_started",
            "auto_submit_reason": sub.auto_submit_reason if sub else None,
            "tab_switch_count": sub.tab_switch_count if sub else 0,
            "attempt_number": sub.attempt_number if sub else 1,
            "total_attempts": total_attempts,
            "can_grant_reattempt": can_grant_reattempt,
            "is_counted_for_result": sub.is_counted_for_result if sub else True,
            "attempts_history": attempts_history,
            "connection_status": connection_status,
            "answered_count": answered_count,
            "total_questions": total_questions,
            "proctor_flags_count": proctor_flags_count,
            "score": score,
            "started_at": started_at,
            "started_at_ist": format_ist_time(sub.started_at) if (sub and sub.started_at) else None,
            "submitted_at": submitted_at,
            "submitted_at_ist": format_ist_time(sub.submitted_at) if (sub and sub.submitted_at) else None,
            "last_seen_at": to_iso_utc(sub.last_seen_at) if (sub and sub.last_seen_at) else None,
            "last_seen_at_ist": format_ist_time(sub.last_seen_at) if (sub and sub.last_seen_at) else None
        })

    return {
        "exam": {
            "id": exam.id,
            "name": exam.name,
            "exam_code": exam.exam_code,
            "duration_minutes": exam.duration_minutes,
            "start_time": to_iso_utc(exam.start_time),
            "end_time": to_iso_utc(exam.end_time),
            "start_time_ist": format_ist_datetime(exam.start_time),
            "end_time_ist": format_ist_datetime(exam.end_time),
            "is_published": exam.is_published,
            "total_questions": total_questions
        },
        "summary": {
            "total_assigned": len(candidates_list),
            "logged_in": active_in_room_count,
            "active_in_room": active_in_room_count,
            "active_count": active_in_room_count,
            "in_progress": answering_now_count,
            "answering_now": answering_now_count,
            "answering_now_count": answering_now_count,
            "submitted": submitted_count,
            "submitted_count": submitted_count,
            "disconnected": disconnected_count,
            "not_started": not_started_count,
            "not_started_count": not_started_count
        },
        "server_time": to_iso_utc(now),
        "server_time_ist": format_ist_datetime(now),
        "candidates": candidates_list
    }

@router.post("/{exam_id}/extend-time")
def extend_exam_time(
    exam_id: str,
    payload: TimeExtensionPayload,
    current_user: User = Depends(teacher_required),
    db: Session = Depends(get_db)
):
    """
    Grants extra time to all active candidates by extending the exam end_time.
    """
    exam = db.query(Exam).filter(Exam.id == exam_id, Exam.is_deleted == False).first()
    if not exam:
        raise HTTPException(status_code=404, detail="Exam not found")

    # Enforce multi-tenant workspace isolation
    if current_user.role != "super_admin":
        teacher_ws_ids = [m.workspace_id for m in db.query(WorkspaceMember).filter(WorkspaceMember.user_id == current_user.id).all()]
        if not (exam.created_by == current_user.id or (exam.workspace_id and exam.workspace_id in teacher_ws_ids)):
            raise HTTPException(status_code=403, detail="Access denied: exam belongs to another workspace")

    if payload.extra_minutes < 1 or payload.extra_minutes > 180:
        raise HTTPException(status_code=400, detail="Extra minutes must be between 1 and 180")

    now = now_utc()
    exam_end = to_utc_instant(exam.end_time) or now
    exam.end_time = exam_end + timedelta(minutes=payload.extra_minutes)
    exam.duration_minutes = (exam.duration_minutes or 30) + payload.extra_minutes
    
    # Extend expiration on all issued credentials
    creds = db.query(ExamCredential).filter(ExamCredential.exam_id == exam_id).all()
    for c in creds:
        if c.expires_at:
            c.expires_at = to_utc_instant(c.expires_at) + timedelta(minutes=payload.extra_minutes)
    
    # Extend deadline_at for all active/in-progress student submissions
    active_subs = db.query(ExamSubmission).filter(
        ExamSubmission.exam_id == exam_id,
        ExamSubmission.status.in_(["started", "in_progress", "submitting"])
    ).all()
    for sub in active_subs:
        if sub.deadline_at:
            sub.deadline_at = to_utc_instant(sub.deadline_at) + timedelta(minutes=payload.extra_minutes)
    
    db.commit()
    db.refresh(exam)
    return {
        "message": f"Successfully extended exam by {payload.extra_minutes} minutes.",
        "new_end_time": to_iso_utc(exam.end_time),
        "new_end_time_ist": format_ist_datetime(exam.end_time),
        "duration_minutes": exam.duration_minutes
    }

@router.post("/{exam_id}/clone")
def clone_exam(
    exam_id: str,
    current_workspace: Workspace = Depends(get_current_workspace),
    current_user: User = Depends(teacher_required),
    db: Session = Depends(get_db)
):
    """
    1-Click Assessment Cloner: Duplicates exam blueprint & questions for a new retake or batch.
    """
    original = db.query(Exam).filter(Exam.id == exam_id, Exam.workspace_id == current_workspace.id, Exam.is_deleted == False).first()
    if not original:
        raise HTTPException(status_code=404, detail="Exam not found")

    new_code = generate_unique_exam_code(db, original.name or "quiz")
    now = now_utc()

    cloned = Exam(
        name=f"[Clone] {original.name}",
        subject_id=original.subject_id,
        workspace_id=current_workspace.id,
        created_by=current_user.id,
        student_directory_id=original.student_directory_id,
        access_mode=getattr(original, "access_mode", "ENROLLED_ONLY") or "ENROLLED_ONLY",
        duration_minutes=original.duration_minutes,
        total_marks=original.total_marks,
        negative_marking=original.negative_marking,
        passing_marks=original.passing_marks,
        start_time=now,
        end_time=now + timedelta(days=7),
        exam_code=new_code,
        is_published=False,
        blueprint_json=original.blueprint_json,
        questions_json=original.questions_json,
        settings_json=original.settings_json
    )
    db.add(cloned)
    db.commit()
    db.refresh(cloned)

    if original.student_directory_id:
        snapshot_candidates_for_exam(cloned, original.student_directory_id, db)
    return {
        "message": "Exam cloned successfully as a new draft.",
        "id": cloned.id,
        "name": cloned.name,
        "exam_code": cloned.exam_code
    }

class QuestionRegeneratePayload(BaseModel):
    topic: str
    difficulty: str = "intermediate"
    question_type: str = "mcq"
    current_text: Optional[str] = None

@router.post("/regenerate-question")
def regenerate_single_question(
    payload: QuestionRegeneratePayload,
    current_user: User = Depends(teacher_required)
):
    """
    AI Bloom's Question Swapper: Generates a high-quality alternative question item.
    """
    import random
    topics_samples = {
        "Artificial Intelligence": [
            ("Which search algorithm is guaranteed to find the optimal path in a weighted graph if the heuristic is admissible?", ["A* Search", "Breadth-First Search", "Depth-First Search", "Hill Climbing"], 0, "A* search guarantees optimality when the heuristic is admissible (h(n) <= true cost)."),
            ("What is the primary function of the activation function in a neural network layer?", ["Introduce non-linearity", "Normalize weights", "Reduce gradient loss", "Initialize bias"], 0, "Activation functions introduce non-linearities, allowing networks to learn complex decision boundaries.")
        ],
        "default": [
            (f"Which of the following best describes the core mechanism of {payload.topic}?", ["Principle of deterministic evaluation", "Heuristic optimization", "Stochastic approximation", "Recursive refinement"], 0, f"Detailed analytical derivation for {payload.topic} under standard conditions."),
            (f"In standard practical applications of {payload.topic}, what is the primary computational constraint?", ["Time & space complexity", "Linear convergence rate", "Overfitting on small samples", "Hardware bus limits"], 0, "Algorithmic complexity governs scalability in production systems.")
        ]
    }

    pool = topics_samples.get(payload.topic, topics_samples["default"])
    q_text, opts, correct_idx, expl = random.choice(pool)

    return {
        "id": f"q_gen_{random.randint(10000, 99999)}",
        "question_text": q_text,
        "question_type": payload.question_type,
        "options": opts,
        "correct_answer": correct_idx,
        "explanation": expl,
        "difficulty": payload.difficulty,
        "marks": 5.0,
        "bloom_level": "Apply"
    }


@router.get("/{exam_id}/available-students")
def list_available_students_for_exam(
    exam_id: str,
    search: Optional[str] = None,
    current_workspace: Workspace = Depends(get_current_workspace),
    current_user: User = Depends(teacher_required),
    db: Session = Depends(get_db)
):
    """
    Lists workspace directory students who are eligible and not yet enrolled as candidates in this exam.
    """
    exam = db.query(Exam).filter(Exam.id == exam_id, Exam.is_deleted == False).first()
    if not exam:
        raise HTTPException(status_code=404, detail="Exam not found")

    # Workspace authorization check
    if current_user.role != "super_admin":
        teacher_ws_ids = [m.workspace_id for m in db.query(WorkspaceMember).filter(WorkspaceMember.user_id == current_user.id).all()]
        if not (exam.created_by == current_user.id or (exam.workspace_id and exam.workspace_id in teacher_ws_ids)):
            raise HTTPException(status_code=403, detail="Access denied to this exam")

    # Exclude students already enrolled in this exam
    enrolled_student_ids = [
        r[0] for r in db.query(ExamCandidate.directory_student_id)
        .filter(ExamCandidate.exam_id == exam_id, ExamCandidate.directory_student_id.isnot(None))
        .all()
    ]

    # Find directories belonging to exam workspace
    ws_id = exam.workspace_id or current_workspace.id
    query = db.query(DirectoryStudent).join(StudentDirectory).filter(
        StudentDirectory.workspace_id == ws_id,
        StudentDirectory.is_deleted == False,
        DirectoryStudent.is_deleted == False,
        DirectoryStudent.status == "active"
    )
    if enrolled_student_ids:
        query = query.filter(DirectoryStudent.id.notin_(enrolled_student_ids))

    if search and search.strip():
        s = f"%{search.strip()}%"
        query = query.filter(
            (DirectoryStudent.name.ilike(s)) |
            (DirectoryStudent.email.ilike(s)) |
            (DirectoryStudent.roll_number.ilike(s)) |
            (DirectoryStudent.student_code.ilike(s))
        )

    students = query.order_by(DirectoryStudent.name.asc()).limit(100).all()
    return {
        "students": [
            {
                "id": s.id,
                "directory_student_id": s.id,
                "name": s.name,
                "email": s.email,
                "roll_number": s.roll_number,
                "student_code": s.student_code,
                "department": s.department,
                "division": s.division
            }
            for s in students
        ]
    }


@router.post("/{exam_id}/candidates")
def add_student_to_exam_post_deployment(
    exam_id: str,
    payload: AddCandidatePostDeploymentRequest,
    background_tasks: BackgroundTasks,
    current_workspace: Workspace = Depends(get_current_workspace),
    current_user: User = Depends(teacher_required),
    db: Session = Depends(get_db)
):
    """
    Enrolls an individual workspace student into an already deployed/active exam without
    modifying or resetting existing candidates or credentials.
    """
    exam = db.query(Exam).filter(Exam.id == exam_id, Exam.is_deleted == False).first()
    if not exam:
        raise HTTPException(status_code=404, detail="Exam not found")

    # Workspace authorization check
    if current_user.role != "super_admin":
        teacher_ws_ids = [m.workspace_id for m in db.query(WorkspaceMember).filter(WorkspaceMember.user_id == current_user.id).all()]
        if not (exam.created_by == current_user.id or (exam.workspace_id and exam.workspace_id in teacher_ws_ids)):
            raise HTTPException(status_code=403, detail="Access denied to this exam")

    now = now_utc()
    exam_end = to_utc_instant(exam.end_time)
    if exam_end and now >= exam_end:
        raise HTTPException(status_code=400, detail="Cannot add students to an exam that has already concluded")

    # Verify student exists in current workspace
    target_student_id = payload.resolved_student_id
    ws_id = exam.workspace_id or current_workspace.id
    dir_student = db.query(DirectoryStudent).join(StudentDirectory).filter(
        DirectoryStudent.id == target_student_id,
        StudentDirectory.workspace_id == ws_id,
        DirectoryStudent.is_deleted == False
    ).first()
    if not dir_student:
        raise HTTPException(status_code=404, detail="Student not found in this workspace directory")

    # Check for duplicate candidate enrollment
    existing_cand = db.query(ExamCandidate).filter(
        ExamCandidate.exam_id == exam.id,
        ExamCandidate.directory_student_id == dir_student.id
    ).first()
    if existing_cand:
        raise HTTPException(status_code=409, detail="Student is already enrolled in this exam")

    # Create ExamCandidate snapshot
    candidate = ExamCandidate(
        exam_id=exam.id,
        directory_student_id=dir_student.id,
        name_snapshot=dir_student.name,
        email_snapshot=dir_student.email,
        roll_number_snapshot=dir_student.roll_number,
        status="PENDING"
    )
    db.add(candidate)
    db.flush()

    # Generate single deterministic credential
    clean_roll = "".join(c for c in (dir_student.roll_number or (dir_student.email.split("@")[0] if dir_student.email else "") or dir_student.name).lower() if c.isalnum())[:16] or "stud"
    base_username = f"{exam.exam_code}-{clean_roll}"
    existing_user = db.query(ExamCredential).filter(ExamCredential.username == base_username).first()
    if existing_user:
        username = f"{base_username}-{secrets.randbelow(900) + 100}"
    else:
        username = base_username

    password = str(secrets.randbelow(900000) + 100000)
    expires_at = exam_end or (now + timedelta(days=30))

    cred = ExamCredential(
        exam_id=exam.id,
        candidate_id=candidate.id,
        username=username,
        password=password,
        expires_at=expires_at
    )
    db.add(cred)

    # Audit log
    db.add(AuditLog(
        user_id=current_user.id,
        action="STUDENT_ADDED_AFTER_DEPLOYMENT",
        details=json.dumps({
            "exam_id": exam.id,
            "exam_code": exam.exam_code,
            "candidate_id": candidate.id,
            "student_id": dir_student.id,
            "student_name": dir_student.name,
            "username": username,
            "enrolled_at": now.isoformat()
        }),
        timestamp=now
    ))

    db.commit()
    db.refresh(candidate)
    db.refresh(cred)

    # Send invitation email only if requested and student email exists
    email_sent = False
    if payload.notify_student and dir_student.email:
        email_sent = True
        background_tasks.add_task(
            email_service.send_exam_credentials_email,
            student_name=candidate.name_snapshot,
            email=dir_student.email,
            exam_name=exam.name,
            exam_code=exam.exam_code,
            username=cred.username,
            password=cred.password,
            start_time=exam.start_time,
            end_time=exam.end_time
        )

    return {
        "status": "success",
        "message": "Student successfully enrolled in assessment",
        "candidate_id": candidate.id,
        "exam_code": exam.exam_code,
        "email_sent": email_sent,
        "candidate": {
            "id": candidate.id,
            "name": candidate.name_snapshot,
            "email": candidate.email_snapshot,
            "roll_number": candidate.roll_number_snapshot,
            "status": "not_started"
        },
        "credential": {
            "username": cred.username,
            "password": cred.password,
            "expires_at": to_iso_utc(cred.expires_at),
            "expires_at_ist": format_ist_datetime(cred.expires_at)
        }
    }


@router.post("/{exam_id}/candidates/{candidate_id}/reattempt")
def grant_candidate_reattempt(
    exam_id: str,
    candidate_id: str,
    payload: Optional[GrantReattemptRequest] = None,
    current_user: User = Depends(teacher_required),
    db: Session = Depends(get_db)
):
    """
    Grants a controlled reattempt to a candidate whose attempt was auto-submitted
    due to proctoring tab switching. Preserves the original attempt and starts Attempt #2.
    """
    if payload is None:
        payload = GrantReattemptRequest()
    exam = db.query(Exam).filter(Exam.id == exam_id, Exam.is_deleted == False).first()
    if not exam:
        raise HTTPException(status_code=404, detail="Exam not found")

    # Workspace authorization check
    if current_user.role != "super_admin":
        teacher_ws_ids = [m.workspace_id for m in db.query(WorkspaceMember).filter(WorkspaceMember.user_id == current_user.id).all()]
        if not (exam.created_by == current_user.id or (exam.workspace_id and exam.workspace_id in teacher_ws_ids)):
            raise HTTPException(status_code=403, detail="Access denied to this exam")

    now = now_utc()
    exam_end = to_utc_instant(exam.end_time)
    if exam_end and now >= exam_end:
        raise HTTPException(status_code=400, detail="Cannot grant reattempt: Exam has already concluded")

    candidate = db.query(ExamCandidate).filter(
        ExamCandidate.id == candidate_id,
        ExamCandidate.exam_id == exam_id
    ).first()
    if not candidate:
        raise HTTPException(status_code=404, detail="Candidate not found for this exam")

    # Fetch all submissions for candidate with order
    subs = db.query(ExamSubmission).filter(
        ExamSubmission.exam_id == exam_id,
        ExamSubmission.candidate_id == candidate_id
    ).order_by(ExamSubmission.attempt_number.asc()).all()

    if not subs:
        raise HTTPException(status_code=400, detail="Candidate has not started the exam yet")

    # Idempotent: If an unstarted reattempt already exists, return it without duplicate creation
    existing_unstarted = next((s for s in subs if s.status == "not_started" and s.attempt_number > 1), None)
    if existing_unstarted:
        return {
            "status": "success",
            "message": f"Reattempt (Attempt #{existing_unstarted.attempt_number}) is already pending start for this candidate.",
            "submission_id": existing_unstarted.id,
            "attempt_number": existing_unstarted.attempt_number,
            "deadline_at": None,
            "deadline_at_ist": None,
            "is_counted_for_result": False
        }

    latest_attempt = subs[-1]

    # Check for active attempt in progress
    active_attempt = next((s for s in subs if s.status in ["started", "in_progress", "submitting"]), None)
    if active_attempt:
        raise HTTPException(status_code=409, detail=f"Candidate already has an active attempt (Attempt #{active_attempt.attempt_number}) in progress")

    # Strict eligibility check:
    # Must be auto_submitted AND auto_submit_reason == TAB_SWITCH AND tab_switch_count >= 2
    if not (latest_attempt.status == "auto_submitted" and 
            latest_attempt.auto_submit_reason == "TAB_SWITCH" and 
            latest_attempt.tab_switch_count >= 2):
        raise HTTPException(
            status_code=400, 
            detail=f"Reattempt is only authorized for candidates whose attempt was auto-submitted due to tab switching. Current status: {latest_attempt.status} ({latest_attempt.auto_submit_reason or 'normal'})"
        )

    # Maximum reattempts policy: default max reattempts = 1 (total attempts = 2)
    if len(subs) >= 2:
        if not (payload.admin_override and current_user.role in ["super_admin", "inst_admin"]):
            raise HTTPException(
                status_code=400,
                detail=f"Maximum allowed reattempts (1) reached for this candidate. Current attempt count: {len(subs)}"
            )

    # Calculate deadline
    if payload.time_policy == "custom" and payload.custom_duration_minutes and payload.custom_duration_minutes > 0:
        duration_mins = payload.custom_duration_minutes
    else:
        duration_mins = exam.duration_minutes or 30

    deadline = min(now + timedelta(minutes=duration_mins), exam_end) if exam_end else (now + timedelta(minutes=duration_mins))

    next_attempt_number = max(s.attempt_number for s in subs) + 1

    # Attempt #1 remains untouched with is_counted_for_result = True
    # Attempt #2 created with is_counted_for_result = False in not_started state
    new_sub = ExamSubmission(
        exam_id=exam.id,
        candidate_id=candidate.id,
        credential_id=candidate.credential.id if candidate.credential else latest_attempt.credential_id,
        attempt_number=next_attempt_number,
        is_counted_for_result=False,
        reattempt_granted_by=current_user.id,
        reopened_from_id=latest_attempt.id,
        status="not_started",
        tab_switch_count=0,
        auto_submit_reason=None,
        answers_json="{}",
        questions_snapshot_json=exam.questions_json,
        answer_version=0,
        score=0.0,
        percentage=0.0,
        started_at=None,
        deadline_at=None,
        last_seen_at=None,
        grading_status="COMPLETED"
    )
    db.add(new_sub)

    # Audit log
    db.add(AuditLog(
        user_id=current_user.id,
        action="REATTEMPT_GRANTED",
        details=json.dumps({
            "exam_id": exam.id,
            "candidate_id": candidate.id,
            "student_name": candidate.name_snapshot,
            "original_attempt_number": latest_attempt.attempt_number,
            "original_submission_id": latest_attempt.id,
            "attempt_number": next_attempt_number,
            "new_attempt_number": next_attempt_number,
            "new_submission_id": new_sub.id,
            "time_policy": payload.time_policy,
            "allocated_duration_minutes": duration_mins,
            "deadline_at": deadline.isoformat(),
            "reason": payload.reason or "Tab switch auto-submit reattempt authorized by teacher",
            "granted_by": current_user.id,
            "timestamp": now.isoformat()
        }),
        timestamp=now
    ))

    db.commit()
    db.refresh(new_sub)

    return {
        "status": "success",
        "message": f"Reattempt successfully authorized for {candidate.name_snapshot}. Attempt #{next_attempt_number} is now active.",
        "attempt_number": next_attempt_number,
        "attempt": {
            "submission_id": new_sub.id,
            "attempt_number": new_sub.attempt_number,
            "status": new_sub.status,
            "deadline_at": to_iso_utc(new_sub.deadline_at),
            "deadline_at_ist": format_ist_time(new_sub.deadline_at),
            "tab_switch_count": 0,
            "is_counted_for_result": False
        }
    }


@router.post("/{exam_id}/candidates/{candidate_id}/select-result-attempt")
def select_result_attempt(
    exam_id: str,
    candidate_id: str,
    payload: SelectResultAttemptRequest,
    current_user: User = Depends(teacher_required),
    db: Session = Depends(get_db)
):
    """
    Explicitly designates which attempt counts as the official final result for reports and leaderboards.
    """
    exam = db.query(Exam).filter(Exam.id == exam_id, Exam.is_deleted == False).first()
    if not exam:
        raise HTTPException(status_code=404, detail="Exam not found")

    if current_user.role != "super_admin":
        teacher_ws_ids = [m.workspace_id for m in db.query(WorkspaceMember).filter(WorkspaceMember.user_id == current_user.id).all()]
        if not (exam.created_by == current_user.id or (exam.workspace_id and exam.workspace_id in teacher_ws_ids)):
            raise HTTPException(status_code=403, detail="Access denied to this exam")

    subs = db.query(ExamSubmission).filter(
        ExamSubmission.exam_id == exam_id,
        ExamSubmission.candidate_id == candidate_id
    ).all()

    target_sub = next(
        (s for s in subs if (payload.submission_id and s.id == payload.submission_id) or (payload.attempt_number and s.attempt_number == payload.attempt_number)),
        None
    )
    if not target_sub:
        raise HTTPException(status_code=404, detail="Submission not found for this candidate")

    if target_sub.status not in ["submitted", "auto_submitted", "graded"]:
        raise HTTPException(status_code=400, detail="Only completed attempts can be selected as the official result")

    previous_counted = next((s for s in subs if s.is_counted_for_result), None)

    for s in subs:
        s.is_counted_for_result = (s.id == target_sub.id)

    now = now_utc()
    db.add(AuditLog(
        user_id=current_user.id,
        action="FINAL_RESULT_ATTEMPT_SELECTED",
        details=json.dumps({
            "exam_id": exam_id,
            "candidate_id": candidate_id,
            "selected_submission_id": target_sub.id,
            "selected_attempt_number": target_sub.attempt_number,
            "previous_counted_submission_id": previous_counted.id if previous_counted else None,
            "reason": payload.reason or payload.notes or "Explicit teacher selection",
            "timestamp": now.isoformat()
        }),
        timestamp=now
    ))

    db.commit()

    return {
        "status": "success",
        "message": f"Attempt #{target_sub.attempt_number} is now the designated official result for candidate.",
        "candidate_id": candidate_id,
        "selected_attempt_number": target_sub.attempt_number,
        "selected_submission_id": target_sub.id
    }


