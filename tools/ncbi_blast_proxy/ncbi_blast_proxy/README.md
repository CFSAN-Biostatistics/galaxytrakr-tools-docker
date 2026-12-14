# ncbi_blast_proxy

A Galaxy tool that BLASTs sequences against NCBI's public databases through a
shared queue, and the queue itself: a proxy service that holds GalaxyTrakr to
NCBI's usage rules for the [BLAST URL API](https://blast.ncbi.nlm.nih.gov/doc/blast-help/developerinfo.html)
while getting as many queries as possible out of each search it is allowed.

| Part | Path | Runs where |
| --- | --- | --- |
| Galaxy tool | `ncbi_blast_proxy.xml`, `macros.xml` | Galaxy |
| Galaxy-side client (stdlib Python) | `blast_proxy_client.py` | Galaxy job, with or without a container |
| Proxy service (FastAPI + SQLite) | `proxy/blast_proxy/` | one long-running container |
| Image for both | `Dockerfile` | built by CI as `quay.io/galaxytrakr/ncbi_blast_proxy` |
| Deployment | `docker-compose.yml`, `job_conf_sample.yml` | |

## Architecture

```mermaid
flowchart TB
    subgraph galaxy["Galaxy"]
        direction LR
        form["Tool form<br/>FASTA · FASTQ SE/PE · pasted sequence"]
        job["Job: blast_proxy_client.py<br/>parse, sample reads, hash → idempotency key"]
        park[("Parked job<br/>resubmit after delay<br/>(exit 75 → fatal_oom)")]
        out["Output dataset<br/>tabular · tabular_ext · JSON"]
        form --> job
        job -- "still queued after<br/>BLAST_PROXY_MAX_WAIT" --> park
        park -- "re-run: re-attaches,<br/>no new NCBI search" --> job
        job --> out
    end

    subgraph proxy["BLAST proxy (one process)"]
        direction LR
        api["HTTP API<br/>POST /v1/jobs (idempotent)<br/>GET /v1/jobs/{id}[/result]"]
        db[("SQLite<br/>jobs · query cache · search ledger")]
        planner["Batch planner<br/>same parameters only · short queries ≤1,000 bp/search<br/>long queries alone · fair-share across users"]
        budget["Budget gate<br/>≤90 searches / rolling 24 h<br/>≤40 of them weekday 5 am–9 pm ET<br/>≤4 RIDs in flight"]
        sched["Scheduler loop<br/>1. fetch READY → split per query<br/>2. poll due RIDs<br/>3. submit ready batches"]
        pacer["Pacer<br/>≥10 s between any two requests<br/>≥60 s between polls of a RID<br/>backoff on 429 / 5xx"]
        api <--> db
        db --> planner --> budget --> sched
        sched <--> db
        sched --> pacer
    end

    ncbi["NCBI Blast.cgi<br/>Put → RID, RTOE<br/>Get SearchInfo → WAITING / READY<br/>Get JSON2_S → one report per query"]
    cloud["Cloud BLAST image<br/>(same URL API, no NCBI limits)"]

    job <-- "HTTPS + bearer token" --> api
    pacer -- "email + tool on every request" --> ncbi
    pacer -. "swap BLAST_PROXY_NCBI_BASE_URL" .-> cloud
```

### A query's path

1. The Galaxy job builds the query list, hashes (user, parameters, sequences)
   into an idempotency key, and `POST`s it. Each sequence becomes a *query row*
   keyed by hash(parameters, sequence). A row that already exists, finished
   within the cache TTL (30 days), is reused: that query never reaches NCBI.
2. Every few seconds the scheduler packs pending queries that share parameters.
   Short queries (≤300 bp) from any job and user are pooled into searches of
   ≤1,000 bp, NCBI's suggested size. Longer queries go alone. A batch is sent
   when it is 80% full, or when its oldest query has waited 15 minutes (2
   minutes off-peak).
3. The budget gate allows a Put only if the rolling 24 h ledger has room, and
   during weekday peak hours only within the peak share. Everything else waits
   for 9 pm ET or the weekend.
