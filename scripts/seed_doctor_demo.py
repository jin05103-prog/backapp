"""이미 있는 더미 회원의 의료진 시연 데이터를 로컬 DB에만 추가합니다."""

import argparse
import asyncio
import os
import sys
from datetime import datetime, time, timedelta
from pathlib import Path

from dotenv import load_dotenv
from sqlalchemy import exists, select, text

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")
sys.path.insert(0, str(ROOT / "src"))

import app.model
import app.model.shop
from app.config.risk_features import FEATURE_SCHEMA_VERSION
from app.enum.pregnancy_enum import PregSymptomType
from app.infrastructure.dummy_data import DUMMY_ID_PREFIX
from app.infrastructure.postgresql import AsyncSessionLocal, engine
from app.model.doctor_model import Doctor
from app.model.fetus_model import Fetus
from app.model.pregnancy_baseline_model import PregnancyBaseline
from app.model.pregnancy_care_link_model import PregnancyCareLink
from app.model.pregnancy_model import Pregnancy
from app.model.pregnancy_record_model import PregnancyRecord
from app.model.pregnancy_symptom_model import PregnancySymptom
from app.model.prenatal_record_model import PrenatalRecord
from app.model.reservation_model import Reservation
from app.model.user_model import User
from app.schema.pregnancy_symptom_schema import dump_survey_answers
from app.service.doctor_record_service import DoctorRecordService
from app.service.symptom_service import SURVEY_VERSION
from app.util.gestation_util import KST


# 주수와 측정값을 달리해 정상 범위, 변동, 종료된 임신의 화면을 함께 확인합니다.
CASES = (
    (False, 29, 109, 68, 82),
    (False, 33, 122, 79, 97),
    (False, 35, 135, 85, 103),
    (False, 31, 118, 76, 87),
    (True, 39, 126, 80, 91),
    (True, 38, 112, 71, 85),
)
VISITS = (
    ("중기 정기 산전 검진", "혈압·체중을 확인하고 초음파 결과를 설명했습니다."),
    ("태아 성장 초음파 및 혈액 검사", "태아 성장과 혈액검사 결과를 확인했습니다."),
    ("정기 산전 검진 및 이전 검사 결과 상담", "지난 검진과 비교해 혈압과 체중 변화를 설명했습니다."),
)
SYMPTOMS = (
    ("HEADACHE", 2, "오후에 가벼운 두통이 있었고 휴식 후 나아졌어요."),
    ("EDEMA", 3, "저녁에 발목이 조금 부었어요."),
    ("FATIGUE", 2, "오후에 평소보다 피곤했어요."),
)


async def add_case(db, doctor, user, index, today):
    ended, weeks, systolic, diastolic, glucose = CASES[index]
    end_day = today - timedelta(days=10 + index) if ended else today
    reference = datetime.combine(end_day - timedelta(weeks=weeks), time.min, tzinfo=KST)
    registered = reference + timedelta(weeks=9)
    pregnancy = Pregnancy(
        user_id=user.id, pregnancy_gestational_reference=reference,
        pregnancy_created_at=registered, pregnancy_gestational_weeks=9,
        pregnancy_due_date=reference + timedelta(weeks=40),
        pregnancy_status="BIRTH" if ended else "PREBIRTH",
        pregnancy_ended_on=datetime.combine(end_day, time.min, tzinfo=KST) if ended else None,
    )
    db.add(pregnancy)
    await db.flush()
    db.add_all([
        Fetus(pregnancy_id=pregnancy.id, fetus_name=f"시연아기 {index + 1}", fetus_gender="UNKNOWN"),
        PregnancyBaseline(
            pregnancy_id=pregnancy.id, previous_births=index % 2,
            previous_preterm_births=0, previous_miscarriages=0,
            registered_values={"height_cm": 159 + index, "prepregnancy_weight_kg": 54 + index},
            clinical_values={"smoking_years_at_registration": 0},
        ),
        PregnancyCareLink(
            pregnancy_id=pregnancy.id, doctor_id=doctor.id, preg_care_link_request_status="APPROVED",
            preg_care_link_status=True, preg_care_link_approved_at=registered,
            preg_care_link_requested_at=registered, share_symptoms=True, sharing_updated_at=registered,
        ),
    ])
    await db.flush()

    # 검진일 순으로 저장해 지난 검진 검사값과 변화량을 실제 모델 경로에서 가져갑니다.
    service = DoctorRecordService(db)
    latest_week = min(35, weeks - 1)
    for visit_index, (title, notes) in enumerate(VISITS):
        visited = reference + timedelta(weeks=latest_week - (2 - visit_index) * 4)
        record = PrenatalRecord(
            pregnancy_id=pregnancy.id, doctor_id=doctor.id, pren_record_visited_at=visited,
            pren_record_title=title, pren_record_examination_notes=notes,
            pren_record_private_memo="시연용 합성 기록",
            feature_schema_version=FEATURE_SCHEMA_VERSION,
            feature_values={
                "systolic_bp_mmhg": systolic + 2 * visit_index,
                "diastolic_bp_mmhg": diastolic + visit_index,
                "maternal_weight_kg": 57 + index + 2 * visit_index,
                "temperature_c": 36.6, "heart_rate_bpm": 76 + 4 * index,
                "hba1c_percent": 5.0 + 0.2 * index, "fasting_glucose_mg_dl": glucose + visit_index,
                "hemoglobin_g_dl": 11.5 + 0.2 * visit_index, "hematocrit_percent": 35 + visit_index,
            },
        )
        db.add(record)
        await db.flush()
        if await service.save_prediction_runs(record, pregnancy=pregnancy) != "SUCCEEDED":
            raise RuntimeError("시연용 검진 예측을 계산하지 못했습니다. 모델 파일과 로그를 확인해 주세요.")
        await db.flush()

    for offset, (symptom, intensity, memo) in enumerate(SYMPTOMS):
        entry = PregnancyRecord(
            pregnancy_id=pregnancy.id, preg_record_date=datetime.combine(
                end_day - timedelta(days=offset + 1), time(hour=19), tzinfo=KST,
            ), preg_record_condition="NORMAL",
            preg_record_survey_version=SURVEY_VERSION, preg_record_memo=memo,
            preg_record_survey_answers=dump_survey_answers({PregSymptomType(symptom): intensity}),
        )
        db.add(entry)
        await db.flush()
        db.add(PregnancySymptom(pregnancy_record_id=entry.id, preg_symptoms_type=symptom))

    visit_days = (-12, -5) if ended else ((0, 7) if index == 0 else (index, index + 7))
    for offset in visit_days:
        db.add(Reservation(
            pregnancy_id=pregnancy.id, doctor_id=doctor.id, reservations_about="정기 산전 검진",
            reservations_date=datetime.combine(end_day + timedelta(days=offset), time(hour=10 + index), tzinfo=KST),
            reservation_memo="시연용 예약",
        ))


