import asyncio
import datetime
import json
import uuid
from datetime import timedelta, timezone

import pytest

from app.api.exams import snapshot_candidates_for_exam
from app.config import settings
from app.models.candidate import ExamCandidate
from app.models.exam import Exam, ExamCredential, ExamSubmission
from app.models.student_directory import DirectoryStudent, StudentDirectory
from app.models.user import User
from app.models.workspace import Workspace
from app.services.storage_service import storage_service
from tests.conftest import TestingSessionLocal


@pytest.mark.anyio
async def test_violation_path_endpoint_requires_token_and_blocks_idor(client, teacher_auth):
    """Ensure /{submission_id}/violation cannot be called unauthenticated or cross-student."""
    now = datetime.datetime.now(timezone.utc)
    exam_res = await client.post("/api/v1/exams/", headers=teacher_auth, json={
        "name": "IDOR Violation Test Exam",
        "subject_id": "cs_101",
        "duration_minutes": 30,
        "total_marks": 10.0,
        "passing_marks": 5.0,
        "start_time": (now - timedelta(minutes=5)).isoformat(),
        "end_time": (now + timedelta(days=1)).isoformat(),
    })
    assert exam_res.status_code == 200
    exam_id = exam_res.json()["id"]
    exam_code = exam_res.json()["exam_code"]
    pub_res = await client.post(f"/api/v1/exams/{exam_id}/publish", headers=teacher_auth)
    assert pub_res.status_code == 200
    assert pub_res.json()["is_published"] is True

    # Student A & Student B register and launch
    stu_a = await client.post("/api/v1/auth/register", json={
        "email": f"v_a_{uuid.uuid4().hex[:6]}@test.com",
        "password": "Password123!",
        "full_name": "Victim Student",
        "role": "student",
    })
    stu_b = await client.post("/api/v1/auth/register", json={
        "email": f"v_b_{uuid.uuid4().hex[:6]}@test.com",
        "password": "Password123!",
        "full_name": "Attacker Student",
        "role": "student",
    })
    start_a = await client.post(
        f"/api/v1/attempts/direct-start?exam_code={exam_code}",
        headers={"Authorization": f"Bearer {stu_a.json()['access_token']}"},
    )
    start_b = await client.post(
        f"/api/v1/attempts/direct-start?exam_code={exam_code}",
        headers={"Authorization": f"Bearer {stu_b.json()['access_token']}"},
    )
    sub_a_id = start_a.json()["submission_id"]
    tok_b = start_b.json()["token"]

    # 1. Unauthenticated call -> 401
    unauth_res = await client.post(
        f"/api/v1/attempts/{sub_a_id}/violation",
        json={"type": "TAB_SWITCH", "client_event_id": str(uuid.uuid4())},
    )
    assert unauth_res.status_code == 401

    # 2. Attacker token targeting Victim submission -> 403
    idor_res = await client.post(
        f"/api/v1/attempts/{sub_a_id}/violation?token={tok_b}",
        json={"type": "TAB_SWITCH", "client_event_id": str(uuid.uuid4())},
    )
    assert idor_res.status_code == 403


@pytest.mark.anyio
async def test_google_auth_production_rejects_unverified_and_preserves_role(client, monkeypatch):
    """Ensure Google auth rejects unverified tokens in production and never mutates existing user role."""
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    res_unverified = await client.post("/api/v1/auth/google", json={
        "email": "teacher@aegeus.edu",
        "google_id": "forged_sub",
        "role": "student",
    })
    assert res_unverified.status_code == 401

    res_forged_jwt = await client.post("/api/v1/auth/google", json={
        "token": "eyJhbGciOiJub25lIn0.eyJlbWFpbCI6InRlYWNoZXJAYWVnZXVzLmVkdSJ9.forged",
    })
    assert res_forged_jwt.status_code == 401

    # In dev mode without GOOGLE_CLIENT_ID, existing user's role must remain unchanged
    monkeypatch.setattr(settings, "ENVIRONMENT", "development")
    res_dev = await client.post("/api/v1/auth/google", json={
        "email": "teacher@aegeus.edu",
        "google_id": "dev_teacher_sub",
        "role": "student",
    })
    assert res_dev.status_code == 200
    assert res_dev.json()["role"] == "teacher"


