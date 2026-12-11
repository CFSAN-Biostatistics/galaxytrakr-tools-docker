from __future__ import annotations

import asyncio
import json
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from blast_proxy.batching import fair_order, is_ready, plan_batches
from blast_proxy.config import Settings
from blast_proxy.ncbi import NcbiError, NcbiUnavailable, Pacer, parse_put_response, parse_status_response
from blast_proxy.results import SplitError, effective_database, match_reports, render, tabular_rows
from blast_proxy.schedule import is_peak, next_offpeak_start
from blast_proxy.searchparams import SearchParams
from blast_proxy.store import PendingQuery, QueryResult

from conftest import json2_doc

ET = ZoneInfo("America/New_York")


def ts(*args) -> float:
    return datetime(*args, tzinfo=ET).timestamp()


# -- config -----------------------------------------------------------------

def test_public_server_floors_cannot_be_lowered():
    s = Settings(ncbi_email="a@b.org", min_request_interval=1, min_poll_interval=5, daily_search_cap=500).validated()
    assert s.min_request_interval == 10 and s.min_poll_interval == 60 and s.daily_search_cap == 100


def test_public_server_requires_email():
    with pytest.raises(ValueError, match="EMAIL"):
        Settings().validated()


def test_cloud_backend_has_no_floors():
    s = Settings(ncbi_base_url="https://my-cloud-blast/Blast.cgi", min_request_interval=0).validated()
    assert s.min_request_interval == 0


def test_from_env_reads_types_and_secret_files(tmp_path):
    tok = tmp_path / "tok"
    tok.write_text("s3cret\n")
    s = Settings.from_env({
        "BLAST_PROXY_NCBI_EMAIL": "a@b.org", "BLAST_PROXY_MAX_BATCH_BASES": "2000",
        "BLAST_PROXY_BATCH_FILL_RATIO": "0.5", "BLAST_PROXY_API_TOKEN_FILE": str(tok),
    })
    assert s.max_batch_bases == 2000 and s.batch_fill_ratio == 0.5 and s.api_token == "s3cret"


# -- search parameters --------------------------------------------------------

def test_defaults_are_explicit_and_megablast_maps_to_blastn():
    p = SearchParams(program="megablast", database="core_nt")
    put = p.to_put_params()
    assert put["PROGRAM"] == "blastn" and put["MEGABLAST"] == "on"
    assert put["WORD_SIZE"] == "28" and (put["NUCL_REWARD"], put["NUCL_PENALTY"]) == ("1", "-2")
    assert put["FILTER"] == "mL" and put["GAPCOSTS"] == "5 2"


def test_invalid_word_size_rejected():
    with pytest.raises(ValidationError):
        SearchParams(program="blastn", database="core_nt", word_size=28)


def test_translated_params():
    put = SearchParams(program="blastx", database="nr", low_complexity_filter=False).to_put_params()
    assert put["MATRIX"] == "BLOSUM62" and put["FILTER"] == "F" and put["COMPOSITION_BASED_STATISTICS"] == "2"
    with pytest.raises(ValidationError):
        SearchParams(program="tblastx", database="core_nt", gapcosts="11 1")


def test_batch_key_ignores_float_spelling_but_not_parameters():
    a = SearchParams(program="blastn", database="core_nt", expect=0.05)
    b = SearchParams(program="blastn", database="core_nt", expect=5e-2)
    c = SearchParams(program="blastn", database="core_nt", expect=0.05, entrez_query="txid590[ORGN]")
    assert a.batch_key() == b.batch_key() != c.batch_key()


def test_entrez_query_is_restricted():
    with pytest.raises(ValidationError):
        SearchParams(program="blastn", database="core_nt", entrez_query="x; rm -rf /")


# -- batching -----------------------------------------------------------------

def pq(key, length, user="u1", t=0.0, bk="k", solo=False):
    return PendingQuery(key, bk, length, user, t, solo)


def test_fair_order_round_robins_users():
    qs = [pq("a1", 1, "a", 0), pq("a2", 1, "a", 1), pq("a3", 1, "a", 2), pq("b1", 1, "b", 5)]
    assert [q.query_key for q in fair_order(qs)] == ["a1", "b1", "a2", "a3"]


def test_packing_respects_base_limit_and_long_queries_go_alone():
    qs = [pq(f"s{i}", 150, t=i) for i in range(10)] + [pq("long", 800, t=0.5)]
    batches = plan_batches(qs, max_batch_bases=1000, short_query_max=300, max_batch_queries=50)
    assert all(b.bases <= 1000 for b in batches)
    solo = [b for b in batches if b.solo]
    assert len(solo) == 1 and solo[0].members[0].query_key == "long"
    assert sum(len(b.members) for b in batches) == 11
    assert len([b for b in batches if not b.solo]) == 2  # 6 x 150 + 4 x 150


def test_different_parameters_never_share_a_batch():
    qs = [pq("a", 100, bk="k1"), pq("b", 100, bk="k2")]
    batches = plan_batches(qs, max_batch_bases=1000, short_query_max=300, max_batch_queries=50)
    assert len(batches) == 2


