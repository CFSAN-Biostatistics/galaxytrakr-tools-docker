"""Pack pending queries into Blast.cgi submissions.

Rules (NCBI developer guidelines plus fairness):

* Only queries with identical search parameters (same batch key) share a search.
* Queries up to ``short_query_max`` bases are packed into searches of at most
  ``max_batch_bases`` total bases ("merge them into one search of up to 1,000
  bases"); longer queries go alone.
* Order is fair-share: users take turns, each user's oldest query first, so a
  500-sample collection from one user cannot starve another user's single query.
* A batch is *ready* when it is nearly full, when its oldest member has waited
  long enough for batch-mates (shorter off-peak), or when it is a solo query.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from itertools import zip_longest

from .store import PendingQuery


@dataclass
class Batch:
    batch_key: str
    members: list[PendingQuery] = field(default_factory=list)
    bases: int = 0
    solo: bool = False  # a long or isolated query: never waits for batch-mates

    @property
    def oldest(self) -> float:
        return min(m.requested_at for m in self.members)

    def fits(self, q: PendingQuery, max_bases: int, max_queries: int) -> bool:
        return self.bases + q.length <= max_bases and len(self.members) < max_queries

    def add(self, q: PendingQuery) -> None:
        self.members.append(q)
        self.bases += q.length


def fair_order(queries: list[PendingQuery]) -> list[PendingQuery]:
    """Round-robin across users; users ordered by their oldest request, FIFO within a user."""
    by_user: dict[str, list[PendingQuery]] = defaultdict(list)
    for q in sorted(queries, key=lambda q: (q.requested_at, q.query_key)):
        by_user[q.user].append(q)
    users = sorted(by_user, key=lambda u: by_user[u][0].requested_at)
    ordered = []
    for round_ in zip_longest(*(by_user[u] for u in users)):
        ordered.extend(q for q in round_ if q is not None)
    return ordered


def plan_batches(
    pending: list[PendingQuery],
    *,
    max_batch_bases: int,
    short_query_max: int,
    max_batch_queries: int,
) -> list[Batch]:
    """First-fit packing in fair order. Returns batches sorted by oldest member."""
    groups: dict[str, list[PendingQuery]] = defaultdict(list)
    for q in pending:
        groups[q.batch_key].append(q)

    batches: list[Batch] = []
    for batch_key, qs in groups.items():
        open_batches: list[Batch] = []
        for q in fair_order(qs):
            if q.solo or q.length > short_query_max:
                batches.append(Batch(batch_key, [q], q.length, solo=True))
                continue
            for b in open_batches:
                if b.fits(q, max_batch_bases, max_batch_queries):
                    b.add(q)
                    break
            else:
                b = Batch(batch_key)
                b.add(q)
                open_batches.append(b)
        batches.extend(open_batches)
    batches.sort(key=lambda b: b.oldest)
    return batches


def is_ready(
    batch: Batch,
    now: float,
    *,
    max_batch_bases: int,
    max_batch_queries: int,
    fill_ratio: float,
    max_wait: float,
) -> bool:
    if batch.solo:
        return True
    if batch.bases >= max_batch_bases * fill_ratio or len(batch.members) >= max_batch_queries:
        return True
    return now - batch.oldest >= max_wait
