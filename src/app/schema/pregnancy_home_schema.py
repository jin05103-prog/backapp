from datetime import date, datetime
from pydantic import BaseModel
from app.schema.fetus_schema import FetusVO


class PregnancyHomeCounts(BaseModel):
    symptom_records: int
    prenatal_records: int
    photos: int | None = None  # 임신 사진/앨범 테이블이 확정되기 전에는 집계하지 않습니다.
    month_schedules: int


class PregnancyHomeSchedule(BaseModel):
    id: int
    source: str
    title: str
    scheduled_at: datetime
    place: str | None = None
    gestational_weeks: int


class PregnancyHomeResponse(BaseModel):
    pregnancy_id: int
    pregnancy_status: str
    as_of_date: date
    gestational_weeks: int
    gestational_days: int
    due_date: date
    ended_on: date | None = None  # 종료된 임신의 종료일
    end_outcome: str | None = None  # 종료된 임신의 종료 종류 (PREMATUREBIRTH, ABORTION, FULLTERM)
    last_schedule_date: date | None = None  # 종료된 임신에서 마지막 일정이 있던 날짜 (캘린더 첫 화면용)
    fetuses: list[FetusVO]
    counts: PregnancyHomeCounts
    upcoming_schedules: list[PregnancyHomeSchedule]
