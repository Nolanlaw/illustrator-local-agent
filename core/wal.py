"""SQLite job ledger with durable publication intent and file reconciliation."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path

from .session import DiskToken, RevisionConflictError, destination_path, publish_atomic


class JobState(StrEnum):
    ACCEPTED = "accepted"
    APPLYING = "applying"
    STAGED = "staged"
    VERIFIED = "verified"
    PUBLISHED = "published"
    NEEDS_RECONCILE = "needs_reconcile"


class CancelState(StrEnum):
    QUEUED_CANCELLED = "queued_cancelled"
    STOPPED_BETWEEN_STEPS = "stopped_between_steps"
    AWAITING_HOST = "awaiting_host"
    ALREADY_PUBLISHED = "already_published"


class IdempotencyConflictError(RuntimeError):
    code = "IDEMPOTENCY_CONFLICT"


class InvalidTransitionError(RuntimeError):
    pass


@dataclass(frozen=True)
class Job:
    caller_scope: str
    operation_key: str
    request_sha256: str
    state: JobState
    cancellation: CancelState | None
    candidate: DiskToken | None
    destination: str | None
    reason: str | None


def request_digest(request: object) -> str:
    """Hash a JSON request with sorted keys and canonical separator whitespace."""
    encoded = json.dumps(request, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class JobLedger:
    """Share a ledger file across workers. A caller owns each native mutation."""

    def __init__(self, path: str | Path):
        self.path = Path(path).resolve()
        with closing(self._connect()) as db:
            if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                raise RuntimeError("SQLite could not enable WAL mode")
            db.execute("""
                CREATE TABLE IF NOT EXISTS jobs (
                    caller_scope TEXT NOT NULL,
                    operation_key TEXT NOT NULL,
                    request_sha256 TEXT NOT NULL,
                    state TEXT NOT NULL CHECK (state IN (
                        'accepted', 'applying', 'staged', 'verified', 'published', 'needs_reconcile'
                    )),
                    cancellation TEXT CHECK (cancellation IN (
                        'queued_cancelled', 'stopped_between_steps', 'awaiting_host', 'already_published'
                    )),
                    candidate TEXT,
                    destination TEXT,
                    reason TEXT,
                    resume_state TEXT,
                    publish_intent TEXT,
                    PRIMARY KEY (caller_scope, operation_key)
                )
            """)

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA synchronous=FULL")
        return db

    @contextmanager
    def _transaction(self):
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    @staticmethod
    def _read(db, key: tuple[str, str]):
        row = db.execute("SELECT * FROM jobs WHERE caller_scope=? AND operation_key=?", key).fetchone()
        if row is None:
            raise KeyError(key)
        return row

    @staticmethod
    def _job(row: sqlite3.Row) -> Job:
        return Job(
            row["caller_scope"], row["operation_key"], row["request_sha256"], JobState(row["state"]),
            CancelState(row["cancellation"]) if row["cancellation"] else None,
            DiskToken(**json.loads(row["candidate"])) if row["candidate"] else None,
            row["destination"], row["reason"],
        )

    def _update(self, db, key: tuple[str, str], **changes) -> Job:
        columns = ", ".join(f"{column}=?" for column in changes)
        db.execute(f"UPDATE jobs SET {columns} WHERE caller_scope=? AND operation_key=?",
                   (*changes.values(), *key))
        return self._job(self._read(db, key))

    @staticmethod
    def _require(job: Job, state: JobState) -> None:
        if job.state != state or job.cancellation is not None:
            raise InvalidTransitionError(f"Expected active {state} job, found {job.state} ({job.cancellation})")

    def accept(self, caller_scope: str, operation_key: str, request: object) -> Job:
        if not caller_scope or not operation_key:
            raise ValueError("caller_scope and operation_key are required")
        key = caller_scope, operation_key
        digest = request_digest(request)
        with self._transaction() as db:
            return self._accept(db, key, digest)

    def _accept(self, db, key: tuple[str, str], digest: str) -> Job:
        db.execute("""
            INSERT INTO jobs (caller_scope, operation_key, request_sha256, state)
            VALUES (?, ?, ?, 'accepted') ON CONFLICT (caller_scope, operation_key) DO NOTHING
        """, (*key, digest))
        job = self._job(self._read(db, key))
        if job.request_sha256 != digest:
            raise IdempotencyConflictError("The caller already used this operation key for a different request")
        return job

    def get(self, caller_scope: str, operation_key: str) -> Job:
        with closing(self._connect()) as db:
            return self._job(self._read(db, (caller_scope, operation_key)))

    @classmethod
    def inspect(cls, path: str | Path, caller_scope: str, operation_key: str) -> Job:
        """Read an existing job without initializing a database or changing its state."""
        path = Path(path).resolve(strict=True)
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            return cls._job(cls._read(db, (caller_scope, operation_key)))

    def start(self, caller_scope: str, operation_key: str) -> Job:
        key = caller_scope, operation_key
        with self._transaction() as db:
            self._require(self._job(self._read(db, key)), JobState.ACCEPTED)
            return self._update(db, key, state=JobState.APPLYING)

    def stage(self, caller_scope: str, operation_key: str, candidate: str | Path, destination: str | Path) -> Job:
        key = caller_scope, operation_key
        token = DiskToken.capture(candidate)
        final = destination_path(destination)
        if not token.file_id or token.device != final.parent.stat().st_dev:
            raise ValueError("Stage on the destination volume with a stable file identity")
        if Path(token.path) == final:
            raise ValueError("Choose a staging filename distinct from the destination")
        with self._transaction() as db:
            self._require(self._job(self._read(db, key)), JobState.APPLYING)
            return self._update(db, key, state=JobState.STAGED, candidate=json.dumps(asdict(token)),
                                destination=str(final))

    def mark_verified(self, caller_scope: str, operation_key: str) -> Job:
        key = caller_scope, operation_key
        with self._transaction() as db:
            job = self._job(self._read(db, key))
            self._require(job, JobState.STAGED)
            assert job.candidate is not None
            if DiskToken.capture(job.candidate.path) != job.candidate:
                raise RevisionConflictError("candidate changed during verification")
            return self._update(db, key, state=JobState.VERIFIED)

    def publish(self, caller_scope: str, operation_key: str) -> Job:
        key = caller_scope, operation_key
        intent = uuid.uuid4().hex
        with self._transaction() as db:
            self._require(self._job(self._read(db, key)), JobState.VERIFIED)
            self._update(db, key, state=JobState.NEEDS_RECONCILE, resume_state=JobState.VERIFIED,
                         publish_intent=intent, reason="publication pending")
        # Keep the committed intent if the file move succeeds and this transaction rolls back.
        with self._transaction() as db:
            row = self._read(db, key)
            job = self._job(row)
            if row["publish_intent"] != intent or job.cancellation is not None:
                raise InvalidTransitionError("Publication was reconciled or cancelled before the file move")
            assert job.candidate is not None and job.destination is not None
            publish_atomic(job.candidate, job.destination)
            return self._update(db, key, state=JobState.PUBLISHED, reason=None,
                                resume_state=None, publish_intent=None)

    def mark_needs_reconcile(self, caller_scope: str, operation_key: str, reason: str) -> Job:
        key = caller_scope, operation_key
        with self._transaction() as db:
            job = self._job(self._read(db, key))
            if job.state == JobState.NEEDS_RECONCILE:
                return job
            if job.state not in {JobState.APPLYING, JobState.STAGED, JobState.VERIFIED}:
                raise InvalidTransitionError(f"Cannot reconcile a {job.state} job")
            return self._update(db, key, state=JobState.NEEDS_RECONCILE, resume_state=job.state, reason=reason)

    def reconcile(self, caller_scope: str, operation_key: str) -> Job:
        key = caller_scope, operation_key
        with self._transaction() as db:
            row = self._read(db, key)
            job = self._job(row)
            if job.state != JobState.NEEDS_RECONCILE or job.candidate is None:
                return job
            assert job.destination is not None
            final = Path(job.destination)
            try:
                final.lstat()
            except FileNotFoundError:
                try:
                    staged = DiskToken.capture(job.candidate.path)
                except (OSError, ValueError, RevisionConflictError) as error:
                    return self._update(db, key, reason=f"Could not confirm the candidate: {error}")
                if staged != job.candidate:
                    return self._update(db, key, reason="The candidate changed")
                cancellation = CancelState.STOPPED_BETWEEN_STEPS if job.cancellation else None
                return self._update(db, key, state=row["resume_state"], cancellation=cancellation, reason=None,
                                    resume_state=None, publish_intent=None)
            except OSError as error:
                return self._update(db, key, reason=f"Could not inspect the destination: {error}")

            try:
                matched = bool(row["publish_intent"]) and not final.is_symlink() and job.candidate.same_artifact(
                    DiskToken.capture(final)
                )
            except (OSError, ValueError, RevisionConflictError) as error:
                return self._update(db, key, reason=f"Could not confirm the publication: {error}")
            if not matched:
                return self._update(db, key, reason="The destination does not match a recorded publication")
            cancellation = CancelState.ALREADY_PUBLISHED if job.cancellation else None
            return self._update(db, key, state=JobState.PUBLISHED, cancellation=cancellation, reason=None,
                                resume_state=None, publish_intent=None)

    def cancel(self, caller_scope: str, operation_key: str) -> Job:
        key = caller_scope, operation_key
        with self._transaction() as db:
            job = self._job(self._read(db, key))
            if job.cancellation is not None:
                return job
            cancellation = {
                JobState.ACCEPTED: CancelState.QUEUED_CANCELLED,
                JobState.APPLYING: CancelState.AWAITING_HOST,
                JobState.STAGED: CancelState.STOPPED_BETWEEN_STEPS,
                JobState.VERIFIED: CancelState.STOPPED_BETWEEN_STEPS,
                JobState.PUBLISHED: CancelState.ALREADY_PUBLISHED,
                JobState.NEEDS_RECONCILE: CancelState.AWAITING_HOST,
            }[job.state]
            return self._update(db, key, cancellation=cancellation)

    def checkpoint(self, caller_scope: str, operation_key: str) -> Job:
        """A worker calls this after a native step returns, before another starts."""
        key = caller_scope, operation_key
        with self._transaction() as db:
            job = self._job(self._read(db, key))
            if job.state == JobState.APPLYING and job.cancellation == CancelState.AWAITING_HOST:
                return self._update(db, key, cancellation=CancelState.STOPPED_BETWEEN_STEPS)
            return job