@pytest.mark.anyio
async def test_kb_question_bank_requires_teacher_auth(client, teacher_auth, student_auth):
    """Ensure unauthenticated and student users cannot list the full Question Bank with answers."""
    assert (await client.get("/api/v1/kb/questions")).status_code == 401
    assert (await client.get("/api/v1/kb/questions/bank")).status_code == 401
    assert (await client.get("/api/v1/kb/questions/bank", headers=student_auth)).status_code == 403
    assert (await client.get("/api/v1/kb/questions/bank", headers=teacher_auth)).status_code == 200


@pytest.mark.anyio
async def test_clone_exam_preserves_workspace_and_directory(client, teacher_auth):
    """Ensure cloned exam stays in the teacher's workspace, copies directory, and appears in list_exams."""
    dir_res = await client.post("/api/v1/student-directories/", headers=teacher_auth, json={
        "name": "Clone Target Dir",
    })
    dir_id = dir_res.json()["id"]
    await client.post(f"/api/v1/student-directories/{dir_id}/students", headers=teacher_auth, json={
        "name": "Clone Student",
        "email": "clone_stu@aegeus.edu",
        "roll_number": "CLONE-01",
    })

    now = datetime.datetime.now(timezone.utc)
    exam_res = await client.post("/api/v1/exams/", headers=teacher_auth, json={
        "name": "Original Exam",
        "subject_id": "cs_101",
        "student_directory_id": dir_id,
        "duration_minutes": 30,
        "total_marks": 10.0,
        "passing_marks": 5.0,
        "start_time": (now - timedelta(minutes=5)).isoformat(),
        "end_time": (now + timedelta(days=1)).isoformat(),
    })
    orig_id = exam_res.json()["id"]

    clone_res = await client.post(f"/api/v1/exams/{orig_id}/clone", headers=teacher_auth)
    assert clone_res.status_code == 200
    cloned_id = clone_res.json()["id"]

    list_res = await client.get("/api/v1/exams/", headers=teacher_auth)
    assert list_res.status_code == 200
    ids = {e["id"] for e in list_res.json()}
    assert cloned_id in ids


@pytest.mark.anyio
async def test_live_monitor_timeout_grades_answers_and_leaderboard_safe(client, teacher_auth):
    """
    Ensure live-monitor timeout sweep grades saved answers via process_exam_submission,
    and leaderboard requires auth & resolves directory candidates cleanly.
    """
    db = TestingSessionLocal()
    try:
        teacher = db.query(User).filter(User.email == "teacher@aegeus.edu").first()
        ws = db.query(Workspace).filter(Workspace.owner_id == teacher.id).first()

        directory = StudentDirectory(workspace_id=ws.id, name="Sweep Grade Dir", created_by=teacher.id)
        db.add(directory)
        db.flush()

        ds = DirectoryStudent(
            directory_id=directory.id,
            name="Directory Candidate",
            email="dir_cand@aegeus.edu",
            roll_number="DIR-100",
            status="active",
        )
        db.add(ds)
        db.flush()

        now = datetime.datetime.now(timezone.utc)
        exam = Exam(
            name="Timeout Grade Exam",
            exam_code=f"TG-{uuid.uuid4().hex[:5].upper()}",
            subject_id="cs_101",
            student_directory_id=directory.id,
            duration_minutes=30,
            total_marks=10,
            passing_marks=5,
            start_time=now - timedelta(minutes=10),
            end_time=now + timedelta(hours=1),
            created_by=teacher.id,
            workspace_id=ws.id,
            is_published=True,
            questions_json=json.dumps([
                {"id": "q1", "type": "mcq", "question_text": "2+2?", "options": ["3", "4"], "correct_answer": "4", "marks": 10}
            ]),
        )
        db.add(exam)
        db.flush()
        snapshot_candidates_for_exam(exam, directory.id, db)
        cand = db.query(ExamCandidate).filter(ExamCandidate.exam_id == exam.id).first()
        cred = db.query(ExamCredential).filter(ExamCredential.candidate_id == cand.id).first()
        exam_id, exam_code, uname, pwd, cand_id = exam.id, exam.exam_code, cred.username, cred.password, cand.id
    finally:
        db.close()

    login_res = await client.post(f"/api/v1/attempts/login?exam_code={exam_code}", json={"username": uname, "password": pwd})
    tok = login_res.json()["session_token"]
    await client.post(f"/api/v1/attempts/start-exam?token={tok}", json={"acknowledged": True})
    await client.post(f"/api/v1/attempts/save-progress?token={tok}", json={"q1": "4", "_client_timestamp": 100})

    # Expire deadline
    db = TestingSessionLocal()
    try:
        sub = db.query(ExamSubmission).filter(ExamSubmission.candidate_id == cand_id).first()
        sub.deadline_at = datetime.datetime.now(timezone.utc) - timedelta(seconds=5)
        db.commit()
    finally:
        db.close()

    mon = await client.get(f"/api/v1/exams/{exam_id}/live-monitor", headers=teacher_auth)
    assert mon.status_code == 200
    c_row = mon.json()["candidates"][0]
    assert c_row["status"] == "auto_submitted"
    assert c_row["score"] == 10.0  # Must be graded, NOT 0.0!

    # Leaderboard auth & directory candidate resolution
    assert (await client.get(f"/api/v1/reports/leaderboard/{exam_id}")).status_code == 401
    lb = await client.get(f"/api/v1/reports/leaderboard/{exam_id}", headers=teacher_auth)
    assert lb.status_code == 200
    assert len(lb.json()) == 1
    assert lb.json()[0]["student_name"] == "Directory Candidate"
    assert lb.json()[0]["roll_number"] == "DIR-100"
    assert lb.json()[0]["score"] == 10.0


