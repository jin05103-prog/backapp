import csv
import io
import logging
import os
import re
import httpx
from datetime import date, datetime, timedelta, timezone
from typing import Literal
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from app.infrastructure.postgresql import get_postgresql_db
from app.infrastructure.sql_helper import id_from, like_contains
from sqlalchemy.exc import IntegrityError
from app.model.admin_account_model import AdminAccount
from app.model.doctor_model import Doctor
from app.model.doctor_verification_review_model import DoctorVerificationReview
from app.model.clinical_record_access_model import ClinicalRecordAccess, ClinicalRecordAccessEvent
from app.model.hospital_model import Hospital
from app.model.license_forgery_log_model import LicenseForgeryLog
from app.model.order_model import Order
from app.model.comment_model import Comment
from app.model.post_model import Post, KST
from app.model.post_report_model import PostReport
from app.model.user_notification_model import UserNotification
from app.model.pregnancy_model import Pregnancy
from app.model.product_model import Product
from app.model.relationship_model import Relationship
from app.model.risk_analysis_model import RiskPredictionRun
from app.model.user_model import User
from app.schema.common_schema import ApiResponseDTO
from app.schema.doctor_verification_schema import AdminLoginDTO, DoctorReviewDTO
from app.service.admin_auth_service import (ADMIN_COOKIE, ADMIN_TTL, AdminAuthService, admin_key,
    admin_secure, check_admin_origin, password_hash, get_admin_auth_service, require_admin, require_perm)
from app.enum.post_enum import PostStatus
from app.service.doctor_license_storage import DoctorLicenseStorage, get_doctor_license_storage
from app.service.doctor_verification_service import DoctorVerificationService
from app.service.member_notice_service import send_member_notice_push

router = APIRouter()
audit = logging.getLogger("admin.audit")  # 누가 무엇을 바꿨는지 남기는 운영 로그


def response(data=None, message="관리자 요청 완료"):
    result = JSONResponse(ApiResponseDTO(success=True, message=message, data=data).model_dump(mode="json"))
    result.headers["Cache-Control"] = "no-store"
    result.headers["Referrer-Policy"] = "no-referrer"
    return result


@router.post("/login")
async def login(values: AdminLoginDTO, request: Request, service: AdminAuthService = Depends(get_admin_auth_service)):
    check_admin_origin(request)
    token = await service.login(values.username, values.password, request.client.host if request.client else "unknown")
    result = response(message="관리자 로그인 완료")
    result.set_cookie(ADMIN_COOKIE, token, max_age=ADMIN_TTL, path="/admin", httponly=True, secure=admin_secure(), samesite="strict")
    return result


@router.get("/session")
async def session(username: str = Depends(require_admin)):
    return response({"username": username})


class AdminCreateDTO(BaseModel):
    model_config = {"extra": "forbid"}
    username: str = Field(pattern=r"^[a-z0-9._-]{4,32}$")
    name: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=10, max_length=128)
    role: Literal["SUPER", "REVIEWER", "OPERATOR", "AUDITOR"]


def admin_account_data(a):
    return {"username": a.username, "name": a.name, "role": a.role, "is_active": a.is_active, "created_at": iso(a.created_at)}


@router.post("/admins")
async def create_admin(values: AdminCreateDTO, request: Request, username: str = Depends(require_admin),
        service: AdminAuthService = Depends(get_admin_auth_service), db: AsyncSession = Depends(get_postgresql_db)):
    check_admin_origin(request)
    if not await service.is_super(username):
        raise HTTPException(403, "관리자 계정을 만들 권한이 없습니다.")
    if values.username == os.getenv("ADMIN_USERNAME"):
        raise HTTPException(409, "이미 사용 중인 아이디입니다.")
    account = AdminAccount(username=values.username, name=values.name.strip(), role=values.role,
        password_hash=await run_in_threadpool(password_hash, values.password), created_by=username)
    db.add(account)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(409, "이미 사용 중인 아이디입니다.")
    return response(admin_account_data(account), "관리자 계정 생성 완료")


@router.get("/admins")
async def list_admins(username: str = Depends(require_admin), service: AdminAuthService = Depends(get_admin_auth_service),
        db: AsyncSession = Depends(get_postgresql_db)):
    if not await service.is_super(username):
        raise HTTPException(403, "관리자 계정을 볼 권한이 없습니다.")
    rows = (await db.scalars(select(AdminAccount).order_by(AdminAccount.id.desc()))).all()
    return response({"items": [admin_account_data(a) for a in rows]})


@router.post("/logout")
async def logout(request: Request, username: str = Depends(require_admin), service: AdminAuthService = Depends(get_admin_auth_service)):
    check_admin_origin(request)
    await service.redis.delete(admin_key(request.cookies[ADMIN_COOKIE]))
    result = response(message="관리자 로그아웃 완료")
    result.delete_cookie(ADMIN_COOKIE, path="/admin", httponly=True, secure=admin_secure(), samesite="strict")
    return result


def doctor_data(d):
    return {"id": d.id, "doctor_name": d.doctor_name, "doctor_email": d.doctor_email,
        "doctor_phone": d.doctor_phone, "doctor_hospital": d.doctor_hospital,
        "doctor_license_number": d.doctor_license_number, "verification_status": d.doctor_review_status,
        "submission_version": d.doctor_submission_version,
        "submitted_at": iso(d.doctor_submitted_at), "reviewed_at": iso(d.doctor_reviewed_at),
        "rejection_reason": d.doctor_rejection_reason, "has_evidence": bool(d.doctor_verification_file_key),
        "doctor_profession": d.doctor_profession, "provider": d.doctor_provider}


@router.get("/doctors")
async def doctors(status: Literal["PENDING", "APPROVED", "REJECTED"] = "PENDING", page: int = Query(default=1, ge=1),
                  username: str = Depends(require_perm("read")), db: AsyncSession = Depends(get_postgresql_db)):
    conditions = (Doctor.doctor_review_status == status, Doctor.doctor_status.is_(True), Doctor.doctor_deleted_at.is_(None))
    count = await db.scalar(select(func.count()).select_from(Doctor).where(*conditions))
    rows = (await db.execute(select(Doctor).where(*conditions).order_by(Doctor.doctor_submitted_at.desc().nullslast(), Doctor.id.desc()).offset((page-1)*PAGE_SIZE).limit(PAGE_SIZE))).scalars().all()
    return response({"items": [doctor_data(d) for d in rows], "total": count, "page": page, "page_size": PAGE_SIZE})


async def find_doctor(db, doctor_id):
    d = await db.get(Doctor, doctor_id)
    if d is None or not d.doctor_status or d.doctor_deleted_at:
        raise HTTPException(404, "의료진을 찾을 수 없습니다.")
    return d


@router.get("/doctors/{doctor_id}")
async def detail(doctor_id: int, username: str = Depends(require_perm("read")), db: AsyncSession = Depends(get_postgresql_db)):
    d = await find_doctor(db, doctor_id)
    rows = (await db.execute(select(DoctorVerificationReview).where(DoctorVerificationReview.doctor_id == doctor_id).order_by(DoctorVerificationReview.id.desc()))).scalars().all()
    data = doctor_data(d)
    data["reviews"] = [{"decision": r.decision, "reviewer": r.reviewer, "reason": r.reason,
        "submission_version": r.submission_version, "reviewed_at": r.reviewed_at.isoformat()} for r in rows]
    return response(data)


