from datetime import date
from typing import Annotated
from fastapi import APIRouter, Depends, Query, Request, Path
from sqlalchemy.ext.asyncio import AsyncSession
from app.infrastructure.postgresql import get_postgresql_db
from app.api.doctor_patient_api import approved_doctor, active_mother, check_mother_origin, response
from app.api.doctor_auth_api import check_origin
from app.schema.doctor_auth_schema import DoctorSessionDTO
from app.schema.user_schema import UserClaimDTO
from app.schema.clinical_record_access_schema import AccessRequestCreate, AccessDecision, DirectoryPregnancyStatus
from app.service.clinical_record_access_service import ClinicalRecordAccessService

doctor_router = APIRouter()
user_router = APIRouter()
EntityId = Annotated[int, Path(gt=0, le=9223372036854775807)]


@doctor_router.get("/directory")
async def directory(
    query: str = Query("", max_length=80),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=20),
    pregnancy_status: DirectoryPregnancyStatus | None = None,
    birth_date: date | None = None,
    exclude_managed: bool = False,
    doctor: DoctorSessionDTO = Depends(approved_doctor),
    db: AsyncSession = Depends(get_postgresql_db),
):
    return response(await ClinicalRecordAccessService(db).directory(
        doctor.id, query, page, page_size, pregnancy_status, birth_date, exclude_managed,
    ))


@doctor_router.get("/directory/{pregnancy_id}/overview")
async def overview(pregnancy_id: EntityId, doctor: DoctorSessionDTO = Depends(approved_doctor),
                   db: AsyncSession = Depends(get_postgresql_db)):
    return response(await ClinicalRecordAccessService(db).overview(doctor.id, pregnancy_id))


@doctor_router.post("/directory/{pregnancy_id}/access-requests")
async def request_access(pregnancy_id: EntityId, values: AccessRequestCreate, request: Request,
                         doctor: DoctorSessionDTO = Depends(approved_doctor), db: AsyncSession = Depends(get_postgresql_db)):
    check_origin(request)
    return response(await ClinicalRecordAccessService(db).request(doctor.id, pregnancy_id, values))


@doctor_router.post("/directory/{pregnancy_id}/access-requests/{access_id}/cancel")
async def cancel(pregnancy_id: EntityId, access_id: EntityId, request: Request,
                 doctor: DoctorSessionDTO = Depends(approved_doctor), db: AsyncSession = Depends(get_postgresql_db)):
    check_origin(request)
    return response(await ClinicalRecordAccessService(db).cancel(doctor.id, pregnancy_id, access_id))


@doctor_router.get("/directory/{pregnancy_id}/records")
async def records(pregnancy_id: EntityId, page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=20),
                  doctor: DoctorSessionDTO = Depends(approved_doctor), db: AsyncSession = Depends(get_postgresql_db)):
    return response(await ClinicalRecordAccessService(db).records(doctor.id, pregnancy_id, page, page_size))


@doctor_router.get("/directory/{pregnancy_id}/records/{record_id}")
async def detail(pregnancy_id: EntityId, record_id: EntityId, doctor: DoctorSessionDTO = Depends(approved_doctor), db: AsyncSession = Depends(get_postgresql_db)):
    return response(await ClinicalRecordAccessService(db).detail(doctor.id, pregnancy_id, record_id))


@doctor_router.get("/directory/{pregnancy_id}/records/{record_id}/history")
async def history(pregnancy_id: EntityId, record_id: EntityId, page: int = Query(1, ge=1), page_size: int = Query(10, ge=1, le=20),
                  doctor: DoctorSessionDTO = Depends(approved_doctor), db: AsyncSession = Depends(get_postgresql_db)):
    return response(await ClinicalRecordAccessService(db).detail(doctor.id, pregnancy_id, record_id, True, page, page_size))


@user_router.get("/record-access-requests")
async def maternal_requests(page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=50), user: UserClaimDTO = Depends(active_mother), db: AsyncSession = Depends(get_postgresql_db)):
    return response(await ClinicalRecordAccessService(db).maternal_requests(user.id, page, page_size))


@user_router.post("/{pregnancy_id}/record-access-requests/{access_id}/decision")
async def decide(pregnancy_id: EntityId, access_id: EntityId, values: AccessDecision, request: Request,
                 user: UserClaimDTO = Depends(active_mother), db: AsyncSession = Depends(get_postgresql_db)):
    check_mother_origin(request)
    return response(await ClinicalRecordAccessService(db).decide(user.id, pregnancy_id, access_id, values))


@user_router.post("/{pregnancy_id}/record-access-requests/{access_id}/revoke")
async def revoke(pregnancy_id: EntityId, access_id: EntityId, request: Request,
                 user: UserClaimDTO = Depends(active_mother), db: AsyncSession = Depends(get_postgresql_db)):
    check_mother_origin(request)
    return response(await ClinicalRecordAccessService(db).revoke(user.id, pregnancy_id, access_id))
