from fastapi import APIRouter, Depends, Path, Response, status

from app.dependency.auth_dependency import get_current_user
from app.schema.common_schema import ApiResponseDTO
from app.schema.user_schema import UserClaimDTO
from app.schema.pregnancy_schema import (
    PregnancyCreateDTO, PregnancyCreateResponseDTO, PregnancyEndDTO, PregnancyEndResponseDTO,
    PregnancyUpdateDTO, PregnancyUpdateResponseDTO, PregnancyVO,
)
from app.service.pregnancy_service import PregnancyService, get_pregnancy_service
from app.schema.pregnancy_home_schema import PregnancyHomeResponse
from app.service.pregnancy_home_service import PregnancyHomeService, get_pregnancy_home_service

router = APIRouter()


@router.get("/{pregnancy_id}/home", response_model=ApiResponseDTO[PregnancyHomeResponse])
async def get_pregnancy_home(
    response: Response,
    pregnancy_id: int = Path(gt=0),
    claims: UserClaimDTO = Depends(get_current_user),
    service: PregnancyHomeService = Depends(get_pregnancy_home_service),
):
    response.headers["Cache-Control"] = "no-store"
    result = await service.get_home(claims.id, pregnancy_id)
    return ApiResponseDTO(success=True, message="임신 홈 조회 성공", data=result)


# 로그인한 사용자의 현재 임신 정보 조회 (등록된 임신 정보가 없으면 data=None)
@router.get("/current", response_model=ApiResponseDTO[PregnancyVO | None])
async def get_current_pregnancy(
    claims: UserClaimDTO = Depends(get_current_user),
    service: PregnancyService = Depends(get_pregnancy_service),
):
    result = await service.get_current_pregnancy(claims.id)
    return ApiResponseDTO(success=True, message="현재 임신 정보 조회 성공", data=result)


# 임신 정보 + 태아 정보 등록 (한 페이지에서 함께 입력)
@router.post(
    "",
    response_model=ApiResponseDTO[PregnancyCreateResponseDTO],
    status_code=status.HTTP_201_CREATED,
)
async def create_pregnancy(
    dto: PregnancyCreateDTO,
    claims: UserClaimDTO = Depends(get_current_user),
    service: PregnancyService = Depends(get_pregnancy_service),
):
    # user_id는 프론트에서 받지 않고 검증된 토큰의 ID를 사용합니다.
    result = await service.create_pregnancy(claims.id, dto)
    return ApiResponseDTO(success=True, message="임신 정보 등록 성공", data=result)

# 임신 정보 + 태아 정보 수정 (한 페이지에서 함께 입력)
@router.put("/{pregnancy_id}", response_model=ApiResponseDTO[PregnancyUpdateResponseDTO])
async def update_pregnancy(
    dto: PregnancyUpdateDTO,
    pregnancy_id: int = Path(gt=0),
    claims: UserClaimDTO = Depends(get_current_user),
    service: PregnancyService = Depends(get_pregnancy_service),
):
    # user_id는 프론트에서 받지 않고 검증된 토큰의 ID로 소유권을 확인합니다.
    result = await service.update_pregnancy(claims.id, pregnancy_id, dto)
    return ApiResponseDTO(success=True, message="임신 정보 수정 성공", data=result)


# 임신 종료 (산모가 종료 종류와 종료일을 입력하면 바로 종료됩니다)
@router.post("/{pregnancy_id}/end", response_model=ApiResponseDTO[PregnancyEndResponseDTO])
async def end_pregnancy(
    dto: PregnancyEndDTO,
    pregnancy_id: int = Path(gt=0),
    claims: UserClaimDTO = Depends(get_current_user),
    service: PregnancyService = Depends(get_pregnancy_service),
):
    # user_id는 프론트에서 받지 않고 검증된 토큰의 ID로 소유권을 확인합니다.
    result = await service.end_pregnancy(claims.id, pregnancy_id, dto)
    return ApiResponseDTO(success=True, message="임신 종료 성공", data=result)