@router.get("/doctors/{doctor_id}/license-url")
async def license_url(doctor_id: int, username: str = Depends(require_perm("doctor:write")), db: AsyncSession = Depends(get_postgresql_db),
                      storage: DoctorLicenseStorage = Depends(get_doctor_license_storage)):
    d = await find_doctor(db, doctor_id)
    audit.info("license_url admin=%s doctor_id=%s", username, doctor_id)
    return response({"url": await storage.view_url(d.doctor_verification_file_key), "expires_in": 120})


FORGERY_URL = os.environ.get("FORGERY_SERVICE_URL", "http://127.0.0.1:8765")
FORGERY_KEY = os.environ.get("FORGERY_API_KEY", "")


FORGERY_MODEL_ID = os.environ.get("FORGERY_MODEL_ID", "s4_from_v4")


async def log_forgery_ai(db, d, result):
    """AI 분석 결과를 (의료진, 제출 회차) 단위로 저장합니다. 실패해도 분석/검토 흐름은 막지 않습니다."""
    try:
        thr = result.get("thresholds") or {}
        row = (await db.execute(select(LicenseForgeryLog).where(LicenseForgeryLog.doctor_id == d.id,
            LicenseForgeryLog.submission_version == d.doctor_submission_version))).scalar_one_or_none()
        if row is None:
            row = LicenseForgeryLog(doctor_id=d.id, submission_version=d.doctor_submission_version)
            db.add(row)
        row.ai_score, row.ai_seg_max, row.ai_level = result.get("score"), result.get("seg_max"), result.get("level")
        row.ai_review_thr, row.ai_high_risk_thr = thr.get("review"), thr.get("high_risk")
        row.model_id, row.ai_checked_at = FORGERY_MODEL_ID, datetime.now(timezone.utc)
        await db.commit()
    except Exception:
        await db.rollback()
        audit.exception("forgery_log ai save failed doctor_id=%s", d.id)


async def log_forgery_human(db, d, decision, reviewer):
    """사람의 최종 판정을 같은 행에 기록합니다(AI 분석 전이었다면 AI 칸은 비어 있는 행을 만듭니다)."""
    try:
        row = (await db.execute(select(LicenseForgeryLog).where(LicenseForgeryLog.doctor_id == d.id,
            LicenseForgeryLog.submission_version == d.doctor_submission_version))).scalar_one_or_none()
        if row is None:
            row = LicenseForgeryLog(doctor_id=d.id, submission_version=d.doctor_submission_version)
            db.add(row)
        row.human_decision, row.reviewer, row.decided_at = decision, reviewer, datetime.now(timezone.utc)
        await db.commit()
    except Exception:
        await db.rollback()
        audit.exception("forgery_log human save failed doctor_id=%s", d.id)


@router.post("/doctors/{doctor_id}/license-forgery-check")
async def license_forgery_check(doctor_id: int, request: Request,
                                username: str = Depends(require_perm("doctor:write")),
                                db: AsyncSession = Depends(get_postgresql_db),
                                storage: DoctorLicenseStorage = Depends(get_doctor_license_storage)):
    check_admin_origin(request)
    d = await find_doctor(db, doctor_id)
    audit.info("license_forgery_check admin=%s doctor_id=%s", username, doctor_id)  # 이미지/이름은 기록하지 않음
    try:
        url = await storage.view_url(d.doctor_verification_file_key)          # 120초짜리 임시 URL
        async with httpx.AsyncClient(timeout=30) as http:
            img = await http.get(url)
            img.raise_for_status()
            r = await http.post(f"{FORGERY_URL}/verify", headers={"X-API-Key": FORGERY_KEY},
                                files={"file": ("license", img.content)})
            r.raise_for_status()
        result = r.json()
        await log_forgery_ai(db, d, result)
        return response({"status": "DONE", "result": result})
    except Exception:
        audit.exception("license_forgery_check failed doctor_id=%s", doctor_id)
        return response({"status": "FAILED", "result": None}, "이미지 위조 분석을 실행하지 못했습니다.")


@router.post("/doctors/{doctor_id}/review")
async def review(doctor_id: int, values: DoctorReviewDTO, request: Request,
                 username: str = Depends(require_perm("doctor:write")), db: AsyncSession = Depends(get_postgresql_db),
                 storage: DoctorLicenseStorage = Depends(get_doctor_license_storage)):
    check_admin_origin(request)
    d = await DoctorVerificationService(db, storage).review(doctor_id, values.decision, values.submission_version, values.reason, username)
    await log_forgery_human(db, d, values.decision, username)
    return response(doctor_data(d), "면허 검토 결과 저장 완료")


def forgery_row(r):
    flagged = None if r.ai_score is None or r.ai_review_thr is None else r.ai_score >= r.ai_review_thr
    agree = None
    if flagged is not None and r.human_decision:
        agree = flagged == (r.human_decision == "REJECTED")   # AI 의심 == 사람 반려
    return {"id": r.id, "doctor_id": r.doctor_id, "submission_version": r.submission_version,
        "ai_score": r.ai_score, "ai_seg_max": r.ai_seg_max, "ai_level": r.ai_level, "ai_flagged": flagged,
        "ai_review_thr": r.ai_review_thr, "ai_high_risk_thr": r.ai_high_risk_thr, "model_id": r.model_id,
        "ai_checked_at": iso(r.ai_checked_at), "human_decision": r.human_decision, "reviewer": r.reviewer,
        "decided_at": iso(r.decided_at), "agree": agree}


@router.get("/forgery-log")
async def forgery_log(page: int = Query(default=1, ge=1), username: str = Depends(require_perm("read")),
                      db: AsyncSession = Depends(get_postgresql_db)):
    """AI 판정과 사람 판정 기록. summary 는 둘 다 있는 건만 비교합니다(사람 판정이 정답이 아님에 유의)."""
    total = await db.scalar(select(func.count()).select_from(LicenseForgeryLog))
    rows = (await db.execute(select(LicenseForgeryLog).order_by(LicenseForgeryLog.id.desc())
        .offset((page - 1) * PAGE_SIZE).limit(PAGE_SIZE))).scalars().all()
    both = [forgery_row(r) for r in (await db.execute(select(LicenseForgeryLog).where(
        LicenseForgeryLog.ai_score.is_not(None), LicenseForgeryLog.human_decision.is_not(None)))).scalars().all()]
    rej, app = [x for x in both if x["human_decision"] == "REJECTED"], [x for x in both if x["human_decision"] == "APPROVED"]
    summary = {"compared": len(both), "human_rejected": len(rej), "human_approved": len(app),
        "ai_flagged_among_rejected": sum(x["ai_flagged"] for x in rej),
        "ai_flagged_among_approved": sum(x["ai_flagged"] for x in app),
        "agree": sum(1 for x in both if x["agree"])}
    return response({"items": [forgery_row(r) for r in rows], "total": total, "page": page, "page_size": PAGE_SIZE, "summary": summary})


