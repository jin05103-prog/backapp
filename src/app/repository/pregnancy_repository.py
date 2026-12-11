from datetime import datetime, timedelta, timezone

from fastapi import Depends
from sqlalchemy import select, exists
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.postgresql import get_postgresql_db
from app.util.gestation_util import resolve_gestation
from app.model.pregnancy_baseline_model import PregnancyBaseline
from app.model.pregnancy_model import Pregnancy
from app.model.fetus_model import Fetus
from app.model.prenatal_record_model import PrenatalRecord
from app.schema.pregnancy_schema import PregnancyCreateDTO, PregnancyUpdateDTO


KST = timezone(timedelta(hours=9))  # UTC+9


class PregnancyRepository:

    # 생성자 주입
    def __init__(self, db: AsyncSession):
        self.db = db

    async def find_baseline(self, pregnancy_id: int) -> PregnancyBaseline | None:
        return await self.db.get(PregnancyBaseline, pregnancy_id)

    # 0. 임신 중(PREBIRTH)인 임신 정보 존재 여부
    async def exists_prebirth_by_user_id(self, user_id: int) -> bool:
        query = select(exists().where(
            Pregnancy.user_id == user_id,
            Pregnancy.pregnancy_status == "PREBIRTH",
        ))
        result = await self.db.execute(query)
        return result.scalar()

    # 0-1. 임신 중(PREBIRTH)인 가장 최근 임신 정보 조회
    async def find_prebirth_by_user_id(self, user_id: int) -> Pregnancy | None:
        result = await self.db.execute(
            select(Pregnancy)
            .where(Pregnancy.user_id == user_id, Pregnancy.pregnancy_status == "PREBIRTH")
            .order_by(Pregnancy.id.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    # 1. 임신 정보 + 태아 정보 생성 (한 트랜잭션)
    async def create_pregnancy_with_fetuses(self, user_id: int, dto: PregnancyCreateDTO) -> Pregnancy:
        # 주수를 입력했다면 입력값을 우선 저장하고, 비워 뒀다면 마지막 생리 시작일로 자동 계산합니다.
        weeks, days = resolve_gestation(
            dto.pregnancy_gestational_reference, dto.pregnancy_gestational_weeks, dto.pregnancy_gestational_days)
        pregnancy = Pregnancy(
            user_id=user_id,
            pregnancy_gestational_weeks=weeks,
            pregnancy_gestational_days=days,
            pregnancy_gestational_reference=dto.pregnancy_gestational_reference,
            pregnancy_due_date=dto.pregnancy_due_date,
            pregnancy_status="PREBIRTH",
        )
        self.db.add(pregnancy)
        await self.db.flush()  # pregnancy.id 확보

        self.db.add(PregnancyBaseline(
            pregnancy_id=pregnancy.id,
            previous_births=dto.pregnancy_previous_birth,
            previous_preterm_births=dto.pregnancy_premature_birth,
            previous_miscarriages=dto.pregnancy_miscarriage,
            registered_values=dto.baseline.model_dump(exclude_none=True),
            clinical_values={},
        ))

        # 관계 컬렉션(lazy load)을 건드리지 않도록 FK로 직접 생성
        self.db.add_all([
            Fetus(
                pregnancy_id=pregnancy.id,
                fetus_name=fetus.fetus_name,
                fetus_gender=fetus.fetus_gender.value,
            )
            for fetus in dto.fetuses
        ])

        try:
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            raise
        await self.db.refresh(pregnancy)
        return pregnancy

    # 2. 태아 목록 조회 (응답 구성용)
    async def find_fetuses_by_pregnancy_id(self, pregnancy_id: int) -> list[Fetus]:
        result = await self.db.execute(
            select(Fetus).where(Fetus.pregnancy_id == pregnancy_id).order_by(Fetus.id)
        )
        return list(result.scalars().all())

    # 3. 로그인한 사용자 소유의 임신 정보 조회 (수정 중 동시 요청을 막기 위해 행 잠금)
    async def find_pregnancy_by_id_and_user_id(self, pregnancy_id: int, user_id: int) -> Pregnancy | None:
        result = await self.db.execute(
            select(Pregnancy)
            .where(Pregnancy.id == pregnancy_id, Pregnancy.user_id == user_id)
            .with_for_update()
        )
        return result.scalar_one_or_none()

    # 4. 검사 기록이 연결된 태아 id 집합 (삭제 가능 여부 확인용)
    async def find_fetus_ids_with_records(self, fetus_ids: list[int]) -> set[int]:
        if not fetus_ids:
            return set()
        prenatal = await self.db.execute(
            select(PrenatalRecord.fetus_id).where(PrenatalRecord.fetus_id.in_(fetus_ids))
        )
        return set(prenatal.scalars().all())

    # 5. 임신 정보 + 태아 정보 수정 (한 트랜잭션)
    # fetuses: 현재 저장된 태아 목록. dto.fetuses의 id로 수정/추가/삭제를 구분합니다.
    async def update_pregnancy_with_fetuses(
        self, pregnancy: Pregnancy, dto: PregnancyUpdateDTO, fetuses: list[Fetus]
    ) -> None:
        baseline = await self.find_baseline(pregnancy.id)
        if baseline is None:
            baseline = PregnancyBaseline(pregnancy_id=pregnancy.id, registered_values={}, clinical_values={})
            self.db.add(baseline)
        baseline.previous_births = dto.pregnancy_previous_birth
        baseline.previous_preterm_births = dto.pregnancy_premature_birth
        baseline.previous_miscarriages = dto.pregnancy_miscarriage
        # 주수를 입력했다면 입력값을 우선 저장하고, 비워 뒀다면 마지막 생리 시작일로 자동 계산합니다.
        weeks, days = resolve_gestation(
            dto.pregnancy_gestational_reference, dto.pregnancy_gestational_weeks, dto.pregnancy_gestational_days)
        # 임신 주수(일수)가 실제로 바뀐 경우에만 수정 일시를 기록합니다. 다른 항목이나 임신 상태 변경은 기록하지 않습니다.
        if pregnancy.pregnancy_gestational_weeks != weeks or pregnancy.pregnancy_gestational_days != days:
            pregnancy.pregnancy_weeks_updated_at = datetime.now(KST)
        pregnancy.pregnancy_gestational_weeks = weeks
        pregnancy.pregnancy_gestational_days = days
        pregnancy.pregnancy_gestational_reference = dto.pregnancy_gestational_reference
        pregnancy.pregnancy_due_date = dto.pregnancy_due_date

        existing = {fetus.id: fetus for fetus in fetuses}
        kept_ids = {item.id for item in dto.fetuses if item.id is not None}

        for item in dto.fetuses:
            if item.id is None:
                self.db.add(Fetus(
                    pregnancy_id=pregnancy.id,
                    fetus_name=item.fetus_name,
                    fetus_gender=item.fetus_gender.value,
                ))
                continue

            fetus = existing[item.id]
            fetus.fetus_name = item.fetus_name
            fetus.fetus_gender = item.fetus_gender.value

        for fetus_id, fetus in existing.items():
            if fetus_id not in kept_ids:
                await self.db.delete(fetus)

        try:
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            raise
        await self.db.refresh(pregnancy)

    # 6. 임신 종료 (상태 BIRTH, 종료일, 종료 종류를 한 번에 저장)
    async def end_pregnancy(self, pregnancy: Pregnancy, outcome: str, ended_on: datetime) -> None:
        pregnancy.pregnancy_status = "BIRTH"
        pregnancy.pregnancy_ended_on = ended_on
        pregnancy.pregnancy_end_outcome = outcome
        try:
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            raise
        await self.db.refresh(pregnancy)


# 주입 팩토리 메서드
def get_pregnancy_repository(db: AsyncSession = Depends(get_postgresql_db)):
    return PregnancyRepository(db)
