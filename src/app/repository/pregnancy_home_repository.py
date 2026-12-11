from datetime import datetime
from fastapi import Depends
from sqlalchemy import func, literal, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession
from app.infrastructure.postgresql import get_postgresql_db
from app.model.pregnancy_model import Pregnancy
from app.repository.pregnancy_access import find_readable_pregnancy
from app.model.fetus_model import Fetus
from app.model.pregnancy_record_model import PregnancyRecord
from app.model.prenatal_record_model import PrenatalRecord
from app.model.calender_model import Calender, CalenderSchedule
from app.model.reservation_model import Reservation


def schedule_query(pregnancy_id: int):
    # 산모 캘린더와 의료진 예약은 별개 일정입니다. 취소된 예약은 표시하지 않습니다.
    return union_all(
        select(
            CalenderSchedule.id.label("id"), literal("calendar").label("source"),
            CalenderSchedule.calender_schedule_title.label("title"),
            CalenderSchedule.calender_schedule_time.label("scheduled_at"),
            CalenderSchedule.calender_place.label("place"),
        ).join(Calender, CalenderSchedule.calender_id == Calender.id).where(Calender.pregnancy_id == pregnancy_id),
        select(
            Reservation.id.label("id"), literal("reservation").label("source"),
            Reservation.reservations_about.label("title"), Reservation.reservations_date.label("scheduled_at"),
            Reservation.maternal_place.label("place"),
        ).where(Reservation.pregnancy_id == pregnancy_id, Reservation.reservation_status == "SCHEDULED"),
    ).subquery()


class PregnancyHomeRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def find_readable_pregnancy(self, pregnancy_id: int, user_id: int):
        return await find_readable_pregnancy(self.db, pregnancy_id, user_id)

    async def find_fetuses(self, pregnancy_id: int):
        result = await self.db.scalars(select(Fetus).where(Fetus.pregnancy_id == pregnancy_id).order_by(Fetus.id))
        return list(result)

    async def counts(self, pregnancy_id: int, month_start: datetime, month_end: datetime):
        schedules = schedule_query(pregnancy_id)
        result = await self.db.execute(select(
            select(func.count()).select_from(PregnancyRecord).where(
                PregnancyRecord.pregnancy_id == pregnancy_id).scalar_subquery().label("symptom_records"),
            select(func.count()).select_from(PrenatalRecord).where(
                PrenatalRecord.pregnancy_id == pregnancy_id).scalar_subquery().label("prenatal_records"),
            select(func.count()).select_from(schedules).where(
                schedules.c.scheduled_at >= month_start, schedules.c.scheduled_at < month_end,
            ).scalar_subquery().label("month_schedules"),
        ))
        return dict(result.mappings().one())

    async def last_schedule_at(self, pregnancy_id: int):
        schedules = schedule_query(pregnancy_id)
        return await self.db.scalar(select(func.max(schedules.c.scheduled_at)))

    async def upcoming(self, pregnancy_id: int, now: datetime):
        schedules = schedule_query(pregnancy_id)
        result = await self.db.execute(select(schedules).where(schedules.c.scheduled_at >= now)
            .order_by(schedules.c.scheduled_at, schedules.c.source, schedules.c.id).limit(3))
        return [dict(row) for row in result.mappings()]


def get_pregnancy_home_repository(db: AsyncSession = Depends(get_postgresql_db)):
    return PregnancyHomeRepository(db)
