"""로그인 의료진과 임신의 연결만 조회합니다. 다른 의료진 ID를 입력받지 않습니다."""
from datetime import datetime, timezone, timedelta
from fastapi import HTTPException
from sqlalchemy import func, select
from app.model.doctor_model import Doctor
from app.model.pregnancy_model import Pregnancy
from app.model.pregnancy_care_link_model import PregnancyCareLink as Link
from app.model.user_model import User
from app.model.fetus_model import Fetus
from app.model.prenatal_record_model import PrenatalRecord
from app.model.risk_analysis_model import RiskPredictionRun
from app.service.user_notification_service import add_user_notification, queue_notification_push
from app.util.delivery_date_util import predicted_delivery_date
from app.util.gestation_util import effective_reference

KST = timezone(timedelta(hours=9))


def pregnancy_active(pregnancy):
    return pregnancy.pregnancy_status == "PREBIRTH" and pregnancy.pregnancy_ended_on is None


def gestational_days(pregnancy, now=None):
    now = now or datetime.now(KST)
    if pregnancy.pregnancy_due_date:
        return max(0, 280 - (pregnancy.pregnancy_due_date.astimezone(KST).date() - now.astimezone(KST).date()).days)
    # 산모가 입력한 주수·일수가 있으면 그 값이 입력한 날부터 늘어난 일수이고, 없으면 마지막 생리 시작일부터의 경과일입니다.
    # 산모 홈과 같은 실질 기준일(임신 0일째)로 계산하므로 입력값을 이중으로 더하지 않습니다.
    return max(0, (now.astimezone(KST).date() - effective_reference(pregnancy)).days)


