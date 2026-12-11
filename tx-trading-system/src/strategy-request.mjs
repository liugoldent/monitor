export function fetchStrategyData(path, signal) {
  let token;
  try {
    token = localStorage.getItem('immediately')?.trim();
  } catch {
    // Use the public view if browser storage is unavailable.
  }
  if (!token || !/^[!-~]+$/.test(token)) return fetch(path, { signal });

  const url = new URL(path, window.location.origin);
  url.searchParams.set('immediately', '1');
  return fetch(url, { signal, headers: { Authorization: `Bearer ${token}` }, cache: 'no-store' });
}
