"""SQLite job queue."""
from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
  id INTEGER PRIMARY KEY,
  path TEXT NOT NULL,
  source TEXT NOT NULL,          -- sonarr | radarr | manual
  payload TEXT NOT NULL,         -- ids needed for rescan / fail
  status TEXT NOT NULL DEFAULT 'queued',  -- queued|running|done|skipped|failed|no_english
  detail TEXT DEFAULT '',
  created TEXT DEFAULT CURRENT_TIMESTAMP,
  updated TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE UNIQUE INDEX IF NOT EXISTS jobs_active ON jobs(path) WHERE status IN ('queued','running');
"""


class Queue:
    def __init__(self, data_dir: Path):
        data_dir.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(data_dir / "jobs.db", check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        with self.lock:
            self.db.executescript(SCHEMA)
            self.db.execute("UPDATE jobs SET status='queued' WHERE status='running'")
            self.db.commit()

    def add(self, path: str, source: str, payload: dict) -> bool:
        with self.lock:
            try:
                self.db.execute("INSERT INTO jobs(path, source, payload) VALUES (?,?,?)",
                                (path, source, json.dumps(payload)))
                self.db.commit()
                return True
            except sqlite3.IntegrityError:
                return False

    def next(self) -> sqlite3.Row | None:
        with self.lock:
            row = self.db.execute("SELECT * FROM jobs WHERE status='queued' ORDER BY id LIMIT 1").fetchone()
            if row:
                self.db.execute("UPDATE jobs SET status='running', updated=CURRENT_TIMESTAMP WHERE id=?", (row["id"],))
                self.db.commit()
            return row

    def finish(self, job_id: int, status: str, detail: str = "") -> None:
        with self.lock:
            self.db.execute("UPDATE jobs SET status=?, detail=?, updated=CURRENT_TIMESTAMP WHERE id=?",
                            (status, detail, job_id))
            self.db.commit()

    def recent(self, limit: int = 100) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.db.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (limit,))]
