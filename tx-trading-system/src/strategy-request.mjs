export function fetchStrategyData(path, signal) {
  let immediately = false;
  try {
    immediately = localStorage.getItem('immediately') === 'true';
  } catch {
    // Use the public view if browser storage is unavailable.
  }
  if (!immediately) return fetch(path, { signal });

  const url = new URL(path, window.location.origin);
  url.searchParams.set('immediately', 'true');
  return fetch(url, { signal, cache: 'no-store' });
}
