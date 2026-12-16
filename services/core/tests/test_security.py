from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import jwt
import pytest
from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr

from app.common import install_error_handlers
from app.config import Settings
from app.main import create_app
from app.security import Principal, Security

KEY = "test-key-for-guard-validation-123456"
SETTINGS = Settings(database_url="postgresql+asyncpg://localhost/core", jwt_secret=SecretStr(KEY))


def token(
    role: str, *, key: str = KEY, seconds: int = 60, audience: str = SETTINGS.jwt_audience
) -> str:
    return jwt.encode(
        {
            "sub": str(uuid4()),
            "role": role,
            "iss": SETTINGS.jwt_issuer,
            "aud": audience,
            "exp": datetime.now(UTC) + timedelta(seconds=seconds),
        },
        key,
        algorithm="HS256",
    )


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    app = FastAPI()
    install_error_handlers(app)
    security = Security(SETTINGS)

    staff = Depends(security.require_roles("moderator", "admin"))

    @app.get("/moderation")
    async def moderation(
        principal: Principal = staff,
    ) -> dict[str, str]:
        return {"role": principal.role}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


@pytest.mark.parametrize(
    ("credential", "status"),
    [
        (None, 401),
        ("malformed", 401),
        (token("admin", seconds=-60), 401),
        (token("admin", key="wrong-key-for-guard-validation-123456"), 401),
        (token("admin", audience="another-service"), 401),
        (token("unrecognized"), 401),
        (token("user"), 403),
        (token("moderator"), 200),
        (token("admin"), 200),
    ],
)
async def test_role_guard_matrix(client: AsyncClient, credential: str | None, status: int) -> None:
    headers = {"Authorization": f"Bearer {credential}"} if credential else {}
    response = await client.get("/moderation", headers=headers)
    assert response.status_code == status
    if status == 401:
        assert response.headers["WWW-Authenticate"] == "Bearer"
        assert response.json()["error"]["code"] == "invalid_token"
    elif status == 403:
        assert response.json()["error"]["code"] == "forbidden"
    else:
        assert response.json()["role"] in ("moderator", "admin")


async def test_guards_are_wired_to_core_routes() -> None:
    async with AsyncClient(
        transport=ASGITransport(app=create_app(SETTINGS)), base_url="http://test"
    ) as client:
        response = await client.patch(f"/api/items/{uuid4()}", json={"stock": 1})
        assert response.status_code == 401
        response = await client.post(
            "/api/orders",
            json={"item_id": str(uuid4()), "quantity": 1},
            headers={"Authorization": f"Bearer {token('moderator')}"},
        )
        assert response.status_code == 403
