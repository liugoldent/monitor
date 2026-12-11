import test from 'node:test';
import assert from 'node:assert/strict';
import { MongoClient } from 'mongodb';
import market from '../api/market.js';
import chartSignals from '../api/chart-signals.js';
import strategies from '../api/strategies.js';
import health from '../api/health.js';
import { allowsImmediateStrategies, setStrategyCacheControl } from './api-request.mjs';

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

test('VIP strategy requests require the configured token and use private responses', () => {
  const vipUrl = new URL('https://example.test/api/strategies?immediately=1');
  const publicUrl = new URL('https://example.test/api/strategies');
  const valid = { headers: { authorization: 'Bearer test-token' } };
  assert.equal(allowsImmediateStrategies(valid, vipUrl, 'test-token'), true);
  assert.equal(allowsImmediateStrategies(valid, vipUrl, ''), false);
  assert.equal(allowsImmediateStrategies(valid, publicUrl, 'test-token'), false);
  assert.equal(allowsImmediateStrategies({}, vipUrl, 'test-token'), false);
  assert.equal(allowsImmediateStrategies(valid, vipUrl, 'badx-token'), false);

  const vipResponse = response();
  setStrategyCacheControl(vipResponse, vipUrl);
  assert.equal(vipResponse.headers['Cache-Control'], 'private, no-store');
  const publicResponse = response();
  setStrategyCacheControl(publicResponse, publicUrl);
  assert.match(publicResponse.headers['Cache-Control'], /^public,/);
});

test('only H3 uses latest trades in VIP mode and strategy responses omit floating points', async t => {
  const env = process.env;
  t.mock.method(Date, 'now', () => Date.parse('2026-11-29T04:00:00Z'));
  process.env = { ...env, MONGO_URI: 'mongodb://localhost', H_STRATEGY_VIP_TOKEN: 'test-token' };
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

  const headers = { authorization: 'Bearer test-token' };
  const vipChart = response();
  await chartSignals({ method: 'GET', url: '/api/chart-signals?date=2026-11-29&immediately=1', headers }, vipChart);
  assert.equal(vipChart.statusCode, 200);
  assert.equal(vipChart.body.positions.h2.time, older.timestamp);
  assert.equal(vipChart.body.positions.h3.time, newer.timestamp);
  assert.ok(vipChart.body.signals.some(signal => signal.strategy === 'h3' && signal.time === newer.timestamp));
  assert.ok(vipChart.body.signals.every(signal => signal.strategy !== 'h2' || signal.time === older.timestamp));

  const vipBoard = response();
  await strategies({ method: 'GET', url: '/api/strategies?immediately=1', headers }, vipBoard);
  assert.equal(vipBoard.statusCode, 200);
  assert.equal(vipBoard.body.hPositions.h2.entryPrice, older.price);
  assert.equal(vipBoard.body.hPositions.h3.entryPrice, newer.price);
  assert.doesNotMatch(JSON.stringify(vipBoard.body), /"floatingPoints"/);

  const publicBoard = response();
  await strategies({ method: 'GET', url: '/api/strategies' }, publicBoard);
  assert.equal(publicBoard.statusCode, 200);
  assert.equal(publicBoard.body.hPositions.h3.time, older.timestamp);
  assert.doesNotMatch(JSON.stringify(publicBoard.body), /"floatingPoints"/);
});