def test_readiness():
    kw = dict(max_batch_bases=1000, max_batch_queries=50, fill_ratio=0.8, max_wait=600)
    [b] = plan_batches([pq("a", 100, t=1000)], max_batch_bases=1000, short_query_max=300, max_batch_queries=50)
    assert not is_ready(b, 1100, **kw)
    assert is_ready(b, 1600, **kw)
    [full] = plan_batches([pq(f"x{i}", 270, t=1000) for i in range(3)],
                          max_batch_bases=1000, short_query_max=300, max_batch_queries=50)
    assert is_ready(full, 1000, **kw)


# -- schedule -----------------------------------------------------------------

def test_peak_window():
    assert is_peak(ts(2026, 12, 9, 10, 0), "America/New_York", 5, 21)  # Wednesday 10:00
    assert not is_peak(ts(2026, 12, 9, 21, 30), "America/New_York", 5, 21)
    assert not is_peak(ts(2026, 12, 9, 4, 59), "America/New_York", 5, 21)
    assert not is_peak(ts(2026, 12, 12, 12, 0), "America/New_York", 5, 21)  # Saturday


def test_next_offpeak_start():
    now = ts(2026, 12, 9, 10, 0)
    assert next_offpeak_start(now, "America/New_York", 5, 21) == ts(2026, 12, 9, 21, 0)
    off = ts(2026, 12, 12, 12, 0)
    assert next_offpeak_start(off, "America/New_York", 5, 21) == off


# -- NCBI response parsing ----------------------------------------------------

def test_parse_put():
    html = "<p>x</p><!--QBlastInfoBegin\n    RID = 7T0ABC123016\n    RTOE = 27\nQBlastInfoEnd\n-->"
    assert parse_put_response(html) == ("7T0ABC123016", 27)


def test_parse_put_error_is_loud():
    with pytest.raises(NcbiError, match="Database not found"):
        parse_put_response('<div class="error msInf">Database not found</div>')


def test_parse_status():
    assert parse_status_response("\n\n").status == "WAITING"
    st = parse_status_response("QBlastInfoBegin\n\tStatus=READY\nQBlastInfoEnd\nQBlastInfoBegin\n\tThereAreHits=yes\n")
    assert st.status == "READY" and st.has_hits
    assert not parse_status_response("Status=READY\n").has_hits
    assert parse_status_response("Status=UNKNOWN\n").status == "UNKNOWN"
    with pytest.raises(NcbiError):
        parse_status_response("<html>maintenance</html>")


def test_pacer_spaces_requests_and_backs_off():
    t = [0.0]
    slept = []

    async def sleep(d):
        slept.append(d)
        t[0] += d

    async def go():
        p = Pacer(10, 100, 400, clock=lambda: t[0], sleep=sleep)
        async with p:
            pass
        async with p:  # must wait the full interval
            pass
        with pytest.raises(NcbiUnavailable):
            async with p:
                raise NcbiUnavailable("429")
        assert p.paused_for == 100
        async with p:
            pass
        return p

    asyncio.run(go())
    assert slept == [10, 10, 100]


# -- results ------------------------------------------------------------------

def test_match_by_name_and_by_order():
    q = [("Q000", "ACGTACGTAA"), ("Q001", "TTTTGGGGCC")]
    doc = json2_doc(q)
    doc["BlastOutput2"].reverse()  # name matching must not depend on order
    m = match_reports(doc, ["Q000", "Q001"])
    assert m["Q000"]["results"]["search"]["query_len"] == 10
    assert m["Q001"]["results"]["search"]["query_title"] == "Q001"
    renamed = match_reports(json2_doc(q, rename=True), ["Q000", "Q001"])
    assert renamed["Q001"]["results"]["search"]["query_id"] == "Query_4198088"
    with pytest.raises(SplitError):
        match_reports(json2_doc(q[:1]), ["Q000", "Q001"])


def test_real_ncbi_response_splits_by_title():
    """Recorded from blast.ncbi.nlm.nih.gov: one megablast Put of three phiX174 fragments."""
    doc = json.loads((Path(__file__).parent / "data" / "ncbi_json2s_megablast_3queries.json").read_text())
    m = match_reports(doc, ["Q002", "Q000", "Q001"])
    assert [m[k]["results"]["search"]["query_len"] for k in ("Q000", "Q001", "Q002")] == [150, 200, 300]
    assert all(effective_database(r) == "core_nt" for r in m.values())
    minus = [row for row in tabular_rows(m["Q001"], "Q001", False) if int(row[8]) > int(row[9])]
    assert minus, "minus-strand hits keep sstart > send, as in BLAST+ tabular output"


def test_tabular_columns():
    doc = json2_doc([("Q000", "ACGTACGTAA")])
    report = doc["BlastOutput2"][0]["report"]
    [row] = list(tabular_rows(report, "myread/1", extended=True))
    assert row[:6] == ["myread/1", "ACC1.1", "80.000", "10", "1", "1"]
    assert row[10] == "1.50e-20" and row[11] == "100.5"
    assert row[12:] == ["10", "5000", "562", "Escherichia coli", "Subject 1 complete genome"]


def test_json_output_restores_names():
    report = json2_doc([("Q007", "ACGT")])["BlastOutput2"][0]["report"]
    out = render([QueryResult("contig_1", "contig_1 len=4", report, "R1", "core_nt", 0.0)], "json")
    assert '"query_id": "contig_1"' in out and '"query_title": "contig_1 len=4"' in out
