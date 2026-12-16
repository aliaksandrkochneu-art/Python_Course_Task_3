from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    database_url: str
    jwt_secret: SecretStr
    jwt_issuer: str = "kickstart-auth"
    jwt_audience: str = "kickstart-core"
    jwt_ttl_seconds: int = Field(default=900, gt=0)
    redis_url: str
    smtp_host: str
    smtp_port: int = 1025
    smtp_sender: str = "auth@example.com"

    @field_validator("jwt_secret")
    @classmethod
    def validate_key(cls, key: SecretStr) -> SecretStr:
        if len(key.get_secret_value().encode()) < 32:
            raise ValueError("JWT secret must be at least 32 bytes")
        return key
