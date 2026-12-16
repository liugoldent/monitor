import test from 'node:test';
import assert from 'node:assert/strict';
import { loadH3Results } from './mongo-data.mjs';

test('H3 returns only the five latest visible exits, oldest first, without amounts', async () => {
  const cutoff = '2026-12-16 14:00:00';
  const db = {
    collection(name) { assert.equal(name, 'h_trades'); return this; },
    find(filter) {
      assert.deepEqual(filter, { action: 'exiting', timestamp: { $lte: cutoff } });
      return this;
    },
    sort(order) { assert.deepEqual(order, { timestamp: -1 }); return this; },
    limit(count) { assert.equal(count, 5); return this; },
    toArray() { return ['2730', -4220, '0', '', null].map(pnl => ({ pnl })); },
  };
  assert.deepEqual(await loadH3Results(db, cutoff), [null, null, 0, -1, 1]);
});
