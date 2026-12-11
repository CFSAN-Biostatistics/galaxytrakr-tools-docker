"""Runtime settings, read from BLAST_PROXY_* environment variables.

NCBI's public-server limits (handoff doc, section "Usage limits") are enforced
as floors when the backend is the public server: an operator can make the
proxy slower, never faster. A cloud BLAST backend (any other base URL) has no
such floor.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, fields, replace
from urllib.parse import urlparse

PUBLIC_HOST = "blast.ncbi.nlm.nih.gov"

# Floors applied when talking to the public NCBI server.
PUBLIC_MIN_REQUEST_INTERVAL = 10.0
PUBLIC_MIN_POLL_INTERVAL = 60.0
PUBLIC_MAX_DAILY_SEARCHES = 100


@dataclass(frozen=True)
class Settings:
    # --- backend ---
    ncbi_base_url: str = "https://blast.ncbi.nlm.nih.gov/Blast.cgi"
    ncbi_email: str = ""
    ncbi_tool: str = "galaxytrakr_blast_proxy"
    # HTTP basic auth, cloud BLAST image only
    ncbi_username: str = ""
    ncbi_password: str = field(default="", repr=False)
    http_timeout: float = 120.0

    # --- NCBI pacing (floors enforced for the public server) ---
    min_request_interval: float = PUBLIC_MIN_REQUEST_INTERVAL
    min_poll_interval: float = PUBLIC_MIN_POLL_INTERVAL
    daily_search_cap: int = 90  # rolling 24 h; leaves headroom under NCBI's ~100
    peak_search_cap: int = 40  # of those, how many may be submitted in peak hours
    max_inflight: int = 4  # RIDs submitted but not yet fetched
    rid_timeout: float = 6 * 3600.0  # give up on a RID after this long
    max_attempts: int = 3  # per query, across FAILED/UNKNOWN/timeouts
    backoff_initial: float = 120.0  # after HTTP 429/5xx or a network error
    backoff_max: float = 3600.0

    # --- off-peak window, NCBI definition: weekends, or weekdays 9 pm-5 am US Eastern ---
    timezone: str = "America/New_York"
    peak_start_hour: int = 5
    peak_end_hour: int = 21

    # --- batching ---
    max_batch_bases: int = 1000  # NCBI: "merge them into one search of up to 1,000 bases"
    short_query_max: int = 300  # queries longer than this are submitted alone
    max_batch_queries: int = 50
    batch_fill_ratio: float = 0.8  # a batch this full is submitted without waiting
    batch_wait_peak: float = 900.0  # max seconds a short query waits for batch-mates (peak)
    batch_wait_offpeak: float = 120.0

    # --- admission limits per proxy job ---
    max_queries_per_job: int = 100
    max_bases_per_job: int = 100_000
    max_query_length: int = 50_000

    # --- storage and housekeeping ---
    db_path: str = "/data/blast_proxy.sqlite3"
    cache_ttl_days: float = 30.0  # NCBI databases change; reuse a hit report at most this long
    orphan_ttl: float = 7 * 86400.0  # drop unsubmitted work no client has asked about for this long
    tick_interval: float = 5.0

    # --- API ---
    api_token: str = field(default="", repr=False)

    @property
    def is_public_ncbi(self) -> bool:
        return urlparse(self.ncbi_base_url).hostname == PUBLIC_HOST

    def validated(self) -> "Settings":
        """Return a copy with NCBI floors applied; raise on unusable config."""
        problems = []
        if self.is_public_ncbi and not self.ncbi_email:
            problems.append("BLAST_PROXY_NCBI_EMAIL is required for the public NCBI server")
        if self.max_batch_bases < self.short_query_max:
            problems.append("BLAST_PROXY_MAX_BATCH_BASES must be >= BLAST_PROXY_SHORT_QUERY_MAX")
        if not 0 <= self.peak_start_hour < self.peak_end_hour <= 24:
            problems.append("peak hours must satisfy 0 <= start < end <= 24")
        if problems:
            raise ValueError("; ".join(problems))
        if not self.is_public_ncbi:
            return self
        return replace(
            self,
            min_request_interval=max(self.min_request_interval, PUBLIC_MIN_REQUEST_INTERVAL),
            min_poll_interval=max(self.min_poll_interval, PUBLIC_MIN_POLL_INTERVAL),
            daily_search_cap=min(self.daily_search_cap, PUBLIC_MAX_DAILY_SEARCHES),
            peak_search_cap=min(self.peak_search_cap, self.daily_search_cap),
        )

    @classmethod
    def from_env(cls, environ=None) -> "Settings":
        environ = os.environ if environ is None else environ
        kwargs = {}
        for f in fields(cls):
            raw = environ.get(f"BLAST_PROXY_{f.name.upper()}")
            if raw is None:
                continue
            default = f.default
            if isinstance(default, bool):
                kwargs[f.name] = raw.strip().lower() in ("1", "true", "yes", "on")
            elif isinstance(default, int):
                kwargs[f.name] = int(raw)
            elif isinstance(default, float):
                kwargs[f.name] = float(raw)
            else:
                kwargs[f.name] = raw
        # Secrets may come from files (docker/k8s secrets) instead of env.
        for name in ("api_token", "ncbi_password"):
            path = environ.get(f"BLAST_PROXY_{name.upper()}_FILE")
            if path and name not in kwargs:
                with open(path, encoding="utf-8") as fh:
                    kwargs[name] = fh.read().strip()
        return cls(**kwargs).validated()

