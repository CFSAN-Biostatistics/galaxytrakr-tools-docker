"""Input handling of the Galaxy-side client (stdlib only, loaded from the tool directory)."""

from __future__ import annotations

import bz2
import gzip
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

spec = importlib.util.spec_from_file_location(
    "blast_proxy_client", Path(__file__).resolve().parents[2] / "blast_proxy_client.py"
)
client = importlib.util.module_from_spec(spec)
spec.loader.exec_module(client)

FASTQ = "".join(f"@r{i} desc\n{'ACGT' * 20}\n+\n{'I' * 80}\n" for i in range(50))


def args(**kw):
    base = dict(fasta=None, fastq=None, fastq_pair=None, sequence_file=None, max_reads=5,
                sampling="random", seed=1, min_length=50, max_n_fraction=0.05)
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.mark.parametrize("opener", [open, gzip.open, bz2.open])
def test_compression_is_sniffed_not_guessed_from_name(tmp_path, opener):
    path = tmp_path / "reads.dat"  # Galaxy datasets carry no meaningful extension
    with opener(path, "wt") as fh:
        fh.write(FASTQ)
    qs = client.collect_queries(args(fastq=str(path)))
    assert len(qs) == 5 and all(len(q["sequence"]) == 80 for q in qs)


def test_random_sampling_is_reproducible_and_ordered(tmp_path):
    path = tmp_path / "r.fq"
    path.write_text(FASTQ)
    a = [q["id"] for q in client.collect_queries(args(fastq=str(path)))]
    b = [q["id"] for q in client.collect_queries(args(fastq=str(path)))]
    assert a == b and a == sorted(a, key=lambda x: int(x[1:]))
    assert a != ["r0", "r1", "r2", "r3", "r4"]


def test_filters_drop_short_and_n_rich_reads(tmp_path):
    path = tmp_path / "r.fq"
    path.write_text("@short\nACGT\n+\nIIII\n@ns\n" + "N" * 60 + "\n+\n" + "I" * 60 + "\n@ok\n" + "A" * 60 + "\n+\n" + "I" * 60 + "\n")
    assert [q["id"] for q in client.collect_queries(args(fastq=str(path)))] == ["ok"]


def test_pasted_raw_and_fasta(tmp_path):
    raw = tmp_path / "raw.txt"
    raw.write_text("acgt acgt\nACGT\n")
    assert client.collect_queries(args(sequence_file=str(raw))) == [
        {"id": "pasted_sequence", "title": "pasted_sequence", "sequence": "acgtacgtACGT"}]
    fa = tmp_path / "fa.txt"
    fa.write_text(">x one\nAC\nGT\n>x two\nTTTT\n")
    qs = client.collect_queries(args(sequence_file=str(fa)))
    assert [q["id"] for q in qs] == ["x", "x.1"] and qs[0]["sequence"] == "ACGT"


def test_unequal_pairs_rejected(tmp_path):
    r1, r2 = tmp_path / "1.fq", tmp_path / "2.fq"
    r1.write_text(FASTQ)
    r2.write_text(FASTQ[: FASTQ.index("@r3")])
    with pytest.raises(client.InputError):
        client.collect_queries(args(fastq_pair=[str(r1), str(r2)], max_reads=100))
