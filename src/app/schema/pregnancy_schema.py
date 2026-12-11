from pydantic import BaseModel, ConfigDict, Field, model_validator
from datetime import date, datetime
from app.enum.pregnancy_enum import PregnancyEndOutcome, PregnancyStatus
from app.schema.fetus_schema import FetusCreateDTO, FetusUpdateDTO, FetusVO

# VO (ERD 테이블: pregnancies / 임신 정보)
class PregnancyVO(BaseModel):
    id: int

    pregnancy_previous_birth: int = 0
    pregnancy_gestational_weeks: int | None = None
    pregnancy_gestational_days: int | None = None
    pregnancy_created_at: datetime
    pregnancy_weeks_updated_at: datetime | None = None
    pregnancy_gestational_reference: datetime
    pregnancy_due_date: datetime | None = None
    pregnancy_status: PregnancyStatus
    pregnancy_ended_on: datetime | None = None
    pregnancy_end_outcome: PregnancyEndOutcome | None = None  # 종료된 임신의 종료 종류 (조산, 유산, 만삭)
    pregnancy_premature_birth: int = 0
    pregnancy_miscarriage: int = 0

    user_id: int

class PregnancyRegistrationBaselineDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    height_cm: float | None = Field(default=None, ge=1, le=300, strict=True)
    prepregnancy_weight_kg: float | None = Field(default=None, ge=1, le=500, strict=True)


class PregnancyCreateDTO(BaseModel):
    baseline: PregnancyRegistrationBaselineDTO = Field(default_factory=PregnancyRegistrationBaselineDTO)
    pregnancy_previous_birth: int = Field(default=0, ge=0)  # 이전 출산 횟수 (0 이상)
    pregnancy_gestational_weeks: int | None = Field(default=None, ge=0, le=42)  # 화면에서 입력한 임신 주수 (0~42, 미입력 가능)
    pregnancy_gestational_days: int | None = Field(default=None, ge=0, le=6)  # 화면에서 입력한 임신 일수 (0~6, 미입력 가능)
    pregnancy_gestational_reference: datetime  # 임신 주수 기준일 (마지막 생리 시작일, 필수)
    pregnancy_due_date: datetime | None = None
    pregnancy_premature_birth: int = Field(default=0, ge=0)
    pregnancy_miscarriage: int = Field(default=0, ge=0)

    fetuses: list[FetusCreateDTO] = Field(min_length=1)  # 태아 최소 1명 (쌍둥이 등 여러 명 가능)

    @model_validator(mode="after")
    def check_days_with_weeks(self):
        # 일수만 입력하고 주수를 비워 둘 수 없습니다.
        if self.pregnancy_gestational_days is not None and self.pregnancy_gestational_weeks is None:
            raise ValueError("임신 일수를 입력할 때는 임신 주수도 입력해 주세요.")
        return self


class PregnancyUpdateDTO(BaseModel):
    pregnancy_previous_birth: int = Field(default=0, ge=0)
    pregnancy_gestational_weeks: int | None = Field(default=None, ge=0, le=42)  # 화면에서 입력한 임신 주수
    pregnancy_gestational_days: int | None = Field(default=None, ge=0, le=6)  # 화면에서 입력한 임신 일수
    pregnancy_gestational_reference: datetime
    pregnancy_due_date: datetime | None = None
    # pregnancy_status는 이 수정에서 바뀌지 않습니다. 임신 종료는 별도 API(POST /pregnancies/{id}/end)로 처리합니다.
    pregnancy_premature_birth: int = Field(default=0, ge=0)
    pregnancy_miscarriage: int = Field(default=0, ge=0)

    fetuses: list[FetusUpdateDTO] = Field(min_length=1)

    @model_validator(mode="after")
    def check_days_with_weeks(self):
        # 일수만 입력하고 주수를 비워 둘 수 없습니다.
        if self.pregnancy_gestational_days is not None and self.pregnancy_gestational_weeks is None:
            raise ValueError("임신 일수를 입력할 때는 임신 주수도 입력해 주세요.")
        return self

class PregnancyCreateResponseDTO(BaseModel):
    pregnancy: PregnancyVO
    fetuses: list[FetusVO]

class PregnancyEndDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")

    outcome: PregnancyEndOutcome  # 종료 종류 (조산, 유산, 만삭) - 산모가 직접 선택
    ended_on: date  # 종료일 (출산일 또는 유산일)

class PregnancyUpdateResponseDTO(PregnancyCreateResponseDTO):
    pass

class PregnancyEndResponseDTO(PregnancyCreateResponseDTO):
    pass
