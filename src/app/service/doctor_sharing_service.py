from collections import defaultdict
from datetime import datetime, timezone
from fastapi import HTTPException
from sqlalchemy import select, func
from app.model.pregnancy_care_link_model import PregnancyCareLink as Link
from app.model.relationship_model import Relationship as Rel
from app.model.pregnancy_model import Pregnancy as P
from app.model.doctor_model import Doctor
from app.model.user_model import User
from app.model.pregnancy_record_model import PregnancyRecord as Record
from app.model.pregnancy_symptom_model import PregnancySymptom
from app.service.doctor_patient_service import KST


def approved_links():
    return [Link.preg_care_link_status.is_(True), Link.preg_care_link_request_status == "APPROVED", Link.preg_care_link_revoked_at.is_(None)]


def approved_relations():
    return [Rel.relationship_status.is_(True), Rel.relationship_approved_at.is_not(None), Rel.relationship_revoked_at.is_(None)]


def maternal_flags(links):
    if not links: raise HTTPException(404, "승인된 의료진 연결을 찾을 수 없습니다.")
    # 중복된 과거 연결이 있더라도 일부 행의 동의만으로 공개하지 않습니다.
    return {"share_symptoms": all(row.share_symptoms for row in links),
        "share_guardian_contacts": all(row.share_guardian_contacts for row in links),
        "version": max(row.sharing_version for row in links),
        "updated_at": max((row.sharing_updated_at for row in links if row.sharing_updated_at), default=None)}


