import secrets

from collections.abc import Callable
from collections.abc import Coroutine
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from typing import Annotated
from typing import Any
from typing import Literal
from uuid import UUID

from argon2 import PasswordHasher
from fastapi import Depends
from pydantic import ValidationError

from src.core.config import config
from src.database.enums import UserStatus
from src.database.repository import BookingParticipantRepository
from src.database.repository import OfficeRepository
from src.database.repository import UserRepository
from src.database.repository.postgres.user.dtos import User
from src.exceptions import AccountDisabled
from src.exceptions import ClientError
from src.exceptions import EmailAlreadyExists
from src.exceptions import InvalidCode
from src.exceptions import InvalidCredentials
from src.exceptions import InvalidSessionData
from src.exceptions import InvalidSessionType
from src.exceptions import InvalidToken
from src.exceptions import NotFound
from src.exceptions import PasswordLoginUnavailable
from src.exceptions import SessionExpired
from src.integrations.redis import RedisClient
from src.services.auth.models import AuthRedisPrefixes
from src.services.auth.models import AuthSession
from src.services.auth.models import JWTToken
from src.services.auth.models import JWTTokens
from src.services.auth.models import SessionTypes
from src.services.security import JWTHandler
from src.services.ses import YandexSESService


class AuthService:
    def __init__(  # noqa: PLR0913, PLR0917
        self,
        users_repository: Annotated[UserRepository, Depends(UserRepository)],
        participant_repository: Annotated[BookingParticipantRepository, Depends(BookingParticipantRepository)],
        email_service: Annotated[YandexSESService, Depends(YandexSESService)],
        redis_cache: Annotated[RedisClient, Depends(RedisClient)],
        jwt_handler: Annotated[JWTHandler, Depends(JWTHandler)],
        offices: Annotated[OfficeRepository, Depends(OfficeRepository)],
    ):
        self._users_repository = users_repository
        self._participant_repository = participant_repository
        self._email_service = email_service
        self._redis_cache = redis_cache
        self._password_hasher = PasswordHasher()
        self._jwt = jwt_handler
        self._offices = offices

    @staticmethod
    def _assert_password_login_allowed(user: User) -> None:
        """
        Reject a password login that cannot succeed, with a reason the user can act on.

        Two accounts have no password: one created by signing in with Google, and an ``invited``
        placeholder created when somebody added the address to a booking. Both would otherwise
        fail as "invalid credentials", which is true but unhelpful.
        """
        if user.status is UserStatus.disabled:
            raise AccountDisabled

        if user.password_hash is None:
            if user.status is UserStatus.invited:
                raise PasswordLoginUnavailable(
                    message='You were invited to a booking but have not finished registration yet'
                )

            raise PasswordLoginUnavailable

    @staticmethod
    def _generate_code() -> str:
        return f'{secrets.randbelow(1_000_000):06d}'

    @staticmethod
    def _get_expires_at() -> datetime:
        return datetime.now(UTC) + timedelta(seconds=config.AUTH_CACHE_TTL)

    @staticmethod
    def _get_register_redis_key(email: str) -> str:
        return f'{AuthRedisPrefixes.registration_prefix}:{email}'

    @staticmethod
    def _get_login_redis_key(email: str) -> str:
        return f'{AuthRedisPrefixes.login_prefix}:{email}'

    @staticmethod
    def _get_password_reset_redis_key(email: str) -> str:
        return f'{AuthRedisPrefixes.password_reset_prefix}:{email}'

    async def _reserve_email(self, email: str) -> None:
        wait = await self._redis_cache.reserve_auth_email(email)
        if wait:
            raise ClientError(
                message=f'Повторный запрос кода доступен через {wait} сек.',
                code='code_rate_limited',
                http_code=429,
            )

    async def _consume_session(self, key: str, code: str, operation: SessionTypes) -> AuthSession:
        status, data = await self._redis_cache.consume_auth_code(key, code)
        if status == 'expired':
            raise SessionExpired
        if status == 'exhausted':
            raise ClientError(
                message='Код аннулирован после 5 неверных попыток. Запросите новый.', code='code_attempts_exhausted'
            )
        if status != 'ok':
            raise InvalidCode
        try:
            session = AuthSession.model_validate(data)
        except ValidationError as exc:
            raise InvalidSessionData from exc
        if session.type != operation:
            raise InvalidSessionType
        if session.expires_at <= datetime.now(UTC):
            raise SessionExpired
        return session

    async def _validate_office(self, office_id: UUID | None) -> None:
        if office_id is not None:
            office = await self._offices.get_by_id(office_id)
            if office is None or not office.is_active:
                raise NotFound(message='Выбранный офис не найден или отключён.')

    # --------- REGISTER ---------
    async def start_registration(
        self,
        email: str,
        password: str,
        full_name: str | None = None,
        office_id: UUID | None = None,
    ) -> None:
        """
        Begin registration, which is also how an invited placeholder becomes a real account.

        An existing ``invited`` row is not a conflict: that address was added to a booking before
        it had an account, and this is the person claiming it.
        """
        redis_key = self._get_register_redis_key(email)
        existing = await self._users_repository.get_by_email(email=email)

        if existing is not None:
            if existing.status is UserStatus.disabled:
                raise AccountDisabled

            if existing.status is not UserStatus.invited:
                raise EmailAlreadyExists

        await self._validate_office(office_id)
        await self._reserve_email(email)

        hashed_password = self._password_hasher.hash(password)
        code = self._generate_code()

        session = AuthSession(
            type=SessionTypes.register,
            email=email,
            password=hashed_password,
            code=code,
            expires_at=self._get_expires_at(),
            full_name=full_name,
            office_id=office_id,
        )
        await self._redis_cache.set(redis_key, session.model_dump(), expire=config.AUTH_CACHE_TTL)
        await self._email_service.send_verification_email(user_email=email, token=code)

    async def complete_registration(
        self,
        email: str,
        password: str,
        code: str,
    ) -> JWTTokens:
        redis_key = self._get_register_redis_key(email)
        session = await self._consume_session(redis_key, code, SessionTypes.register)
        try:
            self._password_hasher.verify(session.password, password)
        except Exception as exc:
            raise InvalidCredentials from exc
        await self._validate_office(session.office_id)

        existing = await self._users_repository.get_by_email(email=email)

        if existing is not None and existing.status is not UserStatus.invited:
            raise EmailAlreadyExists

        if existing is not None:
            existing.password_hash = session.password
            existing.status = UserStatus.active
            existing.full_name = session.full_name or existing.full_name
            existing.office_id = session.office_id or existing.office_id
            user = await self._users_repository.update(existing)
        else:
            user = await self._users_repository.create(
                entity=User(
                    email=email,
                    password_hash=session.password,
                    full_name=session.full_name,
                    office_id=session.office_id,
                ),
            )

        # Attach any invitation that was addressed to this email before the account existed.
        await self._participant_repository.link_user_by_email(user.email, user.identifier)

        return await self._create_tokens(user.identifier)

    # --------- LOGIN ---------
    async def start_login(
        self,
        email: str,
        password: str,
    ) -> None:
        redis_key = self._get_login_redis_key(email)
        user = await self._users_repository.get_by_email(email=email)
        if not user:
            raise InvalidCredentials

        self._assert_password_login_allowed(user)

        try:
            self._password_hasher.verify(user.password_hash, password)
        except Exception as exc:
            raise InvalidCredentials from exc

        await self._reserve_email(email)

        code = self._generate_code()
        session = AuthSession(
            type=SessionTypes.login,
            email=email,
            code=code,
            expires_at=self._get_expires_at(),
        )
        await self._redis_cache.set(redis_key, session.model_dump(), expire=config.AUTH_CACHE_TTL)
        await self._email_service.send_verification_email(user_email=email, token=code)

    async def complete_login(
        self,
        email: str,
        password: str,
        code: str,
    ) -> JWTTokens:
        redis_key = self._get_login_redis_key(email)
        await self._consume_session(redis_key, code, SessionTypes.login)

        user = await self._users_repository.get_by_email(email=email)
        if not user:
            raise NotFound(message='User not found')

        self._assert_password_login_allowed(user)

        try:
            self._password_hasher.verify(user.password_hash, password)
        except Exception as exc:
            raise InvalidCredentials from exc

        return await self._create_tokens(user.identifier)

    # --------- RESET PASSWORD ---------
    async def start_password_reset(
        self,
        email: str,
        new_password: str,
    ) -> None:
        redis_key = self._get_password_reset_redis_key(email)
        await self._reserve_email(email)
        new_hashed = self._password_hasher.hash(new_password)
        user = await self._users_repository.get_by_email(email=email)
        # Match the success response for unknown/disabled addresses; never disclose membership.
        if user is None or user.status is UserStatus.disabled:
            return
        code = self._generate_code()

        session = AuthSession(
            type=SessionTypes.reset_password,
            email=email,
            password=new_hashed,
            code=code,
            expires_at=self._get_expires_at(),
        )
        await self._redis_cache.set(redis_key, session.model_dump(), expire=config.AUTH_CACHE_TTL)
        await self._email_service.send_verification_email(user_email=email, token=code)

    async def complete_password_reset(
        self,
        email: str,
        password: str,
        code: str,
    ) -> JWTTokens:
        redis_key = self._get_password_reset_redis_key(email)
        session = await self._consume_session(redis_key, code, SessionTypes.reset_password)
        try:
            self._password_hasher.verify(session.password, password)
        except Exception as exc:
            raise InvalidCredentials from exc
        user = await self._users_repository.get_by_email(email=email, for_update=True)
        if user is None or user.status is UserStatus.disabled:
            raise InvalidCredentials
        user.auth_version += 1

        user.password_hash = session.password

        # Setting a password is also a valid way for an invited placeholder, or for a
        # Google-only account, to gain password access.
        if user.status is UserStatus.invited:
            user.status = UserStatus.active
            await self._participant_repository.link_user_by_email(user.email, user.identifier)

        await self._users_repository.update(user)

        return await self._create_tokens(user.identifier)

    # --------- TWO-FACTOR DISPATCHER ---------
    async def complete_operation(
        self,
        operation: Literal['register', 'login', 'reset_password'],
        email: str,
        password: str,
        code: str,
    ) -> JWTTokens:
        mapping: dict[str, Callable[[str, str, str], Coroutine[Any, Any, JWTTokens]]] = {
            'register': self.complete_registration,
            'login': self.complete_login,
            'reset_password': self.complete_password_reset,
        }
        method = mapping.get(operation)
        if not method:
            raise ClientError(message='Invalid operation', code='invalid_operation')

        return await method(email, password, code)

    # --------- TOKENS ---------
    async def _create_tokens(self, user_id: UUID) -> JWTTokens:
        user = await self._users_repository.get_by_id(user_id)
        if user is None or not user.can_log_in:
            raise InvalidToken
        access_token, access_exp = self._jwt.get_access_token(user_id=user_id, auth_version=user.auth_version)
        refresh_token, refresh_exp = self._jwt.get_refresh_token(user_id=user_id, auth_version=user.auth_version)
        return JWTTokens(
            access=JWTToken(token=access_token, expires_at=access_exp),
            refresh=JWTToken(token=refresh_token, expires_at=refresh_exp),
        )

    async def refresh_tokens(self, refresh_token: str) -> JWTTokens:
        user, _, token_type = await self.verify_token(refresh_token)
        if token_type != 'refresh':
            raise InvalidToken
        return await self._create_tokens(user.identifier)

    async def verify_token(self, token: str) -> tuple[User, datetime, str]:
        payload = self._jwt.decode_token(token)
        try:
            user_id = UUID(payload['sub'])
            expiration = self._jwt.get_token_expiration(token)
        except (KeyError, ValueError, TypeError, OverflowError) as exc:
            raise InvalidToken from exc
        if expiration <= datetime.now(UTC):
            raise InvalidToken
        user = await self._users_repository.get_by_id(user_id)
        if user is None or not user.can_log_in or payload.get('ver', 0) != user.auth_version:
            raise InvalidToken
        return user, expiration, payload.get('type', 'access')