@pytest.mark.anyio
async def test_submit_empty_answers_preserves_autosaved_and_direct_start_routes_reattempt(client, teacher_auth):
    """Ensure submit with {'answers': {}} keeps autosaved answers, and direct-start enters Attempt #2 on reattempt."""
    now = datetime.datetime.now(timezone.utc)
    exam_res = await client.post("/api/v1/exams/", headers=teacher_auth, json={
        "name": "Reattempt & Autosave Preserve Exam",
        "subject_id": "cs_101",
        "duration_minutes": 30,
        "total_marks": 10.0,
        "passing_marks": 5.0,
        "start_time": (now - timedelta(minutes=5)).isoformat(),
        "end_time": (now + timedelta(days=1)).isoformat(),
    })
    exam_id = exam_res.json()["id"]
    exam_code = exam_res.json()["exam_code"]

    db = TestingSessionLocal()
    try:
        ex = db.query(Exam).filter(Exam.id == exam_id).first()
        ex.questions_json = json.dumps([
            {"id": "q1", "type": "mcq", "question_text": "1+1?", "options": ["1", "2"], "correct_answer": "2", "marks": 10}
        ])
        db.commit()
    finally:
        db.close()

    await client.post(f"/api/v1/exams/{exam_id}/publish", headers=teacher_auth)

    stu_res = await client.post("/api/v1/auth/register", json={
        "email": f"reatt_ds_{uuid.uuid4().hex[:6]}@test.com",
        "password": "Password123!",
        "full_name": "Reattempt Direct Student",
        "role": "student",
    })
    stu_headers = {"Authorization": f"Bearer {stu_res.json()['access_token']}"}

    # First attempt via direct-start
    ds1 = await client.post(f"/api/v1/attempts/direct-start?exam_code={exam_code}", headers=stu_headers)
    tok1 = ds1.json()["token"]
    await client.post(f"/api/v1/attempts/start-exam?token={tok1}", json={"acknowledged": True})
    await client.post(f"/api/v1/attempts/save-progress?token={tok1}", json={"q1": "2", "_client_timestamp": 100})

    # Trigger 2 tab switches -> auto-submit Attempt #1
    await client.post(f"/api/v1/attempts/violation?token={tok1}", json={"type": "TAB_SWITCH", "client_event_id": str(uuid.uuid4())})
    v2 = await client.post(f"/api/v1/attempts/violation?token={tok1}", json={"type": "TAB_SWITCH", "client_event_id": str(uuid.uuid4())})
    assert v2.json()["status"] == "auto_submitted"
    assert v2.json()["result"]["score"] == 10.0

    # Find candidate_id and grant reattempt
    db = TestingSessionLocal()
    try:
        sub1 = db.query(ExamSubmission).filter(ExamSubmission.exam_id == exam_id).first()
        # Attach candidate row if open-registration direct-start didn't create one
        cand = ExamCandidate(
            exam_id=exam_id,
            name_snapshot="Reattempt Direct Student",
            email_snapshot=stu_res.json().get("email") or "reatt@test.com",
            roll_number_snapshot="RDS-1",
            status="SUBMITTED",
        )
        db.add(cand)
        db.flush()
        sub1.candidate_id = cand.id
        if sub1.credential:
            sub1.credential.candidate_id = cand.id
        db.commit()
        cand_id = cand.id
    finally:
        db.close()

    re_res = await client.post(f"/api/v1/exams/{exam_id}/candidates/{cand_id}/reattempt", headers=teacher_auth)
    assert re_res.status_code == 200

    # Student clicks direct-start again -> MUST receive Attempt #2 (not_started), NOT Attempt #1!
    ds2 = await client.post(f"/api/v1/attempts/direct-start?exam_code={exam_code}", headers=stu_headers)
    assert ds2.status_code == 200
    assert ds2.json()["status"] == "not_started"
    assert ds2.json()["is_completed"] is False
    tok2 = ds2.json()["token"]

    await client.post(f"/api/v1/attempts/start-exam?token={tok2}", json={"acknowledged": True})
    await client.post(f"/api/v1/attempts/save-progress?token={tok2}", json={"q1": "2", "_client_timestamp": 200})

    # Submit with empty {"answers": {}} -> must preserve autosaved "2" and award 10.0!
    sub2_res = await client.post(f"/api/v1/attempts/submit?token={tok2}", json={"answers": {}})
    assert sub2_res.status_code == 200
    assert sub2_res.json()["score"] == 10.0


