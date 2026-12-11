from datetime import datetime, timezone
import logging
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, File, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.doctor_patient_api import active_mother, check_mother_origin, response
from app.infrastructure.postgresql import get_postgresql_db
from app.model.fetus_model import Fetus
from app.model.pregnancy_model import Pregnancy
from app.model.relationship_model import Relationship
from app.model.user_model import User
from app.schema.user_schema import ProfileEditDTO, ProfileImageResponseDTO, UserClaimDTO
from app.schema.common_schema import ApiResponseDTO
from app.service.s3_service import S3Service, get_s3_service
from app.service.doctor_patient_service import gestational_days, pregnancy_active
from app.service.user_notification_service import add_user_notification, queue_notification_push

router = APIRouter(prefix="/me/dashboard")
logger = logging.getLogger(__name__)


def pregnancy_summary(pregnancy, names):
    active = pregnancy_active(pregnancy)
    days = gestational_days(pregnancy) if active else None
    return {
        "id": pregnancy.id, "names": names, "active": active,
        "status": pregnancy.pregnancy_status, "days": days,
        "due_date": pregnancy.pregnancy_due_date, "created_at": pregnancy.pregnancy_created_at,
        "ended_on": pregnancy.pregnancy_ended_on, "end_outcome": pregnancy.pregnancy_end_outcome,
        "reference_date": pregnancy.pregnancy_gestational_reference,
    }


@router.get("")
async def dashboard(user: UserClaimDTO = Depends(active_mother), db: AsyncSession = Depends(get_postgresql_db),
                    s3: S3Service = Depends(get_s3_service)):
    member = await db.get(User, user.id)
    pregnancies = (await db.scalars(select(Pregnancy).where(Pregnancy.user_id == user.id)
                                  .order_by(Pregnancy.id.desc()))).all()
    owned = (await db.execute(select(Relationship, User).join(Pregnancy, Relationship.pregnancy_id == Pregnancy.id)
        .join(User, Relationship.user_id == User.id).where(
            Pregnancy.user_id == user.id, Relationship.relationship_revoked_at.is_(None),
            User.user_status.is_(True), User.user_deleted_at.is_(None)).order_by(Relationship.id.desc()))).all()
    linked = (await db.execute(select(Relationship, Pregnancy, User)
        .join(Pregnancy, Relationship.pregnancy_id == Pregnancy.id).join(User, Pregnancy.user_id == User.id)
        .where(Relationship.user_id == user.id, Relationship.relationship_status.is_(True),
               Relationship.relationship_revoked_at.is_(None), User.user_status.is_(True),
               User.user_deleted_at.is_(None)).order_by(Relationship.id.desc()))).all()
    ids = {p.id for p in pregnancies} | {p.id for _, p, _ in linked}
    names = {}
    if ids:
        for fetus in (await db.scalars(select(Fetus).where(Fetus.pregnancy_id.in_(ids)).order_by(Fetus.id))).all():
            names.setdefault(fetus.pregnancy_id, []).append(fetus.fetus_name)
    profile_image_url = await s3.get_view_url(member.user_profile_image_key) if member.user_profile_image_key else None
    return response({
        "user_profile_image_url": profile_image_url,
        "profile": {key: getattr(member, key) for key in (
            "user_name", "user_nickname", "user_email", "user_phone", "user_birth",
            "user_provider", "user_created_at", "user_code")},
        "pregnancies": [pregnancy_summary(p, names.get(p.id, [])) for p in pregnancies],
        "guardians": [{"id": link.id, "name": person.user_nickname,
                       "approved": link.relationship_status, "approved_at": link.relationship_approved_at,
                       "names": names.get(link.pregnancy_id, [])} for link, person in owned],
        "linked": [{"id": link.id, "name": person.user_nickname, "approved_at": link.relationship_approved_at,
                    "is_default": link.relationship_is_default,
                    "pregnancy":pregnancy_summary(p, names.get(p.id, []))} for link, p, person in linked],
    })


@router.put("/profile-image", response_model=ApiResponseDTO[ProfileImageResponseDTO])
async def update_profile_image(request: Request, file: UploadFile = File(...),
                               user: UserClaimDTO = Depends(active_mother),
                               db: AsyncSession = Depends(get_postgresql_db),
                               s3: S3Service = Depends(get_s3_service)):
    check_mother_origin(request)
    # 서버에서 확인한 회원 ID만 사용하고 동시에 저장할 때는 같은 회원 행을 잠급니다.
    member = await db.scalar(select(User).where(User.id == user.id).with_for_update()
                             .execution_options(populate_existing=True))
    if member is None or not member.user_status or member.user_deleted_at:
        raise HTTPException(403, "이용할 수 없는 회원입니다.")
    previous_key = member.user_profile_image_key

    # S3 업로드와 표시 URL 준비가 끝난 뒤 DB의 파일 경로를 바꿉니다.
    key = await s3.upload_user_profile(user.id, file)
    try:
        image_url = await s3.get_view_url(key)
    except Exception:
        await delete_profile_object(s3, key)
        raise
    member.user_profile_image_key = key
    await db.commit()

    # 이전 사진 삭제가 실패해도 이미 저장한 새 사진은 유지합니다.
    if previous_key and previous_key.startswith(f"profiles/users/{user.id}/"):
        await delete_profile_object(s3, previous_key)
    return response(ProfileImageResponseDTO(user_profile_image_url=image_url))


async def delete_profile_object(s3: S3Service, key: str):
    try:
        await s3.delete_file(key)
    except Exception:
        logger.warning("프로필 사진의 이전 S3 객체를 정리하지 못했습니다.", exc_info=True)


