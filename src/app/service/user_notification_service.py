"""웹과 앱이 공유하는 알림을 저장하고 Expo 푸시를 전송합니다."""

import logging
import os

import httpx
from fastapi import BackgroundTasks
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.postgresql import AsyncSessionLocal
from app.model.user_notification_model import UserNotification
from app.model.user_push_device_model import UserPushDevice

logger = logging.getLogger(__name__)


def add_user_notification(
    db: AsyncSession, user_id: int, kind: str, title: str, body: str, link: str,
) -> UserNotification:
    # 이벤트를 만든 호출자와 트랜잭션을 공유합니다. 저장에 성공한 다음 푸시 작업을 예약합니다.
    notice = UserNotification(
        user_id=user_id, notification_type=kind, title=title, body=body, link=link,
    )
    db.add(notice)
    return notice


def queue_notification_push(background: BackgroundTasks | None, notice: UserNotification) -> None:
    # 알림 ID가 확정된 뒤 예약합니다. 푸시에는 제목과 알림 ID만 보냅니다.
    if background is not None:
        background.add_task(deliver_notification_push, notice.user_id, notice.id, notice.title)


async def deliver_notification_push(user_id: int, notification_id: int, title: str) -> None:
    try:
        await send_user_push(user_id, title, {"notificationId": notification_id})
    except Exception:
        # 에러 응답에 기기 토큰이 포함될 수 있어 예외 본문은 기록하지 않습니다.
        logger.warning("회원 푸시 전송에 실패했습니다.")


async def send_user_push(user_id: int, body: str, data: dict) -> None:
    async with AsyncSessionLocal() as db:
        tokens = list(await db.scalars(select(UserPushDevice.expo_token).where(UserPushDevice.user_id == user_id)))
    if not tokens:
        return
    access_token = os.getenv("EXPO_PUSH_ACCESS_TOKEN")
    headers = {"Authorization": f"Bearer {access_token}"} if access_token else {}
    async with httpx.AsyncClient(timeout=8) as client:
        for start in range(0, len(tokens), 100):
            batch = tokens[start:start + 100]
            # 이미 설치한 앱에 등록된 Android 채널을 재사용합니다.
            messages = [{"to": token, "title": "NESTEP", "body": body,
                         "sound": "default", "channelId": "appointments",
                         "data": data} for token in batch]
            response = await client.post("https://exp.host/--/api/v2/push/send", json=messages, headers=headers)
            response.raise_for_status()
            tickets = response.json().get("data", [])
            if len(tickets) != len(batch):
                logger.warning("Expo 푸시 접수 결과의 개수가 일치하지 않습니다.")
                continue
            invalid = [token for token, ticket in zip(batch, tickets)
                       if ticket.get("details", {}).get("error") == "DeviceNotRegistered"]
            if invalid:
                async with AsyncSessionLocal() as db:
                    await db.execute(delete(UserPushDevice).where(
                        UserPushDevice.user_id == user_id, UserPushDevice.expo_token.in_(invalid),
                    ))
                    await db.commit()
            if any(ticket.get("status") == "error" for ticket in tickets):
                logger.warning("일부 회원 푸시 요청을 Expo가 접수하지 못했습니다.")
