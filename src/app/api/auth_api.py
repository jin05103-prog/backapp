import html
import os
from dotenv import load_dotenv
from fastapi import APIRouter, Query, Depends, Response, HTTPException, Request
from app.schema.common_schema import ApiResponseDTO
from app.schema.user_schema import UserClaimDTO, UserCreateDTO
from app.enum.user_enum import UserProvider
from app.schema.auth_schema import (
    JwtTokenDTO, LoginRequestDTO, SocialLoginRequestDTO, SocialJoinRequestDTO,
    AppTokenRequestDTO, AppRefreshRequestDTO,
)
from app.service.auth_service import AuthService, get_auth_service
from app.service.user_service import UserService, get_user_service
from app.dependency.auth_dependency import get_current_user, get_tokens

# 소셜 로그인용
import httpx # 추가 요청
from fastapi.responses import RedirectResponse, HTMLResponse # 페이지 전환
from urllib.parse import urlencode # 요청주소를 조합하기 위한 라이브러리


load_dotenv()
router = APIRouter()



GOOGLE_AUTH_URL=os.getenv("GOOGLE_AUTH_URL")
GOOGLE_TOKEN_URL=os.getenv("GOOGLE_TOKEN_URL")
GOOGLE_USERINFO_URL=os.getenv("GOOGLE_USERINFO_URL")
GOOGLE_CLIENT_ID=os.getenv("GOOGLE_CLIENT_ID")
GOOGLE_CLIENT_SECRET=os.getenv("GOOGLE_CLIENT_SECRET")
GOOGLE_REDIRECT_URI=os.getenv("GOOGLE_REDIRECT_URI")
GOOGLE_APP_REDIRECT_URI=os.getenv("GOOGLE_APP_REDIRECT_URI") or GOOGLE_REDIRECT_URI
FRONTEND_URL=os.getenv("FRONTEND_URL")
# 모바일 앱이 로그인 후 돌아올 수 있는 주소의 시작 부분 (쉼표로 구분)
# workspace:// 는 app.json 의 scheme, exp:// 는 Expo Go, http://localhost:8081/ 은 Expo 웹 개발 서버입니다.
APP_REDIRECT_PREFIXES = [prefix.strip() for prefix in os.getenv(
    "APP_REDIRECT_PREFIXES", "workspace://,exp://,http://localhost:8081/"
).split(",") if prefix.strip()]


# 구글 로그인
# /auth/google/
@router.get(
    "/google",
    summary="구글 로그인"
)
async def google_login(
    app_redirect: str | None = Query(None, description="모바일 앱이 로그인 후 돌아올 주소"),
    auth_service: AuthService = Depends(get_auth_service)
):
    params = {
        "client_id": GOOGLE_CLIENT_ID,
        "redirect_uri": GOOGLE_APP_REDIRECT_URI if app_redirect else GOOGLE_REDIRECT_URI,
        "response_type": "code",
        "scope": "openid email profile",
        "access_type": "offline",
        "prompt": "consent"
    }

    params.update(await _app_state_params(app_redirect, auth_service))
    url = f"{GOOGLE_AUTH_URL}?{urlencode(params)}"
    return RedirectResponse(url)


# 구글 로그인 콜백
# /auth/google/callback
@router.get(
    "/google/callback",
    summary="구글 로그인 콜백"
)
async def google_login_callback(
    response: Response,
    code: str | None = None,
    state: str | None = None,
    auth_service: AuthService = Depends(get_auth_service)
):
    # 앱에서 시작한 로그인이면 state로 앱 주소를 찾습니다. 웹 로그인이면 None
    app_redirect = await auth_service.pop_app_redirect(state)
    if auth_service.is_app_state(state) and not app_redirect:
        # 앱 로그인용 state인데 이미 쓰였거나 만료됨 (새로고침, 기록에서 다시 열기 등). 웹으로 착각하지 않습니다.
        return _expired_login_page()
    # 사용자가 동의 화면에서 취소하면 code 없이 error만 전달됨 → 로그인 화면으로 복귀
    if not code:
        return _redirect_to_login(app_redirect)

    async with httpx.AsyncClient() as client:
        token_res = await client.post(
            GOOGLE_TOKEN_URL,
            data={
                "code": code,
                "client_id": GOOGLE_CLIENT_ID,
                "client_secret": GOOGLE_CLIENT_SECRET,
                "redirect_uri": GOOGLE_APP_REDIRECT_URI if app_redirect else GOOGLE_REDIRECT_URI,
                "grant_type": "authorization_code"
            }
        )

        token_data = token_res.json()
        access_token = token_data.get("access_token")

        if not access_token:
            # 토큰 교환 실패 (redirect_uri 불일치, 만료된 code 등). 비밀 값은 빼고 원인만 남깁니다.
            print("[google login] token exchange failed:", token_data.get("error"), token_data.get("error_description"))
            return _redirect_to_login(app_redirect, "token_failed")

        async with httpx.AsyncClient() as client:
            user_res = await client.get(
                GOOGLE_USERINFO_URL,
                headers={"Authorization": f"Bearer {access_token}"}
            )

        user = user_res.json()
        if not user.get("email"):
            print("[google login] no email in userinfo:", user.get("error"))
            return _redirect_to_login(app_redirect, "no_email")
        user_params = {
            "user_email": user.get("email"),
            "user_provider": UserProvider.GOOGLE.value,
            "user_provider_id": user.get("sub")
        }

        return await _handle_social_login(user_params, auth_service, app_redirect)



