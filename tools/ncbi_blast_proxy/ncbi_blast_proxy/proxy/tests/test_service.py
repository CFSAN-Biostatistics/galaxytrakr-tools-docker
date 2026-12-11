"""The proxy as a whole: API + store + scheduler against a fake Blast.cgi."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from fastapi.testclient import TestClient

from blast_proxy.api import create_app
from blast_proxy.ncbi import NcbiUnavailable
from blast_proxy.searchparams import SearchParams
from blast_proxy.store import Store

from conftest import with_settings

CLIENT = Path(__file__).resolve().parents[2] / "blast_proxy_client.py"

PARAMS = {"program": "megablast", "database": "core_nt", "expect": 0.05}


def job(key, seqs, user="alice", params=PARAMS):
    return {"idempotency_key": key.ljust(16, "0"), "user": user, "params": params,
            "queries": [{"id": f"read{i}", "sequence": s} for i, s in enumerate(seqs)]}


def drive(app, rounds=6):
    """Run scheduler ticks to completion without the background loop."""
    sched = app.state.scheduler
    for _ in range(rounds):
        asyncio.run(sched.tick())


@pytest.fixture
def make_app(settings, ncbi_client, store):
    def make(**changes):
        s = with_settings(settings, **changes) if changes else settings
        ncbi_client.settings = s
        return create_app(s, store=store, ncbi=ncbi_client, run_scheduler=False)
    return make


def test_two_users_share_one_search_and_get_their_own_results(make_app, fake_ncbi):
    app = make_app()
    c = TestClient(app)
    a = c.post("/v1/jobs", json=job("a", ["ACGT" * 25, "GGCC" * 20])).json()
    b = c.post("/v1/jobs", json=job("b", ["TTAA" * 30], user="bob")).json()
    assert a["state"] == b["state"] == "queued"

    drive(app)

    assert len(fake_ncbi.puts) == 1, "short queries with equal parameters must share one Put"
    put = fake_ncbi.puts[0]
    assert put["QUERY"].count(">") == 3 and put["email"] == "ops@example.org" and put["MEGABLAST"] == "on"
    assert c.get(f"/v1/jobs/{a['job_id']}").json()["state"] == "done"

    ta = c.get(f"/v1/jobs/{a['job_id']}/result").text.splitlines()
    tb = c.get(f"/v1/jobs/{b['job_id']}/result").text.splitlines()
    assert [r.split("\t")[0] for r in ta] == ["read0", "read1"]
    assert [r.split("\t")[0] for r in tb] == ["read0"]
    assert tb[0].split("\t")[3] == "120"  # bob's query, not alice's
    r = c.get(f"/v1/jobs/{a['job_id']}/result", params={"format": "json"})
    assert r.headers["x-blast-provenance"].startswith("RID=RID0001 db=core_nt")


def test_idempotent_create_and_cache_reuse(make_app, fake_ncbi):
    app = make_app()
    c = TestClient(app)
    first = c.post("/v1/jobs", json=job("same", ["ACGT" * 25]))
    again = c.post("/v1/jobs", json=job("same", ["ACGT" * 25]))
    assert first.status_code == 201 and again.status_code == 200
    assert first.json()["job_id"] == again.json()["job_id"]
    drive(app)
    # A different job (other user) asking for the same sequence is answered from cache.
    other = c.post("/v1/jobs", json=job("other", ["ACGT" * 25], user="carol")).json()
    assert other["state"] == "done"
    drive(app)
    assert len(fake_ncbi.puts) == 1


def test_budget_cap_stops_submissions(make_app, fake_ncbi):
    app = make_app(daily_search_cap=1, peak_search_cap=1, max_batch_bases=300, short_query_max=300)
    c = TestClient(app)
    c.post("/v1/jobs", json=job("x", ["ACGT" * 70, "TTGG" * 70]))  # 280 bp each: two searches
    drive(app)
    assert len(fake_ncbi.puts) == 1
    status = c.get("/v1/status").json()
    assert status["budget"]["remaining_now"] == 0 and status["queued_batches"] == 1


def test_failed_batch_is_retried_one_query_per_search(make_app, fake_ncbi):
    app = make_app()
    c = TestClient(app)
    j = c.post("/v1/jobs", json=job("f", ["ACGT" * 25, "GGCC" * 25])).json()
    fake_ncbi.fail_rids.add("RID0001")
    drive(app)
    assert [p["QUERY"].count(">") for p in fake_ncbi.puts] == [2, 1, 1]
    assert c.get(f"/v1/jobs/{j['job_id']}").json()["state"] == "done"


def test_throttling_requeues_without_spending_an_attempt(make_app, fake_ncbi, store):
    app = make_app(max_attempts=1)
    c = TestClient(app)
    j = c.post("/v1/jobs", json=job("t", ["ACGT" * 25])).json()
    fake_ncbi.next_put_status = [429]
    with pytest.raises(NcbiUnavailable):  # Scheduler.run() logs this and carries on
        drive(app, rounds=1)
    assert c.get(f"/v1/jobs/{j['job_id']}").json()["state"] == "queued"
    time.sleep(0.05)  # let the (tiny, test-sized) backoff expire
    drive(app)
    assert c.get(f"/v1/jobs/{j['job_id']}").json()["state"] == "done"


def test_validation_and_limits(make_app):
    c = TestClient(make_app(max_queries_per_job=2))
    assert c.post("/v1/jobs", json=job("p", ["MKTAYIAKQRQ"])).status_code == 422
    assert c.post("/v1/jobs", json=job("n", ["ACGT"] * 3)).status_code == 413
    bad = dict(PARAMS, word_size=11)  # not a megablast word size
    assert c.post("/v1/jobs", json=job("w", ["ACGT"], params=bad)).status_code == 422


def test_token_required_when_configured(make_app):
    c = TestClient(make_app(api_token="tok"))
    assert c.get("/v1/status").status_code == 401
    assert c.get("/v1/status", headers={"Authorization": "Bearer tok"}).status_code == 200
    assert c.get("/healthz").status_code == 200


def test_restart_requeues_interrupted_submission(settings, store):
    store.create_or_get_job("k" * 16, "u", SearchParams(**PARAMS), [("r", "", "ACGT")], 0.0, 1e9)
    [pending] = store.pending_queries()
    store.begin_search(pending.batch_key, [(pending.query_key, "Q000")], 1.0, False)
    assert store.recover_after_restart(2.0, 3) == 1
    assert len(store.pending_queries()) == 1


# -- the Galaxy client against a live proxy ------------------------------------

@pytest.fixture
def live_proxy(settings, ncbi_client, tmp_path):
    store = Store(str(tmp_path / "live.sqlite3"))
    app = create_app(settings, store=store, ncbi=ncbi_client, run_scheduler=True)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(5)


def run_client(url, *args, env_extra=None):
    env = dict(os.environ, BLAST_PROXY_URL=url, **(env_extra or {}))
    return subprocess.run([sys.executable, str(CLIENT), *args, "--poll-interval", "0.1"],
                          env=env, capture_output=True, text=True, timeout=60)


def test_client_paired_fastq_end_to_end(live_proxy, tmp_path, fake_ncbi):
    r1, r2 = tmp_path / "r1.fastq", tmp_path / "r2.fastq"
    seq = "ACGTTGCA" * 10
    r1.write_text("".join(f"@pair{i}/1\n{seq}\n+\n{'I' * len(seq)}\n" for i in range(5)))
    r2.write_text("".join(f"@pair{i}/2\n{seq[::-1]}\n+\n{'I' * len(seq)}\n" for i in range(5)))
    out = tmp_path / "out.tsv"
    p = run_client(live_proxy, "--fastq-pair", str(r1), str(r2), "--program", "megablast", "--database", "core_nt",
                   "--max-reads", "2", "--sampling", "first", "--output", str(out), "--user", "7")
    assert p.returncode == 0, p.stderr
    ids = [line.split("\t")[0] for line in out.read_text().splitlines()]
    assert ids == ["pair0/1", "pair0/2", "pair1/1", "pair1/2"]
    assert "RID=" in p.stdout
    # The same Galaxy job run again re-attaches; no new NCBI search.
    p2 = run_client(live_proxy, "--fastq-pair", str(r1), str(r2), "--program", "megablast", "--database", "core_nt",
                    "--max-reads", "2", "--sampling", "first", "--output", str(out), "--user", "7")
    assert p2.returncode == 0 and "attached to existing" in p2.stderr
    assert len(fake_ncbi.puts) == 1


def test_client_requeue_exit_code(live_proxy, tmp_path, fake_ncbi):
    fake_ncbi.polls_until_ready = 10**9  # never finishes
    fa = tmp_path / "q.fa"
    fa.write_text(">c1 contig one\nACGTACGTACGTACGT\n")
    p = run_client(live_proxy, "--fasta", str(fa), "--program", "blastn", "--database", "core_nt",
                   "--output", str(tmp_path / "o"), env_extra={"BLAST_PROXY_MAX_WAIT": "1"})
    assert p.returncode == 75, p.stderr
    assert "re-queues" in p.stderr


def test_client_reports_refusal_and_missing_config(live_proxy, tmp_path):
    fa = tmp_path / "prot.fa"
    fa.write_text(">p1\nMKTAYIAKQRQISFVKSHFSRQ\n")
    p = run_client(live_proxy, "--fasta", str(fa), "--program", "blastn", "--database", "core_nt",
                   "--output", str(tmp_path / "o"))
    assert p.returncode == 2 and "not a nucleotide sequence" in p.stderr
    p = run_client("", "--fasta", str(fa), "--program", "blastn", "--database", "core_nt",
                   "--output", str(tmp_path / "o"))
    assert p.returncode == 1 and "BLAST_PROXY_URL" in p.stderr
