#!/usr/bin/env python3
"""Galaxy-side client for the GalaxyTrakr NCBI BLAST proxy.

Standard library only, so Galaxy can run it with or without a container.
It reads queries from FASTA / FASTQ (plain, gzip or bzip2, sniffed by content)
or pasted text, submits them to the proxy as one job, waits, and writes the
job's alignments.

Configuration comes from the job environment, never the command line:
  BLAST_PROXY_URL         base URL of the proxy, e.g. http://blast-proxy:8080
  BLAST_PROXY_TOKEN       bearer token (or BLAST_PROXY_TOKEN_FILE: path to it)
  BLAST_PROXY_MAX_WAIT    seconds to wait before exiting 75 so that Galaxy
                          re-queues the job (requires a resubmit rule in the
                          job configuration). Unset or 0: wait until done.

The proxy job is keyed by a hash of (user, parameters, queries). Running the
same job again (a Galaxy resubmission, or a user's rerun) re-attaches to the
existing proxy job instead of spending another NCBI search.

Exit codes: 0 done; 1 bad input or configuration; 2 proxy refused the job;
3 search failed at NCBI; 4 gave up waiting; 75 still queued (re-queue me).
"""

from __future__ import annotations

import argparse
import bz2
import gzip
import hashlib
import io
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.request

EXIT_INPUT, EXIT_REFUSED, EXIT_FAILED, EXIT_GAVE_UP, EXIT_TEMPFAIL = 1, 2, 3, 4, 75
DEFAULT_WAIT_CAP = 7 * 86400  # without a resubmit rule, never hold a job longer than a week
ID_SAFE_RE = re.compile(r"[^\w.:|/+-]")


class InputError(Exception):
    pass


def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S ") + msg, file=sys.stderr, flush=True)


# -- reading sequences ------------------------------------------------------

def open_text(path: str):
    """Open plain, gzip or bzip2 text by magic bytes (Galaxy datasets are all *.dat)."""
    with open(path, "rb") as fh:
        magic = fh.read(3)
    if magic[:2] == b"\x1f\x8b":
        return io.TextIOWrapper(gzip.open(path, "rb"), encoding="ascii", errors="replace")
    if magic == b"BZh":
        return io.TextIOWrapper(bz2.open(path, "rb"), encoding="ascii", errors="replace")
    return open(path, encoding="ascii", errors="replace")


def read_fasta(handle):
    """Yield (id, title, sequence)."""
    header, chunks = None, []
    for line in handle:
        line = line.strip()
        if not line or line.startswith(";"):
            continue
        if line.startswith(">"):
            if header is not None:
                yield _fasta_record(header, chunks)
            header, chunks = line[1:].strip(), []
        elif header is None:
            raise InputError("FASTA data must start with a '>' header line")
        else:
            chunks.append(line)
    if header is not None:
        yield _fasta_record(header, chunks)


def _fasta_record(header: str, chunks: list[str]):
    ident = header.split()[0] if header.split() else "unnamed"
    return ident, header, "".join("".join(chunks).split())


def read_fastq(handle):
    """Yield (id, sequence) from four-line FASTQ records."""
    while True:
        head = handle.readline()
        if not head:
            return
        if not head.strip():
            continue
        seq, plus, qual = handle.readline(), handle.readline(), handle.readline()
        if not head.startswith("@") or not plus.startswith("+") or not qual:
            raise InputError("malformed FASTQ record (expected 4-line records starting with '@')")
        yield head[1:].split()[0] if head[1:].split() else "read", seq.strip()


def sample(records, n: int, how: str, seed: int):
    """First n, or a uniform random n (reservoir sampling, one pass, kept in input order)."""
    if how == "first":
        out = []
        for rec in records:
            out.append(rec)
            if len(out) >= n:
                break
        return out
    rng = random.Random(seed)
    reservoir: list[tuple[int, object]] = []
    for i, rec in enumerate(records):
        if i < n:
            reservoir.append((i, rec))
        else:
            j = rng.randint(0, i)
            if j < n:
                reservoir[j] = (i, rec)
    return [rec for _, rec in sorted(reservoir, key=lambda t: t[0])]


def usable(seq: str, min_length: int, max_n_fraction: float) -> bool:
    return len(seq) >= min_length and seq.upper().count("N") <= max_n_fraction * len(seq)


def reads_single(path, args):
    with open_text(path) as fh:
        good = (r for r in read_fastq(fh) if usable(r[1], args.min_length, args.max_n_fraction))
        picked = sample(good, args.max_reads, args.sampling, args.seed)
    return [(rid, rid, seq) for rid, seq in picked]


