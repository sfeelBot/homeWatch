"""SQLite event log + snapshot files. Snapshot names are generated, never client-supplied."""
import json
import logging
import re
import secrets
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger(__name__)


class EventStore:
    def __init__(self, data_dir="data"):
        data_dir = Path(data_dir)
        self.captures = data_dir / "captures"
        self.captures.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()  # one connection shared by monitor + server threads
        self._db = sqlite3.connect(data_dir / "events.db", check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " ts TEXT NOT NULL, kind TEXT NOT NULL, source TEXT NOT NULL,"
            " detail TEXT NOT NULL, snapshot TEXT)"
        )
        self._db.commit()
        self._sweep_orphans()

    def add(self, kind, source, detail=None, jpeg=None, keep=200, ts=None) -> dict:
        """Insert event (+ snapshot file), then prune to the `keep` newest. -> event dict."""
        ts = ts or datetime.now(timezone.utc).isoformat(timespec="seconds")
        name = None
        if jpeg:
            name = secrets.token_hex(16) + ".jpg"
            (self.captures / name).write_bytes(jpeg)
        try:
            with self._lock:
                with self._db:
                    eid = self._insert(ts, kind, source, detail or {}, name)
                    old_snapshots = self._prune(keep)
        except Exception:
            if name:
                (self.captures / name).unlink(missing_ok=True)
            raise
        for old_name in old_snapshots:
            if old_name:
                try:
                    (self.captures / old_name).unlink(missing_ok=True)
                except OSError as exc:
                    log.warning("could not remove pruned snapshot %s (%s)",
                                Path(old_name).name, type(exc).__name__)
        return {"id": eid, "ts": ts, "kind": kind, "source": source,
                "detail": detail or {}, "has_snapshot": name is not None}

    def _insert(self, ts, kind, source, detail, name):
        cur = self._db.execute(
            "INSERT INTO events (ts, kind, source, detail, snapshot) VALUES (?,?,?,?,?)",
            (ts, kind, source, json.dumps(detail), name),
        )
        return cur.lastrowid

    def _prune(self, keep):
        old = self._db.execute(
            "SELECT id, snapshot FROM events ORDER BY id DESC LIMIT -1 OFFSET ?", (keep,)
        ).fetchall()
        for r in old:
            self._db.execute("DELETE FROM events WHERE id = ?", (r["id"],))
        return [r["snapshot"] for r in old]

    def list(self, limit=50, before=None) -> list[dict]:
        """Newest first; `before` = id cursor for the next page."""
        if not 1 <= limit <= 200 or before is not None and before < 1:
            raise ValueError("invalid event query bounds")
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM events WHERE (? IS NULL OR id < ?) ORDER BY id DESC LIMIT ?",
                (before, before, limit),
            ).fetchall()
        return [{"id": r["id"], "ts": r["ts"], "kind": r["kind"], "source": r["source"],
                 "detail": json.loads(r["detail"]), "has_snapshot": r["snapshot"] is not None}
                for r in rows]

    def snapshot_path(self, event_id) -> Path | None:
        if type(event_id) is not int or event_id < 1:
            return None
        with self._lock:
            r = self._db.execute("SELECT snapshot FROM events WHERE id = ?", (event_id,)).fetchone()
        if not r or not r["snapshot"]:
            return None
        name = r["snapshot"]
        if re.fullmatch(r"[0-9a-f]{32}\.jpg", name) is None:
            return None
        root = self.captures.resolve()
        p = (root / name).resolve()
        return p if p.parent == root and p.is_file() else None

    def _sweep_orphans(self):
        names = {row[0] for row in self._db.execute(
            "SELECT snapshot FROM events WHERE snapshot IS NOT NULL").fetchall()}
        for path in self.captures.glob("*.jpg"):
            if re.fullmatch(r"[0-9a-f]{32}\.jpg", path.name) and path.name not in names:
                path.unlink(missing_ok=True)

    def close(self):
        with self._lock:
            self._db.close()