@router.get("/forgery-log/export.csv")
async def forgery_log_export(username: str = Depends(require_perm("read")), db: AsyncSession = Depends(get_postgresql_db)):
    audit.info("forgery_log_export admin=%s", username)
    rows = (await db.execute(select(LicenseForgeryLog).order_by(LicenseForgeryLog.id))).scalars().all()
    cols = ["id", "doctor_id", "submission_version", "ai_score", "ai_seg_max", "ai_level", "ai_flagged", "ai_review_thr",
            "ai_high_risk_thr", "model_id", "ai_checked_at", "human_decision", "reviewer", "decided_at", "agree"]
    buf = io.StringIO(newline="")
    w = csv.writer(buf); w.writerow(cols)
    for r in rows:
        d = forgery_row(r); w.writerow([d[c] for c in cols])
    out = Response("\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                   headers={"Content-Disposition": 'attachment; filename="forgery_log.csv"'})
    out.headers["Cache-Control"] = "no-store"
    return out


# ───────────────────────── 관리자 콘솔 화면 API ─────────────────────────
# 신고는 post_reports 테이블을 사용합니다. 다중 관리자 계정은 테이블이 없어 아직 제공하지 않습니다.

PAGE_SIZE = 20
PRENATAL_STATUSES = ("AVAILABLE", "UNAVAILABLE", "UNCONFIRMED")


def iso(value):
    return value.isoformat() if value else None


def mask_phone(phone):
    digits = re.sub(r"\D", "", phone or "")
    return f"{digits[:3]}-****-{digits[-4:]}" if len(digits) >= 10 else "****"


def count(query):
    return select(func.count()).select_from(query.subquery())


def kst_today_start():
    now = datetime.now(KST)
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def doctor_alive():
    return (Doctor.doctor_status.is_(True), Doctor.doctor_deleted_at.is_(None))


async def pending_doctors(db):
    return await db.scalar(select(func.count()).select_from(Doctor).where(Doctor.doctor_review_status == "PENDING", *doctor_alive()))


async def reported_posts(db):
    return await db.scalar(select(func.count(func.distinct(PostReport.post_id))).where(PostReport.report_status == "PENDING"))


@router.get("/badges")
async def badges(username: str = Depends(require_perm("read")), db: AsyncSession = Depends(get_postgresql_db)):
    return response({"doctors": await pending_doctors(db), "reports": await reported_posts(db)})


RISK_LABELS = {"COMPLETED": "완료 COMPLETED", "PENDING": "대기 PENDING", "FAILED": "실패 FAILED", "NOT_CONFIGURED": "미구성 NOT_CONFIGURED"}


@router.get("/dashboard")
async def dashboard(username: str = Depends(require_perm("read")), db: AsyncSession = Depends(get_postgresql_db)):
    now = datetime.now(timezone.utc)
    is_pending = Doctor.doctor_review_status == "PENDING"
    doc = (await db.execute(select(
        func.count().filter(is_pending).label("pending"),
        func.count().filter(is_pending, Doctor.doctor_submission_version > 1).label("resubmitted"),
        func.count().filter(Doctor.doctor_review_status == "APPROVED").label("approved"),
        func.min(Doctor.doctor_submitted_at).filter(is_pending).label("oldest"),
    ).where(*doctor_alive()))).one()
    pending, resubmitted, approved, oldest = doc.pending, doc.resubmitted, doc.approved, doc.oldest
    wait_days = (now - oldest).days if oldest else 0
    access_pending = await db.scalar(select(func.count()).select_from(ClinicalRecordAccess).where(ClinicalRecordAccess.status == "PENDING"))
    member = (await db.execute(select(
        func.count().label("total"),
        func.count().filter(User.user_created_at >= now - timedelta(days=7)).label("week"),
    ).where(User.user_deleted_at.is_(None)))).one()
    users, users_week = member.total, member.week
    rejected_history = await db.scalar(select(func.count(func.distinct(DoctorVerificationReview.doctor_id))).where(DoctorVerificationReview.decision == "REJECTED"))
    prebirth = await db.scalar(select(func.count()).select_from(Pregnancy).where(Pregnancy.pregnancy_status == "PREBIRTH"))
    hosp = (await db.execute(select(
        func.count().label("total"),
        func.count().filter(Hospital.prenatal_service_status == "UNCONFIRMED").label("unconfirmed"),
    ).where(Hospital.is_active.is_(True)))).one()
    hospitals, unconfirmed = hosp.total, hosp.unconfirmed
    applicants = (await db.execute(select(Doctor).where(*doctor_alive(), Doctor.doctor_submitted_at.is_not(None))
        .order_by(Doctor.doctor_submitted_at.desc()).limit(5))).scalars().all()
    runs = dict((await db.execute(select(RiskPredictionRun.status, func.count()).where(RiskPredictionRun.created_at >= kst_today_start())
        .group_by(RiskPredictionRun.status))).all())
    run_total = sum(runs.values()) or 1
    audits = (await db.execute(select(DoctorVerificationReview, Doctor.doctor_name).join(Doctor, Doctor.id == DoctorVerificationReview.doctor_id)
        .order_by(DoctorVerificationReview.reviewed_at.desc()).limit(4))).all()
    reported = await reported_posts(db)
    report_writers = await db.scalar(select(func.count(func.distinct(Post.user_id))).join(PostReport, PostReport.post_id == Post.id)
        .where(PostReport.report_status == "PENDING"))
    handled = (await db.execute(select(PostReport.post_id, PostReport.handled_action, PostReport.handled_reason, PostReport.handled_by,
        func.max(PostReport.handled_at).label("at")).where(PostReport.handled_at.is_not(None))
        .group_by(PostReport.post_id, PostReport.handled_action, PostReport.handled_reason, PostReport.handled_by)
        .order_by(func.max(PostReport.handled_at).desc()).limit(4))).all()
    reverted = (await db.execute(select(PostReport.post_id, PostReport.reverted_reason, PostReport.reverted_by,
        func.max(PostReport.reverted_at).label("at")).where(PostReport.reverted_at.is_not(None))
        .group_by(PostReport.post_id, PostReport.reverted_reason, PostReport.reverted_by)
        .order_by(func.max(PostReport.reverted_at).desc()).limit(4))).all()
    return response({
        "generated_at": datetime.now(KST).isoformat(),
        "badges": {"doctors": pending, "reports": reported},
        "queue": [
            {"key": "doctor-review", "label": "의료진 자격 검토", "count": pending, "href": "/doctors", "tone": "warn",
             "note": f"가장 오래 대기 {wait_days}일 · 재제출 {resubmitted}건 포함" if pending else "대기 중인 신청 없음"},
            {"key": "record-access", "label": "진료기록 접근 요청", "count": access_pending, "href": "/record-access", "tone": "plain",
             "note": "산모 동의 대기 · 운영자는 승인하지 않음"},
            {"key": "post-report", "label": "신고된 게시글", "count": reported, "href": "/reports", "tone": "danger",
             "note": f"작성자 {report_writers}명" if reported else "미처리 신고 없음"},
        ],
        "stats": [
            {"label": "가입 산모", "value": f"{users:,}", "note": f"이번 주 +{users_week:,}"},
            {"label": "승인 의료진", "value": f"{approved:,}", "note": f"반려 이력 보유 {rejected_history:,}명"},
            {"label": "진행 중 임신", "value": f"{prebirth:,}", "note": "PREBIRTH 상태"},
            {"label": "연동 병원", "value": f"{hospitals:,}", "note": f"산전 진료 미확정 {unconfirmed:,}곳"},
        ],
        "applicants": [{"id": d.id, "doctor_name": d.doctor_name, "doctor_hospital": d.doctor_hospital,
            "doctor_profession": d.doctor_profession, "submission_version": d.doctor_submission_version,
            "submitted_at": iso(d.doctor_submitted_at), "verification_status": d.doctor_review_status} for d in applicants],
        "risk_runs": [{"status": s, "label": label, "count": runs.get(s, 0), "ratio": runs.get(s, 0) / run_total}
            for s, label in RISK_LABELS.items()],
        "audits": sorted([{"reviewed_at": iso(r.reviewed_at), "reviewer": r.reviewer, "target": f"의료진 #{r.doctor_id} {name}",
            "action": "승인" if r.decision == "APPROVED" else "반려", "tone": "plain" if r.decision == "APPROVED" else "danger",
            "reason": r.reason or "—"} for r, name in audits] + [{"reviewed_at": iso(h.at), "reviewer": h.handled_by or "—",
            "target": f"게시글 #{h.post_id}", "action": REPORT_ACTION_LABELS.get(h.handled_action, h.handled_action),
            "tone": "danger" if h.handled_action == "BLOCK" else "plain", "reason": h.handled_reason or "—"} for h in handled]
            + [{"reviewed_at": iso(v.at), "reviewer": v.reverted_by or "—", "target": f"게시글 #{v.post_id}",
            "action": "블라인드 해제", "tone": "plain", "reason": v.reverted_reason or "—"} for v in reverted],
            key=lambda a: a["reviewed_at"] or "", reverse=True)[:5],
    })


# ── 회원 관리 ──
def guardian_exists():
    return (select(Relationship.id).join(Pregnancy, Pregnancy.id == Relationship.pregnancy_id)
        .where(Pregnancy.user_id == User.id, Relationship.relationship_status.is_(True), Relationship.relationship_revoked_at.is_(None)).exists())


def pregnancy_exists(*conditions):
    return select(Pregnancy.id).where(Pregnancy.user_id == User.id, *conditions).exists()


def member_conditions(q="", field="name", joined_from=None, joined_to=None, provider="", status="", pregnancy="", guardian=""):
    # 회원 검색과 조건 전체 대상 처리에서 같은 필터를 쓰도록 조건식을 공용으로 만듭니다.
    conditions = []
    if q.strip():
        column = {"name": User.user_name, "nickname": User.user_nickname, "email": User.user_email, "code": User.user_code}[field]
        conditions.append(like_contains(column, q.strip()))
    if joined_from:
        conditions.append(User.user_created_at >= datetime.combine(joined_from, datetime.min.time(), KST))
    if joined_to:
        conditions.append(User.user_created_at < datetime.combine(joined_to + timedelta(days=1), datetime.min.time(), KST))
    if provider:
        conditions.append(User.user_provider == provider)
    if status == "ACTIVE":
        conditions += [User.user_status.is_(True), User.user_deleted_at.is_(None)]
    elif status == "SUSPENDED":
        conditions += [User.user_status.is_(False), User.user_deleted_at.is_(None)]
    elif status == "WITHDRAWN":
        conditions.append(User.user_deleted_at.is_not(None))
    if pregnancy == "PREBIRTH":
        conditions.append(pregnancy_exists(Pregnancy.pregnancy_status == "PREBIRTH"))
    elif pregnancy == "BIRTH":
        conditions += [pregnancy_exists(Pregnancy.pregnancy_status == "BIRTH"), ~pregnancy_exists(Pregnancy.pregnancy_status == "PREBIRTH")]
    elif pregnancy == "NONE":
        conditions.append(~pregnancy_exists())
    if guardian == "YES":
        conditions.append(guardian_exists())
    elif guardian == "NO":
        conditions.append(~guardian_exists())
    return conditions


@router.get("/members")
async def members(q: str = "", field: Literal["name", "nickname", "email", "code"] = "name",
                  joined_from: date | None = None, joined_to: date | None = None,
                  provider: Literal["", "KAKAO", "NAVER", "GOOGLE"] = "",
                  status: Literal["", "ACTIVE", "SUSPENDED", "WITHDRAWN"] = "",
                  pregnancy: Literal["", "PREBIRTH", "BIRTH", "NONE"] = "",
                  guardian: Literal["", "YES", "NO"] = "", sort: Literal["new", "old"] = "new",
                  page: int = Query(default=1, ge=1),
                  username: str = Depends(require_perm("read")), db: AsyncSession = Depends(get_postgresql_db)):
    conditions = member_conditions(q, field, joined_from, joined_to, provider, status, pregnancy, guardian)
    query = select(User).where(*conditions)
    total = await db.scalar(count(query))
    order = User.user_created_at.desc() if sort == "new" else User.user_created_at.asc()
    rows = (await db.execute(query.order_by(order, User.id.desc()).offset((page-1)*PAGE_SIZE).limit(PAGE_SIZE))).scalars().all()
    ids = [u.id for u in rows]
    latest = {}
    guardians = {}
    if ids:
        for p in (await db.execute(select(Pregnancy).where(Pregnancy.user_id.in_(ids)).order_by(Pregnancy.pregnancy_created_at.asc()))).scalars():
            latest[p.user_id] = p
        guardians = dict((await db.execute(select(Pregnancy.user_id, func.count(Relationship.id)).join(Relationship, Relationship.pregnancy_id == Pregnancy.id)
            .where(Pregnancy.user_id.in_(ids), Relationship.relationship_status.is_(True), Relationship.relationship_revoked_at.is_(None))
            .group_by(Pregnancy.user_id))).all())
    now = datetime.now(timezone.utc)

    def pregnancy_label(p):
        if p is None:
            return "NONE", "등록 없음"
        if p.pregnancy_status == "PREBIRTH":
            return "PREBIRTH", f"임신 {max(0, (now - p.pregnancy_gestational_reference).days // 7)}주"
        return "BIRTH", "출산 완료"

    def account(u):
        if u.user_deleted_at:
            return "WITHDRAWN"
        return "ACTIVE" if u.user_status else "SUSPENDED"

    items = []
    for u in rows:
        kind, label = pregnancy_label(latest.get(u.id))
        items.append({"id": u.id, "name": u.user_name, "nickname": u.user_nickname, "provider": u.user_provider,
            "phone": mask_phone(u.user_phone), "pregnancy": kind, "pregnancy_label": label,
            "guardians": guardians.get(u.id, 0), "status": account(u), "joined_at": iso(u.user_created_at)})
    return response({"items": items, "total": total, "page": page, "page_size": PAGE_SIZE})


class MemberStatusDTO(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=100)
    action: Literal["SUSPEND", "RESTORE"]


@router.post("/members/status")
async def member_status(values: MemberStatusDTO, request: Request, username: str = Depends(require_perm("member:write")), db: AsyncSession = Depends(get_postgresql_db)):
    check_admin_origin(request)
    result = await db.execute(update(User).where(User.id.in_(values.ids), User.user_deleted_at.is_(None))
        .values(user_status=values.action == "RESTORE"))
    await db.commit()
    audit.info("member_status admin=%s action=%s ids=%s updated=%s", username, values.action, values.ids, result.rowcount)
    return response({"updated": result.rowcount}, "회원 상태 변경 완료")


NOTIFY_ALL_LIMIT = 5000


class MemberNotifyDTO(BaseModel):
    """ids 로 고르거나, all_matching 으로 현재 검색 조건에 맞는 회원 전체에게 보냅니다."""
    ids: list[int] | None = Field(default=None, min_length=1, max_length=100)
    all_matching: bool = False
    q: str = Field(default="", max_length=100)
    joined_from: date | None = None
    joined_to: date | None = None
    provider: Literal["", "KAKAO", "NAVER", "GOOGLE"] = ""
    status: Literal["", "ACTIVE", "SUSPENDED", "WITHDRAWN"] = ""
    pregnancy: Literal["", "PREBIRTH", "BIRTH", "NONE"] = ""
    guardian: Literal["", "YES", "NO"] = ""
    title: str = Field(min_length=1, max_length=40)
    body: str = Field(min_length=1, max_length=200)


@router.post("/members/notify")
async def member_notify(values: MemberNotifyDTO, request: Request, background: BackgroundTasks,
                        username: str = Depends(require_perm("member:write")), db: AsyncSession = Depends(get_postgresql_db)):
    check_admin_origin(request)
    title, body = values.title.strip(), values.body.strip()
    if not title or not body:
        raise HTTPException(422, "제목과 내용을 입력해 주세요.")
    # 탈퇴한 회원은 항상 제외하고 선택한 회원에게만 보냅니다.
    if values.all_matching:
        conditions = member_conditions(values.q, "name", values.joined_from, values.joined_to,
                                       values.provider, values.status, values.pregnancy, values.guardian)
    elif values.ids:
        conditions = [User.id.in_(set(values.ids))]
    else:
        raise HTTPException(422, "알람을 받을 회원을 선택해 주세요.")
    conditions.append(User.user_deleted_at.is_(None))
    ids = list((await db.scalars(select(User.id).where(*conditions).limit(NOTIFY_ALL_LIMIT + 1))).all())
    if len(ids) > NOTIFY_ALL_LIMIT:
        raise HTTPException(422, f"한 번에 최대 {NOTIFY_ALL_LIMIT:,}명까지 보낼 수 있습니다. 조건을 좁혀 주세요.")
    for user_id in ids:
        db.add(UserNotification(user_id=user_id, notification_type="ADMIN_NOTICE", title=title, body=body, link=None))
    await db.commit()
    if ids:
        background.add_task(send_member_notice_push, ids, title, body)
    audit.info("member_notify admin=%s scope=%s requested=%s sent=%s", username,
               "ALL_MATCHING" if values.all_matching else "IDS", len(values.ids or []), len(ids))
    return response({"sent": len(ids)}, "알람 발송 완료")


# ── 진료기록 접근 감사 ──
def effective_access(row, now):
    if row.status == "APPROVED" and (not row.expires_at or row.expires_at <= now):
        return "EXPIRED"
    return row.status


EVENT_LABELS = {"VIEW": "산전 기록 열람", "LIST": "기록 목록 조회", "HISTORY": "수정 이력 조회", "RISK": "위험 예측 결과 조회"}


@router.get("/record-access")
async def record_access(status: Literal["", "APPROVED", "PENDING", "EXPIRED", "REVOKED"] = "", q: str = "",
                        page: int = Query(default=1, ge=1),
                        username: str = Depends(require_perm("read")), db: AsyncSession = Depends(get_postgresql_db)):
    now = datetime.now(timezone.utc)
    G = ClinicalRecordAccess
    valid = and_(G.status == "APPROVED", G.expires_at > now)
    month_start = kst_today_start().replace(day=1)
    agg = (await db.execute(select(
        func.count().filter(valid).label("valid"),
        func.count().filter(valid, G.expires_at <= now + timedelta(days=7)).label("expiring"),
        func.count().filter(G.status == "PENDING").label("pending"),
        func.count().filter(G.status == "REVOKED", G.revoked_at >= month_start).label("revoked_month"),
    ).select_from(G))).one()
    stats = {"valid": agg.valid, "expiring": agg.expiring, "pending": agg.pending, "revoked_month": agg.revoked_month}
    conditions = []
    if status == "APPROVED":
        conditions.append(valid)
    elif status == "PENDING":
        conditions.append(G.status == "PENDING")
    elif status == "EXPIRED":
        conditions.append(or_(G.status == "EXPIRED", and_(G.status == "APPROVED", or_(G.expires_at.is_(None), G.expires_at <= now))))
    elif status == "REVOKED":
        conditions.append(G.status == "REVOKED")
    if q.strip():
        term = q.strip()
        access_id = id_from(term.split("-")[-1]) if term.upper().startswith("ACC") else None
        conditions.append(or_(like_contains(Doctor.doctor_name, term), *([G.id == access_id] if access_id else [])))
    query = select(G, Doctor.doctor_name, Doctor.doctor_hospital).join(Doctor, Doctor.id == G.doctor_id).where(*conditions)
    total = await db.scalar(count(query))
    rows = (await db.execute(query.order_by(G.requested_at.desc(), G.id.desc()).offset((page-1)*PAGE_SIZE).limit(PAGE_SIZE))).all()
    views = {}
    if rows:
        views = dict((await db.execute(select(ClinicalRecordAccessEvent.access_id, func.count()).where(
            ClinicalRecordAccessEvent.access_id.in_([r[0].id for r in rows])).group_by(ClinicalRecordAccessEvent.access_id))).all())
    events = (await db.execute(select(ClinicalRecordAccessEvent, Doctor.doctor_name, G.payload_hash, G.requested_at)
        .join(Doctor, Doctor.id == ClinicalRecordAccessEvent.doctor_id).join(G, G.id == ClinicalRecordAccessEvent.access_id)
        .order_by(ClinicalRecordAccessEvent.occurred_at.desc()).limit(20))).all()

    def code(row_id, requested_at):
        return f"ACC-{requested_at.astimezone(KST).year}-{row_id:04d}"

    def short_hash(value):
        return f"{value[:4]}…{value[-4:]}" if value and len(value) > 8 else (value or "—")

    return response({
        "stats": stats,
        "items": [{"id": g.id, "code": code(g.id, g.requested_at), "doctor_name": name, "doctor_hospital": hospital,
            "pregnancy_code": f"P-{g.pregnancy_id:05d}", "purpose": g.purpose, "status": effective_access(g, now),
            "decided_at": iso(g.decided_at), "expires_at": iso(g.expires_at), "revoked_at": iso(g.revoked_at),
            "views": views.get(g.id, 0)} for g, name, hospital in rows],
        "total": total, "page": page, "page_size": PAGE_SIZE,
        "events": [{"occurred_at": iso(e.occurred_at), "code": code(e.access_id, requested_at), "doctor_name": name,
            "action": e.action, "action_label": EVENT_LABELS.get(e.action, e.action),
            "scope": f"산전 기록 #{e.record_id}" if e.record_id else "—", "hash": short_hash(payload_hash)}
            for e, name, payload_hash, requested_at in events],
    })


@router.post("/record-access/{access_id}/revoke")
async def revoke_access(access_id: int, request: Request, username: str = Depends(require_perm("record:write")), db: AsyncSession = Depends(get_postgresql_db)):
    check_admin_origin(request)
    row = await db.scalar(select(ClinicalRecordAccess).where(ClinicalRecordAccess.id == access_id).with_for_update())
    if row is None:
        raise HTTPException(404, "접근 권한을 찾을 수 없습니다.")
    now = datetime.now(timezone.utc)
    if effective_access(row, now) != "APPROVED":
        raise HTTPException(409, "현재 유효한 열람 승인만 철회할 수 있습니다.")
    row.status = "REVOKED"
    row.revoked_at = now
    await db.commit()
    audit.info("record_access_revoke admin=%s access_id=%s", username, access_id)
    return response({"id": row.id, "status": row.status}, "접근 권한 철회 완료")


# ── 병원 디렉터리 ──
def hospital_tab(tab):
    if tab == "UNCONFIRMED":
        return [Hospital.is_active.is_(True), Hospital.prenatal_service_status == "UNCONFIRMED"]
    if tab == "NOGEO":
        return [or_(Hospital.hospital_latitude.is_(None), Hospital.hospital_longitude.is_(None))]
    if tab == "OFF":
        return [Hospital.is_active.is_(False)]
    return []


@router.get("/hospitals")
async def hospitals(tab: Literal["UNCONFIRMED", "NOGEO", "OFF", "ALL"] = "UNCONFIRMED", q: str = "",
                    page: int = Query(default=1, ge=1),
                    username: str = Depends(require_perm("read")), db: AsyncSession = Depends(get_postgresql_db)):
    H = Hospital
    agg = (await db.execute(select(
        func.count().label("total"),
        func.count().filter(H.from_delivery_list.is_(True)).label("delivery"),
        func.count().filter(H.from_obgyn_list.is_(True)).label("obgyn"),
        func.count().filter(H.from_delivery_list.is_(True), H.from_obgyn_list.is_(True)).label("both"),
        func.count().filter(*hospital_tab("UNCONFIRMED")).label("unconfirmed"),
        func.count().filter(*hospital_tab("NOGEO")).label("nogeo"),
        func.count().filter(*hospital_tab("OFF")).label("off"),
    ).select_from(H))).one()
    total, delivery, obgyn, both = agg.total, agg.delivery, agg.obgyn, agg.both
    tabs = {"UNCONFIRMED": agg.unconfirmed, "NOGEO": agg.nogeo, "OFF": agg.off, "ALL": agg.total}
    conditions = hospital_tab(tab)
    if q.strip():
        conditions.append(or_(like_contains(H.hospital_name, q.strip()), like_contains(H.hospital_address, q.strip())))
    query = select(H).where(*conditions)
    filtered = await db.scalar(count(query))
    rows = (await db.execute(query.order_by(H.hospital_name, H.id).offset((page-1)*PAGE_SIZE).limit(PAGE_SIZE))).scalars().all()
    return response({
        "stats": {"total": total, "delivery": delivery, "obgyn": obgyn, "both": both,
                  "unconfirmed": tabs["UNCONFIRMED"], "nogeo": tabs["NOGEO"], "off": tabs["OFF"]},
        "tabs": tabs,
        "items": [{"id": h.id, "name": h.hospital_name, "type": h.hospital_type, "address": h.hospital_address,
            "from_delivery_list": h.from_delivery_list, "from_obgyn_list": h.from_obgyn_list,
            "night_service": h.hospital_night_service, "specialists": h.obgyn_specialist_count,
            "has_geo": h.hospital_latitude is not None and h.hospital_longitude is not None,
            "prenatal_service_status": h.prenatal_service_status, "is_active": h.is_active} for h in rows],
        "total": filtered, "page": page, "page_size": PAGE_SIZE,
    })


class HospitalUpdateDTO(BaseModel):
    prenatal_service_status: Literal["AVAILABLE", "UNAVAILABLE", "UNCONFIRMED"] | None = None
    is_active: bool | None = None


class HospitalBulkDTO(BaseModel):
    """ids 로 고르거나, all_matching 으로 현재 탭 · 검색어에 맞는 병원 전체를 한 번에 바꿉니다."""
    ids: list[int] | None = Field(default=None, min_length=1, max_length=200)
    all_matching: bool = False
    tab: Literal["UNCONFIRMED", "NOGEO", "OFF", "ALL"] = "ALL"
    q: str = Field(default="", max_length=100)
    prenatal_service_status: Literal["AVAILABLE", "UNAVAILABLE", "UNCONFIRMED"] | None = None
    is_active: bool | None = None


@router.post("/hospitals/bulk")
async def update_hospitals_bulk(values: HospitalBulkDTO, request: Request,
                                username: str = Depends(require_perm("hospital:write")), db: AsyncSession = Depends(get_postgresql_db)):
    check_admin_origin(request)
    changes = values.model_dump(include={"prenatal_service_status", "is_active"}, exclude_none=True)
    if not changes:
        raise HTTPException(422, "변경할 값이 없습니다.")
    if values.all_matching:
        conditions = hospital_tab(values.tab)
        if values.q.strip():
            conditions.append(or_(like_contains(Hospital.hospital_name, values.q.strip()), like_contains(Hospital.hospital_address, values.q.strip())))
    elif values.ids:
        conditions = [Hospital.id.in_(set(values.ids))]
    else:
        raise HTTPException(422, "변경할 병원을 선택해 주세요.")
    result = await db.execute(update(Hospital).where(*conditions).values(**changes))
    await db.commit()
    audit.info("hospital_bulk_update admin=%s scope=%s tab=%s q=%r ids=%s changes=%s updated=%s", username,
               "ALL_MATCHING" if values.all_matching else "IDS", values.tab, values.q.strip(), values.ids, changes, result.rowcount)
    return response({"updated": result.rowcount}, "병원 일괄 수정 완료")


@router.patch("/hospitals/{hospital_id}")
async def update_hospital(hospital_id: int, values: HospitalUpdateDTO, request: Request,
                          username: str = Depends(require_perm("hospital:write")), db: AsyncSession = Depends(get_postgresql_db)):
    check_admin_origin(request)
    h = await db.get(Hospital, hospital_id)
    if h is None:
        raise HTTPException(404, "병원을 찾을 수 없습니다.")
    if values.prenatal_service_status is not None:
        h.prenatal_service_status = values.prenatal_service_status
    if values.is_active is not None:
        h.is_active = values.is_active
    await db.commit()
    audit.info("hospital_update admin=%s hospital_id=%s changes=%s", username, hospital_id, values.model_dump(exclude_none=True))
    return response({"id": h.id, "prenatal_service_status": h.prenatal_service_status, "is_active": h.is_active}, "병원 정보 수정 완료")


# ── 베이비샵 ──
@router.get("/shop/products")
async def shop_products(category: str = "", q: str = "", page: int = Query(default=1, ge=1),
                        username: str = Depends(require_perm("read")), db: AsyncSession = Depends(get_postgresql_db)):
    P = Product
    agg = (await db.execute(select(
        func.count().filter(P.product_is_visible.is_(True)).label("visible"),
        func.count().filter(P.product_is_visible.is_(False)).label("hidden"),
        func.count(func.distinct(P.product_seller)).label("sellers"),
        func.count().label("total"),
    ).select_from(P))).one()
    stats = {"visible": agg.visible, "hidden": agg.hidden, "sellers": agg.sellers, "total": agg.total}
    categories = (await db.execute(select(P.product_category).distinct().order_by(P.product_category))).scalars().all()
    conditions = []
    if category:
        conditions.append(P.product_category == category)
    if q.strip():
        conditions.append(or_(like_contains(P.name, q.strip()), like_contains(P.product_seller, q.strip())))
    query = select(P).where(*conditions)
    total = await db.scalar(count(query))
    rows = (await db.execute(query.order_by(P.id.desc()).offset((page-1)*PAGE_SIZE).limit(PAGE_SIZE))).scalars().all()
    orders = {}
    if rows:
        orders = dict((await db.execute(select(Order.product_id, func.count()).where(Order.product_id.in_([p.id for p in rows]))
            .group_by(Order.product_id))).all())
    return response({"stats": stats, "categories": categories, "total": total, "page": page, "page_size": PAGE_SIZE,
        "items": [{"id": p.id, "name": p.name, "category": p.product_category, "seller": p.product_seller,
            "price": p.product_price, "visible": p.product_is_visible, "orders": orders.get(p.id, 0)} for p in rows]})


class ProductVisibleDTO(BaseModel):
    visible: bool


@router.patch("/shop/products/{product_id}")
async def update_product(product_id: int, values: ProductVisibleDTO, request: Request,
                         username: str = Depends(require_perm("shop:write")), db: AsyncSession = Depends(get_postgresql_db)):
    check_admin_origin(request)
    p = await db.get(Product, product_id)
    if p is None:
        raise HTTPException(404, "상품을 찾을 수 없습니다.")
    p.product_is_visible = values.visible
    await db.commit()
    audit.info("product_visible admin=%s product_id=%s visible=%s", username, product_id, values.visible)
    return response({"id": p.id, "visible": p.product_is_visible}, "상품 노출 변경 완료")


@router.get("/shop/orders")
async def shop_orders(status: Literal["", "PLACED", "UNSHIPPED", "ONDELIVERY", "COMPLETE", "CANCELLED"] = "", q: str = "",
                      page: int = Query(default=1, ge=1),
                      username: str = Depends(require_perm("read")), db: AsyncSession = Depends(get_postgresql_db)):
    O = Order
    alive = O.order_cancelled_at.is_(None)
    month_start = kst_today_start().replace(day=1)
    agg = (await db.execute(select(
        func.count().filter(alive, O.order_status == "UNSHIPPED").label("unshipped"),
        func.count().filter(alive, O.order_status == "ONDELIVERY").label("ondelivery"),
        func.count().filter(alive, O.order_status == "COMPLETE", O.order_delivered_at >= month_start).label("complete_month"),
        func.count().filter(O.order_cancelled_at.is_not(None)).label("cancelled"),
        func.count().label("total"),
    ).select_from(O))).one()
    stats = {"unshipped": agg.unshipped, "ondelivery": agg.ondelivery, "complete_month": agg.complete_month,
             "cancelled": agg.cancelled, "total": agg.total}
    conditions = []
    if status == "CANCELLED":
        conditions.append(O.order_cancelled_at.is_not(None))
    elif status:
        conditions += [alive, O.order_status == status]
    if q.strip():
        term = q.strip()
        order_id = id_from(term)
        conditions.append(or_(like_contains(User.user_name, term), *([O.id == order_id] if order_id else [])))
    query = (select(O, User.user_name, Product.name, Product.product_price).join(User, User.id == O.user_id)
        .join(Product, Product.id == O.product_id).where(*conditions))
    total = await db.scalar(count(query))
    rows = (await db.execute(query.order_by(O.order_created_at.desc(), O.id.desc()).offset((page-1)*PAGE_SIZE).limit(PAGE_SIZE))).all()
    return response({"stats": stats, "total": total, "page": page, "page_size": PAGE_SIZE,
        "items": [{"id": o.id, "user_name": user_name, "product_name": product_name, "quantity": o.order_quantity,
            "amount": price * o.order_quantity, "status": "CANCELLED" if o.order_cancelled_at else o.order_status,
            "created_at": iso(o.order_created_at), "shipped_at": iso(o.order_shipped_at),
            "delivered_at": iso(o.order_delivered_at), "cancelled_at": iso(o.order_cancelled_at)}
            for o, user_name, product_name, price in rows]})


NEXT_ORDER_STATUS = {"UNSHIPPED": "ONDELIVERY", "ONDELIVERY": "COMPLETE"}


@router.post("/shop/orders/{order_id}/advance")
async def advance_order(order_id: int, request: Request, username: str = Depends(require_perm("shop:write")), db: AsyncSession = Depends(get_postgresql_db)):
    check_admin_origin(request)
    o = await db.scalar(select(Order).where(Order.id == order_id).with_for_update())
    if o is None:
        raise HTTPException(404, "주문을 찾을 수 없습니다.")
    nxt = NEXT_ORDER_STATUS.get(o.order_status)
    if o.order_cancelled_at or nxt is None:
        raise HTTPException(409, "더 진행할 수 없는 주문입니다.")
    now = datetime.now(KST)
    o.order_status = nxt
    if nxt == "ONDELIVERY":
        o.order_shipped_at = now
    else:
        o.order_delivered_at = now
    await db.commit()
    audit.info("order_advance admin=%s order_id=%s status=%s", username, order_id, nxt)
    return response({"id": o.id, "status": o.order_status}, "주문 상태 변경 완료")



# ── 커뮤니티 신고 ──
def notify_writer(db, post, kind, title, body, link):
    """게시글 작성자의 앱 알림함에 남깁니다. 같은 트랜잭션으로 저장돼 처리와 알림이 함께 커밋됩니다."""
    db.add(UserNotification(user_id=post.user_id, notification_type=kind, title=title[:200], body=body, link=link))


REPORT_ACTION_LABELS = {"BLOCK": "블라인드", "KEEP": "위반 아님", "ASK": "수정 요청", "DISMISS": "신고 기각"}
REPORT_REASON_LABELS = {"MEDICAL_MISINFO": "의학적 허위정보", "ADVERTISING": "광고 · 홍보", "ABUSE": "비방 · 혐오",
                        "PRIVACY": "개인정보 노출", "ETC": "기타"}


def main_report_code(rows):
    """가장 많이 접수된 신고 분류 코드 (동률이면 먼저 접수된 분류)."""
    reasons = [r.report_reason for r in rows]
    return max(dict.fromkeys(reasons), key=reasons.count) if reasons else "ETC"


def main_report_reason(rows):
    return REPORT_REASON_LABELS.get(main_report_code(rows), "기타")


def moderation_item(post, nick, comment_count, reps, report_count=None):
    """신고 목록과 블라인드 목록이 함께 쓰는 게시글 항목."""
    return {"post_id": post.id, "title": post.post_title, "content": post.post_content,
        "category": post.post_category, "status": post.post_status, "writer": nick,
        "writer_type": post.post_writer_type, "created_at": iso(post.post_created_at), "like": post.post_like,
        "comments": comment_count, "report_count": len(reps) if report_count is None else report_count,
        "main_reason": main_report_code(reps),
        "reports": [{"id": r.id, "reason": r.report_reason, "note": r.report_note, "created_at": iso(r.report_created_at)}
            for r in reps]}


@router.get("/reports")
async def reports(reason: Literal["", "MEDICAL_MISINFO", "ADVERTISING", "ABUSE", "PRIVACY", "ETC"] = "",
                  username: str = Depends(require_perm("read")), db: AsyncSession = Depends(get_postgresql_db)):
    R = PostReport
    pending = select(R.post_id).where(R.report_status == "PENDING")
    if reason:
        pending = pending.where(R.report_reason == reason)
    order = (select(R.post_id, func.count().label("n"), func.min(R.report_created_at).label("first"))
        .where(R.report_status == "PENDING", R.post_id.in_(pending)).group_by(R.post_id)
        .order_by(func.count().desc(), func.min(R.report_created_at)).limit(50))
    groups = (await db.execute(order)).all()
    ids = [g.post_id for g in groups]
    items = []
    if ids:
        posts = {p.id: (p, nick) for p, nick in (await db.execute(select(Post, User.user_nickname).join(User, User.id == Post.user_id)
            .where(Post.id.in_(ids)))).all()}
        comments = dict((await db.execute(select(Comment.post_id, func.count()).where(Comment.post_id.in_(ids))
            .group_by(Comment.post_id))).all())
        rows = (await db.execute(select(R).where(R.post_id.in_(ids), R.report_status == "PENDING")
            .order_by(R.report_created_at))).scalars().all()
        by_post = {}
        for r in rows:
            by_post.setdefault(r.post_id, []).append(r)
        for g in groups:
            post, nick = posts[g.post_id]
            reps = by_post.get(g.post_id, [])
            items.append(moderation_item(post, nick, comments.get(post.id, 0), reps, report_count=g.n))
    total = await db.scalar(select(func.count(func.distinct(R.post_id))).where(R.report_status == "PENDING", R.post_id.in_(pending)))
    return response({"items": items, "total": total})


class ReportHandleDTO(BaseModel):
    action: Literal["BLOCK", "KEEP", "ASK", "DISMISS"]
    reason: str = Field(min_length=1, max_length=1000)


@router.post("/reports/posts/{post_id}")
async def handle_report(post_id: int, values: ReportHandleDTO, request: Request,
                        username: str = Depends(require_perm("report:write")), db: AsyncSession = Depends(get_postgresql_db)):
    check_admin_origin(request)
    reason = values.reason.strip()
    if not reason:
        raise HTTPException(422, "처리 사유를 입력해 주세요.")
    post = await db.scalar(select(Post).where(Post.id == post_id).with_for_update())
    if post is None:
        raise HTTPException(404, "게시글을 찾을 수 없습니다.")
    if post.post_status == PostStatus.DELETED.value and values.action in ("BLOCK", "ASK"):
        raise HTTPException(409, "작성자가 삭제한 게시글입니다. 신고 기각만 가능합니다.")
    rows = (await db.execute(select(PostReport).where(PostReport.post_id == post_id, PostReport.report_status == "PENDING")
        .with_for_update())).scalars().all()
    if not rows:
        raise HTTPException(409, "이미 처리된 신고입니다.")
    now = datetime.now(timezone.utc)
    status = "ACTIONED" if values.action in ("BLOCK", "ASK") else "DISMISSED"
    for r in rows:
        r.report_status = status
        r.handled_action = values.action
        r.handled_reason = reason
        r.handled_by = username
        r.handled_at = now
    if values.action == "BLOCK":
        post.post_status = "BLOCKED"
        notify_writer(db, post, "POST_BLOCKED", "게시글이 블라인드 처리되었습니다",
            f"'{post.post_title}' 글이 '{main_report_reason(rows)}' 사유로 블라인드 처리되었습니다.\n"
            f"처리 사유: {reason}\n다른 회원에게는 보이지 않으며, 원문은 삭제되지 않았습니다.", "/my#my-posts")
    elif values.action == "ASK":
        notify_writer(db, post, "POST_EDIT_REQUESTED", "게시글 수정을 요청드려요",
            f"'{post.post_title}' 글에 신고가 접수되어 운영자가 수정을 요청했어요.\n사유: {reason}", f"/community/{post.id}/edit")
    await db.commit()
    return response({"post_id": post_id, "handled": len(rows), "post_status": post.post_status}, "신고 처리 완료")



@router.get("/reports/blocked")
async def blocked_posts(username: str = Depends(require_perm("read")), db: AsyncSession = Depends(get_postgresql_db)):
    R = PostReport
    rows = (await db.execute(select(Post, User.user_nickname).join(User, User.id == Post.user_id)
        .where(Post.post_status == "BLOCKED").order_by(Post.post_updated_at.desc().nullslast(), Post.id.desc()).limit(50))).all()
    ids = [p.id for p, _ in rows]
    by_post, comments = {}, {}
    if ids:
        for r in (await db.execute(select(R).where(R.post_id.in_(ids)).order_by(R.report_created_at))).scalars():
            by_post.setdefault(r.post_id, []).append(r)
        comments = dict((await db.execute(select(Comment.post_id, func.count()).where(Comment.post_id.in_(ids))
            .group_by(Comment.post_id))).all())
    items = []
    for post, nick in rows:
        reps = by_post.get(post.id, [])
        blocks = [r for r in reps if r.handled_action == "BLOCK" and r.reverted_at is None]
        last = max(blocks, key=lambda r: r.handled_at) if blocks else None
        item = moderation_item(post, nick, comments.get(post.id, 0), reps)
        item.update(blocked_by=last.handled_by if last else None, blocked_reason=last.handled_reason if last else None,
            blocked_at=iso(last.handled_at) if last else None)
        items.append(item)
    total = await db.scalar(select(func.count()).select_from(Post).where(Post.post_status == "BLOCKED"))
    return response({"items": items, "total": total})


class UnblockDTO(BaseModel):
    reason: str = Field(min_length=1, max_length=1000)


@router.post("/reports/posts/{post_id}/unblock")
async def unblock_post(post_id: int, values: UnblockDTO, request: Request,
                       username: str = Depends(require_perm("report:write")), db: AsyncSession = Depends(get_postgresql_db)):
    check_admin_origin(request)
    reason = values.reason.strip()
    if not reason:
        raise HTTPException(422, "해제 사유를 입력해 주세요.")
    post = await db.scalar(select(Post).where(Post.id == post_id).with_for_update())
    if post is None:
        raise HTTPException(404, "게시글을 찾을 수 없습니다.")
    if post.post_status != "BLOCKED":
        raise HTTPException(409, "블라인드 상태인 게시글만 해제할 수 있습니다.")
    now = datetime.now(timezone.utc)
    rows = (await db.execute(select(PostReport).where(PostReport.post_id == post_id, PostReport.handled_action == "BLOCK",
        PostReport.reverted_at.is_(None)).with_for_update())).scalars().all()
    for r in rows:
        r.reverted_by = username
        r.reverted_reason = reason
        r.reverted_at = now
    post.post_status = "POSTING"
    notify_writer(db, post, "POST_UNBLOCKED", "게시글이 다시 공개되었어요",
        f"'{post.post_title}' 글의 블라인드가 해제되어 다시 다른 회원에게 보여요.\n사유: {reason}", f"/community/{post.id}")
    await db.commit()
    return response({"post_id": post_id, "post_status": post.post_status, "reverted": len(rows)}, "블라인드 해제 완료")
