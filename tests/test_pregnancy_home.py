"""임신 홈 권한·주차·월 경계·API 계약 검사. 실회원 데이터는 쓰지 않습니다."""
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from app.api.pregnancy_api import router
from app.dependency.auth_dependency import get_current_user
from app.schema.user_schema import UserClaimDTO
from app.service.pregnancy_home_service import PregnancyHomeService, get_pregnancy_home_service, month_bounds, KST


def pregnancy(**changes):
    return SimpleNamespace(**(dict(id=11, user_id=7, pregnancy_status="PREBIRTH",
        pregnancy_gestational_reference=datetime(2026, 5, 13, 15, tzinfo=timezone.utc),
        pregnancy_gestational_weeks=None, pregnancy_gestational_days=None,
        pregnancy_created_at=datetime(2026, 6, 1, tzinfo=timezone.utc), pregnancy_weeks_updated_at=None,
        pregnancy_due_date=None, pregnancy_ended_on=None, pregnancy_end_outcome=None) | changes))


class HomeServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.repo = SimpleNamespace(find_readable_pregnancy=AsyncMock(return_value=pregnancy()),
            find_fetuses=AsyncMock(return_value=[SimpleNamespace(id=1, pregnancy_id=11, fetus_name="첫째", fetus_gender="UNKNOWN"),
                                                SimpleNamespace(id=2, pregnancy_id=11, fetus_name="둘째", fetus_gender="FEMALE")]),
            counts=AsyncMock(return_value=dict(symptom_records=2, prenatal_records=3, month_schedules=1)),
            upcoming=AsyncMock(return_value=[]), last_schedule_at=AsyncMock(return_value=None))
        self.service = PregnancyHomeService(self.repo)
        self.now = datetime(2026, 11, 29, 12, tzinfo=KST)

    async def test_owner_is_checked_before_any_records(self):
        self.repo.find_readable_pregnancy.return_value = None
        with self.assertRaises(HTTPException) as error:
            await self.service.get_home(99, 11, now=self.now)
        self.assertEqual(error.exception.status_code, 404)
        self.repo.find_readable_pregnancy.assert_awaited_once_with(11, 99)
        self.repo.find_fetuses.assert_not_awaited()
        self.repo.counts.assert_not_awaited()
        self.repo.upcoming.assert_not_awaited()

    async def test_without_saved_weeks_current_week_uses_korean_lmp_date(self):
        data = await self.service.get_home(7, 11, now=self.now)
        self.assertEqual((data.gestational_weeks, data.gestational_days), (28, 3))
        self.assertEqual(str(data.due_date), "2027-02-18")
        self.assertEqual([f.fetus_name for f in data.fetuses], ["첫째", "둘째"])
        self.assertIsNone(data.counts.photos)
        self.assertEqual(data.counts.prenatal_records, 3)
        self.assertEqual(data.upcoming_schedules, [])
        self.repo.counts.assert_awaited_once_with(11, datetime(2026, 11, 1, tzinfo=KST), datetime(2026, 12, 1, tzinfo=KST))

    async def test_saved_due_date_takes_priority(self):
        self.repo.find_readable_pregnancy.return_value.pregnancy_due_date = datetime(2027, 2, 9, tzinfo=KST)
        data = await self.service.get_home(7, 11, now=self.now)
        self.assertEqual(str(data.due_date), "2027-02-09")

    async def test_ended_pregnancy_stops_aging_and_has_no_upcoming(self):
        self.repo.find_readable_pregnancy.return_value = pregnancy(pregnancy_status="BIRTH",
            pregnancy_ended_on=datetime(2026, 11, 1, tzinfo=KST))
        data = await self.service.get_home(7, 11, now=self.now)
        self.assertEqual((data.gestational_weeks, data.gestational_days), (24, 3))
        self.repo.upcoming.assert_not_awaited()
        self.assertIsNone(data.end_outcome)

    async def test_ended_pregnancy_exposes_end_outcome(self):
        self.repo.find_readable_pregnancy.return_value = pregnancy(pregnancy_status="BIRTH",
            pregnancy_ended_on=datetime(2026, 11, 1, tzinfo=KST), pregnancy_end_outcome="ABORTION")
        data = await self.service.get_home(7, 11, now=self.now)
        self.assertEqual(data.end_outcome, "ABORTION")

    async def test_future_reference_cannot_produce_negative_week(self):
        self.repo.find_readable_pregnancy.return_value.pregnancy_gestational_reference = self.now + timedelta(days=2)
        data = await self.service.get_home(7, 11, now=self.now)
        self.assertEqual((data.gestational_weeks, data.gestational_days), (0, 0))

    async def test_entered_weeks_are_shown_and_grow_from_entry_date(self):
        # 2026-11-19에 20주 2일로 입력 -> 10일 뒤인 2026-11-29에는 21주 5일
        self.repo.find_readable_pregnancy.return_value = pregnancy(pregnancy_gestational_weeks=20, pregnancy_gestational_days=2,
            pregnancy_created_at=datetime(2026, 11, 19, 3, tzinfo=KST))
        data = await self.service.get_home(7, 11, now=self.now)
        self.assertEqual((data.gestational_weeks, data.gestational_days), (21, 5))

    async def test_weeks_updated_at_is_the_entry_date_when_present(self):
        self.repo.find_readable_pregnancy.return_value = pregnancy(pregnancy_gestational_weeks=30, pregnancy_gestational_days=0,
            pregnancy_created_at=datetime(2026, 6, 1, tzinfo=KST), pregnancy_weeks_updated_at=datetime(2026, 11, 29, 9, tzinfo=KST))
        data = await self.service.get_home(7, 11, now=self.now)
        self.assertEqual((data.gestational_weeks, data.gestational_days), (30, 0))

    async def test_entered_weeks_stop_growing_when_pregnancy_ended(self):
        self.repo.find_readable_pregnancy.return_value = pregnancy(pregnancy_status="BIRTH", pregnancy_gestational_weeks=20,
            pregnancy_gestational_days=0, pregnancy_created_at=datetime(2026, 11, 1, tzinfo=KST),
            pregnancy_ended_on=datetime(2026, 11, 8, tzinfo=KST))
        data = await self.service.get_home(7, 11, now=self.now)
        self.assertEqual((data.gestational_weeks, data.gestational_days), (21, 0))

    async def test_entered_weeks_move_due_date_and_schedule_weeks(self):
        # entered 20w2d on 2026-11-19 -> day 0 is 2026-06-30, due date is day 280
        self.repo.find_readable_pregnancy.return_value = pregnancy(pregnancy_gestational_weeks=20, pregnancy_gestational_days=2,
            pregnancy_created_at=datetime(2026, 11, 19, 3, tzinfo=KST))
        self.repo.upcoming.return_value = [dict(id=8, source="reservation", title="checkup",
            scheduled_at=self.now + timedelta(days=7), place=None)]
        data = await self.service.get_home(7, 11, now=self.now)
        self.assertEqual(str(data.due_date), "2027-04-06")
        self.assertEqual(data.upcoming_schedules[0].gestational_weeks, 22)

    async def test_schedule_week_uses_appointment_date(self):
        self.repo.upcoming.return_value = [dict(id=8, source="reservation", title="검진",
            scheduled_at=self.now + timedelta(days=7), place=None)]
        data = await self.service.get_home(7, 11, now=self.now)
        self.assertEqual(data.upcoming_schedules[0].gestational_weeks, 29)

    def test_month_boundaries_use_kst_and_handle_year_rollover(self):
        start, end = month_bounds(datetime(2026, 12, 31, 15, 1, tzinfo=timezone.utc))
        self.assertEqual(start, datetime(2027, 1, 1, tzinfo=KST))
        self.assertEqual(end, datetime(2027, 2, 1, tzinfo=KST))


