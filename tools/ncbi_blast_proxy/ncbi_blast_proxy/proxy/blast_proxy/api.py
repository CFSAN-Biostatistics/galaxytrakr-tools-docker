"""HTTP API used by the Galaxy tool's client.

POST   /v1/jobs               create (idempotent on idempotency_key) -> 201 new, 200 existing
GET    /v1/jobs/{id}          state: queued | running | done | failed
GET    /v1/jobs/{id}/result   ?format=tabular|tabular_ext|json   (409 until done)
DELETE /v1/jobs/{id}          forget a job; unsubmitted work nobody else wants is dropped
GET    /v1/status             queue, budget and backoff summary
GET    /healthz               liveness
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
import re
import time
from typing import Callable, Literal, Optional

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field, ValidationError, field_validator

from .config import Settings
from .ncbi import NcbiClient, Pacer
from .results import provenance, render
from .scheduler import Scheduler
from .searchparams import SearchParams
from .store import JobConflict, Store

log = logging.getLogger("blast_proxy.api")

# IUPAC nucleotide codes. All supported programs take nucleotide queries.
NUCLEOTIDE_RE = re.compile(r"^[ACGTURYSWKMBDHVN]+$")
LABEL_RE = re.compile(r"^[^\s]{1,200}$")


class QueryIn(BaseModel):
    id: str = Field(..., description="query name, restored in the output")
    title: str = Field("", max_length=1000)
    sequence: str

    @field_validator("id")
    @classmethod
    def _id(cls, v: str) -> str:
        if not LABEL_RE.match(v):
            raise ValueError("query id must be 1-200 non-whitespace characters")
        return v

    @field_validator("sequence")
    @classmethod
    def _seq(cls, v: str) -> str:
        v = "".join(v.split()).upper()
        if not v:
            raise ValueError("empty sequence")
        if not NUCLEOTIDE_RE.match(v):
            bad = sorted(set(v) - set("ACGTURYSWKMBDHVN"))
            raise ValueError(f"not a nucleotide sequence (unexpected characters: {''.join(bad[:10])})")
        return v


class JobIn(BaseModel):
    idempotency_key: str = Field(..., min_length=16, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")
    user: str = Field("anonymous", max_length=200)
    params: SearchParams
    queries: list[QueryIn] = Field(..., min_length=1)


def create_app(
    settings: Settings,
    store: Optional[Store] = None,
    ncbi: Optional[NcbiClient] = None,
    clock: Callable[[], float] = time.time,
    run_scheduler: bool = True,
) -> FastAPI:
    store = store or Store(settings.db_path)
    ncbi = ncbi or NcbiClient(settings, Pacer(settings.min_request_interval, settings.backoff_initial, settings.backoff_max))
    scheduler = Scheduler(store, ncbi, settings, clock)

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        task = asyncio.create_task(scheduler.run()) if run_scheduler else None
        log.info(
            "BLAST proxy up: backend=%s interval=%ss poll=%ss daily_cap=%d peak_cap=%d batch=%dbp",
            settings.ncbi_base_url, settings.min_request_interval, settings.min_poll_interval,
            settings.daily_search_cap, settings.peak_search_cap, settings.max_batch_bases,
        )
        try:
            yield
        finally:
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            await ncbi.aclose()

    app = FastAPI(title="GalaxyTrakr NCBI BLAST proxy", version="0.1.0", lifespan=lifespan)
    app.state.store = store
    app.state.scheduler = scheduler

    def auth(request: Request) -> None:
        if not settings.api_token:
            return
        header = request.headers.get("authorization", "")
        token = header[7:] if header.lower().startswith("bearer ") else ""
        if not hmac.compare_digest(token.encode(), settings.api_token.encode()):
            raise HTTPException(401, "missing or wrong bearer token")

    @app.get("/healthz")
    def healthz() -> dict:
        return {"ok": True}

    @app.get("/v1/status", dependencies=[Depends(auth)])
    def status() -> dict:
        return scheduler.summary()

    @app.post("/v1/jobs", dependencies=[Depends(auth)], status_code=201)
    def create_job(job: JobIn, response: Response) -> dict:
        if len(job.queries) > settings.max_queries_per_job:
            raise HTTPException(413, f"at most {settings.max_queries_per_job} queries per job")
        total = sum(len(q.sequence) for q in job.queries)
        if total > settings.max_bases_per_job:
            raise HTTPException(413, f"at most {settings.max_bases_per_job} bases per job (got {total})")
        longest = max(len(q.sequence) for q in job.queries)
        if longest > settings.max_query_length:
            raise HTTPException(413, f"query longer than {settings.max_query_length} bases")
        try:
            job_id, created = store.create_or_get_job(
                job.idempotency_key,
                job.user,
                job.params,
                [(q.id, q.title, q.sequence) for q in job.queries],
                clock(),
                settings.cache_ttl_days * 86400,
            )
        except JobConflict as e:
            raise HTTPException(409, str(e))
        if not created:
            response.status_code = 200
        return _status(job_id)

    def _status(job_id: str) -> dict:
        st = store.job_status(job_id, clock())
        if st is None:
            raise HTTPException(404, "no such job (finished jobs are forgotten after a week of silence)")
        if st["state"] in ("queued", "running"):
            st["queue"] = {k: v for k, v in scheduler.summary().items() if k in ("peak", "budget", "next_offpeak_start", "queued_batches", "ncbi_paused_for")}
        return st

    @app.get("/v1/jobs/{job_id}", dependencies=[Depends(auth)])
    def get_job(job_id: str) -> dict:
        return _status(job_id)

    @app.get("/v1/jobs/{job_id}/result", dependencies=[Depends(auth)])
    def get_result(job_id: str, format: Literal["tabular", "tabular_ext", "json"] = Query("tabular")):
        st = _status(job_id)
        if st["state"] != "done":
            raise HTTPException(409, f"job is {st['state']}")
        results = store.job_results(job_id)
        prov = provenance(results)
        headers = {"X-Blast-Provenance": "; ".join(
            f"RID={p['rid']} db={p['database']} retrieved={time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(p['retrieved_at']))}"
            for p in prov
        )}
        media = "application/json" if format == "json" else "text/tab-separated-values"
        return PlainTextResponse(render(results, format), media_type=media, headers=headers)

    @app.delete("/v1/jobs/{job_id}", dependencies=[Depends(auth)], status_code=204)
    def delete_job(job_id: str) -> Response:
        if not store.delete_job(job_id):
            raise HTTPException(404, "no such job")
        return Response(status_code=204)

    return app


def app_from_env() -> FastAPI:
    """uvicorn factory: ``uvicorn --factory blast_proxy.api:app_from_env``."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        settings = Settings.from_env()
    except (ValueError, ValidationError) as e:
        raise SystemExit(f"configuration error: {e}")
    return create_app(settings)
