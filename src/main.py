from fastapi import FastAPI
from sqlalchemy import text
from app.infrastructure.hospital_csv_data import seed_hospitals_if_empty
from app.infrastructure.dummy_data import seed_dummy_data_if_empty
from app.security.cors import setup_cors
from app.security.security_headers import set_up_security
from contextlib import asynccontextmanager
from app.infrastructure.postgresql import engine, Base
from app.infrastructure.pregnancy_baseline_upgrade import upgrade_pregnancy_baselines
from app.infrastructure.redis import start_redis_client
from app.infrastructure.s3 import start_s3_client
import app.model
from app.api.support import router as support_router  # 지원 정책 API (테이블 등록 포함)
from app.api import admin_api, doctor_auth_api, ai_api, auth_api, map_api, prenatal_record_api, user_api, doctor_api, babyshop_api, community_api, pregnancy_api, s3_api
from app.api.shop import router as shop_router
from app.api.main_api import router as main_router
from app.api.calender_api import router as calender_router
from app.api.symptom_api import router as symptom_router
from app.api.doctor_patient_api import doctor_router, mother_router
from app.api.doctor_record_api import router as doctor_record_router
from app.api.doctor_appointment_api import router as doctor_appointment_router
from app.api.doctor_sharing_api import doctor_router as sharing_doctor_router, user_router as sharing_user_router
from app.api.clinical_record_access_api import doctor_router as access_doctor_router, user_router as access_user_router
from app.service.appointment_reminder_service import run_appointment_reminders
from app.service.support.support_scheduler_service import run_support_scheduler

@asynccontextmanager
async def lifespan(app: FastAPI):
    # 비동기 연결
    async with engine.begin() as conn:
        # CSV 수동 입력과 서버 동시 시작을 같은 잠금으로 직렬화합니다.
        await conn.execute(text("SELECT pg_advisory_xact_lock(20261201,3)"))
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(upgrade_pregnancy_baselines)
        # 기존 검진 테이블에도 비공개 메모 칸을 추가합니다.
        await conn.execute(text("ALTER TABLE prenatal_records ADD COLUMN IF NOT EXISTS pren_record_private_memo TEXT"))
        seeded = await seed_hospitals_if_empty(conn)
        if seeded:
            print(f"병원 초기 데이터 입력 완료: {seeded:,}행")
        # 더미 데이터는 실패해도 서버 시작을 막지 않는다 (savepoint 로 그 부분만 롤백).
        try:
            async with conn.begin_nested():
                dummy_users, dummy_posts = await seed_dummy_data_if_empty(conn)
            if dummy_users:
                print(f"더미 데이터 입력 완료: 회원 {dummy_users}명, 게시글 {dummy_posts}개")
        except Exception as e:
            print(f"더미 데이터 입력 건너뜀 (마이그레이션 적용 여부를 확인하세요): {e.__class__.__name__}: {str(e).splitlines()[0]}")
        print("PostgreSQL 연결 성공!")

    async with start_redis_client(app):
        print("Redis 연결 성공!")

        async with start_s3_client(app):
            print("S3 연결 성공!")

            async with run_appointment_reminders(), run_support_scheduler():  # 지원 정책 자동 수집
                yield

app = FastAPI(
    lifespan=lifespan,
    title="Fast API Service",
    description="파이썬 백엔드 구축!😎",
    version="1.0.0",
    docs_url="/docs", # Swagger
    redoc_url="/redoc"
)

setup_cors(app) 
set_up_security(app)


@app.middleware("http")
async def limit_doctor_application(request, call_next):
    if request.url.path == "/doctors/auth/apply":
        try:
            length = int(request.headers.get("content-length", "0"))
        except ValueError:
            length = 6 * 1024 * 1024 + 1
        if length > 6 * 1024 * 1024:
            from fastapi.responses import JSONResponse
            return JSONResponse({"detail": "첨부파일 크기를 확인해 주세요."}, status_code=413)
    return await call_next(request)

@app.get("/")
def health_check():
    return {"message": "Hello World"}

# 웹 메인 페이지 조회 (GET /main)
app.include_router(main_router, prefix="/main", tags=["main"])
app.include_router(ai_api.router, prefix="/ai", tags=["AI"])
app.include_router(auth_api.router, prefix="/auth", tags=["auth"])
app.include_router(map_api.router, prefix="/maps", tags=["maps"])
app.include_router(prenatal_record_api.router, prefix="/prenatal-records", tags=["prenatal"])
app.include_router(user_api.router, prefix="/users", tags=["users"])
app.include_router(doctor_api.router, prefix="/doctors", tags=["doctors"])
app.include_router(babyshop_api.router, prefix="/babyshop", tags=["babyshop"])
app.include_router(shop_router, prefix="/babyshop", tags=["babyshop"])
app.include_router(community_api.router, prefix="/communities", tags=["communities"])
app.include_router(pregnancy_api.router, prefix="/pregnancies", tags=["pregnancies"])
app.include_router(calender_router, prefix="/pregnancies", tags=["calenders"])
app.include_router(symptom_router, prefix="/pregnancies", tags=["symptoms"])
app.include_router(s3_api.router, prefix="/s3", tags=["s3"])
# 일반 회원 OAuth와 별도로 의료진 전용 로그인·콜백을 제공합니다.
app.include_router(doctor_auth_api.router, prefix="/doctors/auth", tags=["doctor-auth"])
app.include_router(admin_api.router, prefix="/admin", tags=["admin"])
app.include_router(support_router)
app.include_router(doctor_router, prefix="/doctors/auth/workspace", tags=["doctor-patients"])
app.include_router(mother_router, prefix="/pregnancies", tags=["care-requests"])
app.include_router(doctor_record_router, prefix="/doctors/auth/workspace", tags=["doctor-records"])
app.include_router(doctor_appointment_router, prefix="/doctors/auth/workspace", tags=["doctor-appointments"])
app.include_router(sharing_doctor_router, prefix="/doctors/auth/workspace", tags=["doctor-shared-context"])
app.include_router(sharing_user_router, prefix="/pregnancies", tags=["pregnancy-sharing"])
app.include_router(access_doctor_router, prefix="/doctors/auth/workspace", tags=["clinical-record-access"])
app.include_router(access_user_router, prefix="/pregnancies", tags=["maternal-record-access"])
