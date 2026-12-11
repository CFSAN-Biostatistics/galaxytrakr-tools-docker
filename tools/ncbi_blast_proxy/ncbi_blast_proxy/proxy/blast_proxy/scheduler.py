"""The single worker that talks to NCBI: fetch, poll, submit, in that order.

Finishing work comes before starting work: fetching a READY result frees an
in-flight slot and answers waiting jobs, and costs no search budget.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Callable

from .batching import is_ready, plan_batches
from .config import Settings
from .ncbi import NcbiClient, NcbiError, NcbiUnavailable
from .results import SplitError, effective_database, match_reports
from .schedule import current_budget, is_peak, next_offpeak_start
from .store import Store

log = logging.getLogger("blast_proxy.scheduler")

GC_INTERVAL = 3600.0


class Scheduler:
    def __init__(self, store: Store, ncbi: NcbiClient, settings: Settings, clock: Callable[[], float] = time.time):
        self.store = store
        self.ncbi = ncbi
        self.s = settings
        self.clock = clock
        self._last_gc = 0.0

    # -- loop ---------------------------------------------------------------
    async def run(self) -> None:
        n = self.store.recover_after_restart(self.clock(), self.s.max_attempts)
        if n:
            log.warning("requeued %d search(es) interrupted mid-submission", n)
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except NcbiUnavailable as e:
                log.warning("NCBI unavailable, pausing %.0fs: %s", self.ncbi.pacer.paused_for, e)
            except Exception:
                log.exception("scheduler tick failed")
            await asyncio.sleep(self.s.tick_interval)

    async def tick(self) -> None:
        if self.ncbi.pacer.paused_for > 0:
            return
        await self.fetch_ready()
        await self.poll_due()
        await self.submit_ready()
        now = self.clock()
        if now - self._last_gc >= GC_INTERVAL:
            self.store.gc(now, self.s.orphan_ttl, self.s.cache_ttl_days * 86400)
            self._last_gc = now

    # -- steps --------------------------------------------------------------
    async def fetch_ready(self) -> None:
        for s in self.store.searches_in_state("ready"):
            sid, rid = s["id"], s["rid"]
            members = self.store.search_members(sid)
            try:
                doc = await self.ncbi.fetch_json(rid)
                mapping = match_reports(doc, [label for _, label in members])
            except (NcbiError, SplitError) as e:
                log.error("search %s (RID %s): cannot use result: %s", sid, rid, e)
                self._fail(sid, f"RID {rid}: {e}", isolate=True)
                continue
            reports = {key: (mapping[label], effective_database(mapping[label])) for key, label in members}
            self.store.complete_search(sid, rid, reports, self.clock())
            log.info("search %s (RID %s): %d result(s) stored", sid, rid, len(reports))

    async def poll_due(self) -> None:
        for s in self.store.searches_in_state("submitted"):
            now = self.clock()
            if s["next_poll_at"] > now:
                break  # rows are ordered by next_poll_at
            sid, rid = s["id"], s["rid"]
            if now - s["submitted_at"] > self.s.rid_timeout:
                self._fail(sid, f"RID {rid}: no result after {self.s.rid_timeout / 3600:.1f} h", isolate=False)
                continue
            try:
                st = await self.ncbi.status(rid)
            except NcbiError as e:
                log.warning("search %s (RID %s): unreadable status, will retry: %s", sid, rid, e)
                self.store.search_polled(sid, self.clock() + self.s.min_poll_interval)
                continue
            if st.status == "WAITING":
                self.store.search_polled(sid, self.clock() + self.s.min_poll_interval)
            elif st.status == "READY":
                self.store.search_ready(sid)
            elif st.status == "FAILED":
                log.error("search %s: NCBI reports RID %s FAILED", sid, rid)
                self._fail(sid, f"NCBI reported RID {rid} as FAILED", isolate=True)
            else:  # UNKNOWN: expired or never existed
                self._fail(sid, f"NCBI does not know RID {rid} (expired?)", isolate=False)

    async def submit_ready(self) -> None:
        now = self.clock()
        budget = current_budget(self.store, self.s, now)
        slots = min(budget.remaining, self.s.max_inflight - self.store.inflight_count())
        if slots <= 0:
            return
        for batch in self.ready_batches(now)[:slots]:
            members = [(q.query_key, f"Q{i:03d}") for i, q in enumerate(batch.members)]
            seqs = self.store.sequences(k for k, _ in members)
            fasta = "".join(f">{label}\n{seqs[key]}\n" for key, label in members)
            params = self.store.batch_params(batch.batch_key)
            sid = self.store.begin_search(batch.batch_key, members, self.clock(), budget.peak)
            try:
                rid, rtoe = await self.ncbi.put(params.to_put_params(), fasta)
            except NcbiUnavailable as e:
                self._fail(sid, str(e), isolate=False, count_attempt=False)
                raise
            except NcbiError as e:
                log.error("search %s: submission rejected: %s", sid, e)
                self._fail(sid, f"submission rejected: {e}", isolate=True)
                continue
            first_poll = self.clock() + max(rtoe, self.s.min_request_interval)
            self.store.search_submitted(sid, rid, rtoe, first_poll)
            log.info(
                "search %s: RID %s, %d quer%s, %d bp, RTOE %ss, %s",
                sid, rid, len(members), "y" if len(members) == 1 else "ies", batch.bases, rtoe,
                "peak" if budget.peak else "off-peak",
            )

    # -- helpers ------------------------------------------------------------
    def max_wait(self, now: float) -> float:
        peak = is_peak(now, self.s.timezone, self.s.peak_start_hour, self.s.peak_end_hour)
        return self.s.batch_wait_peak if peak else self.s.batch_wait_offpeak

    def plan(self):
        return plan_batches(
            self.store.pending_queries(),
            max_batch_bases=self.s.max_batch_bases,
            short_query_max=self.s.short_query_max,
            max_batch_queries=self.s.max_batch_queries,
        )

    def ready_batches(self, now: float):
        wait = self.max_wait(now)
        return [
            b for b in self.plan()
            if is_ready(
                b, now,
                max_batch_bases=self.s.max_batch_bases,
                max_batch_queries=self.s.max_batch_queries,
                fill_ratio=self.s.batch_fill_ratio,
                max_wait=wait,
            )
        ]

    def _fail(self, sid: int, reason: str, *, isolate: bool, count_attempt: bool = True) -> None:
        self.store.fail_search(sid, reason, self.clock(), self.s.max_attempts, isolate, count_attempt)

    def summary(self) -> dict:
        now = self.clock()
        budget = current_budget(self.store, self.s, now)
        batches = self.plan()
        return {
            "peak": budget.peak,
            "budget": {
                "daily_used": budget.daily_used,
                "daily_cap": budget.daily_cap,
                "peak_used": budget.peak_used,
                "peak_cap": budget.peak_cap,
                "remaining_now": budget.remaining,
            },
            "next_offpeak_start": next_offpeak_start(
                now, self.s.timezone, self.s.peak_start_hour, self.s.peak_end_hour
            ),
            "queued_batches": len(batches),
            "queued_bases": sum(b.bases for b in batches),
            "inflight_searches": self.store.inflight_count(),
            "ncbi_paused_for": round(self.ncbi.pacer.paused_for, 1),
            "counts": self.store.counts(),
        }
