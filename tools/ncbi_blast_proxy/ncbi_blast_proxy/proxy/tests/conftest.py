"""Shared fixtures: a fake Blast.cgi that speaks just enough of the protocol."""

from __future__ import annotations

import itertools
import json
from dataclasses import replace
from urllib.parse import parse_qs

import httpx
import pytest

from blast_proxy.config import Settings
from blast_proxy.ncbi import NcbiClient, Pacer
from blast_proxy.store import Store

CLOUD_URL = "https://cloud-blast.example/Blast.cgi"  # not the public host: no pacing floors


class FakeNcbi:
    """Records every request; answers Put / SearchInfo / JSON2_S."""

    def __init__(self, polls_until_ready: int = 1):
        self.requests: list[tuple[str, dict]] = []
        self.searches: dict[str, dict] = {}
        self.polls_until_ready = polls_until_ready
        self._rids = itertools.count(1)
        self.next_put_status: list[int] = []  # HTTP codes to return for upcoming Puts
        self.fail_rids: set[str] = set()
        self.rename_queries = False  # also drop query_title, leaving only Query_N

    @property
    def puts(self) -> list[dict]:
        return [p for m, p in self.requests if p.get("CMD") == "Put"]

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            params = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        else:
            params = dict(request.url.params)
        self.requests.append((request.method, params))
        cmd = params.get("CMD")
        if cmd == "Put":
            if self.next_put_status:
                return httpx.Response(self.next_put_status.pop(0), text="busy")
            rid = f"RID{next(self._rids):04d}"
            self.searches[rid] = {"params": params, "queries": _parse_fasta(params["QUERY"]), "polls": 0}
            html = f"<html><!--QBlastInfoBegin\n    RID = {rid}\n    RTOE = 0\nQBlastInfoEnd\n--></html>"
            return httpx.Response(200, text=html)
        rid = params.get("RID")
        search = self.searches.get(rid)
        if params.get("FORMAT_OBJECT") == "SearchInfo":
            if search is None:
                status = "UNKNOWN"
            elif rid in self.fail_rids:
                status = "FAILED"
            else:
                search["polls"] += 1
                status = "READY" if search["polls"] >= self.polls_until_ready else "WAITING"
            body = f"<!--QBlastInfoBegin\n\tStatus={status}\nQBlastInfoEnd\n-->"
            if status == "READY":
                body += "\n<!--QBlastInfoBegin\n\tThereAreHits=yes\nQBlastInfoEnd\n-->"
            return httpx.Response(200, text=body)
        if params.get("FORMAT_TYPE") == "JSON2_S":
            return httpx.Response(200, text=json.dumps(json2_doc(search["queries"], self.rename_queries)))
        return httpx.Response(400, text="unexpected request")


def _parse_fasta(text: str) -> list[tuple[str, str]]:
    out, name, seq = [], None, []
    for line in text.splitlines():
        if line.startswith(">"):
            if name:
                out.append((name, "".join(seq)))
            name, seq = line[1:].split()[0], []
        elif line.strip():
            seq.append(line.strip())
    if name:
        out.append((name, "".join(seq)))
    return out


def json2_doc(queries: list[tuple[str, str]], rename: bool = False) -> dict:
    """One report per query, one hit each, in NCBI's JSON2_S layout (see data/ for a real one)."""
    reports = []
    for i, (label, seq) in enumerate(queries, 1):
        n = len(seq)
        reports.append({"report": {
            "program": "blastn",
            "search_target": {"db": "core_nt"},
            "results": {"search": {
                # Real NCBI: query_id becomes Query_<n>, the defline survives in query_title.
                "query_id": f"Query_{4198086 + i}",
                "query_title": "" if rename else label,
                "query_len": n,
                "hits": [{
                    "num": 1,
                    "description": [{"id": f"gi|1|gb|ACC{i}.1|", "accession": f"ACC{i}.1",
                                     "title": f"Subject {i} complete genome", "taxid": 562,
                                     "sciname": "Escherichia coli"}],
                    "len": 5000,
                    "hsps": [{"num": 1, "bit_score": 100.5, "score": 54, "evalue": 1.5e-20,
                              "identity": n - 2, "gaps": 1, "align_len": n,
                              "query_from": 1, "query_to": n, "hit_from": 1001, "hit_to": 1000 + n - 1,
                              "qseq": seq[:-1] + "-", "hseq": seq, "midline": ""}],
                }],
            }},
        }})
    return {"BlastOutput2": reports}


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        ncbi_base_url=CLOUD_URL,
        ncbi_email="ops@example.org",
        min_request_interval=0,
        min_poll_interval=0,
        backoff_initial=0.01,
        backoff_max=0.02,
        db_path=str(tmp_path / "proxy.sqlite3"),
        tick_interval=0.05,
        batch_wait_peak=0,
        batch_wait_offpeak=0,
    ).validated()


@pytest.fixture
def fake_ncbi() -> FakeNcbi:
    return FakeNcbi()


@pytest.fixture
def store(settings):
    s = Store(settings.db_path)
    yield s
    s.close()


@pytest.fixture
def ncbi_client(settings, fake_ncbi):
    pacer = Pacer(settings.min_request_interval, settings.backoff_initial, settings.backoff_max)
    return NcbiClient(settings, pacer, transport=httpx.MockTransport(fake_ncbi.handler))


def with_settings(settings: Settings, **changes) -> Settings:
    return replace(settings, **changes)
