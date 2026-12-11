"""보호자 열람 권한 검사: 승인된 보호자는 조회만, 쓰기는 산모 본인만. 실회원 데이터는 쓰지 않습니다."""
import unittest
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException
from sqlalchemy import create_engine, select, text

from app.model.pregnancy_model import Pregnancy
from app.repository.pregnancy_access import readable_by
from app.schema.calender_schema import CalenderScheduleUpdateDTO
from app.schema.pregnancy_symptom_schema import SymptomTodaySaveDTO
from app.service.calender_service import CalenderService, KST
from app.service.pregnancy_home_service import PregnancyHomeService
from app.service.symptom_service import SymptomService

MOTHER, GUARDIAN = 1, 2


class ReadableConditionTests(unittest.TestCase):
    """권한 조건을 메모리 DB에서 실제로 실행합니다. 조건에 쓰는 열만 만듭니다."""

    def setUp(self):
        self.engine = create_engine("sqlite://")
        self.addCleanup(self.engine.dispose)
        self.db = self.engine.connect()
        self.addCleanup(self.db.close)
        for statement in (
            "CREATE TABLE users (id INTEGER, user_status BOOLEAN, user_deleted_at TIMESTAMP)",
            "CREATE TABLE pregnancies (id INTEGER, user_id INTEGER)",
            "CREATE TABLE relationship (id INTEGER, pregnancy_id INTEGER, user_id INTEGER,"
            " relationship_status BOOLEAN, relationship_revoked_at TIMESTAMP)",
            "INSERT INTO users VALUES (1, 1, NULL), (2, 1, NULL), (3, 1, NULL)",
            "INSERT INTO pregnancies VALUES (11, 1), (12, 1)",
            "INSERT INTO relationship VALUES (1, 11, 2, 1, NULL)",
        ):
            self.db.execute(text(statement))

    def can_read(self, user_id, pregnancy_id=11):
        query = select(Pregnancy.id).where(Pregnancy.id == pregnancy_id, readable_by(user_id))
        return self.db.execute(query).first() is not None

    def test_mother_and_approved_guardian_can_read(self):
        self.assertTrue(self.can_read(MOTHER))
        self.assertTrue(self.can_read(GUARDIAN))

    def test_link_covers_only_that_pregnancy_and_user(self):
        self.assertFalse(self.can_read(GUARDIAN, 12))
        self.assertFalse(self.can_read(3))

    def test_pending_or_revoked_link_cannot_read(self):
        self.db.execute(text("UPDATE relationship SET relationship_status = 0"))
        self.assertFalse(self.can_read(GUARDIAN))
        self.db.execute(text("UPDATE relationship SET relationship_status = 1, relationship_revoked_at = '2026-12-01'"))
        self.assertFalse(self.can_read(GUARDIAN))

    def test_inactive_member_on_either_side_blocks_guardian(self):
        for user_id in (MOTHER, GUARDIAN):
            for change in ("user_status = 0", "user_deleted_at = '2026-12-01'"):
                self.db.execute(text(f"UPDATE users SET {change} WHERE id = {user_id}"))
                self.assertFalse(self.can_read(GUARDIAN), (user_id, change))
                self.db.execute(text("UPDATE users SET user_status = 1, user_deleted_at = NULL"))


def pregnancy():
    return SimpleNamespace(id=11, user_id=MOTHER, pregnancy_status="PREBIRTH", pregnancy_ended_on=None,
        pregnancy_gestational_reference=datetime(2026, 6, 1, tzinfo=KST), pregnancy_gestational_weeks=None,
        pregnancy_gestational_days=None, pregnancy_created_at=datetime(2026, 6, 1, tzinfo=KST),
        pregnancy_weeks_updated_at=None, pregnancy_due_date=None)


def guardian_repo(**methods):
    # 보호자: 조회용 검색에는 걸리고, 본인 소유 검색에는 걸리지 않습니다.
    return SimpleNamespace(find_readable_pregnancy=AsyncMock(return_value=pregnancy()),
                           find_owned_pregnancy=AsyncMock(return_value=None), **methods)


class GuardianServiceTests(unittest.IsolatedAsyncioTestCase):
    async def assert_not_found(self, call):
        with self.assertRaises(HTTPException) as error:
            await call
        self.assertEqual(error.exception.status_code, 404)

    async def test_guardian_reads_symptoms_as_read_only_and_cannot_write(self):
        repo = guardian_repo(find_record_between=AsyncMock(return_value=None),
            find_recent_records_before=AsyncMock(return_value=[]), find_symptom_types=AsyncMock(return_value={}),
            add_record=AsyncMock(), delete_record=AsyncMock(), save=AsyncMock())
        service = SymptomService(repo)
        self.assertFalse((await service.get_today(GUARDIAN, 11)).writable)
        dto = SymptomTodaySaveDTO(condition="GOOD", symptoms=[], intensities={})
        await self.assert_not_found(service.save_today(GUARDIAN, 11, dto))
        await self.assert_not_found(service.delete_record(GUARDIAN, 11, 3))
        repo.add_record.assert_not_awaited()
        repo.delete_record.assert_not_awaited()
        repo.save.assert_not_awaited()

    async def test_guardian_reads_calendar_and_cannot_change_it(self):
        empty = AsyncMock(return_value=[])
        repo = guardian_repo(find_schedules_between=empty, find_visits_between=empty,
            find_prenatal_records_between=empty, find_symptom_records_between=empty,
            delete_schedule=AsyncMock(), lock_visit=AsyncMock(), save=AsyncMock())
        service = CalenderService(repo)
        self.assertEqual((await service.get_day(GUARDIAN, 11, date(2026, 12, 7))).schedules, [])
        self.assertEqual((await service.get_month(GUARDIAN, 11, 2026, 12)).schedules, [])
        await self.assert_not_found(service.update(GUARDIAN, 11, 5, CalenderScheduleUpdateDTO()))
        await self.assert_not_found(service.delete(GUARDIAN, 11, 5))
        await self.assert_not_found(service.cancel_visit(GUARDIAN, 11, 5, 1))
        repo.delete_schedule.assert_not_awaited()
        repo.lock_visit.assert_not_awaited()
        repo.save.assert_not_awaited()



if __name__ == "__main__":
    unittest.main()
