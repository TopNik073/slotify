import asyncio


# ruff: noqa: PLC0415
from unittest.mock import AsyncMock

import pytest

from src.database.enums import UserStatus
from src.exceptions import ClientError
from src.exceptions import InvalidCode
from src.exceptions import InvalidToken
from src.exceptions import NotFound
from src.exceptions import SessionExpired
from src.services.auth.service import AuthService


@pytest.mark.parametrize('operation', ['login', 'registration', 'password_reset'])
async def test_five_wrong_codes_invalidate_even_a_correct_sixth(auth_context, operation):
    ctx = auth_context
    if operation == 'registration':
        ctx.users.get_by_email.return_value = None
        await ctx.service.start_registration(ctx.user.email, 'new-password')
        complete = ctx.service.complete_registration
        password = 'new-password'
    elif operation == 'password_reset':
        await ctx.service.start_password_reset(ctx.user.email, 'new-password')
        complete = ctx.service.complete_password_reset
        password = 'new-password'
    else:
        await ctx.service.start_login(ctx.user.email, 'old-password')
        complete = ctx.service.complete_login
        password = 'old-password'
    code = ctx.email.send_verification_email.await_args.kwargs['token']
    wrong = '000001' if code == '000000' else '000000'
    for _ in range(4):
        with pytest.raises(InvalidCode):
            await complete(ctx.user.email, password, wrong)
    with pytest.raises(ClientError) as error:
        await complete(ctx.user.email, password, wrong)
    assert error.value.code == 'code_attempts_exhausted'
    with pytest.raises(SessionExpired):
        await complete(ctx.user.email, password, code)


async def test_cooldown_is_shared_between_operations_and_reports_wait(auth_context):
    ctx = auth_context
    await ctx.service.start_login(ctx.user.email, 'old-password')
    with pytest.raises(ClientError) as error:
        await ctx.service.start_password_reset(ctx.user.email, 'new-password')
    assert error.value.http_code == 429
    assert 'сек.' in error.value.message
    ctx.email.send_verification_email.assert_awaited_once()


async def test_sixth_email_within_hour_is_not_sent(auth_context):
    ctx = auth_context
    for _ in range(5):
        await ctx.service.start_login(ctx.user.email, 'old-password')
        # Advance beyond the cooldown while retaining the rolling hourly accounting.
        for key in await ctx.redis.keys('auth:mail:*:cooldown'):
            await ctx.redis.delete(key)
    with pytest.raises(ClientError) as error:
        await ctx.service.start_login(ctx.user.email, 'old-password')
    assert error.value.http_code == 429
    assert ctx.email.send_verification_email.await_count == 5


async def test_concurrent_mail_reservations_are_atomic(auth_context):
    results = await asyncio.gather(*(auth_context.cache.reserve_auth_email('user@example.com') for _ in range(20)))
    assert results.count(0) == 1
    assert all(value == 0 or value > 0 for value in results)


async def test_code_can_only_be_consumed_once_even_concurrently(auth_context):
    ctx = auth_context
    await ctx.service.start_login(ctx.user.email, 'old-password')
    code = ctx.email.send_verification_email.await_args.kwargs['token']
    results = await asyncio.gather(
        *(ctx.service.complete_login(ctx.user.email, 'old-password', code) for _ in range(2)), return_exceptions=True
    )
    assert sum(isinstance(value, SessionExpired) for value in results) == 1


async def test_password_reset_revokes_access_and_refresh_on_all_previous_sessions(auth_context):
    ctx = auth_context
    old = await ctx.service._create_tokens(ctx.user.id)  # noqa: SLF001
    await ctx.service.start_password_reset(ctx.user.email, 'new-password')
    code = ctx.email.send_verification_email.await_args.kwargs['token']
    new = await ctx.service.complete_password_reset(ctx.user.email, 'new-password', code)
    with pytest.raises(InvalidToken):
        await ctx.service.verify_token(old.access.token)
    with pytest.raises(InvalidToken):
        await ctx.service.refresh_tokens(old.refresh.token)
    assert (await ctx.service.verify_token(new.access.token))[0].id == ctx.user.id


async def test_disabled_user_cannot_refresh(auth_context):
    ctx = auth_context
    old = await ctx.service._create_tokens(ctx.user.id)  # noqa: SLF001
    ctx.user.status = UserStatus.disabled
    with pytest.raises(InvalidToken):
        await ctx.service.refresh_tokens(old.refresh.token)


async def test_unknown_reset_address_has_same_success_result_without_sending_mail(auth_context):
    ctx = auth_context
    ctx.users.get_by_email.return_value = None
    assert await ctx.service.start_password_reset('missing@example.com', 'new-password') is None
    ctx.email.send_verification_email.assert_not_awaited()


async def test_nonexistent_office_is_rejected_before_sending_registration_code(auth_context):
    from uuid import uuid4

    ctx = auth_context
    ctx.users.get_by_email.return_value = None
    ctx.offices.get_by_id.return_value = None
    with pytest.raises(NotFound):
        await ctx.service.start_registration(ctx.user.email, 'new-password', office_id=uuid4())
    ctx.email.send_verification_email.assert_not_awaited()


def test_code_uses_cryptographic_generator_and_keeps_leading_zeroes(monkeypatch):
    generator = lambda maximum: 7
    monkeypatch.setattr('src.services.auth.service.secrets.randbelow', generator)
    assert AuthService._generate_code() == '000007'  # noqa: SLF001


async def test_unverified_google_address_cannot_be_linked(auth_context):
    from src.exceptions import GoogleAuthFailed
    from src.integrations.google.entities import GoogleUserInfo
    from src.services.auth.google import GoogleAuthService

    ctx = auth_context
    service = GoogleAuthService(ctx.users, ctx.participants, AsyncMock(), AsyncMock(), ctx.cache, ctx.jwt)
    with pytest.raises(GoogleAuthFailed):
        await service._resolve_user(GoogleUserInfo(sub='external', email=ctx.user.email, email_verified=False))  # noqa: SLF001
    ctx.users.get_by_email.assert_not_awaited()
    ctx.users.get_by_google_sub.assert_not_awaited()
