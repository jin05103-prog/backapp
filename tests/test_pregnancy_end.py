import unittest
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException
from pydantic import ValidationError

from app.schema.pregnancy_schema import PregnancyEndDTO
from app.service.pregnancy_service import PregnancyService

KST = timezone(timedelta(hours=9))


def pregnancy(**changes):
    return SimpleNamespace(**(dict(id=11, user_id=7, pregnancy_status="PREBIRTH", pregnancy_ended_on=None,
        pregnancy_gestational_reference=datetime(2026, 1, 1, tzinfo=KST), pregnancy_gestational_weeks=None,
        pregnancy_gestational_days=None, pregnancy_created_at=datetime(2026, 2, 1, tzinfo=KST),
        pregnancy_weeks_updated_at=None, pregnancy_end_outcome=None) | changes))


class PregnancyEndTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.repo = SimpleNamespace(
            find_pregnancy_by_id_and_user_id=AsyncMock(return_value=pregnancy()),
            end_pregnancy=AsyncMock(), find_fetuses_by_pregnancy_id=AsyncMock(return_value=[]),
            find_baseline=AsyncMock(return_value=None))
        self.service = PregnancyService(self.repo)

    def dto(self, outcome="FULLTERM", ended_on=None):
        return PregnancyEndDTO(outcome=outcome, ended_on=ended_on or date(2026, 11, 1))

    async def test_mother_ends_pregnancy_immediately_with_outcome(self):
        for outcome in ("PREMATUREBIRTH", "ABORTION", "FULLTERM"):
            self.repo.end_pregnancy.reset_mock()
            await self.service.end_pregnancy(7, 11, self.dto(outcome))
            _, saved_outcome, ended_on = self.repo.end_pregnancy.await_args.args
            self.assertEqual(saved_outcome, outcome)
            self.assertEqual(ended_on, datetime(2026, 11, 1, tzinfo=KST))

    async def test_unknown_outcome_is_rejected(self):
        with self.assertRaises(ValidationError):
            PregnancyEndDTO(outcome="UNKNOWN", ended_on=date(2026, 11, 1))

    async def test_missing_pregnancy_is_not_found(self):
        self.repo.find_pregnancy_by_id_and_user_id.return_value = None
        with self.assertRaises(HTTPException) as caught:
            await self.service.end_pregnancy(7, 11, self.dto())
        self.assertEqual(caught.exception.status_code, 404)

    async def test_already_ended_pregnancy_cannot_end_again(self):
        self.repo.find_pregnancy_by_id_and_user_id.return_value = pregnancy(
            pregnancy_status="BIRTH", pregnancy_ended_on=datetime(2026, 11, 1, tzinfo=KST))
        with self.assertRaises(HTTPException) as caught:
            await self.service.end_pregnancy(7, 11, self.dto())
        self.assertEqual(caught.exception.status_code, 409)
        self.repo.end_pregnancy.assert_not_awaited()

    async def test_fullterm_is_allowed_only_from_37_weeks(self):
        # 기준일 2026-01-01 → 37주 0일은 2026-09-17
        with self.assertRaises(HTTPException) as caught:
            await self.service.end_pregnancy(7, 11, self.dto("FULLTERM", date(2026, 9, 16)))
        self.assertEqual(caught.exception.status_code, 400)
        self.repo.end_pregnancy.assert_not_awaited()
        for outcome in ("PREMATUREBIRTH", "ABORTION"):
            await self.service.end_pregnancy(7, 11, self.dto(outcome, date(2026, 9, 16)))
        await self.service.end_pregnancy(7, 11, self.dto("FULLTERM", date(2026, 9, 17)))
        self.assertEqual(self.repo.end_pregnancy.await_count, 3)

    async def test_end_date_must_be_between_start_and_today(self):
        for ended_on in (date(2025, 12, 31), datetime.now(KST).date() + timedelta(days=1)):
            with self.subTest(ended_on=ended_on):
                with self.assertRaises(HTTPException) as caught:
                    await self.service.end_pregnancy(7, 11, self.dto(ended_on=ended_on))
                self.assertEqual(caught.exception.status_code, 400)
        self.repo.end_pregnancy.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
