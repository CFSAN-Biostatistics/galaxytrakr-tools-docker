"""SQLite persistence: jobs, the per-query result cache, and the search ledger.

Three ideas carry the design:

* A *query* row is keyed by hash(search parameters, sequence). It is the unit
  of deduplication and caching: two jobs asking for the same thing share one
  row, and a finished row answers later jobs until it is older than the TTL.
* A *search* row is one Blast.cgi CMD=Put. Rows are written before the HTTP
  request is made, so the table doubles as the rate-limit ledger and survives
  restarts; a crash can never cause a silent resubmission.
* A *job* is what a Galaxy client created: an ordered list of query labels
  pointing at query rows, deduplicated by the client's idempotency key.
"""

from __future__ import annotations

import gzip
import json
import sqlite3
import threading
import uuid
from dataclasses import dataclass
from typing import Iterable, Optional

from .searchparams import SearchParams, query_cache_key

SCHEMA = """
CREATE TABLE IF NOT EXISTS batch_params (
    batch_key TEXT PRIMARY KEY,
    params    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
    id         TEXT PRIMARY KEY,
    idem_key   TEXT NOT NULL UNIQUE,
    user       TEXT NOT NULL,
    batch_key  TEXT NOT NULL REFERENCES batch_params(batch_key),
    created    REAL NOT NULL,
    last_seen  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS queries (
    query_key    TEXT PRIMARY KEY,
    batch_key    TEXT NOT NULL REFERENCES batch_params(batch_key),
    sequence     TEXT NOT NULL,
    length       INTEGER NOT NULL,
    state        TEXT NOT NULL CHECK (state IN ('pending', 'submitted', 'done', 'failed')),
    attempts     INTEGER NOT NULL DEFAULT 0,
    solo         INTEGER NOT NULL DEFAULT 0,
    search_id    INTEGER,
    report       BLOB,
    rid          TEXT,
    effective_db TEXT,
    retrieved_at REAL,
    error        TEXT,
    updated      REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS queries_state ON queries(state);
CREATE TABLE IF NOT EXISTS job_queries (
    job_id    TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    idx       INTEGER NOT NULL,
    label     TEXT NOT NULL,
    title     TEXT NOT NULL,
    query_key TEXT NOT NULL,
    PRIMARY KEY (job_id, idx)
);
CREATE INDEX IF NOT EXISTS job_queries_key ON job_queries(query_key);
CREATE TABLE IF NOT EXISTS searches (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_key    TEXT NOT NULL,
    state        TEXT NOT NULL CHECK (state IN ('submitting', 'submitted', 'ready', 'done', 'failed')),
    rid          TEXT,
    rtoe         INTEGER,
    peak         INTEGER NOT NULL,
    submitted_at REAL NOT NULL,
    next_poll_at REAL,
    polls        INTEGER NOT NULL DEFAULT 0,
    finished_at  REAL,
    error        TEXT
);
CREATE INDEX IF NOT EXISTS searches_state ON searches(state);
CREATE INDEX IF NOT EXISTS searches_time ON searches(submitted_at);
CREATE TABLE IF NOT EXISTS search_queries (
    search_id INTEGER NOT NULL REFERENCES searches(id),
    position  INTEGER NOT NULL,
    query_key TEXT NOT NULL,
    label     TEXT NOT NULL,
    PRIMARY KEY (search_id, position)
);
"""

INFLIGHT_STATES = ("submitting", "submitted", "ready")


@dataclass(frozen=True)
class PendingQuery:
    query_key: str
    batch_key: str
    length: int
    user: str
    requested_at: float
    solo: bool


@dataclass(frozen=True)
class QueryResult:
    label: str
    title: str
    report: dict
    rid: str
    effective_db: str
    retrieved_at: float


class JobConflict(Exception):
    """An idempotency key was reused with different content."""