def reads_paired(path1, path2, args):
    with open_text(path1) as f1, open_text(path2) as f2:
        def pairs():
            it2 = read_fastq(f2)
            for r1 in read_fastq(f1):
                r2 = next(it2, None)
                if r2 is None:
                    raise InputError("reverse reads file has fewer records than forward")
                if usable(r1[1], args.min_length, args.max_n_fraction) and usable(
                    r2[1], args.min_length, args.max_n_fraction
                ):
                    yield r1, r2
            if next(it2, None) is not None:
                raise InputError("reverse reads file has more records than forward")

        picked = sample(pairs(), args.max_reads, args.sampling, args.seed)
    out = []
    for (id1, s1), (_, s2) in picked:
        base = re.sub(r"/[12]$", "", id1)
        out += [(f"{base}/1", f"{base}/1", s1), (f"{base}/2", f"{base}/2", s2)]
    return out


def pasted(path):
    with open(path, encoding="utf-8", errors="replace") as fh:
        text = fh.read().strip()
    if not text:
        raise InputError("no sequence was pasted")
    if text.startswith(">"):
        return list(read_fasta(io.StringIO(text)))
    return [("pasted_sequence", "pasted_sequence", "".join(text.split()))]


def collect_queries(args) -> list[dict]:
    if args.fasta:
        with open_text(args.fasta) as fh:
            recs = list(read_fasta(fh))
    elif args.fastq:
        recs = reads_single(args.fastq, args)
    elif args.fastq_pair:
        recs = reads_paired(args.fastq_pair[0], args.fastq_pair[1], args)
    else:
        recs = pasted(args.sequence_file)
    if not recs:
        raise InputError("no usable query sequences (check the read length / N filters)")
    seen: dict[str, int] = {}
    queries = []
    for ident, title, seq in recs:
        if not seq:
            raise InputError(f"sequence '{ident}' is empty")
        ident = ID_SAFE_RE.sub("_", ident)[:180] or "query"
        if ident in seen:  # query names must be unique within a job
            seen[ident] += 1
            ident = f"{ident}.{seen[ident]}"
        else:
            seen[ident] = 0
        queries.append({"id": ident, "title": title[:1000], "sequence": seq})
    return queries


def search_params(args) -> dict:
    p = {
        "program": args.program,
        "database": args.database,
        "expect": args.expect,
        "hitlist_size": args.hitlist_size,
        "low_complexity_filter": args.filter == "yes",
    }
    for name in ("word_size", "reward", "penalty", "gapcosts", "matrix", "comp_based_stats", "entrez_query"):
        value = getattr(args, name)
        if value not in (None, ""):
            p[name] = value
    return p


# -- talking to the proxy ---------------------------------------------------

class Proxy:
    def __init__(self, url: str, token: str):
        self.url = url.rstrip("/")
        self.token = token

    def call(self, method: str, path: str, body=None, accept="application/json"):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + path, data=data, method=method)
        req.add_header("Accept", accept)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if self.token:
            req.add_header("Authorization", f"Bearer {self.token}")
        with urllib.request.urlopen(req, timeout=120) as resp:
            return resp.status, dict(resp.headers), resp.read()


def http_detail(e: urllib.error.HTTPError) -> str:
    try:
        detail = json.loads(e.read()).get("detail")
    except Exception:
        return f"HTTP {e.code}"
    if isinstance(detail, list):  # pydantic validation errors
        return "; ".join(f"{'.'.join(map(str, d.get('loc', [])[1:]))}: {d.get('msg')}" for d in detail)
    return str(detail)


def describe_queue(st: dict) -> str:
    c = st.get("counts", {})
    msg = f"{st['state']}: {c.get('done', 0)}/{st['queries']} queries done, {c.get('submitted', 0)} at NCBI"
    q = st.get("queue")
    if q:
        b = q["budget"]
        msg += f"; NCBI budget {b['daily_used']}/{b['daily_cap']} searches in 24 h"
        if q.get("peak"):
            msg += f" ({b['peak_used']}/{b['peak_cap']} peak-hours)"
            msg += "; off-peak from " + time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(q["next_offpeak_start"]))
        if q.get("ncbi_paused_for"):
            msg += f"; NCBI backoff {q['ncbi_paused_for']:.0f}s"
    if st.get("rids"):
        msg += "; RID " + ",".join(st["rids"])
    return msg