class DoctorPatientService:
    def __init__(self, db):
        self.db = db

    async def maternal_context(self, user_id):
        """산모 본인 명의의 진행 중인 임신과 그 임신의 요청만 반환합니다."""
        pregnancies = (await self.db.scalars(select(Pregnancy).where(
            Pregnancy.user_id == user_id, Pregnancy.pregnancy_status == "PREBIRTH",
            Pregnancy.pregnancy_ended_on.is_(None)).order_by(Pregnancy.id.desc()))).all()
        ids = [pregnancy.id for pregnancy in pregnancies]
        names = {}
        requests = []
        if ids:
            for fetus in (await self.db.scalars(select(Fetus).where(Fetus.pregnancy_id.in_(ids)).order_by(Fetus.id))).all():
                names.setdefault(fetus.pregnancy_id, []).append(fetus.fetus_name)
            rows = (await self.db.execute(select(Link, Doctor).join(Doctor, Link.doctor_id == Doctor.id)
                .where(Link.pregnancy_id.in_(ids)).order_by(Link.preg_care_link_requested_at.desc(), Link.id.desc()))).all()
            for link, doctor in rows:
                requests.append({"id": link.id, "pregnancy_id": link.pregnancy_id, "doctor_id": doctor.id,
                    "doctor_name": doctor.doctor_name, "doctor_hospital": doctor.doctor_hospital, "hospital_id": doctor.hospital_id,
                    "status": link.preg_care_link_request_status,
                    "doctor_available": bool(doctor.doctor_status and doctor.doctor_deleted_at is None
                                             and doctor.doctor_review_status == "APPROVED"),
                    "requested_at": link.preg_care_link_requested_at.isoformat(),
                    "approved_at": link.preg_care_link_approved_at.isoformat() if link.preg_care_link_approved_at else None})
        return {"pregnancies": [{"id": p.id, "baby_names": names.get(p.id, []),
            "due_date": p.pregnancy_due_date.isoformat() if p.pregnancy_due_date else None} for p in pregnancies],
            "requests": requests}

    async def cancel_request(self, user_id, pregnancy_id, link_id):
        link = (await self.db.execute(select(Link).join(Pregnancy, Link.pregnancy_id == Pregnancy.id).where(
            Link.id == link_id, Link.pregnancy_id == pregnancy_id, Pregnancy.user_id == user_id)
            .with_for_update(of=Link))).scalar_one_or_none()
        if not link:
            raise HTTPException(404, "본인의 연결 요청을 찾을 수 없습니다.")
        if link.preg_care_link_request_status != "PENDING":
            raise HTTPException(409, "수락 대기 중인 요청만 취소할 수 있습니다.")
        link.preg_care_link_request_status = "CANCELLED"
        link.preg_care_link_status = False
        link.preg_care_link_revoked_at = datetime.now(timezone.utc)
        await self.db.commit()
        return {"id": link.id, "status": "CANCELLED"}

    async def create_request(self, pregnancy_id, user_id, doctor_id):
        # 임신 행 잠금으로 같은 임신의 동시 중복 요청을 직렬화합니다.
        pregnancy = (await self.db.execute(select(Pregnancy).where(
            Pregnancy.id == pregnancy_id, Pregnancy.user_id == user_id).with_for_update())).scalar_one_or_none()
        if not pregnancy:
            raise HTTPException(404, "본인의 임신 정보를 찾을 수 없습니다.")
        if not pregnancy_active(pregnancy):
            raise HTTPException(409, "진행 중인 임신에서만 연결을 요청할 수 있습니다.")
        owner = await self.db.get(User, user_id)
        if not owner or not owner.user_status or owner.user_deleted_at:
            raise HTTPException(403, "이용할 수 없는 회원입니다.")
        doctor = await self.db.get(Doctor, doctor_id)
        if not doctor or not doctor.doctor_status or doctor.doctor_deleted_at or doctor.doctor_review_status != "APPROVED":
            raise HTTPException(404, "연결 가능한 의료진을 찾을 수 없습니다.")
        existing = await self.db.scalar(select(Link.id).where(Link.pregnancy_id == pregnancy_id,
            Link.doctor_id == doctor_id, Link.preg_care_link_request_status.in_(["PENDING", "APPROVED"]),
            Link.preg_care_link_revoked_at.is_(None)))
        if existing:
            raise HTTPException(409, "이미 요청했거나 연결된 의료진입니다.")
        link = Link(pregnancy_id=pregnancy_id, doctor_id=doctor_id,
            preg_care_link_request_status="PENDING", preg_care_link_status=False)
        self.db.add(link)
        await self.db.commit()
        return {"id": link.id, "status": "PENDING"}

    async def decide(self, doctor_id, link_id, decision, background=None):
        link = (await self.db.execute(select(Link).where(Link.id == link_id,
            Link.doctor_id == doctor_id).with_for_update())).scalar_one_or_none()
        if not link:
            raise HTTPException(404, "본인에게 온 연결 요청이 아닙니다.")
        if link.preg_care_link_request_status != "PENDING":
            raise HTTPException(409, "이미 처리된 요청입니다. 목록을 새로고침해 주세요.")
        pregnancy = (await self.db.execute(select(Pregnancy).where(
            Pregnancy.id == link.pregnancy_id).with_for_update())).scalar_one()
        owner = await self.db.get(User, pregnancy.user_id)
        if decision == "APPROVED" and (not pregnancy_active(pregnancy) or not owner.user_status or owner.user_deleted_at):
            raise HTTPException(409, "종료된 임신 또는 이용할 수 없는 회원의 요청입니다.")
        link.preg_care_link_request_status = decision
        link.preg_care_link_status = decision == "APPROVED"
        link.preg_care_link_approved_at = datetime.now(timezone.utc) if decision == "APPROVED" else None
        notice = None
        if decision == "APPROVED":
            notice = add_user_notification(
                self.db, pregnancy.user_id, "CLINICIAN_CONNECTED", "의료진 연결이 완료됐어요",
                "마이페이지에서 연결된 의료진을 확인해 주세요.", "/my#care-team",
            )
        await self.db.commit()
        if notice is not None:
            queue_notification_push(background, notice)
        return {"id": link.id, "status": decision}

    async def _latest_delivery_dates(self, doctor_id, pregnancy_ids):
        if not pregnancy_ids:
            return {}

        record = PrenatalRecord
        run = RiskPredictionRun
        latest_run = select(func.max(run.id)).where(
            run.prenatal_record_id == record.id,
            run.record_version == record.record_version,
            run.risk_kind == "PRETERM",
        ).correlate(record).scalar_subquery()
        rows = (await self.db.execute(
            select(
                record.pregnancy_id, record.pren_record_visited_at,
                run.input_snapshot["검진일수_LMP기준"], run.result_payload["predicted_delivery_weeks"],
            ).select_from(record).join(run, run.id == latest_run).where(
                record.pregnancy_id.in_(pregnancy_ids), record.doctor_id == doctor_id,
                run.status == "SUCCEEDED",
            ).order_by(record.pren_record_visited_at.desc(), record.id.desc())
        )).all()
        dates = {}
        for pregnancy_id, visited_at, gestational_day, weeks in rows:
            if pregnancy_id not in dates:
                prediction = predicted_delivery_date(visited_at, gestational_day, weeks)
                if prediction is not None:
                    dates[pregnancy_id] = prediction
        return dates

    async def list_connections(self, doctor_id):
        rows = (await self.db.execute(select(Link, Pregnancy, User).join(Pregnancy,
            Link.pregnancy_id == Pregnancy.id).join(User, Pregnancy.user_id == User.id).where(
            Link.doctor_id == doctor_id, Link.preg_care_link_request_status.in_(["PENDING", "APPROVED"]),
            Link.preg_care_link_revoked_at.is_(None), User.user_status.is_(True), User.user_deleted_at.is_(None)
        ).order_by(Link.preg_care_link_requested_at.desc(), Link.id.desc()))).all()
        pregnancy_ids = {pregnancy.id for _, pregnancy, _ in rows}
        names = {}
        if pregnancy_ids:
            for fetus in (await self.db.scalars(select(Fetus).where(Fetus.pregnancy_id.in_(pregnancy_ids)).order_by(Fetus.id))).all():
                names.setdefault(fetus.pregnancy_id, []).append(fetus.fetus_name)
        patients, requests, seen = [], [], set()
        for link, pregnancy, user in rows:
            if link.preg_care_link_request_status == "PENDING":
                if pregnancy_active(pregnancy):
                    requests.append({"id": link.id, "pregnancy_id": pregnancy.id,
                        "mother_name": user.user_name, "requested_at": link.preg_care_link_requested_at.isoformat()})
                continue
            if not link.preg_care_link_status or pregnancy.id in seen:
                continue
            seen.add(pregnancy.id)
            active = pregnancy_active(pregnancy)
            can_date_archive = pregnancy.pregnancy_ended_on and (pregnancy.pregnancy_due_date or pregnancy.pregnancy_gestational_reference)
            total_days = gestational_days(pregnancy, pregnancy.pregnancy_ended_on) if active or can_date_archive else None
            # 본인이 수락한 담당 목록에서만 생년월일을 보내 이름과 함께 필터링할 수 있게 합니다.
            patients.append({"pregnancy_id": pregnancy.id, "mother_name": user.user_name,
                "mother_birth_date": user.user_birth.astimezone(KST).date().isoformat() if user.user_birth else None,
                "mother_phone": user.user_phone, "baby_names": names.get(pregnancy.id, []),
                "weeks": total_days // 7 if total_days is not None else None, "days": total_days % 7 if total_days is not None else None,
                "due_date": pregnancy.pregnancy_due_date.isoformat() if pregnancy.pregnancy_due_date else None,
                "due_date_at_40_weeks": (effective_reference(pregnancy) + timedelta(weeks=40)).isoformat(),
                "status": "active" if active else "ended", "pregnancy_status": pregnancy.pregnancy_status,
                "ended_on": pregnancy.pregnancy_ended_on.astimezone(KST).isoformat() if pregnancy.pregnancy_ended_on else None})
        delivery_dates = await self._latest_delivery_dates(doctor_id, seen)
        for patient in patients:
            patient["predicted_delivery_date"] = delivery_dates.get(patient["pregnancy_id"])
        return {"patients": patients, "requests": requests}
