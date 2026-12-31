export function subscribeImmediate(onChange) {
  const onStorage = event => {
    if (event.key === 'immediately' || event.key === null) onChange();
  };
  window.addEventListener('storage', onStorage);
  window.addEventListener('focus', onChange);
  return () => {
    window.removeEventListener('storage', onStorage);
    window.removeEventListener('focus', onChange);
  };
}

export function isImmediate() {
  let immediately = false;
  try {
    immediately = localStorage.getItem('immediately') === 'true';
  } catch {
    // Use the public view if browser storage is unavailable.
  }
  return immediately;
}

export function fetchStrategyData(path, signal, immediately = isImmediate()) {
  if (!immediately) return fetch(path, { signal });

  const url = new URL(path, window.location.origin);
  url.searchParams.set('immediately', 'true');
  return fetch(url, { signal, cache: 'no-store' });
}
