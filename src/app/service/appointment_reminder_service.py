"""현재 예약 상태를 기준으로 모바일 리마인더의 발송 시각을 계산합니다."""

import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from datetime import datetime, time, timedelta, timezone

from sqlalchemy import and_, or_, select
from sqlalchemy.dialects.postgresql import insert

from app.infrastructure.postgresql import AsyncSessionLocal
from app.model.appointment_reminder_model import AppointmentReminder
from app.model.pregnancy_model import Pregnancy
from app.model.reservation_model import Reservation
from app.model.user_model import User
from app.model.user_push_device_model import UserPushDevice
from app.service.user_notification_service import send_user_push
from app.service.doctor_patient_service import KST

logger = logging.getLogger(__name__)
DELIVERY_WINDOW = timedelta(minutes=5)
ONE_HOUR = timedelta(hours=1)
REMINDER_BODY = {
    "SAME_DAY": "오늘 검진 방문 일정이 있어요.",
    "ONE_HOUR": "검진 방문 일정까지 1시간 남았어요.",
}


def due_reminders(now, scheduled_at, created_at):
    visit = scheduled_at.astimezone(KST)
    day_start = datetime.combine(visit.date(), time.min, KST)
    # 오전 방문은 당일 알림이 1시간 전 알림보다 앞서도록 시각을 당깁니다.
    morning = min(day_start + timedelta(hours=9), max(day_start, visit - 2 * ONE_HOUR))
    for kind, due_at, key in (
        ("SAME_DAY", morning, day_start),
        ("ONE_HOUR", visit - ONE_HOUR, scheduled_at),
    ):
        if created_at <= due_at <= now < due_at + DELIVERY_WINDOW and now < visit:
            yield kind, key


def eligible_visits():
    return (
        select(Reservation, Pregnancy.user_id).join(Pregnancy, Reservation.pregnancy_id == Pregnancy.id)
        .join(User, Pregnancy.user_id == User.id)
        .where(Reservation.reservation_status == "SCHEDULED", Reservation.created_by_mother.is_(False),
               Reservation.doctor_id.is_not(None), Pregnancy.pregnancy_status == "PREBIRTH",
               Pregnancy.pregnancy_ended_on.is_(None), User.user_status.is_(True), User.user_deleted_at.is_(None))
    )


async def claim_reminder(reservation_id, scheduled_at, kind, key):
    # 잠근 예약의 시각과 상태를 다시 확인하고 유일한 발송 키로 여러 워커의 중복 발송을 막습니다.
    async with AsyncSessionLocal() as db:
        row = (await db.execute(eligible_visits().where(
            Reservation.id == reservation_id, Reservation.reservations_date == scheduled_at,
        ).with_for_update(of=Reservation))).one_or_none()
        if row is None:
            return None
        visit, user_id = row
        if (kind, key) not in due_reminders(datetime.now(timezone.utc), visit.reservations_date, visit.reservation_created_at):
            return None
        claim = insert(AppointmentReminder).values(
            reservation_id=reservation_id, kind=kind, delivery_key=key,
        ).on_conflict_do_nothing().returning(AppointmentReminder.reservation_id)
        claimed = await db.scalar(claim)
        await db.commit()
        return user_id if claimed is not None else None


async def send_due_reminders(now):
    day = now.astimezone(KST).date()
    day_start = datetime.combine(day, time.min, KST)
    appointment_time = Reservation.reservations_date
    windows = [and_(appointment_time > now + ONE_HOUR - DELIVERY_WINDOW, appointment_time <= now + ONE_HOUR)]
    if now < day_start + timedelta(hours=9) + DELIVERY_WINDOW:
        windows.append(appointment_time < day_start + timedelta(days=1))
    async with AsyncSessionLocal() as db:
        candidates = (await db.execute(eligible_visits().where(
            appointment_time > now, or_(*windows),
            select(UserPushDevice.expo_token).where(UserPushDevice.user_id == Pregnancy.user_id).exists(),
        ))).all()
        visits = [(visit.id, visit.reservations_date, visit.reservation_created_at) for visit, _ in candidates]

    for reservation_id, scheduled_at, created_at in visits:
        for kind, key in due_reminders(now, scheduled_at, created_at):
            user_id = await claim_reminder(reservation_id, scheduled_at, kind, key)
            if user_id is None:
                continue
            try:
                await send_user_push(user_id, REMINDER_BODY[kind], {
                    "reminderKind": kind, "reservationId": reservation_id,
                })
            except Exception:
                # 타임아웃 때 FCM이 이미 접수했을 수 있으므로 다시 발송하지 않습니다.
                logger.warning("검진 일정 리마인더 전송에 실패했습니다.")


async def reminder_loop():
    while True:
        try:
            await send_due_reminders(datetime.now(timezone.utc))
        except Exception:
            logger.exception("검진 일정 리마인더를 조회하지 못했습니다.")
        await asyncio.sleep(30)


@asynccontextmanager
async def run_appointment_reminders():
    task = asyncio.create_task(reminder_loop())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
