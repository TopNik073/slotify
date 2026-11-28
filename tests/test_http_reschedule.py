from uuid import uuid4

import pytest

from fastapi import FastAPI
from httpx import ASGITransport
from httpx import AsyncClient

from src.database.repository import User
from src.handlers.api.v1.bookings.router import bookings_router
from src.handlers.dependencies.auth import get_current_user
from src.middlewares.logging_middleware import RequestLoggingMiddleware
from src.services.booking import BookingService


@pytest.fixture
async def client(booking_context):
    ctx = booking_context
    app = FastAPI()
    app.add_middleware(RequestLoggingMiddleware)
    app.include_router(bookings_router, prefix='/api/v1')
    app.dependency_overrides[get_current_user] = lambda: ctx.user
    app.dependency_overrides[BookingService] = lambda: ctx.service
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as http:
        yield http


async def test_move_api_accepts_camelcase_room_and_returns_history(client, booking_context):
    ctx = booking_context
    response = await client.patch(
        f'/api/v1/bookings/{ctx.booking.id}',
        json={
            'startsAt': ctx.booking.starts_at.isoformat(),
            'endsAt': ctx.booking.ends_at.isoformat(),
            'roomId': str(ctx.other_room.id),
            'dropEquipmentIds': [],
        },
    )
    assert response.status_code == 200
    result = response.json()
    assert result['room']['id'] == str(ctx.other_room.id)
    assert result['rescheduleHistory'][0]['room'] == ctx.room.name
    assert result['participants'][0]['response'] == 'accepted'


async def test_api_rejects_other_participants_move(client, booking_context):

    ctx = booking_context
    ctx.user = User(id=uuid4(), email='guest@example.com')
    response = await client.patch(
        f'/api/v1/bookings/{ctx.booking.id}',
        json={
            'startsAt': ctx.booking.starts_at.isoformat(),
            'endsAt': ctx.booking.ends_at.isoformat(),
        },
    )
    assert response.status_code == 403
    ctx.bookings.update.assert_not_awaited()


async def test_options_api_lists_free_rooms_and_named_equipment_problems(client, booking_context):
    ctx = booking_context
    ctx.equipment.is_active = False
    response = await client.get(
        f'/api/v1/bookings/{ctx.booking.id}/reschedule-options',
        params={
            'startsAt': ctx.booking.starts_at.isoformat(),
            'endsAt': ctx.booking.ends_at.isoformat(),
        },
    )
    assert response.status_code == 200
    assert response.json()['unavailableEquipment'][0]['name'] == ctx.equipment.name
    assert len(response.json()['rooms']) == 2
