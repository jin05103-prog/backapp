"""모바일 앱 소셜 로그인(state·login_code·Bearer) 회귀 검사. 실제 OAuth 서버, Redis, DB는 사용하지 않습니다."""
import asyncio
import html
import re
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.auth_api import router as auth_router, _handle_social_login
from app.api.user_api import router as user_router
from app.schema.auth_schema import JwtTokenDTO
from app.schema.user_schema import UserClaimDTO, UserResponseDTO
from app.service.auth_service import AuthService, get_auth_service, TOKEN_BLACKLIST_PREFIX
from app.service.user_service import get_user_service
from app.service.s3_service import get_s3_service
from app.infrastructure.postgresql import get_postgresql_db
from app.util.jwt_token_util import generate_access_token

APP_REDIRECT = "workspace:///"


def app_location(response):
    """앱으로 돌아가는 안내 페이지에 담긴 앱 주소를 꺼냅니다."""
    # TestClient 응답은 text, 핸들러가 바로 돌려준 응답은 body 로 본문을 읽습니다.
    page = response.text if hasattr(response, 'text') else response.body.decode()
    return html.unescape(re.search(r'data-app-url="([^"]*)"', page).group(1))


class MemoryRedis:
    def __init__(self):
        self.values = {}

    async def set(self, key, value, ex=3600):
        self.values[key] = value

    async def get(self, key):
        return self.values.get(key)

    async def getdel(self, key):
        return self.values.pop(key, None)

    async def exists(self, key):
        return key in self.values

    async def delete(self, key):
        self.values.pop(key, None)


