import { api } from './api.js';
import { describeError, escapeHtml, formatRange, shiftDay, showMessage, todayIso } from './ui.js';

export function createRescheduleDialog({ getOffice, onSaved }) {
  const $ = (id) => document.getElementById(`reschedule-${id}`);
  const dialog = $('dialog');
  let booking;
  let office;
  let slots = [];
  let version = 0;
  let busy = false;
  let loading = false;
  let available = false;
  const label = (iso) => new Date(iso).toLocaleTimeString('ru-RU', {
    hour: '2-digit', minute: '2-digit', timeZone: office.timezone,
  });

  function enableSave() {
    $('submit').disabled = busy || loading || !available || !$('start').value || !$('end').value ||
      (Boolean(booking.room) && !$('room').value) ||
      [...$('equipment-list').querySelectorAll('input')].some((input) => !input.checked);
  }

  async function loadOptions() {
    const current = ++version;
    loading = true;
    available = false;
    enableSave();
    showMessage($('message'), '');
    $('equipment-list').innerHTML = '';
    $('equipment').hidden = true;
    if (!$('start').value || !$('end').value) { loading = false; enableSave(); return; }
    const selectedRoom = $('room').value || booking.room?.id || undefined;
    try {
      const result = await api.bookings.rescheduleOptions(booking.id, {
        startsAt: $('start').value, endsAt: $('end').value, roomId: selectedRoom,
      });
      if (current !== version || !dialog.open) return;
      available = true;
      $('room').innerHTML = (booking.room ? '<option value="">Выберите переговорную</option>' : '<option value="">Только оборудование</option>') +
        result.rooms.map((room) => `<option value="${room.id}">${escapeHtml(room.name)}${room.floor ? ` · этаж ${escapeHtml(room.floor)}` : ''}</option>`).join('');
      if (result.rooms.some((room) => room.id === selectedRoom)) $('room').value = selectedRoom;
      $('room').required = Boolean(booking.room);
      $('equipment').hidden = !result.unavailableEquipment.length;
      $('equipment-list').innerHTML = result.unavailableEquipment.map((item) =>
        `<label class="checkbox-label"><input type="checkbox" value="${item.id}" />${escapeHtml(item.name)} — ${escapeHtml(item.reason)}</label>`).join('');
      if (!result.rooms.length && booking.room) showMessage($('message'), 'На это время свободных переговорных нет. Выберите другой интервал.');
    } catch (error) {
      if (current !== version || !dialog.open) return;
      $('room').innerHTML = '<option value="">Не удалось проверить доступность</option>';
      showMessage($('message'), describeError(error));
      // Do not submit stale availability after a failed check, including equipment-only bookings.
      return;
    } finally {
      if (current === version) { loading = false; enableSave(); }
    }
  }

  function populateEnds(preferred) {
    const start = new Date($('start').value);
    const options = slots.map((slot) => slot.endsAt).filter((end) => {
      const minutes = (new Date(end) - start) / 60000;
      return minutes >= office.minBookingMinutes && minutes <= office.maxBookingMinutes;
    });
    $('end').innerHTML = options.map((end) => `<option value="${end}">${label(end)}</option>`).join('');
    if (options.includes(preferred)) $('end').value = preferred;
    else {
      const duration = new Date(booking.endsAt) - new Date(booking.startsAt);
      const match = options.find((end) => new Date(end) - start === duration);
      if (match) $('end').value = match;
    }
  }

  async function loadDay() {
    const current = ++version;
    loading = true;
    available = false;
    $('start').innerHTML = $('end').innerHTML = '';
    enableSave();
    showMessage($('message'), '');
    try {
      const result = await api.rooms.availability(office.id, $('day').value);
      if (current !== version || !dialog.open) return;
      slots = (result.slotGrid || result.rooms[0]?.slots || []).filter((slot) => new Date(slot.startsAt) > new Date());
      $('start').innerHTML = slots.map((slot) => `<option value="${slot.startsAt}">${label(slot.startsAt)}</option>`).join('');
      const original = slots.find((slot) => new Date(slot.startsAt).getTime() === new Date(booking.startsAt).getTime());
      if (original) $('start').value = original.startsAt;
      const originalEnd = slots.find((slot) => new Date(slot.endsAt).getTime() === new Date(booking.endsAt).getTime());
      populateEnds(originalEnd?.endsAt);
      if (!slots.length) showMessage($('message'), 'На эту дату нет доступных слотов в рабочем расписании офиса.');
      loading = false;
      await loadOptions();
    } catch (error) {
      if (current === version) { loading = false; showMessage($('message'), describeError(error)); enableSave(); }
    }
  }

  async function open(value) {
    booking = value;
    office = getOffice(value.officeId);
    if (!office) throw new Error('Не удалось определить офис встречи.');
    busy = false;
    $('caption').textContent = `${value.title} · ${office.name} · ${office.timezone}. Сейчас: ${formatRange(value.startsAt, value.endsAt, office.timezone)}`;
    $('series').hidden = !value.seriesId;
    $('day').min = todayIso(office.timezone);
    $('day').max = shiftDay($('day').min, office.bookingHorizonDays);
    // Use the same date formatter as the rest of the app, independently of the browser timezone.
    const parts = new Intl.DateTimeFormat('en-CA', { timeZone: office.timezone, year: 'numeric', month: '2-digit', day: '2-digit' }).formatToParts(new Date(value.startsAt));
    const date = Object.fromEntries(parts.map((part) => [part.type, part.value]));
    $('day').value = `${date.year}-${date.month}-${date.day}`;
    $('room').innerHTML = value.room ? `<option value="${value.room.id}">${escapeHtml(value.room.name)}</option>` : '<option value="">Только оборудование</option>';
    dialog.showModal();
    await loadDay();
  }

  $('day').addEventListener('change', loadDay);
  $('start').addEventListener('change', () => { populateEnds(); void loadOptions(); });
  $('end').addEventListener('change', loadOptions);
  $('room').addEventListener('change', loadOptions);
  $('equipment-list').addEventListener('change', enableSave);
  dialog.querySelectorAll('[data-close-reschedule]').forEach((button) => button.addEventListener('click', () => { if (!busy) dialog.close(); }));
  dialog.addEventListener('close', () => { ++version; });
  dialog.addEventListener('cancel', (event) => { if (busy) event.preventDefault(); });
  $('form').addEventListener('submit', async (event) => {
    event.preventDefault();
    if ($('submit').disabled) return;
    busy = true;
    const controls = [...$('form').elements];
    controls.forEach((control) => { control.disabled = true; });
    showMessage($('message'), '');
    try {
      const result = await api.bookings.reschedule(booking.id, {
        startsAt: $('start').value, endsAt: $('end').value, roomId: $('room').value || null,
        dropEquipmentIds: [...$('equipment-list').querySelectorAll('input:checked')].map((input) => input.value),
      });
      dialog.close();
      await onSaved(result);
    } catch (error) { showMessage($('message'), describeError(error)); }
    finally { busy = false; controls.forEach((control) => { control.disabled = false; }); enableSave(); }
  });
  return { open };
}
