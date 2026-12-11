import { timingSafeEqual } from 'node:crypto';

export function requestsImmediateStrategies(url) {
  return url.searchParams.get('immediately') === '1';
}

export function allowsImmediateStrategies(req, url, token = process.env.H_STRATEGY_VIP_TOKEN) {
  const authorization = req.headers?.authorization;
  if (!requestsImmediateStrategies(url) || !token || typeof authorization !== 'string') return false;
  const expected = Buffer.from(`Bearer ${token}`);
  const actual = Buffer.from(authorization);
  return actual.length === expected.length && timingSafeEqual(actual, expected);
}

export function setStrategyCacheControl(res, url) {
  res.setHeader('Cache-Control', requestsImmediateStrategies(url)
    ? 'private, no-store'
    : 'public, max-age=15, s-maxage=30, stale-while-revalidate=30');
}

export function allowGet(req, res) {
  res.setHeader('X-Content-Type-Options', 'nosniff');
  if (req.method === 'GET') return true;
  res.setHeader('Allow', 'GET');
  res.setHeader('Cache-Control', 'no-store');
  res.status(405).json({ error: '僅支援 GET' });
  return false;
}
