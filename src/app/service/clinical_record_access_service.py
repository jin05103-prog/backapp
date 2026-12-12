import hashlib
from datetime import date, datetime, time, timedelta, timezone
from fastapi import HTTPException
from sqlalchemy import select, func, exists, case, and_
from sqlalchemy.exc import IntegrityError
from app.model.clinical_record_access_model import ClinicalRecordAccess as Grant, ClinicalRecordAccessEvent as Event, SCOPE_VERSION
from app.model.pregnancy_model import Pregnancy as P
from app.model.user_model import User
from app.model.fetus_model import Fetus
from app.model.reservation_model import Reservation
from app.model.doctor_model import Doctor
from app.model.prenatal_record_model import PrenatalRecord as Record
from app.model.pregnancy_care_link_model import PregnancyCareLink as Link
from app.schema.clinical_record_access_schema import DirectoryPregnancyStatus
from app.service.doctor_record_service import DoctorRecordService
from app.service.doctor_sharing_service import approved_links
from app.service.doctor_patient_service import KST, gestational_days, pregnancy_active
from app.util.gestation_util import effective_reference


def masked_name(name):
    if len(name) <= 1: return "*"
    if len(name) == 2: return name[0] + "*"
    return name[0] + "*" * (len(name)-2) + name[-1]


def effective_status(row, now=None):
    if row.status == "APPROVED" and (not row.expires_at or row.expires_at <= (now or datetime.now(timezone.utc))): return "EXPIRED"
    return row.status


def grant_data(row):
    return {"id": row.id, "pregnancy_id": row.pregnancy_id, "status": effective_status(row), "purpose": row.purpose,
        "scope_version": row.scope_version, "requested_at": row.requested_at.isoformat(), "decision_note": row.decision_note,
        "decided_at": row.decided_at.isoformat() if row.decided_at else None,
        "expires_at": row.expires_at.astimezone(KST).isoformat() if row.expires_at else None,
        "revoked_at": row.revoked_at.isoformat() if row.revoked_at else None}


def pregnancy_summary(pregnancy, name, baby_names):
    active = pregnancy_active(pregnancy)
    reference_date = pregnancy.pregnancy_ended_on if not active else None
    days = gestational_days(pregnancy, reference_date) if active or reference_date else None
    due_date = (
        pregnancy.pregnancy_due_date.astimezone(KST)
        if pregnancy.pregnancy_due_date
        else effective_reference(pregnancy) + timedelta(weeks=40)
    )
    return {
        "pregnancy_id": pregnancy.id, "mother_name": name, "baby_names": baby_names,
        "weeks": days // 7 if days is not None else None,
        "days": days % 7 if days is not None else None,
        "due_date": due_date.isoformat(),
        "pregnancy_status": "active" if active else "ended",
        "ended_on": pregnancy.pregnancy_ended_on.astimezone(KST).isoformat() if pregnancy.pregnancy_ended_on else None,
    }


