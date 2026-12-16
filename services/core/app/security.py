from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from typing import Annotated, Literal
from uuid import UUID

import jwt
from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jwt.exceptions import InvalidTokenError

from app.common import DomainError
from app.config import Settings

type Role = Literal["user", "moderator", "admin"]
Bearer = Annotated[HTTPAuthorizationCredentials | None, Depends(HTTPBearer(auto_error=False))]


@dataclass(frozen=True)
class Principal:
    user_id: UUID
    role: Role


class Security:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    async def authenticate(self, bearer: Bearer) -> Principal:
        unauthorized = DomainError(
            401, "invalid_token", "A valid bearer token is required", {"WWW-Authenticate": "Bearer"}
        )
        if bearer is None:
            raise unauthorized
        try:
            claims = jwt.decode(
                bearer.credentials,
                self.settings.jwt_secret.get_secret_value(),
                algorithms=["HS256"],
                issuer=self.settings.jwt_issuer,
                audience=self.settings.jwt_audience,
                options={"require": ["sub", "role", "exp", "iss", "aud"]},
            )
            subject = UUID(claims["sub"])
        except (InvalidTokenError, ValueError, TypeError):
            raise unauthorized from None
        role = claims["role"]
        if role not in ("user", "moderator", "admin"):
            raise unauthorized
        return Principal(user_id=subject, role=role)

    def require_roles(self, *roles: Role) -> Callable[..., Coroutine[object, object, Principal]]:
        authenticated = Depends(self.authenticate)

        async def guard(principal: Principal = authenticated) -> Principal:
            if principal.role not in roles:
                raise DomainError(403, "forbidden", "Insufficient permissions")
            return principal

        return guard