class Store:
    def __init__(self, path: str):
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(SCHEMA)

    # -- helpers ----------------------------------------------------------
    def _tx(self):
        store = self

        class _Tx:
            def __enter__(self_inner):
                store._lock.acquire()
                store._conn.execute("BEGIN IMMEDIATE")
                return store._conn

            def __exit__(self_inner, exc_type, *_):
                try:
                    store._conn.execute("ROLLBACK" if exc_type else "COMMIT")
                finally:
                    store._lock.release()

        return _Tx()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # -- jobs -------------------------------------------------------------
    def create_or_get_job(
        self,
        idem_key: str,
        user: str,
        params: SearchParams,
        queries: list[tuple[str, str, str]],
        now: float,
        cache_ttl: float,
    ) -> tuple[str, bool]:
        """Register a job. Returns (job_id, created). queries: (label, title, sequence)."""
        batch_key = params.batch_key()
        with self._tx() as c:
            row = c.execute("SELECT id, batch_key FROM jobs WHERE idem_key = ?", (idem_key,)).fetchone()
            if row:
                if row["batch_key"] != batch_key:
                    raise JobConflict("idempotency key reused with different search parameters")
                c.execute("UPDATE jobs SET last_seen = ? WHERE id = ?", (now, row["id"]))
                return row["id"], False

            job_id = uuid.uuid4().hex
            c.execute(
                "INSERT OR IGNORE INTO batch_params(batch_key, params) VALUES (?, ?)",
                (batch_key, json.dumps(params.canonical(), sort_keys=True)),
            )
            c.execute(
                "INSERT INTO jobs(id, idem_key, user, batch_key, created, last_seen) VALUES (?,?,?,?,?,?)",
                (job_id, idem_key, user, batch_key, now, now),
            )
            for idx, (label, title, seq) in enumerate(queries):
                key = query_cache_key(batch_key, seq)
                existing = c.execute(
                    "SELECT state, retrieved_at FROM queries WHERE query_key = ?", (key,)
                ).fetchone()
                if existing is None:
                    c.execute(
                        "INSERT INTO queries(query_key, batch_key, sequence, length, state, updated)"
                        " VALUES (?,?,?,?, 'pending', ?)",
                        (key, batch_key, seq, len(seq), now),
                    )
                elif existing["state"] == "failed" or (
                    existing["state"] == "done" and existing["retrieved_at"] < now - cache_ttl
                ):
                    c.execute(
                        "UPDATE queries SET state='pending', attempts=0, solo=0, error=NULL,"
                        " search_id=NULL, updated=? WHERE query_key=?",
                        (now, key),
                    )
                c.execute(
                    "INSERT INTO job_queries(job_id, idx, label, title, query_key) VALUES (?,?,?,?,?)",
                    (job_id, idx, label, title, key),
                )
            return job_id, True

    def job_exists(self, job_id: str) -> bool:
        with self._lock:
            return self._conn.execute("SELECT 1 FROM jobs WHERE id=?", (job_id,)).fetchone() is not None

    def job_status(self, job_id: str, now: float) -> Optional[dict]:
        with self._tx() as c:
            job = c.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if job is None:
                return None
            c.execute("UPDATE jobs SET last_seen = ? WHERE id = ?", (now, job_id))
            rows = c.execute(
                "SELECT q.state, q.error, q.rid, q.search_id FROM job_queries jq"
                " JOIN queries q ON q.query_key = jq.query_key WHERE jq.job_id = ?",
                (job_id,),
            ).fetchall()
            counts = {"pending": 0, "submitted": 0, "done": 0, "failed": 0}
            errors, rids = [], set()
            for r in rows:
                counts[r["state"]] += 1
                if r["state"] == "failed" and r["error"]:
                    errors.append(r["error"])
                if r["rid"]:
                    rids.add(r["rid"])
            if r_search := [r["search_id"] for r in rows if r["state"] == "submitted" and r["search_id"]]:
                placeholders = ",".join("?" * len(r_search))
                for s in c.execute(f"SELECT rid FROM searches WHERE id IN ({placeholders})", r_search):
                    if s["rid"]:
                        rids.add(s["rid"])
            if counts["failed"]:
                state = "failed"
            elif counts["done"] == len(rows):
                state = "done"
            elif counts["submitted"]:
                state = "running"
            else:
                state = "queued"
            return {
                "job_id": job_id,
                "state": state,
                "queries": len(rows),
                "counts": counts,
                "rids": sorted(rids),
                "errors": sorted(set(errors)),
                "created": job["created"],
            }

    def job_results(self, job_id: str) -> list[QueryResult]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT jq.label, jq.title, q.report, q.rid, q.effective_db, q.retrieved_at, q.state"
                " FROM job_queries jq JOIN queries q ON q.query_key = jq.query_key"
                " WHERE jq.job_id = ? ORDER BY jq.idx",
                (job_id,),
            ).fetchall()
        if any(r["state"] != "done" for r in rows):
            raise ValueError("job is not finished")
        return [
            QueryResult(
                label=r["label"],
                title=r["title"],
                report=json.loads(gzip.decompress(r["report"])),
                rid=r["rid"],
                effective_db=r["effective_db"] or "",
                retrieved_at=r["retrieved_at"],
            )
            for r in rows
        ]

    def delete_job(self, job_id: str) -> bool:
        with self._tx() as c:
            cur = c.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
            return cur.rowcount > 0

    # -- scheduling inputs ------------------------------------------------
    def pending_queries(self) -> list[PendingQuery]:
        """Pending queries that at least one live job still wants, with their earliest requester."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT q.query_key, q.batch_key, q.length, q.solo,
                       MIN(j.created) AS requested_at,
                       (SELECT j2.user FROM job_queries jq2 JOIN jobs j2 ON j2.id = jq2.job_id
                         WHERE jq2.query_key = q.query_key ORDER BY j2.created LIMIT 1) AS user
                FROM queries q
                JOIN job_queries jq ON jq.query_key = q.query_key
                JOIN jobs j ON j.id = jq.job_id
                WHERE q.state = 'pending'
                GROUP BY q.query_key
                """
            ).fetchall()
        return [
            PendingQuery(r["query_key"], r["batch_key"], r["length"], r["user"], r["requested_at"], bool(r["solo"]))
            for r in rows
        ]

    def batch_params(self, batch_key: str) -> SearchParams:
        with self._lock:
            row = self._conn.execute("SELECT params FROM batch_params WHERE batch_key = ?", (batch_key,)).fetchone()
        return SearchParams(**json.loads(row["params"]))

    def sequences(self, keys: Iterable[str]) -> dict[str, str]:
        keys = list(keys)
        with self._lock:
            placeholders = ",".join("?" * len(keys))
            rows = self._conn.execute(
                f"SELECT query_key, sequence FROM queries WHERE query_key IN ({placeholders})", keys
            ).fetchall()
        return {r["query_key"]: r["sequence"] for r in rows}

    def searches_since(self, since: float, peak_only: bool = False) -> int:
        """Put attempts since a time: the rate-limit ledger (failed attempts count too)."""
        sql = "SELECT COUNT(*) FROM searches WHERE submitted_at > ?"
        if peak_only:
            sql += " AND peak = 1"
        with self._lock:
            return self._conn.execute(sql, (since,)).fetchone()[0]

    def oldest_search_since(self, since: float) -> Optional[float]:
        with self._lock:
            return self._conn.execute(
                "SELECT MIN(submitted_at) FROM searches WHERE submitted_at > ?", (since,)
            ).fetchone()[0]

    def inflight_count(self) -> int:
        with self._lock:
            return self._conn.execute(
                f"SELECT COUNT(*) FROM searches WHERE state IN {INFLIGHT_STATES}"
            ).fetchone()[0]

    # -- search lifecycle -------------------------------------------------
    def begin_search(self, batch_key: str, members: list[tuple[str, str]], now: float, peak: bool) -> int:
        """Record a Put about to be sent. members: (query_key, label) in FASTA order."""
        with self._tx() as c:
            cur = c.execute(
                "INSERT INTO searches(batch_key, state, peak, submitted_at) VALUES (?, 'submitting', ?, ?)",
                (batch_key, int(peak), now),
            )
            sid = cur.lastrowid
            for pos, (key, label) in enumerate(members):
                c.execute(
                    "INSERT INTO search_queries(search_id, position, query_key, label) VALUES (?,?,?,?)",
                    (sid, pos, key, label),
                )
                c.execute(
                    "UPDATE queries SET state='submitted', search_id=?, updated=? WHERE query_key=?",
                    (sid, now, key),
                )
            return sid

    def search_submitted(self, sid: int, rid: str, rtoe: int, next_poll_at: float) -> None:
        with self._tx() as c:
            c.execute(
                "UPDATE searches SET state='submitted', rid=?, rtoe=?, next_poll_at=? WHERE id=?",
                (rid, rtoe, next_poll_at, sid),
            )

    def search_members(self, sid: int) -> list[tuple[str, str]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT query_key, label FROM search_queries WHERE search_id=? ORDER BY position", (sid,)
            ).fetchall()
        return [(r["query_key"], r["label"]) for r in rows]

    def searches_in_state(self, state: str) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM searches WHERE state=? ORDER BY COALESCE(next_poll_at, submitted_at)", (state,)
            ).fetchall()

    def search_polled(self, sid: int, next_poll_at: float) -> None:
        with self._tx() as c:
            c.execute("UPDATE searches SET polls=polls+1, next_poll_at=? WHERE id=?", (next_poll_at, sid))

    def search_ready(self, sid: int) -> None:
        with self._tx() as c:
            c.execute("UPDATE searches SET polls=polls+1, state='ready' WHERE id=?", (sid,))

    def complete_search(self, sid: int, rid: str, reports: dict[str, tuple[dict, str]], now: float) -> None:
        """reports: query_key -> (BLAST JSON report for that query, effective database)."""
        with self._tx() as c:
            for key, (report, effective_db) in reports.items():
                blob = gzip.compress(json.dumps(report, separators=(",", ":")).encode())
                c.execute(
                    "UPDATE queries SET state='done', report=?, rid=?, effective_db=?, retrieved_at=?,"
                    " error=NULL, updated=? WHERE query_key=? AND search_id=?",
                    (blob, rid, effective_db, now, now, key, sid),
                )
            c.execute("UPDATE searches SET state='done', finished_at=? WHERE id=?", (now, sid))

    def fail_search(
        self, sid: int, reason: str, now: float, max_attempts: int, isolate: bool, count_attempt: bool = True
    ) -> None:
        """Requeue a search's queries, or fail them once out of attempts.

        isolate: resubmit multi-query batches one query per search, so a query
        that breaks NCBI's parser fails alone instead of sinking its batch-mates.
        count_attempt: False for transient trouble (throttling, network) that
        says nothing about the queries themselves.
        """
        inc = 1 if count_attempt else 0
        with self._tx() as c:
            members = c.execute("SELECT query_key FROM search_queries WHERE search_id=?", (sid,)).fetchall()
            solo = int(isolate and len(members) > 1)
            for m in members:
                c.execute(
                    """UPDATE queries SET attempts = attempts + ?, updated = ?, search_id = NULL,
                         solo = MAX(solo, ?),
                         state = CASE WHEN attempts + ? >= ? THEN 'failed' ELSE 'pending' END,
                         error = CASE WHEN attempts + ? >= ? THEN ? ELSE error END
                       WHERE query_key = ? AND search_id = ?""",
                    (inc, now, solo, inc, max_attempts, inc, max_attempts, reason, m["query_key"], sid),
                )
            c.execute("UPDATE searches SET state='failed', error=?, finished_at=? WHERE id=?", (reason, now, sid))

    def recover_after_restart(self, now: float, max_attempts: int) -> int:
        """A search left in 'submitting' crashed mid-Put: its RID is unknown, so requeue it."""
        stuck = self.searches_in_state("submitting")
        for s in stuck:
            self.fail_search(s["id"], "proxy restarted during submission", now, max_attempts, isolate=False)
        return len(stuck)

    # -- housekeeping -----------------------------------------------------
    def gc(self, now: float, orphan_ttl: float, cache_ttl: float) -> None:
        with self._tx() as c:
            c.execute("DELETE FROM jobs WHERE last_seen < ?", (now - orphan_ttl,))
            # Pending work nobody is waiting for is never submitted.
            c.execute(
                "DELETE FROM queries WHERE state IN ('pending', 'failed')"
                " AND query_key NOT IN (SELECT query_key FROM job_queries)"
            )
            c.execute(
                "DELETE FROM queries WHERE state='done' AND retrieved_at < ?"
                " AND query_key NOT IN (SELECT query_key FROM job_queries)",
                (now - cache_ttl,),
            )
            # Keep the ledger for 2 days (rolling-24 h budget), finished searches for 30.
            c.execute(
                "DELETE FROM search_queries WHERE search_id IN"
                " (SELECT id FROM searches WHERE state IN ('done','failed') AND submitted_at < ?)",
                (now - 30 * 86400,),
            )
            c.execute(
                "DELETE FROM searches WHERE state IN ('done','failed') AND submitted_at < ?",
                (now - 30 * 86400,),
            )

    def counts(self) -> dict:
        with self._lock:
            q = dict(self._conn.execute("SELECT state, COUNT(*) FROM queries GROUP BY state").fetchall())
            s = dict(self._conn.execute("SELECT state, COUNT(*) FROM searches GROUP BY state").fetchall())
            j = self._conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        return {"jobs": j, "queries": q, "searches": s}