class ClinicalRecordAccessService:
    def __init__(self, db): self.db = db

    async def directory(
        self, doctor_id, query, page, page_size, pregnancy_status: DirectoryPregnancyStatus | None = None,
        birth_date: date | None = None,
        exclude_managed: bool = False,
    ):
        query = query.strip()
        managed = exists(select(Link.id).where(
            Link.pregnancy_id == P.id, Link.doctor_id == doctor_id, *approved_links(),
        ))
        active = and_(P.pregnancy_status == "PREBIRTH", P.pregnancy_ended_on.is_(None))
        base = [User.user_status.is_(True), User.user_deleted_at.is_(None)]
        if exclude_managed:
            base.append(~managed)
        if birth_date is not None:
            # 생년월일은 한국 날짜로 비교하고 조회 결과에는 추가로 노출하지 않습니다.
            if not date(1900, 1, 1) <= birth_date <= datetime.now(KST).date():
                raise HTTPException(422, "유효한 생년월일을 입력해 주세요.")
            start = datetime.combine(birth_date, time.min, tzinfo=KST)
            base.extend((User.user_birth >= start, User.user_birth < start + timedelta(days=1)))
        if query.isascii() and query.isdecimal():
            pregnancy_id = int(query)
            if not 0 < pregnancy_id <= 9223372036854775807:
                raise HTTPException(422, "유효한 임신 ID를 입력해 주세요.")
            base.append(P.id == pregnancy_id)
        elif query:
            if len(query) < 2:
                raise HTTPException(422, "산모 이름 전체 또는 임신 ID를 입력해 주세요.")
            base.append(User.user_name == query)
        if pregnancy_status is not None:
            base.append(active if pregnancy_status == "active" else ~active)

        directory_query = select(P).join(User, P.user_id == User.id).where(*base)
        total = await self.db.scalar(select(func.count()).select_from(directory_query.subquery()))
        offset = (page - 1) * page_size
        if offset >= total:
            return {"items": [], "total": total, "page": page, "page_size": page_size}

        recent = select(func.max(Record.pren_record_visited_at)).where(Record.pregnancy_id == P.id).correlate(P).scalar_subquery()
        count = select(func.count()).where(Record.pregnancy_id == P.id).correlate(P).scalar_subquery()
        rows = (await self.db.execute(
            directory_query.add_columns(User.user_name, managed.label("managed"), recent, count)
            .order_by(P.pregnancy_created_at.desc(), P.id.desc()).offset(offset).limit(page_size)
        )).all()
        names = {}
        if rows:
            fetuses = (await self.db.scalars(select(Fetus).where(Fetus.pregnancy_id.in_([row[0].id for row in rows])).order_by(Fetus.id))).all()
            for fetus in fetuses:
                names.setdefault(fetus.pregnancy_id, []).append(fetus.fetus_name)
        items = [{
            **pregnancy_summary(pregnancy, name, names.get(pregnancy.id, [])),
            "managed": is_managed, "record_count": record_count,
            "last_visited_at": visited_at.astimezone(KST).isoformat() if visited_at else None,
            "access": None,
        } for pregnancy, name, is_managed, visited_at, record_count in rows]
        return {"items": items, "total": total, "page": page, "page_size": page_size}

    async def overview(self, doctor_id, pregnancy_id):
        pregnancy = await self._pregnancy(pregnancy_id)
        owner = await self.db.get(User, pregnancy.user_id)
        babies = (await self.db.scalars(select(Fetus.fetus_name).where(Fetus.pregnancy_id == pregnancy_id).order_by(Fetus.id))).all()
        managed = bool(await self.db.scalar(select(Link.id).where(
            Link.pregnancy_id == pregnancy_id, Link.doctor_id == doctor_id, *approved_links()).limit(1)))
        latest = await self.db.scalar(select(Record).where(Record.pregnancy_id == pregnancy_id)
            .order_by(Record.pren_record_visited_at.desc(), Record.id.desc()).limit(1))
        record = (await DoctorRecordService(self.db).serialize_records(None, [latest]))[0] if latest else None
        next_visit = await self.db.scalar(select(Reservation).where(
            Reservation.pregnancy_id == pregnancy_id, Reservation.doctor_id == doctor_id,
            Reservation.reservation_status == "SCHEDULED", Reservation.reservations_date >= datetime.now(timezone.utc))
            .order_by(Reservation.reservations_date, Reservation.id).limit(1)) if managed else None
        return {
            "patient": pregnancy_summary(pregnancy, owner.user_name, list(babies)) | {"mother_phone": owner.user_phone, "managed": managed},
            "latest_record": record,
            "next_appointment": {"scheduled_at": next_visit.reservations_date.astimezone(KST).isoformat(), "title": next_visit.reservations_about} if next_visit else None,
        }

    async def _pregnancy(self, pregnancy_id, user_id=None, lock=False):
        query = select(P).join(User, P.user_id == User.id).where(P.id == pregnancy_id, User.user_status.is_(True), User.user_deleted_at.is_(None))
        if user_id is not None: query = query.where(P.user_id == user_id)
        row = await self.db.scalar(query.with_for_update(of=P) if lock else query)
        if not row: raise HTTPException(404, "접근 가능한 임신 정보를 찾을 수 없습니다.")
        return row

    async def request(self, doctor_id, pregnancy_id, values):
        await self._pregnancy(pregnancy_id, lock=True)
        key, digest = str(values.submission_key), hashlib.sha256(values.purpose.encode()).hexdigest()
        old = await self.db.scalar(select(Grant).where(Grant.doctor_id == doctor_id, Grant.submission_key == key))
        if old:
            if old.pregnancy_id != pregnancy_id or old.payload_hash != digest: raise HTTPException(409, "다른 내용에 이미 사용된 요청입니다.")
            return grant_data(old)
        open_rows = (await self.db.scalars(select(Grant).where(Grant.doctor_id == doctor_id, Grant.pregnancy_id == pregnancy_id,
            Grant.status.in_(["PENDING", "APPROVED"])).with_for_update())).all()
        for row in open_rows:
            if effective_status(row) == "EXPIRED": row.status = "EXPIRED"
            else: raise HTTPException(409, "이미 확인 대기 중이거나 열람 가능한 요청이 있습니다.")
        # 부분 고유 인덱스에서 이전 만료 행을 먼저 제외합니다.
        await self.db.flush()
        row = Grant(doctor_id=doctor_id, pregnancy_id=pregnancy_id, purpose=values.purpose, submission_key=key, payload_hash=digest)
        self.db.add(row)
        try: await self.db.commit()
        except IntegrityError:
            await self.db.rollback(); raise HTTPException(409, "이미 처리된 열람 요청입니다. 최신 목록을 확인해 주세요.") from None
        await self.db.refresh(row)
        return grant_data(row)

    async def cancel(self, doctor_id, pregnancy_id, grant_id):
        await self._pregnancy(pregnancy_id, lock=True)
        row = await self.db.scalar(select(Grant).where(Grant.id == grant_id, Grant.doctor_id == doctor_id, Grant.pregnancy_id == pregnancy_id).with_for_update())
        if not row: raise HTTPException(404, "본인의 열람 요청을 찾을 수 없습니다.")
        if row.status != "PENDING": raise HTTPException(409, "확인 대기 중인 요청만 취소할 수 있습니다.")
        row.status = "CANCELLED"; row.decided_at = datetime.now(timezone.utc)
        await self.db.commit(); return grant_data(row)

    async def maternal_requests(self, user_id, page=1, page_size=20):
        total = await self.db.scalar(select(func.count()).select_from(Grant).join(P, Grant.pregnancy_id == P.id).where(P.user_id == user_id))
        priority = case((Grant.status == "PENDING", 0), (and_(Grant.status == "APPROVED", Grant.expires_at > datetime.now(timezone.utc)), 1), else_=2)
        rows = (await self.db.execute(select(Grant, Doctor.doctor_name, Doctor.doctor_hospital).join(P, Grant.pregnancy_id == P.id)
            .join(Doctor, Grant.doctor_id == Doctor.id).where(P.user_id == user_id)
            .order_by(priority, Grant.id.desc()).offset((page-1)*page_size).limit(page_size))).all()
        access_times = {}
        if rows:
            access_times = dict((await self.db.execute(select(Event.access_id, func.max(Event.occurred_at)).where(Event.access_id.in_([row[0].id for row in rows]))
                .group_by(Event.access_id))).all())
        return {"requests": [grant_data(row) | {"doctor_name": name, "doctor_hospital": hospital,
            "last_access_at": access_times[row.id].isoformat() if row.id in access_times else None} for row, name, hospital in rows], "total": total, "page": page, "page_size": page_size}

    async def decide(self, user_id, pregnancy_id, grant_id, values):
        await self._pregnancy(pregnancy_id, user_id, lock=True)
        row = await self.db.scalar(select(Grant).where(Grant.id == grant_id, Grant.pregnancy_id == pregnancy_id).with_for_update())
        if not row: raise HTTPException(404, "본인 임신의 열람 요청을 찾을 수 없습니다.")
        if row.status != "PENDING": raise HTTPException(409, "이미 처리된 열람 요청입니다.")
        if values.decision == "APPROVED" and row.scope_version != SCOPE_VERSION: raise HTTPException(409, "열람 범위 버전을 확인할 수 없어 승인하지 않습니다.")
        doctor = await self.db.get(Doctor, row.doctor_id)
        if values.decision == "APPROVED" and (not doctor or not doctor.doctor_status or doctor.doctor_deleted_at or doctor.doctor_review_status != "APPROVED"):
            raise HTTPException(409, "승인된 의료진이 아니어서 열람을 허용할 수 없습니다.")
        row.status = values.decision; row.decided_at = datetime.now(timezone.utc); row.decided_by = user_id; row.decision_note = values.note
        row.expires_at = row.decided_at + timedelta(days=values.duration_days) if values.decision == "APPROVED" else None
        await self.db.commit(); return grant_data(row)

    async def revoke(self, user_id, pregnancy_id, grant_id):
        await self._pregnancy(pregnancy_id, user_id, lock=True)
        row = await self.db.scalar(select(Grant).where(Grant.id == grant_id, Grant.pregnancy_id == pregnancy_id).with_for_update())
        if not row: raise HTTPException(404, "본인 임신의 열람 승인을 찾을 수 없습니다.")
        if effective_status(row) != "APPROVED": raise HTTPException(409, "현재 유효한 열람 승인만 철회할 수 있습니다.")
        row.status = "REVOKED"; row.revoked_at = datetime.now(timezone.utc)
        await self.db.commit(); return grant_data(row)

    async def _require_access(self, doctor_id, pregnancy_id):
        # 의료진 자격은 API의 approved_doctor에서 검사합니다.
        return await self._pregnancy(pregnancy_id)

    async def records(self, doctor_id, pregnancy_id, page, page_size):
        await self._require_access(doctor_id, pregnancy_id)
        owner = await self.db.scalar(select(User.user_name).join(P, P.user_id == User.id).where(P.id == pregnancy_id))
        total = await self.db.scalar(select(func.count()).select_from(Record).where(Record.pregnancy_id == pregnancy_id))
        rows = (await self.db.execute(select(Record.id, Record.pren_record_title, Record.pren_record_visited_at, Record.record_version,
            Doctor.doctor_name, Doctor.doctor_hospital).join(Doctor, Record.doctor_id == Doctor.id).where(Record.pregnancy_id == pregnancy_id)
            .order_by(Record.pren_record_visited_at.desc(), Record.id.desc()).offset((page-1)*page_size).limit(page_size))).all()
        result = {"mother_name": owner, "access": None, "total": total, "page": page, "page_size": page_size,
            "records": [{"id": row.id, "title": row.pren_record_title, "visited_at": row.pren_record_visited_at.astimezone(KST).isoformat(),
                "record_version": row.record_version, "author_name": row.doctor_name, "author_hospital": row.doctor_hospital} for row in rows]}
        return result

    async def detail(self, doctor_id, pregnancy_id, record_id, history=False, page=1, page_size=10):
        await self._require_access(doctor_id, pregnancy_id)
        record = await self.db.scalar(select(Record).where(Record.id == record_id, Record.pregnancy_id == pregnancy_id).with_for_update(read=True))
        if not record: raise HTTPException(404, "이 임신의 검진 기록을 찾을 수 없습니다.")
        author = await self.db.get(Doctor, record.doctor_id)
        service = DoctorRecordService(self.db)
        result = {"author_name": author.doctor_name, "author_hospital": author.doctor_hospital, "access": None}
        if history: result["history"] = await service._history_data(record, page, page_size)
        else: result["record"] = (await service.serialize_records(None, [record]))[0]
        return result
