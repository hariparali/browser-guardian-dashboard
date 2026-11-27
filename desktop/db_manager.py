"""
Local SQLite store for browsing history.

Concurrency (fixed 2026-11-27)
-----------------------------
Several threads write here: the URL watcher callback, the Gemini adult-check
threads, the 30s history sync and the 60s Gemini loop. Every function opened its
own connection with SQLite's default 5s busy timeout and the default rollback
journal, where any open reader blocks a writer from committing. Under load this
produced floods of "database is locked" (989 in one day), and because the URL
callback saved to the DB BEFORE running the adult check, each failure silently
skipped that check.

Now:
  * WAL journal mode: readers no longer block the writer, or vice versa.
  * A process-wide write lock: writes take turns instead of colliding.
  * A 30s busy timeout: a brief clash waits instead of erroring.
  * Indexes for the two columns the loops scan on every cycle.
  * Connections are always closed, even on error.
The adult check no longer depends on this file at all (see main.py).
"""
import logging
import os
import sqlite3
import sys
import threading
from contextlib import contextmanager

log = logging.getLogger(__name__)

if getattr(sys, 'frozen', False):
    _BASE = os.path.dirname(sys.executable)
else:
    _BASE = os.path.dirname(os.path.abspath(__file__))

DB_FILE = os.path.join(_BASE, 'browsing_history.db')

_BUSY_TIMEOUT_SECS = 30
_write_lock = threading.Lock()


@contextmanager
def _connect(write=False):
    """Yield a connection that is always closed. Writes are serialised."""
    lock = _write_lock if write else None
    if lock:
        lock.acquire()
    conn = None
    try:
        conn = sqlite3.connect(DB_FILE, timeout=_BUSY_TIMEOUT_SECS)
        yield conn
        if write:
            conn.commit()
    except Exception:
        if conn is not None and write:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        if lock:
            lock.release()


def init_db(db_file=None):
    """Create the table, switch to WAL and add indexes. Call once at startup,
    before any other thread touches the database."""
    global DB_FILE
    if db_file:
        DB_FILE = db_file
    with _connect(write=True) as conn:
        c = conn.cursor()
        c.execute('''
            CREATE TABLE IF NOT EXISTS browsing_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                url TEXT NOT NULL,
                title TEXT,
                domain TEXT,
                visited_at TEXT NOT NULL,
                is_flagged INTEGER DEFAULT 0,
                category TEXT DEFAULT 'unclassified',
                reason TEXT DEFAULT '',
                severity TEXT DEFAULT 'low',
                is_synced INTEGER DEFAULT 0,
                UNIQUE(url, visited_at)
            )
        ''')
        c.execute('CREATE INDEX IF NOT EXISTS idx_bh_category  ON browsing_history(category)')
        c.execute('CREATE INDEX IF NOT EXISTS idx_bh_is_synced ON browsing_history(is_synced)')
    # journal_mode cannot change inside a transaction, so set it separately.
    try:
        with _connect(write=True) as conn:
            mode = conn.execute('PRAGMA journal_mode=WAL').fetchone()[0]
            conn.execute('PRAGMA synchronous=NORMAL')   # safe with WAL, much faster
        log.info('[db] journal_mode=%s', mode)
    except Exception as e:
        log.warning('[db] could not enable WAL: %s', e)


def insert_urls(urls):
    """
    Insert classified history entries, ignore duplicates.
    Each entry: (url, title, domain, visited_at, is_flagged, category, reason, severity)
    """
    if not urls:
        return
    with _connect(write=True) as conn:
        conn.executemany(
            '''INSERT OR IGNORE INTO browsing_history
               (url, title, domain, visited_at, is_flagged, category, reason, severity)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
            urls,
        )


def get_unsynced(limit=200):
    with _connect() as conn:
        return conn.execute(
            '''SELECT id, url, title, domain, visited_at, is_flagged, category, reason, severity
               FROM browsing_history WHERE is_synced=0 LIMIT ?''',
            (limit,),
        ).fetchall()


def update_classification(url, visited_at, is_flagged, category, reason, severity):
    """Update classification for an already-inserted row."""
    with _connect(write=True) as conn:
        conn.execute(
            '''UPDATE browsing_history
               SET is_flagged=?, category=?, reason=?, severity=?, is_synced=0
               WHERE url=? AND visited_at=? AND category='unclassified' ''',
            (is_flagged, category, reason, severity, url, visited_at),
        )


def get_unclassified(limit=50):
    """Return rows still marked unclassified, for background Gemini processing."""
    with _connect() as conn:
        return conn.execute(
            '''SELECT url, title, domain, visited_at FROM browsing_history
               WHERE category='unclassified' LIMIT ?''',
            (limit,),
        ).fetchall()


def mark_synced(ids):
    if not ids:
        return
    with _connect(write=True) as conn:
        conn.executemany('UPDATE browsing_history SET is_synced=1 WHERE id=?',
                         [(i,) for i in ids])