class AppLoginTests(unittest.TestCase):
    def setUp(self):
        self.patches = [
            patch('app.util.jwt_token_util.SECRET_KEY', 'isolated-app-login-key'),
            patch('app.util.jwt_token_util.ALGORITHM', 'HS256'),
            patch('app.api.auth_api.KAKAO_AUTH_URL', 'https://kakao.invalid/authorize'),
            patch('app.api.auth_api.KAKAO_CLIENT_ID', 'test-client'),
            patch('app.api.auth_api.FRONTEND_URL', 'http://localhost:3000'),
            patch('app.api.auth_api.APP_REDIRECT_PREFIXES', ['workspace://', 'exp://']),
        ]
        for item in self.patches:
            item.start()
        self.redis = MemoryRedis()
        self.users = SimpleNamespace(get_user_by_id=AsyncMock(return_value=UserResponseDTO(
            id=7, user_name='검사 사용자', user_provider='KAKAO', user_provider_id='test-provider',
            user_email='test@example.invalid', user_nickname='검사', user_phone='01000000000',
            user_status=True, user_created_at=datetime.now(timezone.utc))))
        self.auth = AuthService(self.redis, self.users)
        app = FastAPI()
        app.include_router(auth_router, prefix='/auth')
        app.include_router(user_router, prefix='/users')
        app.dependency_overrides[get_auth_service] = lambda: self.auth
        app.dependency_overrides[get_user_service] = lambda: self.users
        # /users/me가 쓰는 S3·DB는 서버 시작 시 준비되므로 테스트에서는 대역으로 바꿉니다. (프로필 이미지 없음)
        app.dependency_overrides[get_s3_service] = lambda: SimpleNamespace(get_view_url=AsyncMock())
        app.dependency_overrides[get_postgresql_db] = lambda: SimpleNamespace(scalar=AsyncMock(return_value=None))
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()
        for item in self.patches:
            item.stop()

    def start_app_login(self) -> str:
        response = self.client.get('/auth/kakao', params={'app_redirect': APP_REDIRECT}, follow_redirects=False)
        self.assertEqual(response.status_code, 307)
        return parse_qs(urlsplit(response.headers['location']).query)['state'][0]

    def test_web_login_has_no_state(self):
        response = self.client.get('/auth/kakao', follow_redirects=False)
        self.assertNotIn('state', parse_qs(urlsplit(response.headers['location']).query))

    def test_unlisted_app_redirect_is_rejected(self):
        response = self.client.get('/auth/kakao', params={'app_redirect': 'https://evil.invalid/'}, follow_redirects=False)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.redis.values, {})

    def test_cancelled_app_login_returns_to_app(self):
        state = self.start_app_login()
        response = self.client.get('/auth/kakao/callback', params={'state': state}, follow_redirects=False)
        self.assertEqual(app_location(response), f'{APP_REDIRECT}?error=login_cancelled')
        # state는 1회용입니다.
        self.assertEqual(self.redis.values, {})

    def test_cancelled_web_login_returns_to_front(self):
        response = self.client.get('/auth/kakao/callback', follow_redirects=False)
        self.assertEqual(response.headers['location'], 'http://localhost:3000/login')

    def test_provider_made_state_is_treated_as_web_login(self):
        # 네이버는 웹 로그인에도 자체 state 를 돌려줍니다. 앱 state(app. 접두사)가 아니면 웹 로그인으로 처리합니다.
        response = self.client.get('/auth/kakao/callback', params={'state': 'naver-made-state'}, follow_redirects=False)
        self.assertEqual(response.headers['location'], 'http://localhost:3000/login')

    def test_used_state_is_not_treated_as_web_login(self):
        state = self.start_app_login()
        self.client.get('/auth/kakao/callback', params={'state': state}, follow_redirects=False)
        # 같은 state로 다시 열면 웹 로그인 화면으로 보내지 않고 만료 안내를 보여줍니다.
        response = self.client.get('/auth/kakao/callback', params={'state': state}, follow_redirects=False)
        self.assertEqual(response.status_code, 400)
        self.assertNotIn('location', response.headers)

    def test_existing_member_gets_one_time_login_code(self):
        state = self.start_app_login()
        tokens = JwtTokenDTO(access_token='test-access', refresh_token='test-refresh')
        with patch.object(self.auth, 'social_login_or_none', AsyncMock(return_value=tokens)):
            app_redirect = asyncio.run(self.auth.pop_app_redirect(state))
            redirect = asyncio.run(_handle_social_login(
                {'user_email': 'test@example.invalid', 'user_provider': 'KAKAO', 'user_provider_id': '1'},
                self.auth, app_redirect))
        location = app_location(redirect)
        self.assertTrue(location.startswith(APP_REDIRECT))
        self.assertNotIn('test-access', app_location(redirect))
        self.assertNotIn('set-cookie', redirect.headers)
        login_code = parse_qs(urlsplit(location).query)['login_code'][0]

        response = self.client.post('/auth/app/token', json={'login_code': login_code})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['data'], {'access_token': 'test-access', 'refresh_token': 'test-refresh'})
        # 같은 코드는 다시 쓸 수 없습니다.
        self.assertEqual(self.client.post('/auth/app/token', json={'login_code': login_code}).status_code, 401)

    def test_new_member_returns_pending_token_to_app(self):
        with patch.object(self.auth, 'social_login_or_none', AsyncMock(return_value=None)):
            redirect = asyncio.run(_handle_social_login(
                {'user_email': 'test@example.invalid', 'user_provider': 'KAKAO', 'user_provider_id': '1'},
                self.auth, APP_REDIRECT))
        query = parse_qs(urlsplit(app_location(redirect)).query)
        self.assertTrue(app_location(redirect).startswith(APP_REDIRECT))
        self.assertIn('pending_token', query)
        self.assertEqual(query['user_email'], ['test@example.invalid'])

    def test_bearer_token_is_accepted(self):
        token = generate_access_token(UserClaimDTO(id=7, user_provider='KAKAO'))
        response = self.client.get('/users/me', headers={'Authorization': f'Bearer {token}'})
        self.assertEqual(response.status_code, 200)
        self.users.get_user_by_id.assert_awaited_once_with(7)

    def test_blacklisted_bearer_token_is_rejected(self):
        token = generate_access_token(UserClaimDTO(id=7, user_provider='KAKAO'))
        self.redis.values[f'{TOKEN_BLACKLIST_PREFIX}{token}'] = 'blacklisted'
        response = self.client.get('/users/me', headers={'Authorization': f'Bearer {token}'})
        self.assertEqual(response.status_code, 401)

    def test_app_refresh_rejects_unknown_token(self):
        self.assertEqual(self.client.post('/auth/app/refresh', json={'refresh_token': 'invalid'}).status_code, 401)


if __name__ == '__main__':
    unittest.main()
