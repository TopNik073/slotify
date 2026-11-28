from datetime import timedelta
from uuid import uuid4

import pytest

from src.database.enums import UserRole
from src.database.enums import UserStatus
from src.database.repository import User
from src.exceptions import Conflict
from src.handlers.api.v1.admin.models import UserUpdateRequest
from src.handlers.api.v1.admin.rooms import delete_room
from src.handlers.api.v1.admin.users import delete_user
from src.handlers.api.v1.admin.users import update_user


async def test_deleting_user_with_future_bookings_is_blocked(booking_context):
    ctx = booking_context
    admin = User(id=uuid4(), email='admin@example.com', role=UserRole.admin)
    ctx.bookings.future_for_organizer.return_value = [ctx.booking]
    with pytest.raises(Conflict):
        await delete_user(ctx.user.id, admin, ctx.users, ctx.bookings)
    ctx.users.delete.assert_not_awaited()


async def test_deleting_room_with_future_bookings_is_blocked(booking_context):
    ctx = booking_context
    ctx.bookings.future_for_room.return_value = [ctx.booking]
    with pytest.raises(Conflict):
        await delete_room(ctx.room.id, ctx.rooms, ctx.bookings)
    ctx.rooms.delete.assert_not_awaited()


async def test_deleting_user_waits_for_failed_google_cancellations_to_be_retried(booking_context):
    ctx = booking_context
    admin = User(id=uuid4(), email='admin@example.com', role=UserRole.admin)
    ctx.bookings.has_unsynced_future.return_value = True
    with pytest.raises(Conflict):
        await delete_user(ctx.user.id, admin, ctx.users, ctx.bookings)
    ctx.users.delete.assert_not_awaited()


async def test_disabling_user_can_cancel_future_bookings_with_notice(booking_context):
    ctx = booking_context
    admin = User(id=uuid4(), email='admin@example.com', role=UserRole.admin)
    ctx.users.get_by_id.return_value = ctx.user
    ctx.users.update.side_effect = lambda user: user
    ctx.bookings.future_for_organizer.return_value = [ctx.booking]
    ctx.booking.google_event_id = None
    updated = await update_user(
        ctx.user.id,
        UserUpdateRequest(status=UserStatus.disabled, cancelFutureBookings=True),
        admin,
        ctx.users,
        ctx.offices,
        ctx.bookings,
        ctx.service,
    )
    assert updated.status is UserStatus.disabled
    assert ctx.booking.status.value == 'cancelled'
    ctx.email.send_booking_cancelled_email.assert_awaited_once()


async def test_disabling_user_without_cancellation_keeps_bookings(booking_context):
    ctx = booking_context
    admin = User(id=uuid4(), email='admin@example.com', role=UserRole.admin)
    ctx.users.get_by_id.return_value = ctx.user
    ctx.users.update.side_effect = lambda user: user
    await update_user(
        ctx.user.id,
        UserUpdateRequest(status=UserStatus.disabled),
        admin,
        ctx.users,
        ctx.offices,
        ctx.bookings,
        ctx.service,
    )
    ctx.bookings.update.assert_not_awaited()


async def test_series_conflict_check_uses_two_queries_not_two_per_occurrence(booking_context):
    ctx = booking_context
    windows = [
        (ctx.booking.starts_at + timedelta(days=index), ctx.booking.ends_at + timedelta(days=index))
        for index in range(52)
    ]
    await ctx.service._assert_free(ctx.room, [ctx.equipment], windows)  # noqa: SLF001
    ctx.bookings.find_room_conflicts.assert_awaited_once()
    ctx.links.find_conflicts.assert_awaited_once()
