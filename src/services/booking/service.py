from datetime import UTC
from datetime import date
from datetime import datetime
from typing import Annotated
from urllib.parse import urlencode
from uuid import UUID

from fastapi import Depends
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import config
from src.core.logger import get_logger
from src.database.connection import get_session
from src.database.enums import BookingStatus
from src.database.enums import ParticipantResponse
from src.database.enums import UserStatus
from src.database.repository import Booking
from src.database.repository import BookingParticipant
from src.database.repository import BookingParticipantRepository
from src.database.repository import BookingRepository
from src.database.repository import BookingSeries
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
from src.exceptions import ClientError
from src.exceptions import EquipmentNotMovable
from src.exceptions import NotFound
from src.exceptions import NothingToBook
from src.exceptions import ResourceInactive
from src.exceptions import ResourceOfficeMismatch
from src.services.access import AccessService
from src.services.booking.models import BookingDetails
from src.services.booking.models import BookingDraft
from src.services.booking.models import OfficeDayAvailability
from src.services.booking.models import RoomAvailability
from src.services.booking.models import SeriesDetails
from src.services.booking.models import SlotAvailability
from src.services.booking.recurrence import Recurrence
from src.services.booking.rules import BookingRules
from src.services.google import CalendarEventDraft
from src.services.google import CalendarService
from src.services.ses import YandexSESService

logger = get_logger(__name__)

Window = tuple[datetime, datetime]


