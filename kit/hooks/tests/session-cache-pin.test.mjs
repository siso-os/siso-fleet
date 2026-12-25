import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { after, test } from 'node:test';
import { evaluateCachePin } from '../hooks/session-cache-pin.mjs';

const temps = [];
const makeTemp = () => {
  const dir = mkdtempSync(join(tmpdir(), 'cache-pin-'));
  temps.push(dir);
  return dir;
};
after(() => {
  for (const d of temps) rmSync(d, { recursive: true, force: true });
});

test('off by default and silent on normal same-seat turns within 270s', () => {
  const dir = makeTemp();
  const base = { session_id: 'chat-1', seat: 'seat-a', est_tokens: 100_000 };
  assert.equal(evaluateCachePin(base, { SISO_STATE_HOME: dir }, 1_000), null);

  const env = { SISO_STATE_HOME: dir, SISO_CACHE_PIN_GUARD: '1' };
  const first = evaluateCachePin(base, env, 1_000);
  assert.equal(first?.ok, true);
  assert.deepEqual(first?.alerts, []);

  const second = evaluateCachePin(base, env, 121_000); // +120s, same seat
  assert.equal(second?.ok, true);
  assert.deepEqual(second?.alerts, []);
});

test('flags SEAT_FLIP_REBILL when active >=40k session switches login seat', () => {
  const dir = makeTemp();
  const env = { SISO_STATE_HOME: dir, SISO_CACHE_PIN_GUARD: '1' };
  evaluateCachePin({ session_id: 'chat-2', seat: 'seat-a', est_tokens: 100_000 }, env, 1_000);
  const flipped = evaluateCachePin({ session_id: 'chat-2', seat: 'seat-b', est_tokens: 100_000 }, env, 61_000);
  assert.equal(flipped?.ok, false);
  assert.deepEqual(flipped?.alerts.map((a) => a.code), ['SEAT_FLIP_REBILL']);
  assert.equal(flipped?.state.seatFlips, 1);
  assert.match(flipped?.message || '', /seat-a -> seat-b/);
});

test('flags TTL_CLIFF_RISK when active >=80k session goes idle past 270s', () => {
  const dir = makeTemp();
  const env = { SISO_STATE_HOME: dir, SISO_CACHE_PIN_GUARD: '1' };
  evaluateCachePin({ session_id: 'chat-3', seat: 'seat-a', est_tokens: 100_000 }, env, 1_000);
  const cold = evaluateCachePin({ session_id: 'chat-3', seat: 'seat-a', est_tokens: 100_000 }, env, 311_000); // +310s
  assert.equal(cold?.ok, false);
  assert.deepEqual(cold?.alerts.map((a) => a.code), ['TTL_CLIFF_RISK']);
  assert.equal(cold?.state.ttlCliffs, 1);
});

test('small <40k session seat flip and <80k idle stay silent to avoid false alarms', () => {
  const dir = makeTemp();
  const env = { SISO_STATE_HOME: dir, SISO_CACHE_PIN_GUARD: '1' };
  evaluateCachePin({ session_id: 'chat-4', seat: 'seat-a', est_tokens: 15_000 }, env, 1_000);
  const res = evaluateCachePin({ session_id: 'chat-4', seat: 'seat-b', est_tokens: 20_000 }, env, 400_000);
  assert.equal(res?.ok, true);
  assert.deepEqual(res?.alerts, []);
});
