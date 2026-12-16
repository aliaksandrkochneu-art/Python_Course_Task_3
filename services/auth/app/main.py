import asyncio
import smtplib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from typing import Annotated, Literal
from uuid import UUID

import jwt
import structlog
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import APIRouter, FastAPI
from pydantic import BaseModel, EmailStr, Field, SecretStr
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.common import DomainError, install_error_handlers
from app.config import Settings
from app.models import User
from app.otp import OTPStore

log = structlog.get_logger()
password_hasher = PasswordHasher()


class Credentials(BaseModel):
    email: EmailStr
    password: Annotated[SecretStr, Field(min_length=8, max_length=128)]


class RegisteredUser(BaseModel):
    id: UUID
    email: str
    role: str


class Challenge(BaseModel):
    challenge_id: UUID


class OTPVerification(Challenge):
    code: Annotated[str, Field(pattern=r"^[0-9]{6}$")]


class AccessToken(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = Field(default="bearer")


def send_code(settings: Settings, email: str, code: str) -> None:
    message = EmailMessage()
    message["From"] = settings.smtp_sender
    message["To"] = email
    message["Subject"] = "Your sign-in code"
    message.set_content(f"Your sign-in code is {code}. It expires in five minutes.")
    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=5) as smtp:
        smtp.send_message(message)


def create_app(settings: Settings | None = None) -> FastAPI:
    config = settings or Settings()  # type: ignore[call-arg]
    key = config.jwt_secret.get_secret_value()
    engine = create_async_engine(config.database_url, pool_pre_ping=True, hide_parameters=True)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    redis = Redis.from_url(config.redis_url, decode_responses=True, socket_timeout=2)
    otp = OTPStore(redis, key)
    dummy_hash = password_hasher.hash("dummy-password-for-nonexistent-users")  # noqa: S106

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await redis.aclose()
            await engine.dispose()

    structlog.configure(
        processors=[
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.JSONRenderer(),
        ]
    )
    app = FastAPI(
        title="Auth",
        docs_url="/auth/docs",
        openapi_url="/auth/openapi.json",
        redoc_url=None,
        lifespan=lifespan,
    )
    install_error_handlers(app)
    router = APIRouter(prefix="/auth")

    @router.post("/register", status_code=201)
    async def register(credentials: Credentials) -> RegisteredUser:
        password_hash = await asyncio.to_thread(
            password_hasher.hash, credentials.password.get_secret_value()
        )
        user = User(email=credentials.email.casefold(), password_hash=password_hash)
        try:
            async with sessions.begin() as session:
                session.add(user)
        except IntegrityError:
            log.info("register", outcome="duplicate")
            raise DomainError(409, "email_taken", "Email is already registered") from None
        log.info("register", outcome="success", user_id=str(user.id))
        return RegisteredUser(id=user.id, email=user.email, role=user.role)

    @router.post("/login", status_code=202)
    async def login(credentials: Credentials) -> Challenge:
        async with sessions() as session:
            user = await session.scalar(
                select(User).where(User.email == credentials.email.casefold())
            )
        try:
            await asyncio.to_thread(
                password_hasher.verify,
                user.password_hash if user else dummy_hash,
                credentials.password.get_secret_value(),
            )
        except VerifyMismatchError:
            user = None
        if user is None:
            log.info("login", outcome="invalid_credentials")
            raise DomainError(401, "invalid_credentials", "Invalid email or password")
        try:
            issued = await otp.issue(user.id)
        except RedisError:
            log.info("otp_issue", outcome="unavailable")
            raise DomainError(503, "otp_unavailable", "OTP service unavailable") from None
        if issued is None:
            log.info("otp_issue", outcome="rate_limited")
            raise DomainError(429, "otp_rate_limited", "Wait before requesting another code")
        challenge, code = issued
        try:
            await asyncio.to_thread(send_code, config, user.email, code)
        except (OSError, smtplib.SMTPException):
            log.info("otp_issue", outcome="delivery_failed")
            try:
                await otp.revoke(challenge)
            except RedisError:
                log.info("otp_revoke", outcome="unavailable")
            raise DomainError(503, "otp_unavailable", "Could not deliver the code") from None
        log.info("otp_issue", outcome="sent", user_id=str(user.id))
        return Challenge(challenge_id=challenge)

    @router.post("/otp/verify")
    async def verify(request: OTPVerification) -> AccessToken:
        try:
            user_id = await otp.verify(request.challenge_id, request.code)
        except RedisError:
            log.info("otp_verify", outcome="unavailable")
            raise DomainError(503, "otp_unavailable", "OTP service unavailable") from None
        async with sessions() as session:
            user = await session.get(User, user_id) if user_id else None
        if user is None:
            log.info("otp_verify", outcome="invalid")
            log.info("login", outcome="invalid_otp")
            raise DomainError(401, "invalid_otp", "Invalid or expired code")
        token = jwt.encode(
            {
                "sub": str(user.id),
                "role": user.role,
                "iss": config.jwt_issuer,
                "aud": config.jwt_audience,
                "exp": datetime.now(UTC) + timedelta(seconds=config.jwt_ttl_seconds),
            },
            key,
            algorithm="HS256",
        )
        log.info("otp_verify", outcome="success", user_id=str(user.id))
        log.info("login", outcome="success", user_id=str(user.id))
        return AccessToken(access_token=token)

    @app.get("/health", include_in_schema=False)
    @router.get("/health", include_in_schema=False)
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/ready", include_in_schema=False)
    @router.get("/ready", include_in_schema=False)
    async def ready() -> dict[str, str]:
        try:
            async with asyncio.timeout(2), engine.connect() as connection:
                await connection.execute(text("SELECT 1 FROM users LIMIT 1"))
                await redis.ping()
        except (TimeoutError, SQLAlchemyError, RedisError, OSError):
            raise DomainError(503, "not_ready", "Dependencies are unavailable") from None
        return {"status": "ready"}

    app.include_router(router)
    return app
