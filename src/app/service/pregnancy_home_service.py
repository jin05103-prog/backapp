from datetime import datetime, time, timedelta, timezone
from fastapi import Depends, HTTPException
from app.repository.pregnancy_home_repository import PregnancyHomeRepository, get_pregnancy_home_repository
from app.schema.fetus_schema import FetusVO
from app.schema.pregnancy_home_schema import PregnancyHomeResponse
from app.util.gestation_util import effective_reference

KST = timezone(timedelta(hours=9))


def korean_date(value: datetime):
    return value.astimezone(KST).date()


def month_bounds(now: datetime):
    start = datetime.combine(korean_date(now).replace(day=1), time.min, KST)
    end = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
    return start, end


class PregnancyHomeService:
    def __init__(self, repo: PregnancyHomeRepository):
        self.repo = repo

    async def get_home(self, user_id: int, pregnancy_id: int, *, now: datetime | None = None):
        pregnancy = await self.repo.find_readable_pregnancy(pregnancy_id, user_id)
        if pregnancy is None:
            # 없는 임신과 타인 임신을 구별해 노출하지 않습니다.
            raise HTTPException(404, "임신 정보를 찾을 수 없습니다.")
        now = now or datetime.now(KST)
        as_of = korean_date(now)
        # 종료된 임신의 주수가 종료일 이후에도 증가하지 않게 조회 기준일을 고정합니다.
        if pregnancy.pregnancy_status != "PREBIRTH" and pregnancy.pregnancy_ended_on:
            as_of = min(as_of, korean_date(pregnancy.pregnancy_ended_on))
        # 산모가 입력(또는 서버가 자동 계산해 저장)한 주수·일수가 기준입니다. 입력한 날부터 매일 늘어나도록
        # "임신 0일째 날짜(실질 기준일)"를 구해, 현재 주수·출산 예정일·일정의 주차를 모두 이 날짜로 계산합니다.
        reference = effective_reference(pregnancy)
        elapsed_days = max(0, (as_of - reference).days)
        start, end = month_bounds(now)
        fetuses = await self.repo.find_fetuses(pregnancy_id)
        counts = await self.repo.counts(pregnancy_id, start, end)
        upcoming = await self.repo.upcoming(pregnancy_id, now) if pregnancy.pregnancy_status == "PREBIRTH" else []
        ended = pregnancy.pregnancy_status != "PREBIRTH"
        last_schedule = await self.repo.last_schedule_at(pregnancy_id) if ended else None
        return PregnancyHomeResponse(
            pregnancy_id=pregnancy.id, pregnancy_status=pregnancy.pregnancy_status,
            as_of_date=as_of, gestational_weeks=elapsed_days // 7, gestational_days=elapsed_days % 7,
            due_date=korean_date(pregnancy.pregnancy_due_date) if pregnancy.pregnancy_due_date else reference + timedelta(days=280),
            ended_on=korean_date(pregnancy.pregnancy_ended_on) if ended and pregnancy.pregnancy_ended_on else None,
            end_outcome=pregnancy.pregnancy_end_outcome if ended else None,
            last_schedule_date=korean_date(last_schedule) if last_schedule else None,
            fetuses=[FetusVO.model_validate(f, from_attributes=True) for f in fetuses],
            counts=counts,
            upcoming_schedules=[dict(row, gestational_weeks=max(0, (korean_date(row["scheduled_at"]) - reference).days // 7)) for row in upcoming],
        )


def get_pregnancy_home_service(repo: PregnancyHomeRepository = Depends(get_pregnancy_home_repository)):
    return PregnancyHomeService(repo)