# 환경 변수로 들고오기
KAKAO_CLIENT_ID=os.getenv("KAKAO_CLIENT_ID")
KAKAO_CLIENT_SECRET=os.getenv("KAKAO_CLIENT_SECRET")
KAKAO_REDIRECT_URI=os.getenv("KAKAO_REDIRECT_URI")
# 앱(Expo Go 등 실기기)용 콜백 주소. 없으면 웹과 같은 주소를 씁니다.
KAKAO_APP_REDIRECT_URI=os.getenv("KAKAO_APP_REDIRECT_URI") or KAKAO_REDIRECT_URI
KAKAO_AUTH_URL=os.getenv("KAKAO_AUTH_URL")
KAKAO_TOKEN_URL=os.getenv("KAKAO_TOKEN_URL")
KAKAO_USERINFO_URL=os.getenv("KAKAO_USERINFO_URL")

@router.get("/kakao", summary="카카오 로그인 리다이렉트")
async def kakao_login(
    app_redirect: str | None = Query(None, description="모바일 앱이 로그인 후 돌아올 주소"),
    auth_service: AuthService = Depends(get_auth_service)
):
    params = {
        "client_id": KAKAO_CLIENT_ID,
        "redirect_uri": KAKAO_APP_REDIRECT_URI if app_redirect else KAKAO_REDIRECT_URI,
        "response_type": "code",
    }

    params.update(await _app_state_params(app_redirect, auth_service))
    url = f"{KAKAO_AUTH_URL}?{urlencode(params)}"
    return RedirectResponse(url)

@router.get("/kakao/callback", summary="카카오 로그인 콜백")
async def kakao_login_callback(
    response: Response,
    code: str | None = None,
    state: str | None = None,
    auth_service: AuthService = Depends(get_auth_service)
):
    # 앱에서 시작한 로그인이면 state로 앱 주소를 찾습니다. 웹 로그인이면 None
    app_redirect = await auth_service.pop_app_redirect(state)
    if auth_service.is_app_state(state) and not app_redirect:
        # 앱 로그인용 state인데 이미 쓰였거나 만료됨 (새로고침, 기록에서 다시 열기 등). 웹으로 착각하지 않습니다.
        return _expired_login_page()
    if not code:
        return _redirect_to_login(app_redirect)

    async with httpx.AsyncClient() as client:
        token_res = await client.post(
            KAKAO_TOKEN_URL,
            data={
                "code": code,
                "client_id": KAKAO_CLIENT_ID,
                "client_secret": KAKAO_CLIENT_SECRET,
                # 인가 요청 때 쓴 redirect_uri와 같아야 합니다.
                "redirect_uri": KAKAO_APP_REDIRECT_URI if app_redirect else KAKAO_REDIRECT_URI,
                "grant_type": "authorization_code"
            }
        )

        token_data = token_res.json()
        access_token = token_data.get("access_token")

        if not access_token:
            # 토큰 교환 실패 (redirect_uri 불일치, 만료된 code 등). 비밀 값은 빼고 원인만 남깁니다.
            print("[kakao login] token exchange failed:", token_data.get("error"), token_data.get("error_description"))
            return _redirect_to_login(app_redirect, "token_failed")

        async with httpx.AsyncClient() as client:
            user_res = await client.get(
                KAKAO_USERINFO_URL,
                headers={"Authorization": f"Bearer {access_token}"}
            )

        user = user_res.json()
        user_email = (user.get("kakao_account") or {}).get("email")
        if not user_email:
            print("[kakao login] no email in userinfo (동의항목 확인)")
            return _redirect_to_login(app_redirect, "no_email")
        user_profile_id = str(user.get("id"))

        user_params = {
            "user_email": user_email,
            "user_provider": UserProvider.KAKAO.value,
            "user_provider_id": user_profile_id
        }

    return await _handle_social_login(user_params, auth_service, app_redirect)


