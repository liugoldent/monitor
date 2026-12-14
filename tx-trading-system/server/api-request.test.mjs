import test from 'node:test';
import assert from 'node:assert/strict';
import { MongoClient } from 'mongodb';
import market from '../api/market.js';
import chartSignals from '../api/chart-signals.js';
import strategies from '../api/strategies.js';
import health from '../api/health.js';
import { requestsImmediateStrategies, setStrategyCacheControl } from './api-request.mjs';

function response() {
  return {
    headers: {},
    statusCode: null,
    body: null,
    setHeader(name, value) { this.headers[name] = value; },
    status(code) { this.statusCode = code; return this; },
    json(value) { this.body = value; return this; },
  };
}

test('public data APIs reject POST before touching MongoDB', async () => {
  for (const handler of [market, chartSignals, strategies]) {
    const res = response();
    await handler({ method: 'POST', url: '/api/market' }, res);
    assert.equal(res.statusCode, 405);
    assert.equal(res.headers.Allow, 'GET');
    assert.equal(res.headers['Cache-Control'], 'no-store');
  }
});

test('invalid and overly broad queries fail before opening MongoDB', async () => {
  const invalidMarket = response();
  await market({ method: 'GET', url: '/api/market?date=invalid' }, invalidMarket);
  assert.equal(invalidMarket.statusCode, 400);
  const broadSignals = response();
  await chartSignals({ method: 'GET', url: '/api/chart-signals?from=2026-01-01&date=2026-11-28' }, broadSignals);
  assert.equal(broadSignals.statusCode, 400);
});

test('health endpoint remains available for GET only', () => {
  const get = response();
  health({ method: 'GET' }, get);
  assert.equal(get.statusCode, 200);
  const post = response();
  health({ method: 'POST' }, post);
  assert.equal(post.statusCode, 405);
});

test('only immediately=true selects the live response and bypasses shared caching', () => {
  const vipUrl = new URL('https://example.test/api/strategies?immediately=true');
  const publicUrl = new URL('https://example.test/api/strategies');
  assert.equal(requestsImmediateStrategies(vipUrl), true);
  assert.equal(requestsImmediateStrategies(publicUrl), false);
  assert.equal(requestsImmediateStrategies(new URL('?immediately=false', publicUrl)), false);

  const vipResponse = response();
  setStrategyCacheControl(vipResponse, true);
  assert.equal(vipResponse.headers['Cache-Control'], 'private, no-store');
  const publicResponse = response();
  setStrategyCacheControl(publicResponse, false);
  assert.match(publicResponse.headers['Cache-Control'], /^public,/);
});

test('only H3 uses latest trades in VIP mode and H-series responses omit entry prices', async t => {
  const env = process.env;
  t.mock.method(Date, 'now', () => Date.parse('2026-11-29T04:00:00Z'));
  process.env = { ...env, MONGO_URI: 'mongodb://localhost' };
  t.after(() => { process.env = env; });

  const older = { timestamp: '2026-11-29 11:20:00', action: 'enter', side: 'bull', price: 38000 };
  const newer = { timestamp: '2026-11-29 11:55:00', action: 'enter', side: 'bear', price: 38100 };
  t.mock.method(MongoClient.prototype, 'db', () => ({
    collection(name) {
      return {
        find(filter) {
          const records = name === 'strategy_signals'
            ? [{ strategy_code: 'EF', previous_position: 0, new_position: 1 }]
            : [newer, older].filter(row => row.timestamp <= filter.timestamp.$lte);
          return {
            sort() { return this; },
            limit(count) { return { toArray: async () => records.slice(0, count) }; },
            toArray: async () => records,
          };
        },
      };
    },
  }));

  const vipChart = response();
  await chartSignals({ method: 'GET', url: '/api/chart-signals?date=2026-11-29&immediately=true' }, vipChart);
  assert.equal(vipChart.statusCode, 200);
  const olderPosition = { position: 1, time: older.timestamp };
  const newerPosition = { position: -1, time: newer.timestamp };
  assert.deepEqual(vipChart.body.positions, { h2: olderPosition, h3: newerPosition });
  assert.ok(vipChart.body.signals.some(signal => signal.strategy === 'h3' && signal.time === newer.timestamp));
  assert.ok(vipChart.body.signals.every(signal => signal.strategy !== 'h2' || signal.time === older.timestamp));

  const vipBoard = response();
  await strategies({ method: 'GET', url: '/api/strategies?immediately=true' }, vipBoard);
  assert.equal(vipBoard.statusCode, 200);
  assert.deepEqual(vipBoard.body.hPositions, { h2: olderPosition, h3: newerPosition });
  assert.doesNotMatch(JSON.stringify(vipBoard.body), /"floatingPoints"/);

  const publicBoard = response();
  await strategies({ method: 'GET', url: '/api/strategies' }, publicBoard);
  assert.equal(publicBoard.statusCode, 200);
  assert.deepEqual(publicBoard.body.hPositions, { h2: olderPosition, h3: olderPosition });
  assert.doesNotMatch(JSON.stringify(publicBoard.body), /"floatingPoints"/);
});

test('live market bypasses cached rows and discovers a new trading date', async t => {
  const env = process.env;
  process.env = { ...env, MONGO_URI: 'mongodb://localhost' };
  t.after(() => { process.env = env; });
  let date = '2026-12-11';
  let reads = 0;
  t.mock.method(MongoClient.prototype, 'db', () => ({
    collection() {
      return {
        distinct: async () => [date],
        find() {
          reads++;
          return { sort() { return this; }, limit() { return this; }, toArray: async () => [] };
        },
      };
    },
  }));
  const read = async url => {
    const res = response();
    await market({ method: 'GET', url }, res);
    assert.equal(res.statusCode, 200);
    return res;
  };
  await read('/api/market');
  date = '2026-12-14';
  for (let i = 0; i < 2; i++) {
    const live = await read('/api/market?immediately=true');
    assert.equal(live.headers['Cache-Control'], 'private, no-store');
    assert.equal(live.body.date, date);
  }
  assert.equal((await read('/api/market')).body.date, '2026-12-11');
  assert.equal(reads, 6);
});
