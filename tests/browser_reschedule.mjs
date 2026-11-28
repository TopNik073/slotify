// Node.js 22+, a static frontend server, and a disposable Chrome with remote debugging.
// All API calls below are fixtures; no email, Google account or database is touched.
import assert from 'node:assert/strict';
import { writeFile } from 'node:fs/promises';

const base = process.env.SLOTIFY_PREVIEW_URL || 'http://127.0.0.1:8027';
const debug = process.env.SLOTIFY_CHROME_URL || 'http://127.0.0.1:9237';
const target = await fetch(`${debug}/json/new?about:blank`, { method: 'PUT' }).then((response) => response.json());
const socket = new WebSocket(target.webSocketDebuggerUrl);
await new Promise((resolve, reject) => { socket.onopen = resolve; socket.onerror = reject; });
const pending = new Map();
const exceptions = [];
let nextId = 0;
socket.onmessage = ({ data }) => {
  const message = JSON.parse(data);
  if (message.id) {
    const job = pending.get(message.id);
    pending.delete(message.id);
    if (message.error) job.reject(message.error); else job.resolve(message.result);
  }
  if (message.method === 'Runtime.exceptionThrown') exceptions.push(message.params.exceptionDetails);
};
const send = (method, params = {}) => new Promise((resolve, reject) => {
  const id = ++nextId;
  pending.set(id, { resolve, reject });
  socket.send(JSON.stringify({ id, method, params }));
});
const evaluate = async (expression) => {
  const result = await send('Runtime.evaluate', { expression, awaitPromise: true, returnByValue: true });
  if (result.exceptionDetails) throw new Error(JSON.stringify(result.exceptionDetails));
  return result.result.value;
};
const waitFor = async (expression) => {
  for (let index = 0; index < 100; index++) {
    if (await evaluate(expression)) return;
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  throw new Error(`Timed out: ${expression}; ${JSON.stringify(await evaluate('({ message: document.querySelector("#message")?.textContent, dialog: document.querySelector("#reschedule-message")?.textContent })'))}`);
};
const click = (selector) => evaluate(`document.querySelector(${JSON.stringify(selector)}).click()`);
const change = (selector, value) => evaluate(`{
  const input = document.querySelector(${JSON.stringify(selector)});
  input.value = ${JSON.stringify(value)};
  input.dispatchEvent(new Event('change', { bubbles: true }));
}`);

function fixtures() {
  const officeId = '10000000-0000-0000-0000-000000000001';
  const userId = '20000000-0000-0000-0000-000000000001';
  const roomId = '30000000-0000-0000-0000-000000000001';
  const secondRoomId = '30000000-0000-0000-0000-000000000002';
  const equipmentId = '40000000-0000-0000-0000-000000000001';
  const day = new Date(Date.now() + 3 * 86400000).toISOString().slice(0, 10);
  const user = { id: userId, email: 'alex@example.com', fullName: 'Алексей', role: 'user', status: 'active', officeId, googleCalendarConnected: true };
  const room = { id: roomId, officeId, name: 'Нева', floor: '2', capacity: 6, isActive: true };
  const secondRoom = { ...room, id: secondRoomId, name: 'Волга' };
  const equipmentOnly = new URLSearchParams(location.search).has('equipmentOnly');
  const office = { id: officeId, name: 'Москва', city: 'Москва', timezone: 'Europe/Moscow', isActive: true,
    workdays: [1, 2, 3, 4, 5, 6, 7], opensAt: '09:00:00', closesAt: '20:00:00', slotMinutes: 30,
    minBookingMinutes: 30, maxBookingMinutes: 480, bookingHorizonDays: 90 };
  const item = { id: equipmentId, name: 'Проектор', officeId, type: 'projector' };
  let booking = { id: '50000000-0000-0000-0000-000000000001', title: 'Планирование', description: 'Встреча команды',
    organizerId: userId, officeId, seriesId: '60000000-0000-0000-0000-000000000001',
    startsAt: `${day}T07:00:00Z`, endsAt: `${day}T08:00:00Z`, status: 'active', room: equipmentOnly ? null : room,
    equipment: [item], participants: [{ userId, email: user.email, isOrganizer: true, response: 'accepted' }],
    calendarSynced: true, rescheduleHistory: [] };
  window.__requests = [];
  window.__day = day;
  window.__room = secondRoomId;
  window.__equipment = equipmentId;
  const access = `header.${btoa(JSON.stringify({ exp: Date.now() / 1000 + 3600 }))}.signature`;
  localStorage.setItem('slotify.accessToken', access);
  localStorage.setItem('slotify.refreshToken', 'fixture-refresh');
  window.fetch = async (input, options = {}) => {
    const url = new URL(input, location.origin);
    const path = url.pathname.replace('/api/v1', '');
    const body = options.body ? JSON.parse(options.body) : null;
    window.__requests.push({ path, body, query: Object.fromEntries(url.searchParams), method: options.method || 'GET' });
    const json = (data, status = 200) => new Response(JSON.stringify(data), { status, headers: { 'Content-Type': 'application/json' } });
    if (path === '/users/me') return json(user);
    if (path === '/offices/') return json({ offices: [office] });
    if (path === '/bookings/') return json({ bookings: [booking,
      { ...booking, id: 'other-booking', organizerId: 'another-user', title: 'Чужая встреча' },
    ] });
    if (path === '/rooms/availability') {
      const grid = Array.from({ length: 22 }, (_, index) => ({
        startsAt: new Date(Date.parse(`${url.searchParams.get('day')}T06:00:00Z`) + index * 1800000).toISOString(),
        endsAt: new Date(Date.parse(`${url.searchParams.get('day')}T06:00:00Z`) + (index + 1) * 1800000).toISOString(),
      }));
      return json({ office, day: url.searchParams.get('day'), slotGrid: window.__closedDay ? [] : grid,
        rooms: equipmentOnly || window.__closedDay ? [] : [{ room, slots: grid.map((slot) => ({ ...slot, isFree: true })) }] });
    }
    if (path.endsWith('/reschedule-options')) {
      if (window.__optionsFail) return json({ detail: 'Проверка доступности временно недоступна' }, 503);
      return json({ rooms: equipmentOnly ? [] : [room, secondRoom], unavailableEquipment: window.__busyEquipment ? [
        { id: equipmentId, name: 'Проектор', reason: 'Занято на выбранное время' },
      ] : [] });
    }
    if (path.startsWith('/bookings/') && options.method === 'PATCH') {
      if (window.__saveFail) return json({ code: 'booking_conflict', detail: 'Волга: переговорную уже заняли. Выберите другое время.' }, 409);
      const previous = booking;
      booking = { ...booking, startsAt: body.startsAt, endsAt: body.endsAt,
        room: body.roomId === secondRoomId ? secondRoom : previous.room,
        equipment: body.dropEquipmentIds.includes(equipmentId) ? [] : previous.equipment,
        rescheduleHistory: [...previous.rescheduleHistory, { startsAt: previous.startsAt, endsAt: previous.endsAt,
          room: previous.room?.name || 'Только оборудование' }] };
      return json(booking);
    }
    return json({ detail: 'Unexpected fixture route' }, 404);
  };
}

try {
  await send('Page.enable');
  await send('Runtime.enable');
  await send('Network.enable');
  await send('Network.setCacheDisabled', { cacheDisabled: true });
  await send('Emulation.setTimezoneOverride', { timezoneId: 'America/New_York' });
  await send('Emulation.setDeviceMetricsOverride', { width: 1440, height: 1000, deviceScaleFactor: 1, mobile: false });
  await send('Page.addScriptToEvaluateOnNewDocument', { source: `(${fixtures.toString()})()` });
  await send('Page.navigate', { url: `${base}/my-bookings.html` });
  await waitFor('document.querySelectorAll("[data-reschedule]").length === 1');
  await click('[data-reschedule]');
  await waitFor('document.querySelector("#reschedule-dialog").open && !document.querySelector("#reschedule-submit").disabled');
  assert.equal(await evaluate('document.querySelector("#reschedule-start").selectedOptions[0].textContent'), '10:00');
  assert.equal(await evaluate('document.querySelector("#reschedule-series").hidden'), false);
  await change('#reschedule-start', await evaluate('`${window.__day}T09:00:00.000Z`'));
  await waitFor('!document.querySelector("#reschedule-submit").disabled');
  await change('#reschedule-room', await evaluate('window.__room'));
  await waitFor('!document.querySelector("#reschedule-submit").disabled');
  await evaluate('window.__busyEquipment = true');
  await change('#reschedule-end', await evaluate('`${window.__day}T10:30:00.000Z`'));
  await waitFor('document.querySelector("#reschedule-equipment-list input")');
  assert.equal(await evaluate('document.querySelector("#reschedule-submit").disabled'), true);
  await click('#reschedule-equipment-list input');
  assert.equal(await evaluate('document.querySelector("#reschedule-submit").disabled'), false);
  await evaluate('window.__saveFail = true');
  await click('#reschedule-submit');
  await waitFor('!document.querySelector("#reschedule-submit").disabled && document.querySelector("#reschedule-message").textContent.includes("Волга")');
  assert.equal(await evaluate('document.querySelector("#reschedule-dialog").open'), true);
  await evaluate('window.__saveFail = false');
  await click('#reschedule-submit');
  await waitFor('!document.querySelector("#reschedule-dialog").open && document.querySelector("#bookings").textContent.includes("Перенесена")');
  assert.equal(await evaluate('window.__requests.filter((request) => request.method === "PATCH").at(-1).body.roomId'), await evaluate('window.__room'));
  assert.deepEqual(await evaluate('window.__requests.filter((request) => request.method === "PATCH").at(-1).body.dropEquipmentIds'), [await evaluate('window.__equipment')]);
  await send('Emulation.setDeviceMetricsOverride', { width: 320, height: 844, deviceScaleFactor: 1, mobile: true });
  await click('[data-reschedule]');
  await waitFor('!document.querySelector("#reschedule-submit").disabled || document.querySelector("#reschedule-equipment-list input")');
  assert.ok(await evaluate('document.documentElement.scrollWidth <= innerWidth'));
  assert.ok(await evaluate('document.querySelector("#reschedule-dialog").getBoundingClientRect().width <= innerWidth'));
  if (process.env.SLOTIFY_SCREENSHOT) {
    const result = await send('Page.captureScreenshot', { format: 'png', captureBeyondViewport: true });
    await writeFile(process.env.SLOTIFY_SCREENSHOT, Buffer.from(result.data, 'base64'));
  }
  await click('[data-close-reschedule]');
  await send('Page.navigate', { url: `${base}/my-bookings.html?equipmentOnly=1` });
  await waitFor('document.querySelector("[data-reschedule]")');
  await click('[data-reschedule]');
  await waitFor('!document.querySelector("#reschedule-submit").disabled');
  await evaluate('window.__optionsFail = true');
  await change('#reschedule-start', await evaluate('`${window.__day}T09:00:00.000Z`'));
  await waitFor('document.querySelector("#reschedule-message").textContent.includes("недоступна")');
  assert.equal(await evaluate('document.querySelector("#reschedule-submit").disabled'), true);
  assert.deepEqual(exceptions, []);
  console.log('Browser reschedule checks passed: office timezone, permissions, room and equipment selection, conflict retry, history, 320px layout, equipment-only bookings and availability failure.');
} finally {
  await send('Page.close').catch(() => {});
  socket.close();
}