async def seed(doctor_name, commit):
    if engine.url.host not in {"localhost", "127.0.0.1", "::1"} or os.getenv("APP_ENV", "").lower() in {"prod", "production"}:
        raise RuntimeError("시연 데이터는 로컬 개발 DB에만 넣을 수 있습니다.")
    async with AsyncSessionLocal() as db:
        # 동시에 두 번 실행돼도 한 세트만 생성되게 트랜잭션이 끝날 때까지 잠급니다.
        await db.execute(text("SELECT pg_advisory_xact_lock(2026121206)"))
        matches = (await db.scalars(select(Doctor).where(
            Doctor.doctor_name == doctor_name, Doctor.doctor_provider == "NAVER",
            Doctor.doctor_status.is_(True), Doctor.doctor_deleted_at.is_(None),
            Doctor.doctor_review_status == "APPROVED", Doctor.doctor_verification_status.is_(True),
        ))).all()
        if len(matches) != 1:
            raise RuntimeError("이름이 일치하는 승인된 네이버 의료진 계정을 하나만 찾을 수 있어야 합니다.")
        doctor = matches[0]
        existing = await db.scalar(select(Fetus.id).join(Pregnancy).join(User).join(
            PregnancyCareLink, PregnancyCareLink.pregnancy_id == Pregnancy.id,
        ).where(
            Fetus.fetus_name.like("시연아기 %"), User.user_provider_id.startswith(DUMMY_ID_PREFIX),
            PregnancyCareLink.doctor_id == doctor.id,
        ).limit(1))
        if existing:
            print("이 의료진에 연결된 시연 데이터가 이미 있습니다.")
            return
        users = (await db.scalars(select(User).where(
            User.user_provider_id.startswith(DUMMY_ID_PREFIX), User.user_status.is_(True),
            User.user_deleted_at.is_(None),
            ~exists(select(Pregnancy.id).where(Pregnancy.user_id == User.id)),
        ).order_by(User.id).limit(len(CASES)))).all()
        if len(users) != len(CASES):
            raise RuntimeError("기존 임신이 없는 활성 더미 회원이 충분하지 않습니다.")
        today = datetime.now(KST).date()
        for index, user in enumerate(users):
            await add_case(db, doctor, user, index, today)
        await db.flush()
        if commit:
            await db.commit()
        else:
            await db.rollback()
        print(f"{'저장 완료' if commit else '검증 후 롤백'}: 임신 6건(진행 4건, 종료 2건), 검진 18건, 증상 18건, 일정 12건")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--doctor-name", required=True)
    parser.add_argument("--commit", action="store_true", help="검증한 시연 데이터를 저장합니다.")
    args = parser.parse_args()
    asyncio.run(seed(args.doctor_name, args.commit))
