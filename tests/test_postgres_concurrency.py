"""Opt-in real PostgreSQL tests; require an explicitly supplied disposable test database."""

import asyncio
import os

from datetime import UTC
from datetime import datetime
from datetime import time
from datetime import timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from src.database.enums import EquipmentType
from src.database.models import BaseORM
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
from src.exceptions import BookingConflict
from src.exceptions import GoogleCalendarNotConnected
from src.services.access import AccessService
from src.services.booking import BookingService
from src.services.google import CalendarService


@pytest.mark.parametrize('equipment_only', [False, True])
async def test_only_one_concurrent_move_can_take_a_room_or_equipment(equipment_only):  # noqa: PLR0915
    url = os.environ.get('TEST_DATABASE_URL')
    if not url:
        pytest.skip('Set TEST_DATABASE_URL to a disposable PostgreSQL test database')
    schema = 'slotify_test_' + uuid4().hex
    admin_engine = create_async_engine(url, poolclass=NullPool, hide_parameters=True)
    engine = create_async_engine(
        url, connect_args={'server_settings': {'search_path': f'{schema},public'}}, hide_parameters=True
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with admin_engine.begin() as connection:
            await connection.execute(text('CREATE EXTENSION IF NOT EXISTS btree_gist'))
            await connection.execute(text(f'CREATE SCHEMA {schema}'))
        async with engine.begin() as connection:
            await connection.run_sync(BaseORM.metadata.create_all)
        async with sessions() as session:
            office = await OfficeRepository(session).create(
                Office(
                    name='Тест',
                    city='Москва',
                    timezone='Europe/Moscow',
                    workdays=[1, 2, 3, 4, 5, 6, 7],
                    opens_at=time(9),
                    closes_at=time(20),
                )
            )
            user = await UserRepository(session).create(User(email='race@example.com'))
            room = await RoomRepository(session).create(Room(office_id=office.id, name='Тестовая'))
            equipment = await EquipmentRepository(session).create(
                Equipment(office_id=office.id, name='Проектор', type=EquipmentType.projector)
            )
            start = (datetime.now(UTC) + timedelta(days=3)).replace(hour=7, minute=0, second=0, microsecond=0)
            bookings = await BookingRepository(session).create_many(
                [
                    Booking(
                        title=f'Встреча {index}',
                        organizer_id=user.id,
                        office_id=office.id,
                        room_id=None if equipment_only else room.id,
                        starts_at=start + timedelta(hours=index * 2),
                        ends_at=start + timedelta(hours=index * 2 + 1),
                    )
                    for index in range(2)
                ]
            )
            if equipment_only:
                for booking in bookings:
                    await BookingEquipmentRepository(session).set_for_booking(
                        booking.id,
                        [equipment.id],
                        starts_at=booking.starts_at,
                        ends_at=booking.ends_at,
                    )
            await session.commit()

        target = start + timedelta(hours=5)
        barrier = asyncio.Event()
        entered = 0

        async def move(booking):
            nonlocal entered
            async with sessions() as session:
                participants = BookingParticipantRepository(session)
                tokens = AsyncMock()
                tokens.get_access_token.side_effect = GoogleCalendarNotConnected()
                service = BookingService(
                    OfficeRepository(session),
                    RoomRepository(session),
                    EquipmentRepository(session),
                    BookingRepository(session),
                    BookingEquipmentRepository(session),
                    participants,
                    BookingSeriesRepository(session),
                    UserRepository(session),
                    AccessService(participants),
                    CalendarService(AsyncMock(), tokens),
                    AsyncMock(),
                    session,
                )
                original_check = service._assert_free  # noqa: SLF001

                async def synchronize(*args, **kwargs):
                    nonlocal entered
                    await original_check(*args, **kwargs)
                    entered += 1
                    if entered == 2:
                        barrier.set()
                    await asyncio.wait_for(barrier.wait(), timeout=10)

                service._assert_free = synchronize  # noqa: SLF001
                try:
                    result = await service.reschedule(user, booking.id, target, target + timedelta(hours=1))
                    await session.commit()
                    return result
                except BookingConflict as error:
                    await session.rollback()
                    return error

        results = await asyncio.wait_for(asyncio.gather(*(move(booking) for booking in bookings)), timeout=30)
        assert sum(isinstance(result, BookingConflict) for result in results) == 1
        async with sessions() as session:
            stored = [await BookingRepository(session).get_by_id(booking.id) for booking in bookings]
            assert sum(booking.starts_at == target for booking in stored) == 1
            assert sum(booking.starts_at in {start, start + timedelta(hours=2)} for booking in stored) == 1
    finally:
        await engine.dispose()
        async with admin_engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA IF EXISTS {schema} CASCADE'))
        await admin_engine.dispose()
