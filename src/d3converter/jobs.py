"""SQLite job queue and history. Safe to open from several processes."""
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
  status TEXT NOT NULL DEFAULT 'queued',  -- queued|running|done|skipped|failed|no_english|review|deleting|deleted
  detail TEXT DEFAULT '',
  created TEXT DEFAULT CURRENT_TIMESTAMP,
  updated TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE UNIQUE INDEX IF NOT EXISTS jobs_active ON jobs(path) WHERE status IN ('queued','running');
"""
# Columns added after the first release; added to existing databases on startup.
EXTRA_COLUMNS = {
    "size_before": "INTEGER",
    "size_after": "INTEGER",
    "dry_run": "INTEGER DEFAULT 0",
    "stage": "TEXT DEFAULT ''",      # live: probing / audio / subtitles / encoding / verifying
    "progress": "REAL",              # live: encode percent
    "eta": "TEXT DEFAULT ''",        # live: short note for the current step (ETA, "track 2 of 5")
    "started": "TEXT",
    "attempts": "INTEGER DEFAULT 0",  # times a worker picked the job up; caps crash-restart loops
    "pos": "REAL",                   # processing order for queued jobs (lowest first); NULL = id
    "findings": "TEXT DEFAULT '{}'",  # JSON: what each step found (tracks, languages, kept/removed)
}
# Queue order. Jobs from before the "pos" column sort by id, which was the old order.
ORDER = "COALESCE(pos, id), id"
MAX_ATTEMPTS = 3


def _row(r: sqlite3.Row) -> dict:
    d = dict(r)
    try:
        d["findings"] = json.loads(d.get("findings") or "{}")
    except ValueError:
        d["findings"] = {}
    return d


class Queue:
    def __init__(self, data_dir: Path, recover: bool = False):
        data_dir.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(data_dir / "jobs.db", check_same_thread=False, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        with self.lock:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.executescript(SCHEMA)
            have = {r["name"] for r in self.db.execute("PRAGMA table_info(jobs)")}
            for col, typ in EXTRA_COLUMNS.items():
                if col not in have:
                    self.db.execute(f"ALTER TABLE jobs ADD COLUMN {col} {typ}")
            if recover:  # only the long-running server owns 'running' jobs
                # A job still 'running' at startup was interrupted, possibly because it crashed the
                # container. Retry it, but not forever.
                self.db.execute("UPDATE jobs SET status='failed', stage='', progress=NULL, eta='', "
                                "detail='interrupted ' || attempts || ' times (crash or restart); not retrying', "
                                "updated=CURRENT_TIMESTAMP WHERE status='running' AND attempts>=?", (MAX_ATTEMPTS,))
                self.db.execute("UPDATE jobs SET status='queued', stage='' WHERE status='running'")
            self.db.commit()

    def _exec(self, sql: str, args: tuple = ()) -> None:
        with self.lock:
            self.db.execute(sql, args)
            self.db.commit()

    def add(self, path: str, source: str, payload: dict) -> bool:
        try:
            # New jobs go to the back of the queue.
            self._exec("INSERT INTO jobs(path, source, payload, pos) VALUES (?,?,?,"
                       "(SELECT COALESCE(MAX(COALESCE(pos, id)), 0) + 1 FROM jobs))",
                       (path, source, json.dumps(payload)))
            return True
        except sqlite3.IntegrityError:
            return False

    def next(self) -> sqlite3.Row | None:
        with self.lock:
            row = self.db.execute(f"SELECT * FROM jobs WHERE status='queued' ORDER BY {ORDER} LIMIT 1").fetchone()
            if row:
                self.db.execute("UPDATE jobs SET status='running', stage='starting', progress=NULL, eta='', findings='{}', "
                                "attempts=COALESCE(attempts,0)+1, started=CURRENT_TIMESTAMP, updated=CURRENT_TIMESTAMP WHERE id=?", (row["id"],))
                self.db.commit()
            return row

    def set_stage(self, job_id: int, stage: str, progress: float | None = None, eta: str = "") -> None:
        self._exec("UPDATE jobs SET stage=?, progress=?, eta=?, updated=CURRENT_TIMESTAMP WHERE id=?",
                   (stage, progress, eta, job_id))

    def set_found(self, job_id: int, step: str, value) -> None:
        """Record what a step found, e.g. the audio tracks with their language and keep/remove."""
        with self.lock:
            row = self.db.execute("SELECT findings FROM jobs WHERE id=?", (job_id,)).fetchone()
            found = json.loads(row["findings"] or "{}") if row else {}
            found[step] = value
            self.db.execute("UPDATE jobs SET findings=? WHERE id=?", (json.dumps(found), job_id))
            self.db.commit()

    # ----- queue controls: these only ever touch jobs that are still 'queued' -----

    def queued(self) -> list[dict]:
        with self.lock:
            return [_row(r) for r in self.db.execute(f"SELECT * FROM jobs WHERE status='queued' ORDER BY {ORDER}")]

    def remove(self, job_id: int) -> bool:
        """Delete a queued job. A running or finished job is never removed."""
        with self.lock:
            n = self.db.execute("DELETE FROM jobs WHERE id=? AND status='queued'", (job_id,)).rowcount
            self.db.commit()
        return n > 0

    def move(self, job_id: int, where: str) -> bool:
        """Move a queued job 'up', 'down', to the 'top' or to the 'bottom' of the queue."""
        with self.lock:
            ids = [r["id"] for r in self.db.execute(f"SELECT id FROM jobs WHERE status='queued' ORDER BY {ORDER}")]
            if job_id not in ids:
                return False
            i = ids.index(job_id)
            ids.pop(i)
            j = {"up": max(i - 1, 0), "down": i + 1, "top": 0, "bottom": len(ids)}[where]
            ids.insert(j, job_id)
            # Renumber the whole queue; it is short, and this keeps positions tidy.
            self.db.executemany("UPDATE jobs SET pos=? WHERE id=? AND status='queued'",
                                [(n + 1, jid) for n, jid in enumerate(ids)])
            self.db.commit()
        return True

    # ----- deleting a rejected file by hand -----

    def get(self, job_id: int) -> dict | None:
        with self.lock:
            r = self.db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return _row(r) if r else None

    def newer_job_for(self, job_id: int, path: str) -> bool:
        """True if the same file was queued again after this job (e.g. Sonarr re-grabbed it)."""
        with self.lock:
            return self.db.execute("SELECT 1 FROM jobs WHERE path=? AND id>?", (path, job_id)).fetchone() is not None

    def claim(self, job_id: int, allowed: tuple[str, ...], status: str) -> str | None:
        """Atomically move a job from one of `allowed` to `status`. Returns its old status, or None."""
        with self.lock:
            r = self.db.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
            if not r or r["status"] not in allowed:
                return None
            n = self.db.execute("UPDATE jobs SET status=?, updated=CURRENT_TIMESTAMP WHERE id=? AND status=?",
                                (status, job_id, r["status"])).rowcount
            self.db.commit()
        return r["status"] if n else None

    def set_status(self, job_id: int, status: str, detail: str | None = None) -> None:
        if detail is None:
            self._exec("UPDATE jobs SET status=?, updated=CURRENT_TIMESTAMP WHERE id=?", (status, job_id))
        else:
            self._exec("UPDATE jobs SET status=?, detail=?, updated=CURRENT_TIMESTAMP WHERE id=?",
                       (status, detail, job_id))

    def finish(self, job_id: int, status: str, detail: str = "", size_before: int | None = None,
               size_after: int | None = None, dry_run: bool = False) -> None:
        self._exec("UPDATE jobs SET status=?, detail=?, size_before=?, size_after=?, dry_run=?, stage='', "
                   "progress=NULL, eta='', updated=CURRENT_TIMESTAMP WHERE id=?",
                   (status, detail, size_before, size_after, int(dry_run), job_id))

    def recent(self, limit: int = 200, status: str | None = None) -> list[dict]:
        sql, args = "SELECT * FROM jobs", ()
        if status:
            sql, args = sql + " WHERE status=?", (status,)
        with self.lock:
            return [_row(r) for r in self.db.execute(sql + " ORDER BY id DESC LIMIT ?", (*args, limit))]

    def stats(self) -> dict:
        with self.lock:
            counts = {r["status"]: r["n"] for r in
                      self.db.execute("SELECT status, COUNT(*) n FROM jobs GROUP BY status")}
            saved = self.db.execute(
                "SELECT COALESCE(SUM(size_before - size_after),0) s, COALESCE(SUM(size_before),0) b "
                "FROM jobs WHERE status='done' AND dry_run=0 AND size_after IS NOT NULL").fetchone()
            would = self.db.execute(
                "SELECT COALESCE(SUM(size_before - size_after),0) s FROM jobs "
                "WHERE status='done' AND dry_run=1 AND size_after IS NOT NULL").fetchone()
        return {"counts": counts, "saved_bytes": saved["s"], "processed_bytes": saved["b"],
                "dry_run_saved_bytes": would["s"]}