NAVER_CLIENT_ID=os.getenv("NAVER_CLIENT_ID")
NAVER_CLIENT_SECRET=os.getenv("NAVER_CLIENT_SECRET")
NAVER_REDIRECT_URI=os.getenv("NAVER_REDIRECT_URI")
NAVER_APP_REDIRECT_URI=os.getenv("NAVER_APP_REDIRECT_URI") or NAVER_REDIRECT_URI
NAVER_AUTH_URL=os.getenv("NAVER_AUTH_URL")
NAVER_TOKEN_URL=os.getenv("NAVER_TOKEN_URL")
NAVER_USERINFO_URL=os.getenv("NAVER_USERINFO_URL")


@router.get("/naver", summary="네이버 로그인 리다이렉트")
async def naver_login(
    app_redirect: str | None = Query(None, description="모바일 앱이 로그인 후 돌아올 주소"),
    auth_service: AuthService = Depends(get_auth_service)
):
    params = {
        "client_id": NAVER_CLIENT_ID,
        "redirect_uri": NAVER_APP_REDIRECT_URI if app_redirect else NAVER_REDIRECT_URI,
        "response_type": "code",
    }

    params.update(await _app_state_params(app_redirect, auth_service))
    url = f"{NAVER_AUTH_URL}?{urlencode(params)}"
    return RedirectResponse(url)


@router.get("/naver/callback", summary="네이버 로그인 콜백")
async def naver_login_callback(
    response: Response,
    code: str | None = None,
    state: str | None = None,
    auth_service: AuthService = Depends(get_auth_service)
):
    # 앱에서 시작한 로그인이면 state로 앱 주소를 찾습니다. 웹 로그인이면 None
    app_redirect = await auth_service.pop_app_redirect(state)
    if auth_service.is_app_state(state) and not app_redirect:
        # 앱 로그인용 state인데 이미 쓰였거나 만료됨 (새로고침, 기록에서 다시 열기 등). 웹으로 착각하지 않습니다.
        return _expired_login_page()
    if not code:
        return _redirect_to_login(app_redirect)

    async with httpx.AsyncClient() as client:
        token_res = await client.post(
            NAVER_TOKEN_URL,
            data={
                "code": code,
                "client_id": NAVER_CLIENT_ID,
                "client_secret": NAVER_CLIENT_SECRET,
                "redirect_uri": NAVER_APP_REDIRECT_URI if app_redirect else NAVER_REDIRECT_URI,
                "grant_type": "authorization_code"
            }
        )

        token_data = token_res.json()
        access_token = token_data.get("access_token")

        if not access_token:
            # 토큰 교환 실패 (redirect_uri 불일치, 만료된 code 등). 비밀 값은 빼고 원인만 남깁니다.
            print("[naver login] token exchange failed:", token_data.get("error"), token_data.get("error_description"))
            return _redirect_to_login(app_redirect, "token_failed")

        async with httpx.AsyncClient() as client:
            user_res = await client.get(
                NAVER_USERINFO_URL,
                headers={"Authorization": f"Bearer {access_token}"}
            )

        user = user_res.json()
        print("naver user", user)

        naver_user = user.get("response") or {}
        user_email = naver_user.get("email")
        if not user_email:
            print("[naver login] no email in userinfo (동의항목 확인)")
            return _redirect_to_login(app_redirect, "no_email")
        user_profile_id = str(naver_user.get("id"))

        user_params = {
            "user_email": user_email,
            "user_provider": UserProvider.NAVER.value,
            "user_provider_id": user_profile_id
        }

    return await _handle_social_login(user_params, auth_service, app_redirect)


# 로그아웃
@router.post(
    "/logout",
    summary="로그아웃",
    response_model=ApiResponseDTO,
)
async def logout(
    response: Response,
    user_claims: UserClaimDTO = Depends(get_current_user),
    tokens: JwtTokenDTO = Depends(get_tokens),
    auth_service: AuthService = Depends(get_auth_service)
):
    await auth_service.logout(user_claims.id, tokens)

    response.delete_cookie("access_token")
    response.delete_cookie("refresh_token")

    return ApiResponseDTO(
        success=True,
        message="로그아웃 성공"
    )


