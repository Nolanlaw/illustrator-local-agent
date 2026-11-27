"""Progress and cancellation for a multi-variant job in the publication WAL."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from core.wal import CancelState, InvalidTransitionError, JobLedger, JobState, request_digest

SCOPE = "local"


class BatchLedger(JobLedger):
    def __init__(self, path):
        super().__init__(path)
        with self._transaction() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS batches (
                    operation_key TEXT PRIMARY KEY, request TEXT NOT NULL, total INTEGER NOT NULL,
                    staging TEXT, in_host INTEGER NOT NULL DEFAULT 0,
                    samples TEXT NOT NULL DEFAULT '[]'
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS batch_variants (
                    operation_key TEXT NOT NULL, position INTEGER NOT NULL,
                    name TEXT NOT NULL, outcome TEXT NOT NULL CHECK(outcome IN ('produced', 'failed')),
                    detail TEXT NOT NULL, PRIMARY KEY(operation_key, position)
                )
            """)

    def enqueue(self, operation_key, request):
        with self._transaction() as db:
            job = self._accept(db, (SCOPE, operation_key), request_digest({"batch": request}))
            db.execute("INSERT OR IGNORE INTO batches (operation_key, request, total) VALUES (?, ?, ?)",
                       (operation_key, json.dumps(request, ensure_ascii=False), len(request["rows"])))
            return job

    @staticmethod
    def _batch(db, operation_key):
        row = db.execute("SELECT * FROM batches WHERE operation_key=?", (operation_key,)).fetchone()
        if row is None:
            raise KeyError(operation_key)
        return row

    @staticmethod
    def is_batch(path, operation_key):
        try:
            path = Path(path).resolve(strict=True)
        except FileNotFoundError:
            return False
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
            exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='batches'").fetchone()
            return bool(exists and db.execute("SELECT 1 FROM batches WHERE operation_key=?", (operation_key,)).fetchone())

    def progress(self, operation_key):
        with closing(self._connect()) as db:
            row = self._batch(db, operation_key)
            return dict(row) | {"samples": json.loads(row["samples"]), "request": json.loads(row["request"])}

    @staticmethod
    def _rows(db, operation_key):
        return db.execute("SELECT position,name,outcome,detail FROM batch_variants WHERE operation_key=? ORDER BY position",
                          (operation_key,)).fetchall()

    def results(self, operation_key):
        with closing(self._connect()) as db:
            return [dict(row) | {"detail": json.loads(row["detail"])} for row in self._rows(db, operation_key)]

    @classmethod
    def read_progress(cls, path, operation_key):
        with closing(sqlite3.connect(Path(path).resolve(strict=True).as_uri() + "?mode=ro",
                                     uri=True, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            batch = cls._batch(db, operation_key)
            job = cls._job(cls._read(db, (SCOPE, operation_key)))
            rows = cls._rows(db, operation_key)
            failures = [{"position": row["position"], "variant_id": row["name"], **json.loads(row["detail"])}
                        for row in rows if row["outcome"] == "failed"]
            return job, {"total": batch["total"], "processed": len(rows), "failed": len(failures),
                         "produced": len(rows) - len(failures), "failures": failures[:50],
                         "failure_list_truncated": len(failures) > 50, "host_in_flight": bool(batch["in_host"]),
                         "memory_samples": json.loads(batch["samples"])}

    @contextmanager
    def runner(self, operation_key):
        """A per-batch OS lock leaves no stale ownership on process exit."""
        name = self.path.name + "." + request_digest(operation_key)[:24] + ".run"
        with self.path.with_name(name).open("a+b") as handle:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                acquire = lambda: msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                release = lambda: msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                acquire = lambda: fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                release = lambda: fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            try:
                acquire()
            except (BlockingIOError, PermissionError, OSError) as error:
                # EACCES/EAGAIN are lock contention; other filesystem failures matter.
                import errno

                if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                yield False
            else:
                try:
                    yield True
                finally:
                    handle.seek(0)
                    release()

    def begin(self, operation_key, *, resume=False):
        key = SCOPE, operation_key
        with self._transaction() as db:
            batch = self._batch(db, operation_key)
            job = self._job(self._read(db, key))
            if batch["in_host"] and job.state == JobState.APPLYING:
                return self._update(db, key, state=JobState.NEEDS_RECONCILE,
                                    reason="Illustrator call ended without a confirmed response")
            if job.state in (JobState.PUBLISHED, JobState.NEEDS_RECONCILE):
                return job
            if job.cancellation:
                if not resume or job.cancellation == CancelState.AWAITING_HOST:
                    return job
                job = self._update(db, key, cancellation=None)
            if job.state == JobState.ACCEPTED:
                job = self._update(db, key, state=JobState.APPLYING)
            return job

    def set_staging(self, operation_key, path):
        with self._transaction() as db:
            changed = db.execute("UPDATE batches SET staging=? WHERE operation_key=? AND staging IS NULL",
                                 (str(path), operation_key))
            if changed.rowcount != 1:
                raise InvalidTransitionError("Batch staging already exists")

    def enter_host(self, operation_key):
        key = SCOPE, operation_key
        with self._transaction() as db:
            job = self._job(self._read(db, key))
            if job.cancellation:
                return False
            self._require(job, JobState.APPLYING)
            db.execute("UPDATE batches SET in_host=1 WHERE operation_key=?", (operation_key,))
            return True

    def leave_host(self, operation_key):
        key = SCOPE, operation_key
        with self._transaction() as db:
            db.execute("UPDATE batches SET in_host=0 WHERE operation_key=?", (operation_key,))
            if self._job(self._read(db, key)).cancellation == CancelState.AWAITING_HOST:
                self._update(db, key, cancellation=CancelState.STOPPED_BETWEEN_STEPS)

    def record(self, operation_key, position, name, outcome, detail):
        with self._transaction() as db:
            db.execute("INSERT INTO batch_variants VALUES (?, ?, ?, ?, ?)",
                       (operation_key, position, name, outcome, json.dumps(detail, ensure_ascii=False)))

    def sample(self, operation_key, sample):
        with self._transaction() as db:
            samples = json.loads(self._batch(db, operation_key)["samples"])
            samples.append(sample)
            db.execute("UPDATE batches SET samples=? WHERE operation_key=?", (json.dumps(samples), operation_key))

    def cancel_batch(self, operation_key):
        key = SCOPE, operation_key
        with self._transaction() as db:
            batch = self._batch(db, operation_key)
            job = self._job(self._read(db, key))
            if job.cancellation:
                return job
            if job.state == JobState.PUBLISHED:
                cancellation = CancelState.ALREADY_PUBLISHED
            elif job.state == JobState.ACCEPTED:
                cancellation = CancelState.QUEUED_CANCELLED
            elif batch["in_host"] or job.state == JobState.NEEDS_RECONCILE:
                cancellation = CancelState.AWAITING_HOST
            else:
                cancellation = CancelState.STOPPED_BETWEEN_STEPS
            return self._update(db, key, cancellation=cancellation)
