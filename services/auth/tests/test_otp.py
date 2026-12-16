import asyncio
from collections.abc import AsyncIterator
from uuid import uuid4

import pytest
from fakeredis import FakeAsyncRedis

from app.otp import MAX_ATTEMPTS, OTP_TTL, OTPStore


@pytest.fixture
async def store() -> AsyncIterator[OTPStore]:
    async with FakeAsyncRedis(decode_responses=True) as redis:
        yield OTPStore(redis, "test-otp-key")


async def test_correct_code_is_single_use(store: OTPStore) -> None:
    user = uuid4()
    issued = await store.issue(user)
    assert issued is not None
    challenge, code = issued
    results = await asyncio.gather(store.verify(challenge, code), store.verify(challenge, code))
    assert results.count(user) == 1
    assert results.count(None) == 1


async def test_wrong_code_preserves_challenge_and_expiration(store: OTPStore) -> None:
    user = uuid4()
    issued = await store.issue(user)
    assert issued is not None
    challenge, code = issued
    wrong_code = "000000" if code != "000000" else "000001"
    assert await store.verify(challenge, wrong_code) is None
    assert 0 < await store.redis.ttl(f"otp:challenge:{challenge}") <= OTP_TTL
    assert await store.verify(challenge, code) == user


async def test_expired_code_is_rejected(store: OTPStore) -> None:
    issued = await store.issue(uuid4())
    assert issued is not None
    challenge, code = issued
    assert await store.redis.pexpire(f"otp:challenge:{challenge}", 0)
    assert await store.verify(challenge, code) is None


async def test_attempt_limit_and_issue_cooldown(store: OTPStore) -> None:
    user = uuid4()
    issued = await store.issue(user)
    assert issued is not None
    assert await store.issue(user) is None
    challenge, code = issued
    wrong_code = "000000" if code != "000000" else "000001"
    for _ in range(MAX_ATTEMPTS):
        assert await store.verify(challenge, wrong_code) is None
    assert await store.verify(challenge, code) is None