class HomeApiTests(unittest.TestCase):
    def setUp(self):
        app = FastAPI()
        app.include_router(router, prefix="/pregnancies")
        self.app = app
        self.service = SimpleNamespace(get_home=AsyncMock())
        app.dependency_overrides[get_pregnancy_home_service] = lambda: self.service
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()

    def test_login_is_required(self):
        self.assertEqual(self.client.get("/pregnancies/11/home").status_code, 401)
        self.service.get_home.assert_not_awaited()

    def test_invalid_pregnancy_id_is_rejected(self):
        self.app.dependency_overrides[get_current_user] = lambda: UserClaimDTO(id=7, user_provider="NAVER")
        self.assertEqual(self.client.get("/pregnancies/0/home").status_code, 422)
        self.service.get_home.assert_not_awaited()

    def test_member_id_comes_from_session_not_query(self):
        self.app.dependency_overrides[get_current_user] = lambda: UserClaimDTO(id=7, user_provider="NAVER")
        self.service.get_home.return_value = dict(pregnancy_id=11, pregnancy_status="PREBIRTH", as_of_date="2026-11-29",
            gestational_weeks=28, gestational_days=3, due_date="2027-02-18", fetuses=[],
            counts=dict(symptom_records=0, prenatal_records=0, photos=None, month_schedules=0), upcoming_schedules=[])
        response = self.client.get("/pregnancies/11/home?user_id=99")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.service.get_home.assert_awaited_once_with(7, 11)
        self.assertEqual(response.json()["data"]["pregnancy_id"], 11)
