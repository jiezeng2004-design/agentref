"""Metadata ordering and comparisons for the session index."""

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Lock


_ISO_ORDER_CACHE_LIMIT = 4096
_ISO_ORDER_CACHE_SEEN = object()
_ISO_ORDER_CACHE_MISS = object()
_ISO_ORDER_CACHE = {}
_ISO_ORDER_CACHE_LOCK = Lock()
SESSION_COLUMNS = ("ref", "agent", "sessionId", "title", "cwd", "createdAt", "updatedAt",
                   "sourcePath", "latestAgentState", "mtime", "size", "offset", "fingerprint", "warnings")
SEARCH_DOCUMENT_POSITIONS = tuple(SESSION_COLUMNS.index(name)
                                  for name in ("ref", "agent", "sessionId", "title", "cwd"))


def _session_order_key(updated_at, created_at, mtime):
    for raw in (updated_at, created_at):
        if not isinstance(raw, str):
            continue
        value = _iso_session_order_key(raw)
        if value is not None:
            return value
    try:
        value = datetime.fromtimestamp(mtime / 1_000_000_000, timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        value = datetime.fromtimestamp(0, timezone.utc)
    return _datetime_order_key(value)


def _iso_session_order_key(raw):
    if len(raw) > 128:
        return _parse_iso_session_order_key(raw)
    value = _ISO_ORDER_CACHE.get(raw, _ISO_ORDER_CACHE_MISS)
    if value is not _ISO_ORDER_CACHE_MISS and value is not _ISO_ORDER_CACHE_SEEN:
        return value
    with _ISO_ORDER_CACHE_LOCK:
        value = _ISO_ORDER_CACHE.get(raw, _ISO_ORDER_CACHE_MISS)
        if value is not _ISO_ORDER_CACHE_MISS:
            if value is _ISO_ORDER_CACHE_SEEN:
                value = _parse_iso_session_order_key(raw)
                _ISO_ORDER_CACHE[raw] = value
            return value
        value = _parse_iso_session_order_key(raw)
        if len(_ISO_ORDER_CACHE) >= _ISO_ORDER_CACHE_LIMIT:
            _ISO_ORDER_CACHE.clear()
        _ISO_ORDER_CACHE[raw] = _ISO_ORDER_CACHE_SEEN
        return value


def _parse_iso_session_order_key(raw):
    try:
        value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return _datetime_order_key(value)


def _datetime_order_key(value):
    offset = value.utcoffset() or timedelta(0)
    # Convert to an integer UTC timeline without datetime.astimezone(), which
    # can overflow for valid ISO dates near year 1 or 9999.
    local_us = (((value.toordinal() - 1) * 24 + value.hour) * 60 + value.minute) * 60_000_000
    local_us += value.second * 1_000_000 + value.microsecond
    offset_us = ((offset.days * 24 + offset.seconds // 3600) * 60 + (offset.seconds % 3600) // 60) * 60_000_000
    offset_us += (offset.seconds % 60) * 1_000_000 + offset.microseconds
    return local_us - offset_us


def _search_casefold(value):
    # Older SQLite trigram tokenizers stop at NUL. Only this temporary candidate
    # document is normalized; exact matching still uses the original metadata.
    # Queries containing NUL bypass FTS, so replacing it cannot lose a valid gram.
    return value.casefold().replace("\x00", " ") if isinstance(value, str) else ""


def _search_document_changed(old, values):
    if old is None:
        return True
    if isinstance(old, tuple):
        return any(old[position] != values[position] for position in SEARCH_DOCUMENT_POSITIONS)
    return any(old[name] != values[position]
               for position, name in zip(SEARCH_DOCUMENT_POSITIONS,
                                         ("ref", "agent", "sessionId", "title", "cwd")))


def _path_name(value):
    if not isinstance(value, str):
        return Path(value).name
    separators = os.sep + (os.altsep or "")
    drive, tail = os.path.splitdrive(value)
    if not tail or not tail.strip(separators):
        return ""
    return os.path.basename(value.rstrip(separators))


def _alias_identity_changed(old, values):
    if old is None:
        return True
    for key, value in values.items():
        previous = old[SESSION_COLUMNS.index(key)] if isinstance(old, tuple) else old[key]
        if previous != value:
            return True
    return False
