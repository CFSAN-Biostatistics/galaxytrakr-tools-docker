"""Split a batched BLAST JSON2_S document per query, and render per-job output.

A batched search returns one ``report`` per query in ``BlastOutput2``. Queries
are submitted under proxy-assigned labels (``q0``, ``q1`` ...); this module
matches reports back to labels and, at render time, restores each job's own
query names.
"""

from __future__ import annotations

import copy
import json
import re
from typing import Iterable

from .store import QueryResult

TABULAR_STD = ["qseqid", "sseqid", "pident", "length", "mismatch", "gapopen",
               "qstart", "qend", "sstart", "send", "evalue", "bitscore"]
TABULAR_EXT = TABULAR_STD + ["qlen", "slen", "staxid", "ssciname", "stitle"]

GAP_RUN_RE = re.compile(r"-+")


class SplitError(Exception):
    pass


def reports_of(doc: dict) -> list[dict]:
    """The per-query ``report`` objects of a JSON2_S document, in order."""
    entries = doc.get("BlastOutput2")
    if entries is None:
        raise SplitError("no BlastOutput2 in result document")
    if isinstance(entries, dict):
        entries = [entries]
    reports = []
    for e in entries:
        r = e.get("report") if isinstance(e, dict) else None
        if not isinstance(r, dict) or "results" not in r:
            raise SplitError("BlastOutput2 entry without a report")
        reports.append(r)
    return reports


def _report_label(report: dict) -> set[str]:
    search = report.get("results", {}).get("search", {})
    names = set()
    for field in ("query_id", "query_title"):
        v = search.get(field)
        if v:
            token = str(v).split()[0]
            names.add(token.split("|")[-1] if token.startswith("lcl|") else token)
    return names


def match_reports(doc: dict, labels: list[str]) -> dict[str, dict]:
    """Map each submitted label to its report. Match by name; fall back to order only if names are absent."""
    reports = reports_of(doc)
    if len(reports) != len(labels):
        raise SplitError(f"expected {len(labels)} reports, got {len(reports)}")
    wanted = set(labels)
    by_name: dict[str, dict] = {}
    for r in reports:
        hit = _report_label(r) & wanted
        if len(hit) == 1:
            by_name[hit.pop()] = r
    if len(by_name) == len(labels):
        return by_name
    if not by_name:
        # NCBI renamed every query (e.g. Query_1...): order is the only key left.
        return dict(zip(labels, reports))
    raise SplitError("could only match some reports to submitted queries")


def effective_database(report: dict) -> str:
    """The database NCBI actually searched (nt may be silently redirected to core_nt)."""
    target = report.get("search_target") or {}
    return str(target.get("db") or target.get("subjects") or "")


def renamed(report: dict, label: str, title: str) -> dict:
    r = copy.deepcopy(report)
    search = r.setdefault("results", {}).setdefault("search", {})
    search["query_id"] = label
    search["query_title"] = title or label
    return r


# -- rendering --------------------------------------------------------------

def _fmt_evalue(e: float) -> str:
    if e == 0:
        return "0.0"
    return f"{e:.2e}" if e < 1e-3 else f"{e:.3g}"


def _gap_opens(qseq: str, hseq: str) -> int:
    return len(GAP_RUN_RE.findall(qseq or "")) + len(GAP_RUN_RE.findall(hseq or ""))


def _hit_ids(hit: dict) -> tuple[str, str, str, str]:
    desc = (hit.get("description") or [{}])[0]
    sseqid = desc.get("accession") or desc.get("id") or ""
    return sseqid, str(desc.get("taxid", "")), desc.get("sciname", ""), desc.get("title", "")


def tabular_rows(report: dict, label: str, extended: bool) -> Iterable[list[str]]:
    search = report.get("results", {}).get("search", {})
    qlen = search.get("query_len", "")
    for hit in search.get("hits", []):
        sseqid, taxid, sciname, stitle = _hit_ids(hit)
        for h in hit.get("hsps", []):
            align_len = int(h.get("align_len", 0))
            identity = int(h.get("identity", 0))
            gaps = int(h.get("gaps", 0))
            row = [
                label,
                sseqid,
                f"{100.0 * identity / align_len:.3f}" if align_len else "0.000",
                str(align_len),
                str(max(0, align_len - identity - gaps)),
                str(_gap_opens(h.get("qseq", ""), h.get("hseq", ""))),
                str(h.get("query_from", "")),
                str(h.get("query_to", "")),
                str(h.get("hit_from", "")),
                str(h.get("hit_to", "")),
                _fmt_evalue(float(h.get("evalue", 0))),
                f"{float(h.get('bit_score', 0)):.1f}",
            ]
            if extended:
                row += [str(qlen), str(hit.get("len", "")), taxid, sciname, stitle]
            yield row


def render(results: list[QueryResult], fmt: str) -> str:
    if fmt == "json":
        doc = {"BlastOutput2": [{"report": renamed(r.report, r.label, r.title)} for r in results]}
        return json.dumps(doc, indent=1) + "\n"
    if fmt in ("tabular", "tabular_ext"):
        lines = []
        for r in results:
            for row in tabular_rows(r.report, r.label, fmt == "tabular_ext"):
                lines.append("\t".join(c.replace("\t", " ").replace("\n", " ") for c in row))
        return "".join(line + "\n" for line in lines)
    raise ValueError(f"unknown format {fmt!r}")


def provenance(results: list[QueryResult]) -> list[dict]:
    """One line per (RID, database): what was searched, where, and when."""
    seen = {}
    for r in results:
        seen.setdefault((r.rid, r.effective_db), r.retrieved_at)
    return [{"rid": rid, "database": db, "retrieved_at": ts} for (rid, db), ts in sorted(seen.items())]
