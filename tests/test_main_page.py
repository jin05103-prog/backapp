"""메인 페이지(GET /main) 서비스·API 계약 검사. 실회원 데이터는 쓰지 않습니다."""
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.community_api import get_optional_user_id
from app.api.main_api import router
from app.schema.main_schema import MainPageDTO
from app.service.auth_service import get_auth_service
from app.service.main_service import MainService, get_main_service
from app.service.pregnancy_home_service import KST

NOW = datetime(2026, 12, 3, 12, tzinfo=KST)


def pregnancy():
    return SimpleNamespace(id=11, pregnancy_gestational_reference=datetime(2026, 5, 13, 15, tzinfo=timezone.utc),
        pregnancy_gestational_weeks=None, pregnancy_gestational_days=None,
        pregnancy_created_at=datetime(2026, 6, 1, tzinfo=timezone.utc), pregnancy_weeks_updated_at=None,
        pregnancy_due_date=None, pregnancy_end_outcome=None)


def schedule(schedule_id, day):
    return dict(id=schedule_id, source="calendar", title="검진", scheduled_at=datetime(2026, 12, day, 10, tzinfo=KST), place=None)


class MainServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.repo = SimpleNamespace(find_current_pregnancy=AsyncMock(return_value=pregnancy()),
            find_linked_pregnancy=AsyncMock(return_value=None),
            has_guardian_link=AsyncMock(return_value=False),
            find_latest_ended_pregnancy=AsyncMock(return_value=None),
            count_schedules=AsyncMock(return_value=4),
            find_schedules=AsyncMock(return_value=[schedule(2, 20), schedule(1, 1)]))
        post = SimpleNamespace(id=5, category="health", title="제목", author_name="닉네임", thumbnail_url=None)
        self.community = SimpleNamespace(list_posts=AsyncMock(return_value=SimpleNamespace(items=[post])))
        self.service = MainService(self.repo, self.community)

    # 비로그인은 개인 정보를 조회하지 않고 인기글만 받는다.
    async def test_guest_gets_only_popular_posts(self):
        data = await self.service.get_main_page(None, now=NOW)
        self.assertFalse(data.is_logged_in)
        self.assertIsNone(data.journey)
        self.assertIsNone(data.month_schedule)
        self.assertEqual([p.id for p in data.popular_posts], [5])
        self.repo.find_current_pregnancy.assert_not_awaited()
        self.community.list_posts.assert_awaited_once_with(None, "popular", "", 1, 3)

    async def test_member_without_pregnancy(self):
        self.repo.find_current_pregnancy.return_value = None
        data = await self.service.get_main_page(7, now=NOW)
        self.assertTrue(data.is_logged_in)
        self.assertIsNone(data.journey)
        self.repo.count_schedules.assert_not_awaited()

    # 보호자는 연결된 산모의 임신을 산모와 같은 계산 결과로 받는다.
    async def test_guardian_sees_linked_mother(self):
        mother = await self.service.get_main_page(1, now=NOW)
        linked = pregnancy()
        linked.pregnancy_status = "PREBIRTH"
        self.repo.find_current_pregnancy.return_value = None
        self.repo.find_linked_pregnancy.return_value = linked
        data = await self.service.get_main_page(7, now=NOW)
        self.assertTrue(data.is_guardian)
        self.assertEqual(data.journey, mother.journey)

    # 승인 대기 중이거나 산모의 임신이 종료된 보호자는 임신정보 없이 보호자로 표시한다.
    async def test_guardian_without_readable_pregnancy(self):
        self.repo.find_current_pregnancy.return_value = None
        self.repo.has_guardian_link.return_value = True
        data = await self.service.get_main_page(7, now=NOW)
        self.assertTrue(data.is_guardian)
        self.assertIsNone(data.journey)
        ended = pregnancy()
        ended.pregnancy_status = "POSTBIRTH"
        self.repo.find_linked_pregnancy.return_value = ended
        data = await self.service.get_main_page(7, now=NOW)
        self.assertTrue(data.is_guardian)
        self.assertIsNone(data.journey)

    # 종료 종류별: 만삭·조산은 출산일 기준 주수를 보내고, 유산은 보호자 표시도 하지 않는다.
    async def test_ended_pregnancy_by_outcome(self):
        ended = pregnancy()
        ended.pregnancy_status = "BIRTH"
        ended.pregnancy_ended_on = datetime(2026, 11, 26, tzinfo=KST)
        cases = [("FULLTERM", True), ("PREMATUREBIRTH", True), ("ABORTION", False), (None, True)]
        self.repo.find_current_pregnancy.return_value = None
        for is_guardian in (False, True):
            self.repo.find_latest_ended_pregnancy.return_value = None if is_guardian else ended
            self.repo.find_linked_pregnancy.return_value = ended if is_guardian else None
            for outcome, born in cases:
                with self.subTest(guardian=is_guardian, outcome=outcome):
                    ended.pregnancy_end_outcome = outcome
                    data = await self.service.get_main_page(7, now=NOW)
                    self.assertIsNone(data.journey)
                    self.assertEqual(data.birth_journey is not None, born)
                    self.assertEqual(data.is_guardian, is_guardian and outcome != "ABORTION")
                    if born:
                        self.assertEqual((data.birth_journey.gestational_weeks, data.birth_journey.gestational_days), (28, 0))
        # 종료일이 없는 BIRTH 데이터도 포옹 화면 대상이며, 주수는 오늘 기준입니다.
        ended.pregnancy_ended_on = None
        ended.pregnancy_end_outcome = None
        data = await self.service.get_main_page(7, now=NOW)
        self.assertEqual(data.birth_journey.gestational_weeks, 29)

    # 주수·예정일 계산, 이번 달 경계, 일정의 날짜순 정렬
    async def test_member_with_pregnancy(self):
        data = await self.service.get_main_page(7, now=NOW)
        self.assertEqual((data.journey.gestational_weeks, data.journey.gestational_days), (29, 0))
        self.assertEqual(str(data.journey.due_date), "2027-02-18")
        self.assertEqual(data.month_schedule.total_count, 4)
        self.assertEqual([s.id for s in data.month_schedule.items], [1, 2])
        self.repo.count_schedules.assert_awaited_once_with(11, datetime(2026, 12, 1, tzinfo=KST), datetime(2027, 1, 1, tzinfo=KST))


class MainApiTests(unittest.TestCase):
    # 로그아웃 처리(블랙리스트)된 토큰은 비로그인으로 조회하고, 응답은 캐시하지 않는다.
    def test_blacklisted_token_is_treated_as_guest(self):
        service = SimpleNamespace(get_main_page=AsyncMock(return_value=MainPageDTO(is_logged_in=False)))
        app = FastAPI()
        app.include_router(router, prefix="/main")
        app.dependency_overrides[get_optional_user_id] = lambda: 7
        app.dependency_overrides[get_main_service] = lambda: service
        app.dependency_overrides[get_auth_service] = lambda: SimpleNamespace(is_blacklisted_token=AsyncMock(return_value=True))
        response = TestClient(app).get("/main")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        service.get_main_page.assert_awaited_once_with(None)


if __name__ == "__main__":
    unittest.main()
