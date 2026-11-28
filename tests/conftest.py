"""Unit tests use dummy settings and isolated in-memory Redis, never production services."""
# ruff: noqa: PLC0415

import base64
import os

from datetime import UTC
from datetime import datetime
from datetime import time
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

# Use dummy settings before imports, independently of the developer's real credentials.
# Integration services are selected only through TEST_DATABASE_URL / TEST_REDIS_URL.
for key, value in {
    'DEBUG': 'false',
    'DB_HOST': '127.0.0.1',
    'DB_PORT': '55439',
    'DB_USER': 'test',
    'DB_PASS': 'test',
    'DB_NAME': 'slotify_test',
    'REDIS_HOST': '127.0.0.1',
    'REDIS_PORT': '6399',
    'YC_POSTBOX_ACCESS_KEY': 'test',
    'YC_POSTBOX_SECRET_KEY': 'test',
    'MAIL_FROM': 'test@example.com',
    'JWT_SECRET': 'test-secret-not-for-production',
    'TOKEN_ENCRYPTION_KEY': base64.urlsafe_b64encode(b'0' * 32).decode(),
    'LOG_TO_FILE': 'false',
    'SQLALCHEMY_ECHO': 'false',
    'PUBLIC_BASE_URL': 'https://slotify.example',
    'GOOGLE_CREDENTIALS__REDIRECT_URI': 'https://slotify.example/api/v1/auth/google/callback',
    'GOOGLE_CREDENTIALS__CLIENT_ID': 'test',
    'GOOGLE_CREDENTIALS__CLIENT_SECRET': 'test',
}.items():
    os.environ[key] = value


@pytest.fixture
def booking_context():  # noqa: PLR0915
    from src.database.enums import EquipmentType
    from src.database.repository import Booking
    from src.database.repository import BookingParticipantRepository
    from src.database.repository import BookingRepository
    from src.database.repository import BookingSeriesRepository
    from src.database.repository import Equipment
    from src.database.repository import EquipmentRepository
    from src.database.repository import Office
    from src.database.repository import OfficeRepository
    from src.database.repository import Room
    from src.database.repository import RoomRepository
    from src.database.repository import User
    from src.database.repository import UserRepository
    from src.database.repository.postgres.booking_equipment import BookingEquipmentRepository
    from src.services.access import AccessService
    from src.services.booking import BookingService
    from src.services.google import CalendarService

    office = Office(
        id=uuid4(),
        name='Офис',
        city='Москва',
        timezone='Europe/Moscow',
        workdays=[1, 2, 3, 4, 5, 6, 7],
        opens_at=time(9),
        closes_at=time(20),
    )
    user = User(id=uuid4(), email='organizer@example.com')
    room = Room(id=uuid4(), office_id=office.id, name='Нева')
    other_room = Room(id=uuid4(), office_id=office.id, name='Волга')
    equipment = Equipment(id=uuid4(), office_id=office.id, name='Проектор', type=EquipmentType.projector)
    start = (datetime.now(UTC) + timedelta(days=3)).replace(hour=7, minute=0, second=0, microsecond=0)
    booking = Booking(
        id=uuid4(),
        title='Совещание',
        description='Обсуждение',
        organizer_id=user.id,
        office_id=office.id,
        room_id=room.id,
        starts_at=start,
        ends_at=start + timedelta(hours=1),
        google_event_id=uuid4().hex,
    )
    bookings = AsyncMock(spec=BookingRepository)
    bookings.get_by_id.return_value = bookings.get_for_update.return_value = booking
    bookings.update.side_effect = lambda value: value
    bookings.save_calendar_state.side_effect = lambda value: value
    bookings.find_room_conflicts.return_value = []
    bookings.list_in_range.return_value = [booking]
    bookings.future_for_organizer.return_value = []
    bookings.future_for_room.return_value = []
    bookings.has_unsynced_future.return_value = False
    rooms = AsyncMock(spec=RoomRepository)
    rooms.get_by_id.side_effect = lambda identifier: next((r for r in [room, other_room] if r.id == identifier), None)
    rooms.get_for_update.side_effect = rooms.get_by_id.side_effect
    rooms.get_by_ids.side_effect = lambda identifiers: [r for r in [room, other_room] if r.id in identifiers]
    rooms.list_rooms.return_value = [room, other_room]
    offices = AsyncMock(spec=OfficeRepository)
    offices.get_by_id.return_value = office
    items = AsyncMock(spec=EquipmentRepository)
    items.get_by_ids.side_effect = lambda identifiers: [equipment] if equipment.id in identifiers else []
    links = AsyncMock(spec=BookingEquipmentRepository)
    links.list_for_bookings.return_value = [SimpleNamespace(booking_id=booking.id, equipment_id=equipment.id)]
    links.find_conflicts.return_value = []

    async def set_equipment(booking_id, identifiers, **kwargs):
        links.list_for_bookings.return_value = [
            SimpleNamespace(booking_id=booking_id, equipment_id=value) for value in identifiers
        ]

    links.set_for_booking.side_effect = set_equipment
    participants = AsyncMock(spec=BookingParticipantRepository)
    participants.list_for_bookings.return_value = [
        SimpleNamespace(
            booking_id=booking.id, user_id=user.id, email=user.email, is_organizer=True, response='accepted'
        ),
    ]
    client = AsyncMock()
    tokens = AsyncMock()
    tokens.get_access_token.return_value = 'mock-google-token'
    calendar = CalendarService(client, tokens)
    email = AsyncMock()
    session = AsyncMock()
    users = AsyncMock(spec=UserRepository)
    users.get_for_update.return_value = user
    service = BookingService(
        offices,
        rooms,
        items,
        bookings,
        links,
        participants,
        AsyncMock(spec=BookingSeriesRepository),
        users,
        AccessService(participants),
        calendar,
        email,
        session,
    )
    return SimpleNamespace(**locals())


@pytest.fixture
async def auth_context():
    from redis.asyncio import Redis

    from src.database.repository import BookingParticipantRepository
    from src.database.repository import OfficeRepository
    from src.database.repository import User
    from src.database.repository import UserRepository
    from src.integrations.redis import RedisClient
    from src.services.auth.service import AuthService
    from src.services.security import JWTHandler
    from tests.memory_auth_cache import MemoryAuthCache

    test_url = os.environ.get('TEST_REDIS_URL')
    if test_url:
        if not test_url.rstrip('/').endswith('/15'):
            raise ValueError('TEST_REDIS_URL must use the dedicated test database /15')
        redis = Redis.from_url(test_url, decode_responses=True)
        cache = RedisClient(redis)
        existing_keys = set(await redis.keys('auth:*'))
    else:
        redis = cache = MemoryAuthCache()
    user = User(id=uuid4(), email='user@example.com')
    users = AsyncMock(spec=UserRepository)
    users.get_by_email.return_value = users.get_by_id.return_value = user
    users.update.side_effect = lambda value: value
    email = AsyncMock()
    participants = AsyncMock(spec=BookingParticipantRepository)
    offices = AsyncMock(spec=OfficeRepository)
    jwt = JWTHandler()
    service = AuthService(users, participants, email, cache, jwt, offices)
    user.password_hash = service._password_hasher.hash('old-password')  # noqa: SLF001
    try:
        yield SimpleNamespace(**locals())
    finally:
        if test_url:
            new_keys = set(await redis.keys('auth:*')) - existing_keys
            if new_keys:
                await redis.delete(*new_keys)
        await redis.aclose()
