"""SQLite event history and evidence index.

The dashboard event timeline is persisted here so it survives a restart, and
every evidence file is indexed with the detection that produced it. The store
never takes the application down: if SQLite cannot be opened (disk full, file
locked) the error is kept in ``store.error``, writes become no-ops and the live
console keeps working from memory.

Severity vocabulary used by the UI:
    normal     - green, routine operation
    warning    - yellow, sensor band or recoverable problem
    detection  - orange, AI output that requires operator verification
    critical   - red, critical sensor band or system failure
"""
import datetime as dt
import json
import logging
import os
import sqlite3
import threading
import time

log = logging.getLogger("aurora.db")

SEVERITIES = ("normal", "warning", "detection", "critical")

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT    NOT NULL,
    ts_epoch    REAL    NOT NULL,
    type        TEXT    NOT NULL,
    source      TEXT    NOT NULL,
    severity    TEXT    NOT NULL,
    description TEXT    NOT NULL,
    confidence  REAL,
    meta        TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_epoch ON events(ts_epoch DESC);
CREATE TABLE IF NOT EXISTS evidence (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         TEXT    NOT NULL,
    ts_epoch   REAL    NOT NULL,
    category   TEXT    NOT NULL,
    kind       TEXT    NOT NULL,
    path       TEXT    NOT NULL,
    event_id   INTEGER,
    confidence REAL,
    meta       TEXT
);
CREATE INDEX IF NOT EXISTS idx_evidence_epoch ON evidence(ts_epoch DESC);
"""


def iso(ts: float = None) -> str:
    return dt.datetime.fromtimestamp(ts or time.time()).isoformat(timespec="seconds")


class EventStore:
    def __init__(self, path: str, enabled: bool = True):
        self.path = path
        self.enabled = bool(enabled)
        self.error = ""
        self._lock = threading.Lock()
        self._conn = None
        self._warned = False
        if self.enabled:
            self._open()

    # ------------------------------------------------------------------ setup
    def _open(self):
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            conn = sqlite3.connect(self.path, timeout=5.0, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(SCHEMA)
            conn.commit()
            self._conn = conn
            self.error = ""
        except Exception as e:  # noqa
            self._conn = None
            self.error = f"Event database unavailable: {e}"
            log.exception("cannot open event database %s", self.path)

    @property
    def available(self) -> bool:
        return self._conn is not None

    def _fail(self, exc):
        self.error = f"Database error: {exc}"
        if not self._warned:
            log.exception("event database write failed")
            self._warned = True

    # ------------------------------------------------------------------ writes
    def add_event(self, etype: str, source: str, severity: str, description: str,
                  confidence: float = None, meta: dict = None, ts: float = None) -> int:
        if not self.available:
            return 0
        ts = float(ts or time.time())
        severity = severity if severity in SEVERITIES else "normal"
        try:
            payload = json.dumps(meta, default=str) if meta else None
            with self._lock:
                cur = self._conn.execute(
                    "INSERT INTO events (ts, ts_epoch, type, source, severity, description, confidence, meta)"
                    " VALUES (?,?,?,?,?,?,?,?)",
                    (iso(ts), ts, str(etype), str(source), severity, str(description),
                     None if confidence is None else float(confidence), payload))
                self._conn.commit()
                return int(cur.lastrowid)
        except Exception as e:  # noqa
            self._fail(e)
            return 0

    def add_evidence(self, category: str, kind: str, path: str, event_id: int = None,
                     confidence: float = None, meta: dict = None, ts: float = None) -> int:
        if not self.available:
            return 0
        ts = float(ts or time.time())
        try:
            payload = json.dumps(meta, default=str) if meta else None
            with self._lock:
                cur = self._conn.execute(
                    "INSERT INTO evidence (ts, ts_epoch, category, kind, path, event_id, confidence, meta)"
                    " VALUES (?,?,?,?,?,?,?,?)",
                    (iso(ts), ts, str(category), str(kind), str(path), event_id,
                     None if confidence is None else float(confidence), payload))
                self._conn.commit()
                return int(cur.lastrowid)
        except Exception as e:  # noqa
            self._fail(e)
            return 0

    # ------------------------------------------------------------------ reads
    def recent_events(self, limit: int = 100, severity: str = None, etype: str = None,
                      since: float = None, until: float = None) -> list:
        if not self.available:
            return []
        limit = max(1, min(int(limit or 100), 1000))
        sql = "SELECT * FROM events WHERE 1=1"
        args = []
        if severity:
            sql += " AND severity = ?"
            args.append(severity)
        if etype:
            sql += " AND type = ?"
            args.append(etype)
        if since:
            sql += " AND ts_epoch >= ?"
            args.append(float(since))
        if until:
            sql += " AND ts_epoch <= ?"
            args.append(float(until))
        sql += " ORDER BY ts_epoch DESC, id DESC LIMIT ?"
        args.append(limit)
        try:
            with self._lock:
                rows = self._conn.execute(sql, args).fetchall()
        except Exception as e:  # noqa
            self._fail(e)
            return []
        return [self._event_row(r) for r in rows]

    @staticmethod
    def _event_row(r) -> dict:
        try:
            meta = json.loads(r["meta"]) if r["meta"] else {}
        except (ValueError, TypeError):
            meta = {}
        return {"id": r["id"], "ts": r["ts"], "ts_epoch": r["ts_epoch"], "type": r["type"],
                "source": r["source"], "severity": r["severity"],
                "description": r["description"],
                "confidence": None if r["confidence"] is None else round(float(r["confidence"]), 3),
                "meta": meta}

    def recent_evidence(self, limit: int = 200, category: str = None,
                        since: float = None) -> list:
        if not self.available:
            return []
        limit = max(1, min(int(limit or 200), 2000))
        sql = "SELECT * FROM evidence WHERE 1=1"
        args = []
        if category:
            sql += " AND category = ?"
            args.append(category)
        if since:
            sql += " AND ts_epoch >= ?"
            args.append(float(since))
        sql += " ORDER BY ts_epoch DESC, id DESC LIMIT ?"
        args.append(limit)
        try:
            with self._lock:
                rows = self._conn.execute(sql, args).fetchall()
        except Exception as e:  # noqa
            self._fail(e)
            return []
        out = []
        for r in rows:
            try:
                meta = json.loads(r["meta"]) if r["meta"] else {}
            except (ValueError, TypeError):
                meta = {}
            out.append({"id": r["id"], "ts": r["ts"], "ts_epoch": r["ts_epoch"],
                        "category": r["category"], "kind": r["kind"], "path": r["path"],
                        "event_id": r["event_id"],
                        "confidence": None if r["confidence"] is None else round(float(r["confidence"]), 3),
                        "meta": meta})
        return out

    def counts(self) -> dict:
        if not self.available:
            return {"events": 0, "evidence": 0}
        try:
            with self._lock:
                e = self._conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
                v = self._conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0]
            return {"events": int(e), "evidence": int(v)}
        except Exception as e:  # noqa
            self._fail(e)
            return {"events": 0, "evidence": 0}

    # ------------------------------------------------------------------ maintenance
    def purge_older_than(self, days: int) -> int:
        """Drop event rows older than `days`. Returns rows removed."""
        if not self.available or not days:
            return 0
        cutoff = time.time() - float(days) * 86400.0
        try:
            with self._lock:
                cur = self._conn.execute("DELETE FROM events WHERE ts_epoch < ?", (cutoff,))
                cur2 = self._conn.execute("DELETE FROM evidence WHERE ts_epoch < ?", (cutoff,))
                self._conn.commit()
            return int(cur.rowcount or 0) + int(cur2.rowcount or 0)
        except Exception as e:  # noqa
            self._fail(e)
            return 0

    def close(self):
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.commit()
            except Exception:  # noqa
                pass
            try:
                conn.close()
            except Exception:  # noqa
                pass
