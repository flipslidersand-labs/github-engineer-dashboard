"""SQLite-backed TTL cache for GitHub API responses (Issue #1).

Caching responses keeps the dashboard usable when the GitHub rate limit is
exhausted: a stale-but-present entry beats an error screen. TTL defaults to
5 minutes.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
import weakref
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)


class SQLiteCache:
    def __init__(
        self,
        path: str,
        ttl_seconds: int = 300,
        *,
        clock: Callable[[], float] = time.time,
        purge_interval: float = 60.0,
    ) -> None:
        self._ttl = ttl_seconds
        self._clock = clock
        self._purge_interval = purge_interval
        self._next_purge = clock() + purge_interval
        self._lock = threading.Lock()
        # Weak values: a lock disappears once no caller holds it, so the dict stays bounded.
        self._key_locks: weakref.WeakValueDictionary[str, threading.Lock] = (
            weakref.WeakValueDictionary()
        )
        self._key_locks_guard = threading.Lock()
        # check_same_thread=False: FastAPI serves requests across a threadpool;
        # a process-wide lock serializes access to this single connection.
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS cache ("
            "  key TEXT PRIMARY KEY,"
            "  value TEXT NOT NULL,"
            "  expires_at REAL NOT NULL"
            ")"
        )
        self._conn.commit()

    def get(self, key: str) -> Any | None:
        """Return the cached value, or None if missing, expired or unreadable.

        The cache is an optimization: a SQLite error or a corrupt value is a miss,
        and a corrupt row is dropped so the key does not fail until it expires.
        """
        now = self._clock()
        with self._lock:
            try:
                row = self._conn.execute(
                    "SELECT value, expires_at FROM cache WHERE key = ?", (key,)
                ).fetchone()
                if row is None:
                    return None
                value, expires_at = row
                if expires_at <= now:
                    self._conn.execute("DELETE FROM cache WHERE key = ?", (key,))
                    self._conn.commit()
                    return None
                try:
                    return json.loads(value)
                except ValueError:
                    logger.warning("cache: dropping corrupt entry for key %r", key)
                    self._conn.execute("DELETE FROM cache WHERE key = ?", (key,))
                    self._conn.commit()
                    return None
            except sqlite3.Error:
                logger.warning("cache: get failed for key %r", key, exc_info=True)
                return None

    def set(self, key: str, value: Any) -> None:
        """Store `value`; SQLite failures are logged and swallowed (best effort)."""
        now = self._clock()
        expires_at = now + self._ttl
        payload = json.dumps(value)
        with self._lock:
            try:
                self._conn.execute(
                    "INSERT INTO cache (key, value, expires_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
                    "expires_at = excluded.expires_at",
                    (key, payload, expires_at),
                )
                # Drop expired rows periodically; otherwise keys that are never
                # re-read (e.g. per-token fingerprints) accumulate forever.
                if now >= self._next_purge:
                    self._conn.execute("DELETE FROM cache WHERE expires_at <= ?", (now,))
                    self._next_purge = now + self._purge_interval
                self._conn.commit()
            except sqlite3.Error:
                logger.warning("cache: set failed for key %r", key, exc_info=True)

    def lock_for(self, key: str) -> threading.Lock:
        """Return a lock scoped to `key`, creating it on first use.

        Callers use this to deduplicate concurrent fetches for the same key
        (double-checked locking: re-check `get()` after acquiring) instead of
        letting simultaneous cache-miss requests all re-run `fetch_fn` — that
        matters most where the fetch is a paid LLM call (see /api/review).
        """
        with self._key_locks_guard:
            lock = self._key_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._key_locks[key] = lock
            return lock

    def close(self) -> None:
        with self._lock:
            self._conn.close()
