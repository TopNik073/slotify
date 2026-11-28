from datetime import UTC
from datetime import datetime
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError

from src.database.enums import BookingStatus
from src.database.enums import UserRole
from src.database.repository import User
from src.exceptions import BookingConflict
from src.exceptions import ClientError
from src.exceptions import GoogleApiError
from src.exceptions import GoogleCalendarNotConnected
from src.exceptions import PermissionDenied
from src.exceptions import ResourceOfficeMismatch
from src.handlers.api.v1.bookings.models import RecurrenceRequest
from src.integrations.google.entities import GoogleCalendarEvent
from src.services.booking.models import BookingDraft
from src.services.booking.models import RecurrenceDraft


async def move(ctx, **kwargs):
    return await ctx.service.reschedule(
        ctx.user,
        ctx.booking.id,
        ctx.booking.starts_at + timedelta(hours=2),
        ctx.booking.ends_at + timedelta(hours=2),
        **kwargs,
    )


async def test_move_preserves_identity_attendees_answers_equipment_and_records_history(booking_context):
    ctx = booking_context
    result = await move(ctx, room_id=ctx.other_room.id)
    assert result.booking.id == ctx.booking.id
    assert result.booking.title == ctx.booking.title
    assert result.booking.description == ctx.booking.description
    assert result.booking.room_id == ctx.other_room.id
    assert result.equipment == [ctx.equipment]
    assert result.participants[0].response == 'accepted'
    ctx.participants.set_for_booking.assert_not_awaited()
    assert result.booking.reschedule_history[0]['startsAt'] == ctx.booking.starts_at.isoformat()
    assert result.booking.reschedule_history[0]['room'] == ctx.room.name
    assert result.calendar_synced
    ctx.client.create_event.assert_not_awaited()
    patch = ctx.client.update_event.await_args.args[2]
    assert set(patch) == {'start', 'end', 'location', 'description'}


async def test_admin_may_move_other_organizers_booking(booking_context):
    ctx = booking_context
    ctx.user = User(id=uuid4(), email='admin@example.com', role=UserRole.admin)
    assert (await move(ctx)).booking.organizer_id == ctx.booking.organizer_id


async def test_participant_cannot_move_booking(booking_context):
    ctx = booking_context
    ctx.user = User(id=uuid4(), email='guest@example.com')
    with pytest.raises(PermissionDenied):
        await move(ctx)
    ctx.bookings.update.assert_not_awaited()
    ctx.client.update_event.assert_not_awaited()


@pytest.mark.parametrize('past,cancelled', [(True, False), (False, True)])
async def test_past_or_cancelled_meeting_cannot_be_moved(booking_context, past, cancelled):
    ctx = booking_context
    if past:
        ctx.booking.starts_at = datetime.now(UTC) - timedelta(hours=2)
    if cancelled:
        ctx.booking.status = BookingStatus.cancelled
    with pytest.raises(ClientError):
        await move(ctx)
    ctx.bookings.update.assert_not_awaited()


async def test_room_conflict_is_localized_and_does_not_mutate_booking(booking_context):
    ctx = booking_context
    previous = ctx.booking.model_dump()
    ctx.bookings.find_room_conflicts.return_value = [
        ctx.booking.model_copy(
            update={
                'starts_at': ctx.booking.starts_at + timedelta(hours=2),
                'ends_at': ctx.booking.ends_at + timedelta(hours=2),
            }
        )
    ]
    with pytest.raises(BookingConflict) as error:
        await move(ctx)
    assert 'Europe/Moscow' in error.value.message
    assert 'занято' in error.value.message
    assert ctx.booking.model_dump() == previous
    ctx.bookings.update.assert_not_awaited()


async def test_busy_equipment_is_named_and_can_only_be_dropped_explicitly(booking_context):
    ctx = booking_context
    ctx.links.find_conflicts.return_value = [SimpleNamespace(equipment_id=ctx.equipment.id)]
    with pytest.raises(BookingConflict) as error:
        await move(ctx)
    assert ctx.equipment.name in error.value.message
    ctx.bookings.update.assert_not_awaited()
    result = await move(ctx, drop_equipment_ids=[ctx.equipment.id])
    assert result.equipment == []
    assert ctx.links.set_for_booking.await_args.args[1] == []