4. The Put is recorded *before* it is sent. A crash never causes a silent
   resubmission, and failed attempts count against the budget.
5. The RID (Request ID) is polled no sooner than its RTOE (estimated time to
   completion), then at most once a minute. A READY RID's JSON2_S document is
   split into one report per query: matched by `query_title` (NCBI rewrites
   `query_id` to `Query_NNN`), stored gzipped in the query row, then the
   search is closed.
6. The Galaxy job sees `done` and downloads its own rows, renamed back to its
   own query names, as tabular or JSON. RID, effective database and retrieval
   time go to the job's stdout.

Failure handling: a FAILED batch is retried one query per search, so a bad
query fails alone. UNKNOWN/expired RIDs and the 6 h RID timeout requeue.
Each query gets 3 attempts. HTTP 429, 5xx and network errors pause all
traffic with exponential backoff (2 min → 1 h) without using up attempts.

## Galaxy features used, and why

* **Resubmission with delay instead of a blocked slot.** Waiting can take a
  weekend. With `BLAST_PROXY_MAX_WAIT` set, the client exits 75 after that
  long. `<stdio>` maps 75 to `fatal_oom`, and a `resubmit` rule on
  `memory_limit_reached` with `delay:` re-queues the job. While parked it holds
  no process, container or cluster slot. Verified in Galaxy 25.0 source
  (`jobs/runners/state_handlers/resubmit.py`, `jobs/__init__.py`
  `is_ready_for_resubmission`). Galaxy offers no gentler path: the
  `tool_detected_failure` condition would also resubmit real errors, and the
  local runner fails a walltime overrun outright. Side effect: the job info
  line says "exceeded the amount of allocated memory". See
  `job_conf_sample.yml`.
* **Idempotency makes the resubmission safe.** A re-run (or a user's rerun)
  produces the same key and re-attaches to the proxy job.
* **A local runner with many workers, no container.** The client needs only
  `python3`. `$__tool_directory__` makes it available with or without a
  container. A sleeping job on the Galaxy host costs a thread, not an AWS
  Batch instance.
* **`docker_env_*`, not `env`, for containers.** Destination `env` entries do
  not reach a Docker container in Galaxy, only `docker_env_*` parameters do
  (`tool_util/deps/container_classes.py`).
* **Collections map over naturally.** A list of 50 samples becomes 50 jobs
  whose short queries the proxy pools across samples and users. Per-user
  concurrency limits (`environment_user_concurrent_jobs`) stop one collection
  holding every worker.
* **Job cache.** If the admin enables Galaxy's job reuse, identical reruns do
  not even reach the proxy.
* **Not used.** `data_source_async` cannot take history datasets and does not
  work in workflows. Galaxy 25.1's per-user `<credentials>` suit per-user keys,
  not one site token. `<resource>` requirements are documented as descriptive
  only.

## Deploying

```bash
openssl rand -hex 32 > blast_proxy_token
```

```bash
BLAST_PROXY_NCBI_EMAIL=ops@example.org docker compose up -d
```

Then give Galaxy `BLAST_PROXY_URL` and the token (`job_conf_sample.yml`).
Settings are `BLAST_PROXY_*` environment variables (see
`proxy/blast_proxy/config.py`). Against the public server, the 10 s / 60 s /
100-per-day limits are floors the configuration cannot lower. Set
`BLAST_PROXY_NCBI_BASE_URL` to a cloud BLAST instance and the floors no longer
apply.

Run exactly one replica. `GET /v1/status` shows the budget, the queue and any
backoff.

## Development

```bash
cd proxy && pip install -r requirements.txt pytest && pip install -e . && pytest
```

The tests run against a fake Blast.cgi, plus one recorded real NCBI response
(`tests/data/`). The Docker build runs them too, and an image whose tests fail
is never produced. The Galaxy `<tests>` submit real searches: they need a
configured proxy.

**CI caveat:** `docker4galaxy.yml` rebuilds the image only when a commit
touches a `Dockerfile`. A change under `proxy/` alone ships nothing, so bump
`org.opencontainers.image.version` in the Dockerfile with every proxy change.
