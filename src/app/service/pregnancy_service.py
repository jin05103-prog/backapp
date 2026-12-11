from datetime import datetime, time

from fastapi import Depends, HTTPException

from app.repository.pregnancy_repository import PregnancyRepository, get_pregnancy_repository
from app.schema.pregnancy_schema import PregnancyCreateDTO, PregnancyEndDTO, PregnancyUpdateDTO, PregnancyVO
from app.schema.fetus_schema import FetusVO
from app.enum.pregnancy_enum import PregnancyEndOutcome
from app.util.gestation_util import KST, effective_reference, exceeds_max_gestation

LMP_WEEKS_EXCEEDED_MESSAGE = "마지막 생리 시작일 기준 임신 주수가 43주 이상이면 등록·수정할 수 없습니다."
FULLTERM_WEEKS = 37  # 만삭은 임신 37주 0일부터입니다.


class PregnancyService:

    def __init__(self, repo: PregnancyRepository):
        self.repo = repo

    async def pregnancy_vo(self, pregnancy) -> PregnancyVO:
        data = PregnancyVO.model_validate(pregnancy, from_attributes=True)
        baseline = await self.repo.find_baseline(pregnancy.id)
        if baseline is None:
            return data
        return data.model_copy(update={
            "pregnancy_previous_birth": baseline.previous_births,
            "pregnancy_premature_birth": baseline.previous_preterm_births,
            "pregnancy_miscarriage": baseline.previous_miscarriages,
        })

    # 로그인한 사용자의 현재 임신 중(PREBIRTH) 정보 조회 (없으면 None)
    async def get_current_pregnancy(self, user_id: int) -> PregnancyVO | None:
        pregnancy = await self.repo.find_prebirth_by_user_id(user_id)
        if pregnancy is None:
            return None
        return await self.pregnancy_vo(pregnancy)

    # 임신 정보 + 태아 정보 등록
    async def create_pregnancy(self, user_id: int, dto: PregnancyCreateDTO) -> dict:
        # 임신 중(PREBIRTH)인 정보가 이미 있으면 등록 불가 (수정만 가능)
        if await self.repo.exists_prebirth_by_user_id(user_id):
            raise HTTPException(status_code=409, detail="이미 등록된 임신 정보가 있습니다. 정보를 수정해 주세요.")

        # 마지막 생리 시작일로 계산한 주수가 43주 이상이면 등록할 수 없습니다.
        if exceeds_max_gestation(dto.pregnancy_gestational_reference):
            raise HTTPException(status_code=400, detail=LMP_WEEKS_EXCEEDED_MESSAGE)

        pregnancy = await self.repo.create_pregnancy_with_fetuses(user_id, dto)
        fetuses = await self.repo.find_fetuses_by_pregnancy_id(pregnancy.id)
        return {
            "pregnancy": await self.pregnancy_vo(pregnancy),
            "fetuses": [FetusVO.model_validate(f, from_attributes=True) for f in fetuses],
        }

    # 임신 정보 + 태아 정보 수정
    async def update_pregnancy(self, user_id: int, pregnancy_id: int, dto: PregnancyUpdateDTO) -> dict:
        # 본인 소유의 임신 정보만 수정할 수 있습니다.
        pregnancy = await self.repo.find_pregnancy_by_id_and_user_id(pregnancy_id, user_id)
        if pregnancy is None:
            raise HTTPException(status_code=404, detail="임신 정보를 찾을 수 없습니다.")

        # 이미 출산/종료된 임신은 수정할 수 없습니다.
        if pregnancy.pregnancy_status != "PREBIRTH" or pregnancy.pregnancy_ended_on is not None:
            raise HTTPException(status_code=409, detail="종료된 임신 정보는 수정할 수 없습니다.")

        # 기준일을 바꾸는 수정에서만 43주 이상을 막습니다. 기준일이 그대로인 수정은 막지 않습니다.
        reference_changed = (
            dto.pregnancy_gestational_reference.astimezone(KST).date()
            != pregnancy.pregnancy_gestational_reference.astimezone(KST).date()
        )
        if reference_changed and exceeds_max_gestation(dto.pregnancy_gestational_reference):
            raise HTTPException(status_code=400, detail=LMP_WEEKS_EXCEEDED_MESSAGE)

        fetuses = await self.repo.find_fetuses_by_pregnancy_id(pregnancy_id)
        existing_ids = {fetus.id for fetus in fetuses}
        requested_ids = [item.id for item in dto.fetuses if item.id is not None]

        # 이 임신에 속한 태아 id만 허용하고, 같은 id의 중복 전송도 막습니다.
        if len(requested_ids) != len(set(requested_ids)) or not set(requested_ids) <= existing_ids:
            raise HTTPException(status_code=400, detail="잘못된 태아 정보입니다.")

        # 검사 기록이 연결된 태아는 삭제할 수 없습니다.
        removed_ids = list(existing_ids - set(requested_ids))
        if await self.repo.find_fetus_ids_with_records(removed_ids):
            raise HTTPException(status_code=409, detail="기록이 있는 태아는 삭제할 수 없습니다.")

        await self.repo.update_pregnancy_with_fetuses(pregnancy, dto, fetuses)
        fetuses = await self.repo.find_fetuses_by_pregnancy_id(pregnancy.id)
        return {
            "pregnancy": await self.pregnancy_vo(pregnancy),
            "fetuses": [FetusVO.model_validate(f, from_attributes=True) for f in fetuses],
        }

    # 임신 종료 (산모가 종료 종류와 종료일을 입력하면 바로 종료됩니다)
    async def end_pregnancy(self, user_id: int, pregnancy_id: int, dto: PregnancyEndDTO) -> dict:
        # 본인 소유의 임신 정보만 종료할 수 있습니다.
        pregnancy = await self.repo.find_pregnancy_by_id_and_user_id(pregnancy_id, user_id)
        if pregnancy is None:
            raise HTTPException(status_code=404, detail="임신 정보를 찾을 수 없습니다.")

        if pregnancy.pregnancy_status != "PREBIRTH" or pregnancy.pregnancy_ended_on is not None:
            raise HTTPException(status_code=409, detail="이미 종료된 임신입니다.")

        # 종료일은 임신 시작일보다 앞서거나 오늘보다 뒤일 수 없습니다.
        if dto.ended_on > datetime.now(KST).date():
            raise HTTPException(status_code=400, detail="종료일은 오늘 이후로 입력할 수 없습니다.")
        started_on = effective_reference(pregnancy)
        if dto.ended_on < started_on:
            raise HTTPException(status_code=400, detail="종료일은 임신 시작일보다 앞설 수 없습니다.")
        # 만삭은 종료일 기준 37주부터만 선택할 수 있습니다.
        if dto.outcome == PregnancyEndOutcome.FULLTERM and (dto.ended_on - started_on).days < FULLTERM_WEEKS * 7:
            raise HTTPException(status_code=400, detail="임신 37주 이전에는 만삭을 선택할 수 없습니다.")

        await self.repo.end_pregnancy(pregnancy, dto.outcome.value, datetime.combine(dto.ended_on, time.min, tzinfo=KST))
        fetuses = await self.repo.find_fetuses_by_pregnancy_id(pregnancy.id)
        return {
            "pregnancy": await self.pregnancy_vo(pregnancy),
            "fetuses": [FetusVO.model_validate(f, from_attributes=True) for f in fetuses],
        }


# 레포지토리 주입 팩토리 함수
def get_pregnancy_service(repo: PregnancyRepository = Depends(get_pregnancy_repository)):
    return PregnancyService(repo)
