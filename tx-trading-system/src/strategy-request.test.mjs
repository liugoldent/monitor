import test from 'node:test';
import assert from 'node:assert/strict';
import { fetchStrategyData, subscribeImmediate } from './strategy-request.mjs';

test('chart rechecks immediate mode on focus, cross-tab changes and storage clear', t => {
  globalThis.window = new EventTarget();
  t.after(() => { delete globalThis.window; });
  const notify = t.mock.fn();
  const unsubscribe = subscribeImmediate(notify);
  const change = key => window.dispatchEvent(Object.assign(new Event('storage'), { key }));
  change('tx-theme');
  assert.equal(notify.mock.callCount(), 0);
  change('immediately');
  change(null);
  window.dispatchEvent(new Event('focus'));
  assert.equal(notify.mock.callCount(), 3);
  unsubscribe();
  change('immediately');
  window.dispatchEvent(new Event('focus'));
  assert.equal(notify.mock.callCount(), 3);
});

test('market and signals follow localStorage and preserve date filters', async t => {
  let value = 'true';
  const storage = Object.getOwnPropertyDescriptor(globalThis, 'localStorage');
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: {
    getItem: key => key === 'immediately' ? value : null,
  } });
  globalThis.window = { location: { origin: 'https://example.test' } };
  t.after(() => {
    delete globalThis.window;
    delete globalThis.localStorage;
    if (storage) Object.defineProperty(globalThis, 'localStorage', storage);
  });
  t.mock.method(globalThis, 'fetch', async (url, options) => ({ url, options }));
  for (const path of ['/api/market', '/api/chart-signals?date=2026-12-14']) {
    value = 'true';
    const live = await fetchStrategyData(path);
    assert.equal(live.url.searchParams.get('immediately'), 'true');
    assert.equal(live.options.cache, 'no-store');
    live.url.searchParams.delete('immediately');
    assert.equal(live.url.pathname + live.url.search, path);
    value = null;
    assert.equal((await fetchStrategyData(path)).url, path);
  }
});