async def test_equipment_fixed_to_old_room_cannot_be_moved_without_confirmation(booking_context):
    ctx = booking_context
    ctx.equipment.is_movable = False
    ctx.equipment.home_room_id = ctx.room.id
    with pytest.raises(BookingConflict):
        await move(ctx, room_id=ctx.other_room.id)
    assert (await move(ctx, room_id=ctx.other_room.id, drop_equipment_ids=[ctx.equipment.id])).equipment == []


async def test_room_in_another_office_is_rejected(booking_context):
    ctx = booking_context
    ctx.other_room.office_id = uuid4()
    with pytest.raises(ResourceOfficeMismatch):
        await move(ctx, room_id=ctx.other_room.id)


async def test_database_exclusion_conflict_cannot_publish_google_change(booking_context):
    ctx = booking_context
    ctx.bookings.update.side_effect = IntegrityError('UPDATE', {}, Exception('exclusion violation'))
    with pytest.raises(BookingConflict):
        await move(ctx)
    ctx.client.update_event.assert_not_awaited()
    ctx.email.send_booking_rescheduled_email.assert_not_awaited()


async def test_booking_is_committed_before_google_update(booking_context):
    ctx = booking_context

    async def update(*args):
        ctx.session.commit.assert_awaited_once()

    ctx.client.update_event.side_effect = update
    await move(ctx)


async def test_disconnected_calendar_does_not_lose_move_and_sends_old_and_new_details(booking_context):
    ctx = booking_context
    ctx.tokens.get_access_token.side_effect = GoogleCalendarNotConnected()
    result = await move(ctx, room_id=ctx.other_room.id)
    assert not result.calendar_synced
    assert result.booking.starts_at > ctx.booking.starts_at
    ctx.email.send_booking_rescheduled_email.assert_awaited_once()
    notice = ctx.email.send_booking_rescheduled_email.await_args.kwargs
    assert notice['previous_room'] == ctx.room.name
    assert notice['new_room'] == ctx.other_room.name
    assert notice['previous_when'] != notice['new_when']


async def test_one_series_occurrence_is_updated_and_master_is_untouched(booking_context):
    ctx = booking_context
    ctx.booking.series_id = uuid4()
    ctx.client.list_instances.return_value = [
        GoogleCalendarEvent(
            id='selected-instance',
            start={'dateTime': ctx.booking.starts_at.isoformat()},
        )
    ]
    result = await move(ctx)
    assert result.booking.google_instance_id == 'selected-instance'
    assert ctx.client.update_event.await_args.args[1] == 'selected-instance'
    assert 'recurrence' not in ctx.client.update_event.await_args.args[2]
    ctx.bookings.list_by_series.assert_not_awaited()


async def test_repeated_move_uses_saved_instance_id(booking_context):
    ctx = booking_context
    ctx.booking.series_id = uuid4()
    ctx.booking.google_instance_id = 'already-moved-instance'
    await move(ctx)
    ctx.client.list_instances.assert_not_awaited()
    assert ctx.client.update_event.await_args.args[1] == 'already-moved-instance'


async def test_lost_patch_response_preserves_instance_id_and_same_time_retry_preserves_history(booking_context):
    ctx = booking_context
    ctx.booking.series_id = uuid4()
    ctx.client.list_instances.return_value = [
        GoogleCalendarEvent(
            id='resolved-instance',
            start={'dateTime': ctx.booking.starts_at.isoformat()},
        )
    ]
    ctx.client.update_event.side_effect = GoogleApiError(message='Response lost', status_code=503)
    first = await move(ctx)
    assert not first.calendar_synced
    assert first.booking.google_instance_id == 'resolved-instance'
    ctx.bookings.get_for_update.return_value = first.booking
    ctx.client.update_event.side_effect = None
    ctx.client.list_instances.reset_mock()
    retried = await ctx.service.reschedule(ctx.user, first.booking.id, first.booking.starts_at, first.booking.ends_at)
    assert retried.calendar_synced
    assert len(retried.booking.reschedule_history) == 1
    ctx.client.list_instances.assert_not_awaited()


