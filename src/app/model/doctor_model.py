from sqlalchemy import BigInteger, String, Text, Boolean, Identity, ForeignKey, DateTime, Integer, UniqueConstraint
from sqlalchemy.orm import synonym, Mapped, mapped_column, relationship
from datetime import datetime, timedelta, timezone

# PostgreSQL의 Base를 상속받아서 서버가 켜질 때 동기화시킨다.
from app.infrastructure.postgresql import Base
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.model.user_model import User
    from app.model.pregnancy_care_link_model import PregnancyCareLink
    from app.model.prenatal_record_model import PrenatalRecord
    from app.model.reservation_model import Reservation

KST = timezone(timedelta(hours=9))  # UTC+9

class Doctor(Base):
    __tablename__ = "doctors"  # 의료진
    __table_args__ = (UniqueConstraint("doctor_provider", "doctor_provider_id", name="uq_doctors_provider_identity"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)  # 기본키 (PK)
    doctor_name: Mapped[str] = mapped_column(String(40), nullable=False)  # 실명
    doctor_phone: Mapped[str] = mapped_column(String(20), nullable=False)  # 전화번호
    doctor_profession: Mapped[str] = mapped_column(String(40), nullable=False)  # 의료진 직종(분야)
    doctor_license_number: Mapped[str | None] = mapped_column(String(100))  # 면허번호
    doctor_verification_file_key: Mapped[str | None] = mapped_column(Text)  # 증빙 파일 식별자
    doctor_verification_status: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)  # 자격 검증 상태
    doctor_hospital: Mapped[str] = mapped_column(Text, nullable=False)  # 소속 병원명
    # 기존 로그인 DTO와의 호환성을 위해 bool을 유지하고 검토 상태를 함께 갱신합니다.
    doctor_review_status: Mapped[str] = mapped_column(String(16), nullable=False, default="PENDING", server_default="PENDING")
    hospital_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("hospitals.id"))
    hospital_directory_id = synonym("hospital_id")  # 기존 API 입력명 호환, DB에는 hospital_id만 저장
    doctor_submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    doctor_reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    doctor_rejection_reason: Mapped[str | None] = mapped_column(Text)
    doctor_submission_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    doctor_provider: Mapped[str] = mapped_column(String(40), nullable=False)  # 소셜 로그인 제공자 (GOOGLE, NAVER, KAKAO)
    doctor_provider_id: Mapped[str] = mapped_column(String(255), nullable=False)  # 제공자 회원 ID
    doctor_email: Mapped[str] = mapped_column(String(255), nullable=False)  # 이메일
    doctor_status: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)  # 계정 상태 (True, False)
    doctor_created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(KST))  # 가입 일시
    doctor_deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # 탈퇴 일시

    # 관계
    pregnancy_care_links: Mapped[list["PregnancyCareLink"]] = relationship("PregnancyCareLink", back_populates="doctor", cascade="all, delete-orphan")
    prenatal_records: Mapped[list["PrenatalRecord"]] = relationship("PrenatalRecord", back_populates="doctor", cascade="all, delete-orphan")
    reservations: Mapped[list["Reservation"]] = relationship("Reservation", back_populates="doctor")