@router.get(
    "/refresh",
    response_model=ApiResponseDTO,
    summary="토큰 재발급"
)
async def refresh(
    request: Request,
    response: Response,
    auth_service: AuthService = Depends(get_auth_service)
):
    # access_token은 만료/삭제되어도 됩니다. 재발급은 refresh_token으로만 검사합니다.
    refresh_token = request.cookies.get("refresh_token")
    response.headers["Cache-Control"] = "no-store"
    try:
        if not refresh_token:
            raise HTTPException(status_code=401, detail="로그인이 필요합니다.")
        access_token = await auth_service.refresh(refresh_token)

        response.set_cookie(
            key="access_token",
            value=access_token,
            httponly=True,
            secure=False,
            samesite="lax",
            max_age=60 * 60 * 24 
        )

        return ApiResponseDTO(
            success=True,
            message="Access Token 재발급 성공"
        )
    
    except Exception as e:
        response.delete_cookie("access_token")
        response.delete_cookie("refresh_token")

        return ApiResponseDTO(
            success=False,
            message="Refresh Token 만료"
        )



# 모바일 앱: 1회용 login_code를 토큰으로 교환
# /auth/app/token
@router.post(
    "/app/token",
    summary="앱 로그인 코드로 토큰 발급",
    response_model=ApiResponseDTO[JwtTokenDTO],
)
async def app_token(
    request_dto: AppTokenRequestDTO,
    response: Response,
    auth_service: AuthService = Depends(get_auth_service)
):
    response.headers["Cache-Control"] = "no-store"
    tokens = await auth_service.pop_app_login_code(request_dto.login_code)
    if not tokens:
        raise HTTPException(status_code=401, detail="로그인 시간이 만료되었거나 잘못된 요청입니다. 다시 로그인해 주세요.")

    return ApiResponseDTO(
        success=True,
        message="앱 로그인 성공",
        data=tokens
    )


# 모바일 앱: 본문의 refresh_token으로 access_token 재발급
# /auth/app/refresh
@router.post(
    "/app/refresh",
    summary="앱 토큰 재발급",
    response_model=ApiResponseDTO[JwtTokenDTO],
)
async def app_refresh(
    request_dto: AppRefreshRequestDTO,
    response: Response,
    auth_service: AuthService = Depends(get_auth_service)
):
    response.headers["Cache-Control"] = "no-store"
    try:
        access_token = await auth_service.refresh(request_dto.refresh_token)
    except Exception:
        raise HTTPException(status_code=401, detail="로그인이 만료되었습니다. 다시 로그인해 주세요.")

    return ApiResponseDTO(
        success=True,
        message="Access Token 재발급 성공",
        data=JwtTokenDTO(access_token=access_token)
    )


# 소셜 추가정보 입력 후 회원가입
# /auth/social/join
# 소셜 정보는 콜백에서 저장한 pending_token으로만 확인합니다 (클라이언트 값 신뢰 X)
@router.post(
    "/social/join",
    summary="소셜 추가정보 입력 후 회원가입",
    response_model=ApiResponseDTO,
)
async def social_join(
    join_dto: SocialJoinRequestDTO,
    auth_service: AuthService = Depends(get_auth_service),
    user_service: UserService = Depends(get_user_service),
):
    pending = await auth_service.get_social_pending(join_dto.pending_token)
    if not pending:
        raise HTTPException(
            status_code=400,
            detail="추가 정보 입력 시간이 만료되었거나 잘못된 요청입니다. 다시 로그인해 주세요."
        )

    await user_service.join(UserCreateDTO(
        user_provider=pending["user_provider"],
        user_provider_id=pending["user_provider_id"],
        user_email=pending["user_email"],
        user_name=join_dto.user_name,
        user_nickname=join_dto.user_nickname,
        user_phone=join_dto.user_phone,
        user_birth=join_dto.user_birth
    ), join_dto.agree_terms, join_dto.agree_health_data)

    # 가입 성공 후에만 임시 정보 삭제 (실패 시 재시도 가능)
    await auth_service.delete_social_pending(join_dto.pending_token)

    return ApiResponseDTO(
        success=True,
        message="회원가입 성공"
    )