class BookingService:
    """
    Creating, moving and cancelling reservations of rooms and equipment.

    Validation happens in two layers that are both necessary. The service checks the office
    policy and reports precisely what is wrong, which the database cannot do; the database
    enforces non-overlap, which the service cannot do safely because two concurrent requests
    would both pass their checks before either inserts.
    """

    def __init__(  # noqa: PLR0913, PLR0917
        self,
        office_repository: Annotated[OfficeRepository, Depends(OfficeRepository)],
        room_repository: Annotated[RoomRepository, Depends(RoomRepository)],
        equipment_repository: Annotated[EquipmentRepository, Depends(EquipmentRepository)],
        booking_repository: Annotated[BookingRepository, Depends(BookingRepository)],
        booking_equipment_repository: Annotated[BookingEquipmentRepository, Depends(BookingEquipmentRepository)],
        participant_repository: Annotated[BookingParticipantRepository, Depends(BookingParticipantRepository)],
        series_repository: Annotated[BookingSeriesRepository, Depends(BookingSeriesRepository)],
        user_repository: Annotated[UserRepository, Depends(UserRepository)],
        access_service: Annotated[AccessService, Depends(AccessService)],
        calendar_service: Annotated[CalendarService, Depends(CalendarService)],
        email_service: Annotated[YandexSESService, Depends(YandexSESService)],
        session: Annotated[AsyncSession, Depends(get_session, scope='function')],
    ):
        self._offices = office_repository
        self._rooms = room_repository
        self._equipment = equipment_repository
        self._bookings = booking_repository
        self._booking_equipment = booking_equipment_repository
        self._participants = participant_repository
        self._series = series_repository
        self._users = user_repository
        self._access = access_service
        self._calendar = calendar_service
        self._email = email_service
        self._session = session

    # --------- AVAILABILITY ---------
    async def get_availability(
        self,
        office_id: UUID,
        day: date,
        *,
        room_ids: list[UUID] | None = None,
        min_capacity: int | None = None,
        user: User | None = None,
    ) -> OfficeDayAvailability:
        """The slot grid of every room of an office for one local day, each slot marked free or taken."""
        office = await self._require_office(office_id)
        rules = BookingRules(office)

        rooms = await self._rooms.list_rooms(office_id=office_id, min_capacity=min_capacity)
        if room_ids is not None:
            wanted = set(room_ids)
            rooms = [room for room in rooms if room.identifier in wanted]

        slots = rules.iter_slots(day)
        if not slots or not rooms:
            return OfficeDayAvailability(office=office, day=day, rooms=[])

        day_start, day_end = slots[0][0], slots[-1][1]
        bookings = await self._bookings.list_in_range(
            day_start,
            day_end,
            office_id=office_id,
            room_ids=[room.identifier for room in rooms],
        )

        my_booking_ids: set[UUID] = set()
        if user is not None and bookings:
            my_booking_ids = {booking.identifier for booking in bookings if booking.organizer_id == user.identifier}
            other_booking_ids = [booking.identifier for booking in bookings if booking.identifier not in my_booking_ids]
            # One batch for the whole day; do not load attendees separately for each room or slot.
            if other_booking_ids:
                participants = await self._participants.list_for_bookings(other_booking_ids)
                my_booking_ids.update(
                    participant.booking_id
                    for participant in participants
                    if (participant.user_id == user.identifier or participant.email == user.email)
                    and participant.response != ParticipantResponse.declined
                )

        taken: dict[UUID, list[Booking]] = {}
        for booking in bookings:
            if booking.room_id is not None:
                taken.setdefault(booking.room_id, []).append(booking)

        return OfficeDayAvailability(
            office=office,
            day=day,
            rooms=[
                RoomAvailability(
                    room=room,
                    slots=self._mark_slots(slots, taken.get(room.identifier, []), my_booking_ids=my_booking_ids),
                )
                for room in rooms
            ],
        )

    @staticmethod
    def _mark_slots(
        slots: list[Window],
        bookings: list[Booking],
        *,
        my_booking_ids: set[UUID] | None = None,
    ) -> list[SlotAvailability]:
        marked: list[SlotAvailability] = []
        my_booking_ids = my_booking_ids or set()

        for slot_start, slot_end in slots:
            blocking = next(
                (booking for booking in bookings if booking.starts_at < slot_end and booking.ends_at > slot_start),
                None,
            )
            marked.append(
                SlotAvailability(
                    starts_at=slot_start,
                    ends_at=slot_end,
                    is_free=blocking is None,
                    booking_id=blocking.id if blocking else None,
                    is_mine=blocking is not None and blocking.identifier in my_booking_ids,
                )
            )

        return marked

    async def find_free_rooms(
        self,
        office_id: UUID,
        starts_at: datetime,
        ends_at: datetime,
        *,
        min_capacity: int | None = None,
    ) -> list[Room]:
        """Rooms of an office with nothing booked in the window; the window itself must be bookable."""
        office = await self._require_office(office_id)
        BookingRules(office).validate(starts_at, ends_at)

        rooms = await self._rooms.list_rooms(office_id=office_id, min_capacity=min_capacity)
        if not rooms:
            return []

        bookings = await self._bookings.list_in_range(
            starts_at,
            ends_at,
            office_id=office_id,
            room_ids=[room.identifier for room in rooms],
        )
        busy = {booking.room_id for booking in bookings if booking.room_id is not None}

        return [room for room in rooms if room.identifier not in busy]

    async def get_equipment_availability(
        self,
        office_id: UUID,
        starts_at: datetime,
        ends_at: datetime,
        *,
        room_id: UUID | None = None,
    ) -> list[Equipment]:
        """Equipment of an office that is free for the whole window and usable in the given room."""
        candidates = await self._equipment.list_equipment(office_id=office_id, room_id=room_id)
        if not candidates:
            return []

        conflicts = await self._booking_equipment.find_conflicts(
            [item.identifier for item in candidates],
            starts_at,
            ends_at,
        )
        busy = {conflict.equipment_id for conflict in conflicts}

        return [item for item in candidates if item.identifier not in busy]

    # --------- CREATE ---------
    async def create(self, organizer: User, draft: BookingDraft) -> SeriesDetails:
        office, room, equipment = await self._resolve_resources(draft)
        rules = BookingRules(office)

        recurrence = self._build_recurrence(office, draft)
        windows = (
            recurrence.expand(draft.starts_at, draft.ends_at) if recurrence else [(draft.starts_at, draft.ends_at)]
        )

        for starts_at, ends_at in windows:
            rules.validate(starts_at, ends_at)

        await self._assert_free(room, equipment, windows)

        series: BookingSeries | None = None
        if recurrence:
            series = await self._series.create(
                BookingSeries(
                    organizer_id=organizer.identifier,
                    frequency=draft.recurrence.frequency,  # type: ignore[union-attr]
                    interval=draft.recurrence.interval,  # type: ignore[union-attr]
                    byweekday=draft.recurrence.byweekday,  # type: ignore[union-attr]
                    until=draft.recurrence.until,  # type: ignore[union-attr]
                    occurrence_count=draft.recurrence.count,  # type: ignore[union-attr]
                    rrule=recurrence.to_rrule_string(),
                )
            )

        participants = await self._resolve_participants(organizer, draft, office)

        drafts = [
            Booking(
                title=draft.title,
                description=draft.description,
                organizer_id=organizer.identifier,
                office_id=office.identifier,
                room_id=room.identifier if room else None,
                series_id=series.identifier if series else None,
                starts_at=starts_at,
                ends_at=ends_at,
            )
            for starts_at, ends_at in windows
        ]

        created = await self._insert(drafts, equipment, participants)
        # Publish external effects only after room/equipment reservations are durable.
        await self._session.commit()

        event_id = await self._publish_to_calendar(
            organizer=organizer,
            office=office,
            room=room,
            equipment=equipment,
            booking=created[0],
            attendee_emails=list(participants),
            rrule=recurrence.to_rrule_string() if recurrence else None,
        )

        if event_id:
            created = await self._attach_event_id(created, series, event_id)

        # Google owns the calendar invitation. Slotify only helps placeholder users register,
        # including when Google's creation result is unknown after a lost response.
        await self._notify_invited(organizer, participants)

        return SeriesDetails(
            series_id=series.identifier if series else None,
            occurrences=[
                BookingDetails(
                    booking=booking,
                    room=room,
                    equipment=equipment,
                    participants=await self._participants.list_for_bookings([booking.identifier]),
                    calendar_synced=booking.calendar_sync_ok is True,
                )
                for booking in created
            ],
        )

    async def _insert(
        self,
        drafts: list[Booking],
        equipment: list[Equipment],
        participants: dict[str, UUID | None],
    ) -> list[Booking]:
        """
        Write the booking, its equipment and its attendees as one unit.

        An ``IntegrityError`` here is almost always an exclusion constraint firing, which means
        another request booked the same room or unit in the meantime.
        """
        equipment_ids = [item.identifier for item in equipment]

        try:
            created = await self._bookings.create_many(drafts)

            for booking in created:
                if equipment_ids:
                    await self._booking_equipment.set_for_booking(
                        booking.identifier,
                        equipment_ids,
                        starts_at=booking.starts_at,
                        ends_at=booking.ends_at,
                    )

                await self._participants.set_for_booking(
                    booking.identifier,
                    [
                        BookingParticipant(
                            booking_id=booking.identifier,
                            user_id=user_id,
                            email=email,
                            is_organizer=index == 0,
                            response=ParticipantResponse.accepted if index == 0 else ParticipantResponse.needs_action,
                        )
                        for index, (email, user_id) in enumerate(participants.items())
                    ],
                )
        except IntegrityError as exc:
            await logger.awarning('Booking rejected by a database constraint', error=str(exc.orig))
            raise BookingConflict from exc

        return created

    async def _attach_event_id(
        self,
        bookings: list[Booking],
        series: BookingSeries | None,
        event_id: str,
    ) -> list[Booking]:
        calendar_id = config.google_credentials.calendar_id

        if series is not None:
            series.google_event_id = event_id
            series.google_calendar_id = calendar_id
            await self._series.update(series)

        updated: list[Booking] = []
        for booking in bookings:
            booking.google_event_id = event_id
            booking.calendar_sync_ok = True
            booking.google_calendar_id = calendar_id
            updated.append(await self._bookings.save_calendar_state(booking))

        return updated

    # --------- READ ---------
    async def get(self, user: User, booking_id: UUID) -> BookingDetails:
        booking = await self._require_booking(booking_id)
        await self._access.ensure_can_view_booking(user, booking)

        return (await self.build_details([booking]))[0]

    async def list_mine(
        self,
        user: User,
        *,
        starts_after: datetime | None = None,
        ends_before: datetime | None = None,
        include_cancelled: bool = False,
    ) -> list[BookingDetails]:
        bookings = await self._bookings.list_for_user(
            user.identifier,
            starts_after=starts_after or datetime.now(UTC),
            ends_before=ends_before,
            only_active=not include_cancelled,
        )

        return await self.build_details(bookings)

    async def build_details(self, bookings: list[Booking]) -> list[BookingDetails]:
        """Resolve rooms, equipment and attendees for a page of bookings without a query per row."""
        if not bookings:
            return []

        booking_ids = [booking.identifier for booking in bookings]

        room_ids = list({booking.room_id for booking in bookings if booking.room_id})
        rooms = {room.identifier: room for room in await self._rooms.get_by_ids(room_ids)}

        links = await self._booking_equipment.list_for_bookings(booking_ids)
        equipment = {
            item.identifier: item
            for item in await self._equipment.get_by_ids(list({link.equipment_id for link in links}))
        }
        equipment_by_booking: dict[UUID, list[Equipment]] = {}
        for link in links:
            item = equipment.get(link.equipment_id)
            if item is not None:
                equipment_by_booking.setdefault(link.booking_id, []).append(item)

        participants = await self._participants.list_for_bookings(booking_ids)
        participants_by_booking: dict[UUID, list[BookingParticipant]] = {}
        for participant in participants:
            participants_by_booking.setdefault(participant.booking_id, []).append(participant)

        return [
            BookingDetails(
                booking=booking,
                room=rooms.get(booking.room_id) if booking.room_id else None,
                equipment=equipment_by_booking.get(booking.identifier, []),
                participants=participants_by_booking.get(booking.identifier, []),
                calendar_synced=(
                    booking.calendar_sync_ok
                    if booking.calendar_sync_ok is not None
                    else booking.google_event_id is not None
                ),
            )
            for booking in bookings
        ]

    # --------- MODIFY ---------
    @staticmethod
    def _ensure_future(booking: Booking) -> None:
        if booking.status is not BookingStatus.active:
            raise ClientError(message='Встреча уже отменена.', code='booking_cancelled')
        if booking.starts_at <= datetime.now(UTC):
            raise ClientError(message='Начавшуюся или прошедшую встречу изменить нельзя.', code='booking_in_past')

    async def reschedule_options(
        self, user: User, booking_id: UUID, starts_at: datetime, ends_at: datetime, room_id: UUID | None = None
    ) -> dict:
        booking = await self._require_booking(booking_id)
        self._access.ensure_can_modify_booking(user, booking)
        self._ensure_future(booking)
        office = await self._require_office(booking.office_id)
        BookingRules(office).validate(starts_at, ends_at)
        rooms = await self._rooms.list_rooms(office_id=booking.office_id)
        occupied = await self._bookings.list_in_range(starts_at, ends_at, office_id=booking.office_id)
        busy_rooms = {item.room_id for item in occupied if item.identifier != booking.identifier}
        links = await self._booking_equipment.list_for_bookings([booking.identifier])
        equipment = await self._equipment.get_by_ids([link.equipment_id for link in links])
        issues = await self._equipment_issues(
            equipment, room_id or booking.room_id, starts_at, ends_at, booking.identifier
        )
        return {'rooms': [room for room in rooms if room.identifier not in busy_rooms], 'unavailable_equipment': issues}

    async def _equipment_issues(
        self,
        equipment: list[Equipment],
        room_id: UUID | None,
        starts_at: datetime,
        ends_at: datetime,
        booking_id: UUID,
    ) -> list[dict]:
        conflicts = await self._booking_equipment.find_conflicts(
            [item.identifier for item in equipment],
            starts_at,
            ends_at,
            exclude_booking_ids=[booking_id],
        )
        busy = {item.equipment_id for item in conflicts}
        issues = []
        for item in equipment:
            reason = (
                'Оборудование отключено'
                if not item.is_active
                else 'Закреплено за другой переговорной'
                if not item.is_available_in_room(room_id)
                else 'Занято на выбранное время'
                if item.identifier in busy
                else None
            )
            if reason:
                issues.append({'id': item.identifier, 'name': item.name, 'reason': reason})
        return issues

    async def reschedule(  # noqa: PLR0913
        self,
        user: User,
        booking_id: UUID,
        starts_at: datetime,
        ends_at: datetime,
        *,
        room_id: UUID | None = None,
        drop_equipment_ids: list[UUID] | None = None,
    ) -> BookingDetails:
        booking = await self._bookings.get_for_update(booking_id)
        if booking is None:
            raise NotFound(message='Встреча не найдена.')
        self._access.ensure_can_modify_booking(user, booking)
        self._ensure_future(booking)
        office = await self._require_office(booking.office_id)
        BookingRules(office).validate(starts_at, ends_at)
        old_room = await self._rooms.get_by_id(booking.room_id) if booking.room_id else None
        selected_room_id = room_id or booking.room_id
        room = await self._rooms.get_by_id(selected_room_id) if selected_room_id else None
        if selected_room_id and (room is None or not room.is_active):
            raise ResourceInactive(message='Переговорная не найдена или отключена.')
        if room is not None and room.office_id != booking.office_id:
            raise ResourceOfficeMismatch
        links = await self._booking_equipment.list_for_bookings([booking.identifier])
        reserved_ids = {link.equipment_id for link in links}
        dropped = set(drop_equipment_ids or [])
        if not dropped <= reserved_ids:
            raise ClientError(message='Можно исключить только оборудование этой встречи.')
        equipment = await self._equipment.get_by_ids(list(reserved_ids - dropped))
        if room is None and not equipment:
            raise NothingToBook
        issues = await self._equipment_issues(equipment, selected_room_id, starts_at, ends_at, booking.identifier)
        if issues:
            names = ', '.join(f'{item["name"]}: {item["reason"]}' for item in issues)
            local = starts_at.astimezone(office.zone)
            raise BookingConflict(
                message=f'{local:%d.%m.%Y %H:%M} ({office.timezone}): {names}. Выберите другое время или исключите это оборудование.'
            )
        await self._assert_free(room, equipment, [(starts_at, ends_at)], exclude_booking_ids=[booking.identifier])
        if (starts_at, ends_at, selected_room_id) == (
            booking.starts_at,
            booking.ends_at,
            booking.room_id,
        ) and not dropped:
            if booking.google_event_id and booking.calendar_sync_ok is False:
                await self._session.commit()
                booking.calendar_sync_ok = await self._reschedule_calendar(office, room, equipment, booking, booking)
                booking = await self._bookings.save_calendar_state(booking)
            return (await self.build_details([booking]))[0]
        previous = booking.model_copy(deep=True)
        history = {
            'changedAt': datetime.now(UTC).isoformat(),
            'changedBy': str(user.identifier),
            'startsAt': booking.starts_at.isoformat(),
            'endsAt': booking.ends_at.isoformat(),
            'room': old_room.name if old_room else 'Только оборудование',
            'newStartsAt': starts_at.isoformat(),
            'newEndsAt': ends_at.isoformat(),
            'newRoom': room.name if room else 'Только оборудование',
            'droppedEquipmentIds': [str(value) for value in dropped],
        }
        booking = booking.model_copy(
            update={
                'starts_at': starts_at,
                'ends_at': ends_at,
                'room_id': selected_room_id,
                'reschedule_history': [*booking.reschedule_history, history],
                'calendar_sync_ok': False,
            }
        )
        try:
            booking = await self._bookings.update(booking)
            await self._booking_equipment.set_for_booking(
                booking.identifier,
                [item.identifier for item in equipment],
                starts_at=starts_at,
                ends_at=ends_at,
            )
            await self._session.commit()
        except IntegrityError as exc:
            local = starts_at.astimezone(office.zone)
            raise BookingConflict(
                message=f'{local:%d.%m.%Y %H:%M} ({office.timezone}): переговорную или оборудование уже заняли. Выберите другое время.'
            ) from exc
        synced = await self._reschedule_calendar(office, room, equipment, previous, booking)
        booking.calendar_sync_ok = synced
        booking = await self._bookings.save_calendar_state(booking)
        if not synced:
            await self._notify_reschedule(office, previous, booking, old_room, room)
        return (await self.build_details([booking]))[0]

    async def cancel(self, user: User, booking_id: UUID, *, whole_series: bool = False) -> int:
        booking = await self._bookings.get_for_update(booking_id)
        if booking is None:
            raise NotFound(message='Встреча не найдена.')
        self._access.ensure_can_modify_booking(user, booking)
        if booking.status is not BookingStatus.active:
            if booking.starts_at > datetime.now(UTC) and booking.google_event_id and booking.calendar_sync_ok is False:
                await self._session.commit()
                booking.calendar_sync_ok = await self._withdraw_from_calendar(user, booking, whole_series=False)
                await self._bookings.save_calendar_state(booking)
            return 0
        self._ensure_future(booking)
        targets = [booking]
        if whole_series and booking.series_id is not None:
            targets = await self._bookings.list_by_series(booking.series_id, starts_after=datetime.now(UTC))
        targets = [
            item for item in targets if item.status is BookingStatus.active and item.starts_at > datetime.now(UTC)
        ]
        cancelled_at = datetime.now(UTC)
        for target in targets:
            target.status = BookingStatus.cancelled
            target.cancelled_at = cancelled_at
            await self._bookings.update(target)
        await self._booking_equipment.sync_status([item.identifier for item in targets], BookingStatus.cancelled)
        await self._session.commit()
        # Cancel concrete instances, never the master: historical occurrences must survive.
        for target in targets:
            synced = await self._withdraw_from_calendar(user, target, whole_series=False)
            target.calendar_sync_ok = synced
            await self._bookings.save_calendar_state(target)
            if not synced:
                office = await self._require_office(target.office_id)
                participants = await self._participants.list_for_bookings([target.identifier])
                for email in dict.fromkeys(item.email for item in participants):
                    try:
                        await self._email.send_booking_cancelled_email(
                            user_email=email,
                            booking_title=target.title,
                            when=f'{target.starts_at.astimezone(office.zone):%d.%m.%Y %H:%M} ({office.timezone})',
                        )
                    except Exception:
                        await logger.awarning('Could not send cancellation notice', booking_id=str(target.identifier))
        return len(targets)

    async def respond(self, user: User, booking_id: UUID, response: ParticipantResponse) -> None:
        booking = await self._require_booking(booking_id)
        await self._access.ensure_can_respond_to_booking(user, booking)

        await self._participants.set_response(booking.identifier, user.email, response)

    # --------- RESOURCE RESOLUTION ---------
    async def _resolve_resources(self, draft: BookingDraft) -> tuple[Office, Room | None, list[Equipment]]:
        room: Room | None = None
        if draft.room_id is not None:
            room = await self._rooms.get_by_id(draft.room_id)
            if room is None:
                raise NotFound(message='Переговорная не найдена.')

        equipment = await self._equipment.get_by_ids(draft.equipment_ids)
        if len(equipment) != len(set(draft.equipment_ids)):
            raise NotFound(message='Часть выбранного оборудования не найдена.')

        if room is None and not equipment:
            raise NothingToBook

        if room is not None and not room.is_active:
            raise ResourceInactive(message=f'Переговорная «{room.name}» отключена.')

        inactive = next((item for item in equipment if not item.is_active), None)
        if inactive is not None:
            raise ResourceInactive(message=f'Оборудование «{inactive.name}» отключено.')

        office_id = room.office_id if room is not None else equipment[0].office_id
        if any(item.office_id != office_id for item in equipment):
            raise ResourceOfficeMismatch

        fixed_elsewhere = next(
            (item for item in equipment if not item.is_available_in_room(draft.room_id)),
            None,
        )
        if fixed_elsewhere is not None:
            raise EquipmentNotMovable(
                message=f'Оборудование «{fixed_elsewhere.name}» закреплено за другой переговорной.'
            )

        return await self._require_office(office_id), room, equipment

    @staticmethod
    def _build_recurrence(office: Office, draft: BookingDraft) -> Recurrence | None:
        if draft.recurrence is None:
            return None

        return Recurrence(
            office,
            draft.recurrence.frequency,
            interval=draft.recurrence.interval,
            byweekday=draft.recurrence.byweekday,
            until=draft.recurrence.until,
            count=draft.recurrence.count,
        )

    async def _assert_free(
        self,
        room: Room | None,
        equipment: list[Equipment],
        windows: list[Window],
        *,
        exclude_booking_ids: list[UUID] | None = None,
    ) -> None:
        equipment_ids = [item.identifier for item in equipment]
        names = {item.identifier: item.name for item in equipment}

        if not windows:
            return
        first = min(start for start, _ in windows)
        last = max(end for _, end in windows)
        room_conflicts = (
            await self._bookings.find_room_conflicts(
                room.identifier,
                first,
                last,
                exclude_booking_ids=exclude_booking_ids,
            )
            if room
            else []
        )
        equipment_conflicts = (
            await self._booking_equipment.find_conflicts(
                equipment_ids,
                first,
                last,
                exclude_booking_ids=exclude_booking_ids,
            )
            if equipment_ids
            else []
        )
        for starts_at, ends_at in windows:
            if room and any(item.starts_at < ends_at and item.ends_at > starts_at for item in room_conflicts):
                office = await self._require_office(room.office_id)
                local = starts_at.astimezone(office.zone)
                raise BookingConflict(message=f'{room.name}: занято {local:%d.%m.%Y %H:%M} ({office.timezone}).')
            busy = next(
                (item for item in equipment_conflicts if item.starts_at < ends_at and item.ends_at > starts_at), None
            )
            if busy is not None:
                name = names.get(busy.equipment_id, 'Оборудование')
                office = await self._require_office(equipment[0].office_id)
                local = starts_at.astimezone(office.zone)
                raise BookingConflict(message=f'{name}: занято {local:%d.%m.%Y %H:%M} ({office.timezone}).')

    # --------- PARTICIPANTS ---------
    async def _resolve_participants(
        self,
        organizer: User,
        draft: BookingDraft,
        office: Office,
    ) -> dict[str, UUID | None]:
        """
        Map every attendee to an email and, where possible, to an account.

        The organizer always comes first so that ``_insert`` can mark them as the organizer.
        Unknown addresses get an ``invited`` placeholder account: the person is a real attendee
        of a real booking, and a row now is what lets them see it the moment they register.
        """
        resolved: dict[str, UUID | None] = {organizer.email: organizer.identifier}

        if draft.participant_user_ids:
            users = await self._users.get_by_ids(draft.participant_user_ids)
            if len(users) != len(set(draft.participant_user_ids)):
                raise NotFound(message='Часть выбранных участников не найдена.')

            for user in users:
                resolved.setdefault(user.email, user.identifier)

        requested = [str(email).strip().lower() for email in draft.participant_emails]
        unknown = [email for email in requested if email not in resolved]
        if not unknown:
            return resolved

        known = {user.email: user for user in await self._users.get_by_emails(unknown)}
        for email in unknown:
            if email in resolved:
                continue

            user = known.get(email)
            if user is None:
                user = await self._users.create(
                    User(
                        email=email,
                        status=UserStatus.invited,
                        office_id=office.identifier,
                    )
                )
                await logger.ainfo('Created an invited placeholder account', email=email)

            resolved[email] = user.identifier

        return resolved

    async def _notify_invited(
        self,
        organizer: User,
        participants: dict[str, UUID | None],
    ) -> None:
        """Send account setup instructions without creating a second meeting invitation."""
        user_ids = [user_id for user_id in participants.values() if user_id is not None]
        users = await self._users.get_by_ids(user_ids)
        invited = [user for user in users if user.status is UserStatus.invited]
        if not invited:
            return

        for user in invited:
            try:
                await self._email.send_registration_invitation_email(
                    user_email=user.email,
                    organizer_name=organizer.display_name,
                    registration_url=(
                        f'{config.PUBLIC_BASE_URL.rstrip("/")}/register.html?{urlencode({"email": user.email})}'
                    ),
                )
            except Exception as exc:
                await logger.awarning(
                    'Could not send a registration invitation email', email=user.email, error=str(exc)
                )

    # --------- CALENDAR ---------
    async def _publish_to_calendar(  # noqa: PLR0913
        self,
        *,
        organizer: User,
        office: Office,
        room: Room | None,
        equipment: list[Equipment],
        booking: Booking,
        attendee_emails: list[str],
        rrule: str | None,
    ) -> str | None:
        draft = self._event_draft(
            office=office,
            room=room,
            equipment=equipment,
            booking=booking,
            attendee_emails=attendee_emails,
            organizer_email=organizer.email,
            rrule=rrule,
        )

        return await self._calendar.create_event(organizer.identifier, draft)

    async def _reschedule_calendar(
        self, office: Office, room: Room | None, equipment: list[Equipment], previous: Booking, booking: Booking
    ) -> bool:
        if not booking.google_event_id:
            return False
        original = previous.reschedule_history[0] if previous.reschedule_history else {}
        old_start = datetime.fromisoformat(original['startsAt']) if original else previous.starts_at
        old_end = datetime.fromisoformat(original['endsAt']) if original else previous.ends_at
        draft = self._event_draft(
            office=office,
            room=room,
            equipment=equipment,
            booking=booking,
            attendee_emails=[],
            organizer_email='',
            rrule=None,
        )
        event_id, synced = await self._calendar.reschedule_event(
            booking.organizer_id,
            booking.google_event_id,
            draft,
            series=booking.series_id is not None,
            starts_at=old_start,
            ends_at=old_end,
            instance_id=booking.google_instance_id,
        )
        if event_id and booking.series_id:
            booking.google_instance_id = event_id
        return synced

    async def _notify_reschedule(
        self, office: Office, previous: Booking, booking: Booking, old_room: Room | None, room: Room | None
    ) -> None:
        participants = await self._participants.list_for_bookings([booking.identifier])

        def when(item):
            return (
                f'{item.starts_at.astimezone(office.zone):%d.%m.%Y %H:%M}-'
                f'{item.ends_at.astimezone(office.zone):%H:%M} ({office.timezone})'
            )

        for email in dict.fromkeys(item.email for item in participants):
            try:
                await self._email.send_booking_rescheduled_email(
                    user_email=email,
                    booking_title=booking.title,
                    previous_when=when(previous),
                    new_when=when(booking),
                    previous_room=old_room.name if old_room else 'Только оборудование',
                    new_room=room.name if room else 'Только оборудование',
                )
            except Exception:
                await logger.awarning('Could not send a reschedule notice', booking_id=str(booking.identifier))

    async def _withdraw_from_calendar(self, user: User, booking: Booking, *, whole_series: bool) -> bool:
        del user, whole_series
        if booking.google_event_id is None:
            return False
        if booking.series_id is not None:
            if booking.google_instance_id:
                return await self._calendar.delete_event(booking.organizer_id, booking.google_instance_id)
            original = booking.reschedule_history[0] if booking.reschedule_history else {}
            return await self._calendar.cancel_occurrence(
                booking.organizer_id,
                booking.google_event_id,
                datetime.fromisoformat(original['startsAt']) if original else booking.starts_at,
                datetime.fromisoformat(original['endsAt']) if original else booking.ends_at,
            )
        return await self._calendar.delete_event(booking.organizer_id, booking.google_event_id)

    @staticmethod
    def _event_draft(  # noqa: PLR0913
        *,
        office: Office,
        room: Room | None,
        equipment: list[Equipment],
        booking: Booking,
        attendee_emails: list[str],
        organizer_email: str,
        rrule: str | None,
    ) -> CalendarEventDraft:
        location = f'{room.name}, {office.name}' if room else office.name

        description = booking.description or ''
        if equipment:
            listed = ', '.join(item.name for item in equipment)
            description = f'{description}\n\nEquipment: {listed}'.strip()

        base_url = config.PUBLIC_BASE_URL.rstrip('/')
        links = '\n'.join((f'Встречи в Slotify: {base_url}/my-bookings.html',))
        description = f'{description}\n\n{links}'.strip()

        return CalendarEventDraft(
            event_id=(booking.series_id or booking.identifier).hex,
            title=booking.title,
            description=description or None,
            location=location,
            starts_at=booking.starts_at,
            ends_at=booking.ends_at,
            timezone=office.timezone,
            attendee_emails=attendee_emails,
            organizer_email=organizer_email,
            recurrence=rrule,
        )

    # --------- LOOKUPS ---------
    async def _require_office(self, office_id: UUID) -> Office:
        office = await self._offices.get_by_id(office_id)
        if office is None:
            raise NotFound(message='Офис не найден.')

        if not office.is_active:
            raise ResourceInactive(message=f'Офис «{office.name}» отключён для бронирования.')

        return office

    async def _require_booking(self, booking_id: UUID) -> Booking:
        booking = await self._bookings.get_by_id(booking_id)
        if booking is None:
            raise NotFound(message='Встреча не найдена.')

        return booking