@router.patch("/profile")
async def edit_profile(values: ProfileEditDTO, request: Request, user: UserClaimDTO = Depends(active_mother),
                       db: AsyncSession = Depends(get_postgresql_db)):
    check_mother_origin(request)
    member = await db.get(User, user.id)
    if member is None or not member.user_status or member.user_deleted_at:
        raise HTTPException(403, "이용할 수 없는 회원입니다.")
    if values.user_name is not None:
        member.user_name = values.user_name
    member.user_nickname = values.user_nickname
    member.user_phone = values.user_phone
    try:
        await db.commit()
    except IntegrityError as error:
        await db.rollback()
        # 프로필에서 수정하는 컬럼 중 닉네임에만 고유 제약이 있습니다.
        if getattr(error.orig, "sqlstate", None) == "23505":
            raise HTTPException(409, "이미 사용 중인 닉네임입니다.") from error
        raise
    return response(None)


class GuardianRequest(BaseModel):
    code: str = Field(min_length=1, max_length=20, pattern=r"^[A-Z0-9-]+$")


@router.post("/guardians")
async def request_guardian(values: GuardianRequest, request: Request, background: BackgroundTasks,
                           user: UserClaimDTO = Depends(active_mother),
                           db: AsyncSession = Depends(get_postgresql_db)):
    check_mother_origin(request)
    owners = (await db.scalars(select(User.id).where(User.user_code == values.code,
        User.user_status.is_(True), User.user_deleted_at.is_(None)).limit(2))).all()
    if len(owners) != 1:
        raise HTTPException(404, "초대 코드를 확인해 주세요.")
    if owners[0] == user.id:
        raise HTTPException(400, "내 초대 코드로는 연결할 수 없어요.")
    pregnancies = (await db.scalars(select(Pregnancy).where(
        Pregnancy.user_id == owners[0], Pregnancy.pregnancy_status == "PREBIRTH",
        Pregnancy.pregnancy_ended_on.is_(None)).order_by(Pregnancy.id).limit(2).with_for_update())).all()
    if len(pregnancies) != 1:
        raise HTTPException(409, "연결할 진행 중 임신을 한 건으로 특정할 수 없어요.")
    pregnancy_id = pregnancies[0].id
    existing = await db.scalar(select(Relationship.id).where(
        Relationship.pregnancy_id == pregnancy_id, Relationship.user_id == user.id,
        Relationship.relationship_revoked_at.is_(None)))
    if existing is not None:
        raise HTTPException(409, "이미 연결됐거나 승인 대기 중이에요.")
    db.add(Relationship(pregnancy_id=pregnancy_id, user_id=user.id,
                        relationship_status=False, relationship_access_scope="SUMMARY"))
    notice = add_user_notification(
        db, owners[0], "GUARDIAN_REQUESTED", "보호자 연결 요청이 왔어요",
        "마이페이지에서 받은 요청을 확인해 주세요.", "/my#guardian-requests",
    )
    await db.commit()
    queue_notification_push(background, notice)
    return response(None)


class GuardianDecision(BaseModel):
    action: Literal["accept", "reject", "remove"]


@router.patch("/guardians/{link_id}")
async def decide_guardian(link_id: int, values: GuardianDecision, request: Request, background: BackgroundTasks,
                          user: UserClaimDTO = Depends(active_mother), db: AsyncSession = Depends(get_postgresql_db)):
    check_mother_origin(request)
    link = await db.scalar(select(Relationship).join(Pregnancy, Relationship.pregnancy_id == Pregnancy.id)
        .where(Relationship.id == link_id, Pregnancy.user_id == user.id,
               Relationship.relationship_revoked_at.is_(None)).with_for_update(of=Relationship))
    if link is None:
        raise HTTPException(404, "보호자 연결을 찾을 수 없어요.")
    if link.relationship_status != (values.action == "remove"):
        raise HTTPException(409, "이미 처리된 요청이에요.")
    now = datetime.now(timezone.utc)
    notice = None
    if values.action == "accept":
        link.relationship_status = True
        link.relationship_approved_at = now
        notice = add_user_notification(
            db, link.user_id, "GUARDIAN_APPROVED", "보호자 연결이 승인됐어요",
            "연결된 산모를 확인할 수 있어요.", "/my#linked-mothers",
        )
    else:
        link.relationship_status = False
        link.relationship_revoked_at = now
        link.relationship_is_default = False
    await db.commit()
    if notice is not None:
        queue_notification_push(background, notice)
    return response(None)


@router.put("/linked/{link_id}/default")
async def set_default_linked(link_id: int, request: Request, user: UserClaimDTO = Depends(active_mother),
                             db: AsyncSession = Depends(get_postgresql_db)):
    check_mother_origin(request)
    # 동시에 두 산모를 고르는 요청은 같은 회원 행을 잠가 차례로 처리합니다.
    await db.scalar(select(User.id).where(User.id == user.id).with_for_update())
    # 내가 보호자이고 승인된 연결만 고를 수 있습니다.
    link = await db.scalar(select(Relationship).join(Pregnancy, Relationship.pregnancy_id == Pregnancy.id)
        .join(User, Pregnancy.user_id == User.id)
        .where(Relationship.id == link_id, Relationship.user_id == user.id,
               Relationship.relationship_status.is_(True), Relationship.relationship_revoked_at.is_(None),
               User.user_status.is_(True), User.user_deleted_at.is_(None))
        .with_for_update(of=Relationship))
    if link is None:
        raise HTTPException(404, "연결된 산모를 찾을 수 없어요.")
    # 고유 인덱스에 걸리지 않도록 기존 기본값을 먼저 해제합니다.
    await db.execute(update(Relationship).where(
        Relationship.user_id == user.id, Relationship.relationship_is_default.is_(True),
    ).values(relationship_is_default=False))
    link.relationship_is_default = True
    await db.commit()
    return response(None)
