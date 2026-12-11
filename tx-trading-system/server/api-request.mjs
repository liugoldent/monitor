export function requestsImmediateStrategies(url) {
  return url.searchParams.get('immediately') === 'true';
}

export function setStrategyCacheControl(res, immediately) {
  res.setHeader('Cache-Control', immediately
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