async def test_slow_google_result_only_updates_calendar_fields(booking_context):
    ctx = booking_context
    await move(ctx)
    # The full booking is updated once; post-network persistence uses a separate partial update.
    ctx.bookings.update.assert_awaited_once()
    ctx.bookings.save_calendar_state.assert_awaited_once()


async def test_google_already_cancelled_instance_is_acknowledged_without_resending(booking_context):
    ctx = booking_context
    ctx.booking.series_id = uuid4()
    ctx.client.list_instances.return_value = [
        GoogleCalendarEvent(
            id='cancelled-instance',
            status='cancelled',
            originalStartTime={'dateTime': ctx.booking.starts_at.isoformat()},
        )
    ]
    assert await ctx.service.cancel(ctx.user, ctx.booking.id) == 1
    ctx.client.update_event.assert_not_awaited()
    ctx.client.delete_event.assert_not_awaited()


async def test_free_room_options_exclude_own_booking(booking_context):
    ctx = booking_context
    options = await ctx.service.reschedule_options(ctx.user, ctx.booking.id, ctx.booking.starts_at, ctx.booking.ends_at)
    assert options['rooms'] == [ctx.room, ctx.other_room]


@pytest.mark.parametrize('model', [RecurrenceRequest, RecurrenceDraft])
def test_count_and_until_cannot_be_used_together(model):
    with pytest.raises(ValidationError):
        model(frequency='weekly', count=3, until=datetime.now(UTC) + timedelta(days=30))


async def test_series_validation_names_the_failing_local_date(booking_context):
    ctx = booking_context
    ctx.office.booking_horizon_days = 5
    draft = BookingDraft(
        title='Серия',
        starts_at=ctx.booking.starts_at,
        ends_at=ctx.booking.ends_at,
        room_id=ctx.room.id,
        recurrence=RecurrenceDraft(frequency='weekly', count=3),
    )
    expected = (ctx.booking.starts_at + timedelta(days=7)).astimezone(ctx.office.zone).strftime('%d.%m.%Y')
    with pytest.raises(ClientError) as error:
        await ctx.service.create(ctx.user, draft)
    assert expected in error.value.message
    assert 'дней' in error.value.message


async def test_cancel_future_series_keeps_past_and_never_deletes_google_master(booking_context):
    ctx = booking_context
    ctx.booking.series_id = uuid4()
    past = ctx.booking.model_copy(
        update={
            'id': uuid4(),
            'starts_at': datetime.now(UTC) - timedelta(days=7),
            'ends_at': datetime.now(UTC) - timedelta(days=7) + timedelta(hours=1),
        }
    )
    cancelled = ctx.booking.model_copy(update={'id': uuid4(), 'status': BookingStatus.cancelled})
    second = ctx.booking.model_copy(
        update={
            'id': uuid4(),
            'starts_at': ctx.booking.starts_at + timedelta(days=7),
            'ends_at': ctx.booking.ends_at + timedelta(days=7),
        }
    )
    ctx.bookings.list_by_series.return_value = [past, ctx.booking, second, cancelled]

    async def instances(token, event_id, *, time_min, time_max):
        start = time_min + timedelta(minutes=1)
        return [GoogleCalendarEvent(id=f'instance-{start.isoformat()}', start={'dateTime': start.isoformat()})]

    ctx.client.list_instances.side_effect = instances
    assert await ctx.service.cancel(ctx.user, ctx.booking.id, whole_series=True) == 2
    assert past.status is BookingStatus.active
    assert ctx.client.update_event.await_count == 2
    ctx.client.delete_event.assert_not_awaited()
    assert all(call.args[1].startswith('instance-') for call in ctx.client.update_event.await_args_list)


async def test_cancelling_already_cancelled_booking_returns_zero_without_notifying(booking_context):
    ctx = booking_context
    ctx.booking.status = BookingStatus.cancelled
    assert await ctx.service.cancel(ctx.user, ctx.booking.id) == 0
    ctx.client.update_event.assert_not_awaited()


async def test_cancelling_past_booking_is_rejected(booking_context):
    ctx = booking_context
    ctx.booking.starts_at = datetime.now(UTC) - timedelta(hours=2)
    with pytest.raises(ClientError):
        await ctx.service.cancel(ctx.user, ctx.booking.id)