def _app_return_page(url: str) -> HTMLResponse:
    # 앱 주소(workspace:// 등)로 돌아가는 안내 페이지입니다.
    # 서버 리다이렉트(307)만으로는 일부 Android Chrome 이 앱을 열지 못해 멈추므로,
    # 페이지가 열리면 JS 로 앱 이동을 시도하고, 막히면 사용자가 버튼을 눌러 앱을 열 수 있게 합니다.
    # 앱이 열리면 login_code / pending_token / error 쿼리로 다음 화면을 정합니다.
    safe_url = html.escape(url, quote=True)
    body = (
        '<!doctype html><html lang="ko"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="referrer" content="no-referrer">'
        '<title>앱으로 돌아가기</title>'
        '<style>body{font-family:sans-serif;text-align:center;padding:72px 24px;color:#222}'
        'a{display:inline-block;margin-top:24px;padding:14px 28px;border-radius:999px;'
        'background:#13CDA6;color:#fff;font-weight:700;text-decoration:none}</style></head>'
        f'<body data-app-url="{safe_url}"><p>앱으로 돌아가는 중이에요.<br>앱이 열리지 않으면 아래 버튼을 눌러 주세요.</p>'
        f'<a href="{safe_url}">앱으로 돌아가기</a>'
        '<script>setTimeout(function(){location.href=document.body.dataset.appUrl},100)</script>'
        '</body></html>'
    )
    return HTMLResponse(body, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


def _expired_login_page() -> HTMLResponse:
    body = (
        '<!doctype html><html lang="ko"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<title>로그인 만료</title>'
        '<style>body{font-family:sans-serif;text-align:center;padding:72px 24px;color:#222}</style></head>'
        '<body><p>로그인 시간이 만료되었거나 이미 처리된 요청이에요.<br>앱으로 돌아가서 다시 로그인해 주세요.</p></body></html>'
    )
    return HTMLResponse(body, status_code=400, headers={"Cache-Control": "no-store"})


def _redirect_to_login(app_redirect: str | None = None, reason: str = "login_cancelled"):
    # 소셜 로그인 취소/실패 시 앱이면 앱으로, 웹이면 프론트 로그인 화면으로 이동
    if app_redirect:
        return _app_return_page(_with_query(app_redirect, {"error": reason}))
    return RedirectResponse(url=f"{FRONTEND_URL}/login")


def _is_allowed_app_redirect(app_redirect: str) -> bool:
    # 허용한 앱 주소로만 돌려보냅니다. (임의 주소로 login_code가 새어 나가는 것을 막음)
    return any(app_redirect.startswith(prefix) for prefix in APP_REDIRECT_PREFIXES)


async def _app_state_params(app_redirect: str | None, auth_service: AuthService) -> dict:
    # 웹 로그인은 기존과 동일하게 state 없이 진행합니다.
    if app_redirect is None:
        return {}
    if not _is_allowed_app_redirect(app_redirect):
        raise HTTPException(status_code=400, detail="허용되지 않은 앱 주소입니다.")
    return {"state": await auth_service.save_app_redirect(app_redirect)}


def _with_query(url: str, params: dict) -> str:
    # 앱 주소에 이미 있는 쿼리는 유지하고 params를 덧붙입니다.
    # urlunsplit은 "workspace:///" 처럼 호스트가 빈 주소의 "//"를 지우므로 문자열로 이어 붙입니다.
    base, hash_mark, fragment = url.partition("#")
    separator = "&" if "?" in base else "?"
    return f"{base}{separator}{urlencode(params)}{hash_mark}{fragment}"


async def _handle_social_login(user_params: dict, auth_service: AuthService, app_redirect: str | None = None):
    # 앱은 일회용 로그인 코드로 토큰을 교환하고 웹은 쿠키로 세션을 이어갑니다.
    social_user = SocialLoginRequestDTO.model_validate(user_params)
    tokens = await auth_service.social_login_or_none(social_user)

    # 비회원: 소셜 정보를 임시 저장하고 pending_token과 함께 추가정보 입력 페이지로 이동
    if not tokens:
        pending_token = await auth_service.save_social_pending(user_params)
        if app_redirect:
            return _app_return_page(_with_query(app_redirect, {**user_params, "pending_token": pending_token}))
        url = f"{FRONTEND_URL}/onboarding?{urlencode({**user_params, 'pending_token': pending_token})}"
        return RedirectResponse(url)

    # 기존 회원 (앱): 쿠키 대신 1회용 login_code를 앱 주소로 전달하고, 앱이 /auth/app/token 으로 교환합니다.
    if app_redirect:
        login_code = await auth_service.save_app_login_code(tokens)
        return _app_return_page(_with_query(app_redirect, {"login_code": login_code}))

    # 기존 회원 
    access_token = tokens.access_token
    refresh_token = tokens.refresh_token

    redirect_response = RedirectResponse(url=FRONTEND_URL)
    redirect_response.set_cookie(
        key="access_token",
        value=access_token,
        httponly=True,
        secure=False,
        samesite="lax",
        max_age=60 * 60 * 24 
    )

    redirect_response.set_cookie(
        key="refresh_token",
        value=refresh_token,
        httponly=True,
        secure=False,
        samesite="lax",
        max_age=60 * 60 * 24 * 30
    )

    return redirect_response









