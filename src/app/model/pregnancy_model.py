from datetime import datetime, timedelta, timezone
from sqlalchemy import BigInteger, SmallInteger, String, DateTime, Identity, ForeignKey
from sqlalchemy.orm import Mapped, mapped_column, relationship

# PostgreSQL의 Base를 상속받아서 서버가 켜질 때 동기화시킨다.
from app.infrastructure.postgresql import Base
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.model.user_model import User
    from app.model.relationship_model import Relationship
    from app.model.pregnancy_care_link_model import PregnancyCareLink
    from app.model.pregnancy_record_model import PregnancyRecord
    from app.model.fetus_model import Fetus
    from app.model.reservation_model import Reservation
    from app.model.calender_model import Calender

KST = timezone(timedelta(hours=9))  # UTC+9

class Pregnancy(Base):
    __tablename__ = "pregnancies"  # 임신 정보

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)  # 기본키 (PK)
    pregnancy_gestational_weeks: Mapped[int | None] = mapped_column(SmallInteger)  # 등록 당시 임신 주수 (미입력 시 자동 계산)
    pregnancy_gestational_days: Mapped[int | None] = mapped_column(SmallInteger)  # 등록 당시 임신 일수 (미입력 시 자동 계산)
    pregnancy_created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(KST))  # 임신 정보 생성 일시
    pregnancy_weeks_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # 임신 주수(일수) 수정 일시 - 주수·일수가 바뀔 때만 저장 시 직접 기록 (미수정 시 NULL)
    pregnancy_gestational_reference: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)  # 임신 주수 기준일 (마지막 생리 시작일)
    pregnancy_due_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # 출산 예정일
    pregnancy_status: Mapped[str] = mapped_column(String(40), nullable=False, default="PREBIRTH")  # 임신 상태 (BIRTH, PREBIRTH)
    pregnancy_ended_on: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # 종료일
    pregnancy_end_outcome: Mapped[str | None] = mapped_column(String(40))  # 종료 종류 (PREMATUREBIRTH 조산, ABORTION 유산, FULLTERM 만삭) - 산모가 종료할 때 입력, 임신 중에는 NULL

    # 관계
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), nullable=False)  # 외래키 (FK)
    user: Mapped["User"] = relationship("User", back_populates="pregnancies")
    relationships: Mapped[list["Relationship"]] = relationship("Relationship", back_populates="pregnancy", cascade="all, delete-orphan")
    pregnancy_care_links: Mapped[list["PregnancyCareLink"]] = relationship("PregnancyCareLink", back_populates="pregnancy", cascade="all, delete-orphan")
    pregnancy_records: Mapped[list["PregnancyRecord"]] = relationship("PregnancyRecord", back_populates="pregnancy", cascade="all, delete-orphan")
    fetuses: Mapped[list["Fetus"]] = relationship("Fetus", back_populates="pregnancy", cascade="all, delete-orphan")
    reservations: Mapped[list["Reservation"]] = relationship("Reservation", back_populates="pregnancy")
    calenders: Mapped[list["Calender"]] = relationship("Calender", back_populates="pregnancy", cascade="all, delete-orphan")