class DoctorSharingService:
    def __init__(self, db): self.db = db

    async def maternal_settings(self, user_id):
        rows = (await self.db.execute(select(Link, P.pregnancy_status, Doctor.doctor_name, Doctor.doctor_hospital)
            .join(P, Link.pregnancy_id == P.id).join(Doctor, Link.doctor_id == Doctor.id).where(P.user_id == user_id,
                *approved_links(), Doctor.doctor_status.is_(True), Doctor.doctor_deleted_at.is_(None), Doctor.doctor_review_status == "APPROVED")
            .order_by(P.id.desc(), Doctor.id, Link.id))).all()
        groups = defaultdict(list)
        for row in rows: groups[(row[0].pregnancy_id, row[0].doctor_id)].append(row)
        return {"settings": [{"pregnancy_id": key[0], "doctor_id": key[1], "pregnancy_status": group[0][1],
            "doctor_name": group[0][2], "doctor_hospital": group[0][3], **maternal_flags([r[0] for r in group])} for key, group in groups.items()]}

    async def update_maternal(self, user_id, pregnancy_id, doctor_id, values):
        # 연결만 잠급니다. 임신 → 연결의 역순 잠금을 만들지 않습니다.
        links = (await self.db.scalars(select(Link).join(P, Link.pregnancy_id == P.id).where(P.user_id == user_id,
            P.id == pregnancy_id, Link.doctor_id == doctor_id, *approved_links()).order_by(Link.id).with_for_update(of=Link))).all()
        if not links: raise HTTPException(404, "본인의 승인된 의료진 연결을 찾을 수 없습니다.")
        flags = maternal_flags(links)
        if flags["version"] != values.expected_version: raise HTTPException(409, "공유 설정이 변경됐습니다. 최신 상태를 확인해 주세요.")
        for link in links:
            link.share_symptoms = values.share_symptoms
            link.share_guardian_contacts = values.share_guardian_contacts
            link.sharing_version = flags["version"] + 1
            link.sharing_updated_at = datetime.now(timezone.utc)
        await self.db.commit()
        return maternal_flags(links)

    async def guardian_settings(self, user_id):
        rows = (await self.db.scalars(select(Rel).join(P, Rel.pregnancy_id == P.id).join(User, P.user_id == User.id)
            .where(Rel.user_id == user_id, P.user_id != user_id, *approved_relations(), User.user_status.is_(True), User.user_deleted_at.is_(None))
            .order_by(Rel.pregnancy_id.desc(), Rel.id))).all()
        groups = defaultdict(list)
        for row in rows: groups[row.pregnancy_id].append(row)
        return {"settings": [{"pregnancy_id": key, "share_contact": any(row.share_contact_with_doctors for row in group),
            "version": max(row.contact_sharing_version for row in group),
            "updated_at": max((row.contact_sharing_updated_at for row in group if row.contact_sharing_updated_at), default=None)} for key, group in groups.items()]}

    async def update_guardian(self, user_id, pregnancy_id, values):
        rows = (await self.db.scalars(select(Rel).join(P, Rel.pregnancy_id == P.id).join(User, P.user_id == User.id)
            .where(Rel.user_id == user_id, P.id == pregnancy_id, P.user_id != user_id, *approved_relations(), User.user_status.is_(True), User.user_deleted_at.is_(None))
            .order_by(Rel.id).with_for_update(of=Rel))).all()
        if not rows: raise HTTPException(404, "본인의 승인된 보호자 연결을 찾을 수 없습니다.")
        if max(row.contact_sharing_version for row in rows) != values.expected_version:
            raise HTTPException(409, "연락처 공유 설정이 변경됐습니다. 최신 상태를 확인해 주세요.")
        for row in rows:
            row.share_contact_with_doctors = values.share_contact
            row.contact_sharing_version = values.expected_version + 1
            row.contact_sharing_updated_at = datetime.now(timezone.utc)
        await self.db.commit()
        return {"share_contact": values.share_contact, "version": values.expected_version + 1}

    async def doctor_context(self, doctor_id, pregnancy_id, page, page_size):
        # 승인 의료진 여부는 라우터가 검증합니다. 이 조회의 범위는 활성 산모의 임신입니다.
        pregnancy = await self.db.scalar(select(P).join(User, P.user_id == User.id).where(
            P.id == pregnancy_id, User.user_status.is_(True), User.user_deleted_at.is_(None)))
        if not pregnancy:
            raise HTTPException(404, "접근 가능한 산모를 찾을 수 없습니다.")
        rows = (await self.db.execute(select(User.id, User.user_name, User.user_phone).join(Rel, Rel.user_id == User.id)
            .where(Rel.pregnancy_id == pregnancy_id, *approved_relations(),
                User.id != pregnancy.user_id, User.user_status.is_(True), User.user_deleted_at.is_(None))
            .distinct().order_by(User.id))).all()
        guardians = [{"id": row.id, "name": row.user_name, "phone": row.user_phone} for row in rows]
        result = {"guardian_contacts": {"shared": True, "items": guardians},
            "symptoms": {"shared": True, "items": [], "total": 0, "page": page, "page_size": page_size}}
        conditions = [Record.pregnancy_id == pregnancy_id, Record.preg_record_date <= datetime.now(timezone.utc)]
        total = await self.db.scalar(select(func.count()).select_from(Record).where(*conditions))
        records = (await self.db.scalars(select(Record).where(*conditions).order_by(Record.preg_record_date.desc(), Record.id.desc())
            .offset((page - 1) * page_size).limit(page_size))).all()
        symptoms = defaultdict(list)
        if records:
            rows = (await self.db.execute(select(PregnancySymptom.pregnancy_record_id, PregnancySymptom.preg_symptoms_type)
                .where(PregnancySymptom.pregnancy_record_id.in_([row.id for row in records])).order_by(PregnancySymptom.id))).all()
            for record_id, symptom in rows:
                if symptom not in symptoms[record_id]: symptoms[record_id].append(symptom)
        result["symptoms"].update(total=total, items=[{"id": row.id, "recorded_at": row.preg_record_date.astimezone(KST).isoformat(),
            "condition": row.preg_record_condition, "memo": row.preg_record_memo or "", "symptom_types": symptoms[row.id]} for row in records])
        # 설문 응답 원문·모델 입력값은 반환하지 않으며 증상 코드는 화면에서 정의된 항목만 번역합니다.
        return result
