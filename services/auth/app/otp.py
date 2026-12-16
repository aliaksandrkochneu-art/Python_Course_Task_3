import hmac
from secrets import randbelow
from uuid import UUID, uuid4

from redis.asyncio import Redis
from redis.exceptions import WatchError

OTP_TTL = 300
MAX_ATTEMPTS = 5
ISSUE_INTERVAL = 30


class OTPStore:
    def __init__(self, redis: Redis, key: str) -> None:
        self.redis = redis
        self.key = key.encode()

    def digest(self, challenge: UUID, code: str) -> str:
        return hmac.digest(self.key, f"otp:{challenge}:{code}".encode(), "sha256").hex()

    async def issue(self, user_id: UUID) -> tuple[UUID, str] | None:
        allowed = await self.redis.set(f"otp:issue:{user_id}", "1", nx=True, ex=ISSUE_INTERVAL)
        if not allowed:
            return None
        challenge = uuid4()
        code = f"{randbelow(1_000_000):06d}"
        value = f"{user_id}:{self.digest(challenge, code)}:{MAX_ATTEMPTS}"
        await self.redis.set(f"otp:challenge:{challenge}", value, ex=OTP_TTL)
        return challenge, code

    async def revoke(self, challenge: UUID) -> None:
        await self.redis.delete(f"otp:challenge:{challenge}")

    async def verify(self, challenge: UUID, code: str) -> UUID | None:
        key = f"otp:challenge:{challenge}"
        supplied = self.digest(challenge, code)
        async with self.redis.pipeline() as transaction:
            while True:
                try:
                    await transaction.watch(key)
                    value = await transaction.get(key)
                    if value is None:
                        return None
                    entry = value.decode() if isinstance(value, bytes) else value
                    user_id, expected, remaining = entry.split(":")
                    valid = hmac.compare_digest(supplied, expected)
                    transaction.multi()  # type: ignore[no-untyped-call]
                    if valid or int(remaining) == 1:
                        transaction.delete(key)
                    else:
                        transaction.set(
                            key, f"{user_id}:{expected}:{int(remaining) - 1}", keepttl=True, xx=True
                        )
                    result = await transaction.execute()
                    return UUID(user_id) if valid and result[0] == 1 else None
                except WatchError:
                    continue
