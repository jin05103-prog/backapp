from datetime import datetime, timedelta

from fastapi import Depends

from app.repository.main_repository import MainRepository, get_main_repository
from app.schema.main_schema import (
    MainJourneyDTO, MainMonthScheduleDTO, MainPageDTO, MainPopularPostDTO, MainScheduleDTO,
)
from app.service.community_service import CommunityService, get_community_service
from app.service.pregnancy_home_service import KST, korean_date, month_bounds
from app.util.gestation_util import effective_reference

SCHEDULE_LIMIT = 3  # 메인 화면에 보여줄 일정 수
POPULAR_POST_LIMIT = 3  # 메인 화면에 보여줄 인기글 수
PREGNANCY_DAYS = 280  # 출산 예정일이 저장되지 않은 경우: 기준일 + 40주


# 메인 페이지에 필요한 정보를 모아 하나의 응답으로 만든다.
class MainService:
    def __init__(self, repo: MainRepository, community_service: CommunityService):
        self.repo = repo
        self.community_service = community_service

    # 메인 페이지 데이터. user_id 가 None(비로그인)이면 공개 정보인 인기글만 담는다.
    async def get_main_page(self, user_id: int | None, *, now: datetime | None = None) -> MainPageDTO:
        now = now or datetime.now(KST)
        popular_posts = await self._get_popular_posts()
        if user_id is None:
            return MainPageDTO(is_logged_in=False, popular_posts=popular_posts)

        # 본인의 진행 중인 임신이 먼저입니다. 없으면 보호자로 연결된 산모의 임신을 같은 계산식으로 보여 줍니다.
        pregnancy = await self.repo.find_current_pregnancy(user_id)
        is_guardian = False
        ended = None  # 진행 중인 임신이 없을 때 확인할 종료된 임신
        if pregnancy is None:
            linked = await self.repo.find_linked_pregnancy(user_id)
            if linked is not None and linked.pregnancy_status == "PREBIRTH":
                pregnancy, is_guardian = linked, True
            else:
                # 승인 대기 중이거나 산모의 임신이 종료된 보호자에게는 임신정보 등록을 요구하지 않습니다.
                ended = await self.repo.find_latest_ended_pregnancy(user_id)
                if ended is None:
                    is_guardian = linked is not None or await self.repo.has_guardian_link(user_id)
                    if linked is not None and linked.pregnancy_status == "BIRTH":
                        ended = linked
        if pregnancy is None:
            birth_journey = None
            if ended is not None:
                # 주수와 무관하게 임신 상태(BIRTH)면 출산입니다. 유산도 BIRTH 로 저장되므로 종료 종류로만 걸러 냅니다.
                if ended.pregnancy_end_outcome == "ABORTION":
                    is_guardian = False  # 유산: 보호자도 임신 정보 등록 화면을 보여 줍니다.
                else:
                    # 카드의 주수는 출산일 기준입니다. 종료일이 비어 있으면 오늘 기준으로 계산합니다.
                    birth_journey = self._to_journey(ended, ended.pregnancy_ended_on or now)
            return MainPageDTO(is_logged_in=True, is_guardian=is_guardian, birth_journey=birth_journey, popular_posts=popular_posts)

        return MainPageDTO(
            is_logged_in=True,
            is_guardian=is_guardian,
            journey=self._to_journey(pregnancy, now),
            month_schedule=await self._get_month_schedule(pregnancy.id, now),
            popular_posts=popular_posts,
        )

    # 주수·예정일은 임신 홈과 같은 기준(effective_reference)으로 계산해 화면끼리 값이 어긋나지 않게 한다.
    def _to_journey(self, pregnancy, now: datetime) -> MainJourneyDTO:
        reference = effective_reference(pregnancy)
        elapsed_days = max(0, (korean_date(now) - reference).days)
        due_date = (
            korean_date(pregnancy.pregnancy_due_date) if pregnancy.pregnancy_due_date
            else reference + timedelta(days=PREGNANCY_DAYS)
        )
        return MainJourneyDTO(
            pregnancy_id=pregnancy.id,
            gestational_weeks=elapsed_days // 7,
            gestational_days=elapsed_days % 7,
            due_date=due_date,
        )

    # 이번 달(KST 1일 0시 ~ 다음 달 1일 0시) 일정. 목록은 날짜순으로 정렬해 돌려준다.
    async def _get_month_schedule(self, pregnancy_id: int, now: datetime) -> MainMonthScheduleDTO:
        start, end = month_bounds(now)
        total = await self.repo.count_schedules(pregnancy_id, start, end)
        rows = await self.repo.find_schedules(pregnancy_id, start, end, now, SCHEDULE_LIMIT)
        rows.sort(key=lambda row: row["scheduled_at"])
        return MainMonthScheduleDTO(total_count=total, items=[MainScheduleDTO(**row) for row in rows])

    # 인기글은 커뮤니티의 인기순 정렬과 사진 서명 URL 처리를 그대로 재사용한다.
    async def _get_popular_posts(self) -> list[MainPopularPostDTO]:
        feed = await self.community_service.list_posts(None, "popular", "", 1, POPULAR_POST_LIMIT)
        return [
            MainPopularPostDTO(
                id=item.id,
                category=item.category,
                title=item.title,
                author_name=item.author_name,
                thumbnail_url=item.thumbnail_url,
            )
            for item in feed.items
        ]


# 서비스 주입 팩토리 함수
def get_main_service(
    repo: MainRepository = Depends(get_main_repository),
    community_service: CommunityService = Depends(get_community_service),
):
    return MainService(repo, community_service)