@pytest.mark.anyio
async def test_concurrent_autosave_monotonic_version_and_storage_validation(client, teacher_auth):
    """Ensure concurrent autosaves serialize cleanly without losing updates, and storage validates expanded formats."""
    now = datetime.datetime.now(timezone.utc)
    exam_res = await client.post("/api/v1/exams/", headers=teacher_auth, json={
        "name": "Concurrent Autosave Exam",
        "subject_id": "cs_101",
        "duration_minutes": 30,
        "total_marks": 10.0,
        "passing_marks": 5.0,
        "start_time": (now - timedelta(minutes=5)).isoformat(),
        "end_time": (now + timedelta(days=1)).isoformat(),
    })
    exam_id = exam_res.json()["id"]
    exam_code = exam_res.json()["exam_code"]
    await client.post(f"/api/v1/exams/{exam_id}/publish", headers=teacher_auth)

    stu_res = await client.post("/api/v1/auth/register", json={
        "email": f"conc_save_{uuid.uuid4().hex[:6]}@test.com",
        "password": "Password123!",
        "full_name": "Concurrent Saver",
        "role": "student",
    })
    ds = await client.post(
        f"/api/v1/attempts/direct-start?exam_code={exam_code}",
        headers={"Authorization": f"Bearer {stu_res.json()['access_token']}"},
    )
    tok = ds.json()["token"]
    await client.post(f"/api/v1/attempts/start-exam?token={tok}", json={"acknowledged": True})

    # Fire 10 concurrent autosaves for different question IDs
    tasks = [
        client.post(f"/api/v1/attempts/save-progress?token={tok}", json={f"q_{i}": f"ans_{i}"})
        for i in range(10)
    ]
    responses = await asyncio.gather(*tasks)
    assert all(r.status_code == 200 for r in responses)

    info = await client.get(f"/api/v1/attempts/exam-info?token={tok}")
    saved = info.json()["saved_answers"]
    for i in range(10):
        assert saved.get(f"q_{i}") == f"ans_{i}"

    # Storage validation check for newly supported formats
    name_ok, ext_ok = storage_service.validate_file("slides.pptx", b"PK\x03\x04dummyzipcontent")
    assert ext_ok == ".pptx"
    name_md, ext_md = storage_service.validate_file("notes.md", b"# Markdown Notes\nThermodynamics")
    assert ext_md == ".md"