def run(args) -> int:
    url = os.environ.get("BLAST_PROXY_URL", "").strip()
    if not url:
        log("BLAST_PROXY_URL is not set: ask your Galaxy administrator to configure the BLAST proxy for this tool.")
        return EXIT_INPUT
    token = os.environ.get("BLAST_PROXY_TOKEN", "")
    token_file = os.environ.get("BLAST_PROXY_TOKEN_FILE")
    if not token and token_file:
        with open(token_file, encoding="utf-8") as fh:
            token = fh.read().strip()
    max_wait = float(os.environ.get("BLAST_PROXY_MAX_WAIT") or 0)
    requeue = max_wait > 0
    deadline = time.time() + (max_wait if requeue else DEFAULT_WAIT_CAP)

    try:
        queries = collect_queries(args)
    except (InputError, OSError, EOFError) as e:
        log(f"input error: {e}")
        return EXIT_INPUT
    total = sum(len(q["sequence"]) for q in queries)
    log(f"{len(queries)} quer{'y' if len(queries) == 1 else 'ies'}, {total} bp, {args.program} vs {args.database}")

    body = {"user": args.user or "anonymous", "params": search_params(args), "queries": queries}
    body["idempotency_key"] = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
    proxy = Proxy(url, token)

    job_id, last_msg, delay = None, None, 5.0
    while True:
        try:
            if job_id is None:
                status, _, raw = proxy.call("POST", "/v1/jobs", body)
                st = json.loads(raw)
                job_id = st["job_id"]
                log(("attached to existing" if status == 200 else "created") + f" proxy job {job_id}")
            else:
                _, _, raw = proxy.call("GET", f"/v1/jobs/{job_id}")
                st = json.loads(raw)
            delay = args.poll_interval
        except urllib.error.HTTPError as e:
            if e.code == 404 and job_id:
                log("proxy no longer knows this job; submitting it again")
                job_id = None
                continue
            if e.code in (400, 401, 403, 409, 413, 422):
                log(f"proxy refused the job: {http_detail(e)}")
                return EXIT_REFUSED
            log(f"proxy error {e.code}; retrying")
            st, delay = None, min(300.0, delay * 2)
        except (urllib.error.URLError, OSError, ValueError) as e:
            log(f"cannot reach proxy at {url}: {e}; retrying")
            st, delay = None, min(300.0, delay * 2)

        if st:
            msg = describe_queue(st)
            if msg != last_msg:
                log(msg)
                last_msg = msg
            if st["state"] == "done":
                return fetch_result(proxy, job_id, args)
            if st["state"] == "failed":
                log("BLAST search failed: " + "; ".join(st.get("errors") or ["no detail"]))
                return EXIT_FAILED

        if time.time() + delay > deadline:
            if requeue:
                log(f"still waiting after {max_wait:.0f}s; exiting so Galaxy re-queues this job (it will re-attach)")
                return EXIT_TEMPFAIL
            log("gave up after waiting a week")
            return EXIT_GAVE_UP
        time.sleep(delay)


def fetch_result(proxy: Proxy, job_id: str, args) -> int:
    accept = "application/json" if args.output_format == "json" else "text/tab-separated-values"
    _, headers, raw = proxy.call("GET", f"/v1/jobs/{job_id}/result?format={args.output_format}", accept=accept)
    with open(args.output, "wb") as fh:
        fh.write(raw)
    prov = next((v for k, v in headers.items() if k.lower() == "x-blast-provenance"), "")
    for item in filter(None, (p.strip() for p in prov.split(";"))):
        print(item)  # stdout: shown in Galaxy's job information
    log(f"wrote {len(raw)} bytes")
    return 0


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--fasta")
    src.add_argument("--fastq")
    src.add_argument("--fastq-pair", nargs=2, metavar=("R1", "R2"))
    src.add_argument("--sequence-file", help="pasted sequence text (raw or FASTA)")
    ap.add_argument("--program", required=True, choices=["blastn", "megablast", "blastx", "tblastx"])
    ap.add_argument("--database", required=True)
    ap.add_argument("--expect", type=float, default=0.05)
    ap.add_argument("--hitlist-size", type=int, default=50)
    ap.add_argument("--word-size", type=int)
    ap.add_argument("--filter", choices=["yes", "no"], default="yes")
    ap.add_argument("--reward", type=int)
    ap.add_argument("--penalty", type=int)
    ap.add_argument("--gapcosts")
    ap.add_argument("--matrix")
    ap.add_argument("--comp-based-stats", type=int)
    ap.add_argument("--entrez-query")
    ap.add_argument("--max-reads", type=int, default=20, help="reads (or read pairs) sampled from FASTQ")
    ap.add_argument("--sampling", choices=["first", "random"], default="random")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--min-length", type=int, default=50)
    ap.add_argument("--max-n-fraction", type=float, default=0.05)
    ap.add_argument("--user", default="")
    ap.add_argument("--output-format", choices=["tabular", "tabular_ext", "json"], default="tabular")
    ap.add_argument("--output", required=True)
    ap.add_argument("--poll-interval", type=float, default=30.0)
    args = ap.parse_args(argv)
    if args.max_reads < 1:
        ap.error("--max-reads must be at least 1")
    return args


if __name__ == "__main__":
    sys.exit(run(parse_args()))
