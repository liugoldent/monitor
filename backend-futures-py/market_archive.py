"""Weekly Taipei market snapshots into monthly files, with off-session compaction."""
from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Taipei")
PRICES = "webhook_data_1min.csv"
CHIPS = "mxf_value.csv"
FIELDS = {PRICES: b"Record Time", CHIPS: b"time"}


@contextmanager
def writer_lock(path):
    """Lock the stable sidecar, never the inode being replaced."""
    path = Path(path)
    if path.name not in FIELDS:
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with (path.parent / (path.name + ".lock")).open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
        yield  # Closing the handle also releases the lock on exceptions.


def _index(path):
    return path.parent / "archive" / (path.name + ".index.json")


def _catalog(path):
    try:
        entries = json.loads(_index(path).read_bytes())
    except FileNotFoundError:
        return {}
    if not isinstance(entries, dict) or any(not re.fullmatch(r"\d{4}-\d{2}", k) for k in entries):
        raise ValueError(f"Invalid archive index: {path.name}")
    return entries


def archived_parts(path, live, since=""):
    """Pin the live handle first. An index published before a swap is safe
    for both generations: months still in the live file are never replayed.
    """
    if path.name not in FIELDS:
        return
    header = live.readline()
    first = live.readline()[:7].decode("utf-8")
    live.seek(0)
    for month, digest in sorted(_catalog(path).items()):
        if month < since[:7] or (first and month >= first):
            continue
        part = path.parent / "archive" / month / path.name
        data = part.read_bytes()
        if not data.startswith(header) or hashlib.sha256(data).hexdigest() != digest:
            raise ValueError(f"Archive verification failed: {part}")
        yield data[len(header):]


@contextmanager
def history_lines(path, since=""):
    """Expose one header and the original row order to csv.DictReader."""
    path = Path(path)
    if path.name not in FIELDS:
        with path.open(encoding="utf-8-sig", newline="") as f:
            yield f
        return
    with path.open("rb") as live:
        def lines():
            header = live.readline()
            yield header.decode("utf-8-sig")
            live.seek(0)
            for part in archived_parts(path, live, since):
                for line in part.splitlines(keepends=True):
                    yield line.decode("utf-8")
            live.readline()
            for line in live:
                yield line.decode("utf-8")
        yield lines()


@contextmanager
def _staged(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".market-", delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
            f.close()
            if tmp.read_bytes() != data:
                raise OSError(f"Write verification failed: {path}")
            yield tmp
        finally:
            f.close()
            tmp.unlink(missing_ok=True)


def _publish(path, data):
    with _staged(path, data) as tmp:
        tmp.replace(path)
    if os.name == "posix":
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _partition(path, data, month, previous):
    """Preserve raw bytes, including duplicate rows and original line endings."""
    header, _, body = data.partition(b"\n")
    header += b"\n"
    columns = next(csv.reader([header.decode("utf-8-sig")]))
    if not columns or not data.endswith(b"\n") or columns[0].encode() != FIELDS[path.name]:
        raise ValueError(f"Incomplete or unexpected file: {path.name}")
    groups = {}
    kept = bytearray(header)
    for row in body.splitlines(keepends=True):
        fields = next(csv.reader([row.decode("utf-8")], strict=True))
        if len(fields) != len(columns) or not row.endswith(b"\n"):
            raise ValueError(f"Unexpected row in {path.name}")
        stamp = datetime.fromisoformat(fields[0])
        key = stamp.strftime("%Y-%m")
        if fields[0][:7] != key or not row.startswith(key.encode()):
            raise ValueError(f"Invalid local timestamp in {path.name}")
        if key > month:
            raise ValueError(f"Future month in {path.name}")
        if key not in groups:
            groups[key] = bytearray(header)
        groups[key].extend(row)
        if key >= previous:
            kept.extend(row)
    return header, groups, kept


def maintenance(now):
    # Taipei Saturday 05:15 through Sunday, including a late weekend boot.
    return now.weekday() == 6 or (now.weekday() == 5 and (now.hour, now.minute) >= (5, 15))


def archive_file(path, now, *, clock):
    if not maintenance(now):
        return False
    month = now.strftime("%Y-%m")
    previous = (now.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    original = path.read_bytes()
    header, groups, kept = _partition(path, original, month, previous)
    index = _catalog(path)
    # Verify previously retired months before extending the chain. A missing
    # or edited archive must not silently become the new historical baseline.
    for key, digest in index.items():
        part = path.parent / "archive" / key / path.name
        if hashlib.sha256(part.read_bytes()).hexdigest() != digest:
            raise ValueError(f"Archive verification failed: {part}")
    removed = bytearray()
    for key, data in sorted(groups.items()):
        target = path.parent / "archive" / key / path.name
        existing = target.read_bytes() if target.exists() else b""
        if key in index and hashlib.sha256(data).hexdigest() != index[key]:
            raise ValueError(f"Conflicting indexed archive: {target}")
        if not data.startswith(existing):
            raise ValueError(f"Conflicting history, preserved both files: {target}")
        if data != existing:
            _publish(target, data)
        if target.read_bytes() != data:
            raise OSError(f"Verification failed: {target}")
        if key < previous:
            index[key] = hashlib.sha256(data).hexdigest()
            removed.extend(data[len(header):])
    if not removed:
        return False
    # A grouped archive must reconstruct the exact input, never silently sort it.
    if header + removed + kept[len(header):] != original:
        raise ValueError(f"Interleaved months, retaining original: {path.name}")
    if len(kept) == len(header):
        raise ValueError(f"No recent samples, retaining original: {path.name}")
    with _staged(path, kept) as tmp:
        tmp.chmod(path.stat().st_mode & 0o777)
        _publish(_index(path), json.dumps(index, sort_keys=True).encode())
        if _catalog(path) != index:
            raise OSError(f"Archive index verification failed: {path.name}")
        with writer_lock(path):
            current = clock()
            if not maintenance(current) or current.date() != now.date() or path.read_bytes() != original:
                raise RuntimeError(f"Window or contents changed, retry: {path.name}")
            tmp.replace(path)
    return True


def taipei_now():
    return datetime.now(TZ)


def tick(folder, completed, clock=taipei_now):
    now = clock()
    if not maintenance(now):
        return
    saturday = now.date() - timedelta(days=now.weekday() - 5)
    for name in FIELDS:
        if completed.get(name) == saturday:
            continue
        try:
            trimmed = archive_file(folder / name, now, clock=clock)
            completed[name] = saturday
            print(f"{now.isoformat()} {name} verified, trimmed={trimmed}", flush=True)
        except Exception as exc:
            print(f"{name} archive deferred: {exc}", flush=True)


def run(folder, clock=taipei_now):
    completed = {}
    while True:
        tick(folder, completed, clock)
        now = clock()
        time.sleep(max(0.1, 60 - now.second - now.microsecond / 1e6))


if __name__ == "__main__":
    run(Path(__file__).resolve().parent / "tv_doc")
