"""Search parameters: validation, canonical form, batch key, and Blast.cgi mapping.

Every parameter is sent explicitly (never left to NCBI's per-program default),
so a result is reproducible from what the proxy recorded. Allowed values come
from NCBI's Common URL API tables (handoff doc, Appendix A).
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

Program = Literal["blastn", "megablast", "blastx", "tblastx"]

NUCLEOTIDE_DB_PROGRAMS = {"blastn", "megablast", "tblastx"}
PROTEIN_DB_PROGRAMS = {"blastx"}

WORD_SIZES = {
    "blastn": {7, 11, 15},
    "megablast": {16, 20, 24, 28, 32, 48, 64},
    "blastx": {2, 3, 5, 6},
    "tblastx": {2, 3},
}
DEFAULT_WORD_SIZE = {"blastn": 11, "megablast": 28, "blastx": 5, "tblastx": 3}

REWARD_PENALTY = {(1, -2), (1, -3), (2, -3), (1, -4), (4, -5), (1, -1)}
DEFAULT_REWARD_PENALTY = {"blastn": (2, -3), "megablast": (1, -2)}

NUCL_GAPCOSTS = {"4 4", "2 4", "0 4", "3 3", "6 2", "5 2", "4 2", "2 2"}
PROT_GAPCOSTS = {"11 2", "10 2", "9 2", "8 2", "7 2", "6 2", "13 1", "12 1", "11 1", "10 1", "9 1"}
# NCBI's URL API lists 5 2 as the blastn default; megablast in BLAST+ uses
# linear costs, which the URL API cannot express, so 5 2 is used for both.
# The URL API page lists 11 2 as the protein default; BLAST+ uses 11 1 with
# BLOSUM62. Either way the proxy sends the value explicitly.
DEFAULT_GAPCOSTS = {"blastn": "5 2", "megablast": "5 2", "blastx": "11 1"}

MATRICES = {"BLOSUM45", "BLOSUM50", "BLOSUM62", "BLOSUM80", "BLOSUM90", "PAM250", "PAM30", "PAM70"}

DATABASE_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_./-]{0,99}$")
# ENTREZ_QUERY is not in NCBI's parameter tables but is honoured (Biopython
# sends it). Restrict to the characters Entrez query syntax needs.
ENTREZ_RE = re.compile(r"^[A-Za-z0-9 _.,:()\[\]\"'*-]{1,300}$")


class SearchParams(BaseModel):
    """What determines a search's result, apart from the query sequence."""

    program: Program
    database: str
    expect: float = Field(0.05, gt=0, le=1000)
    hitlist_size: int = Field(50, ge=1, le=500)
    word_size: Optional[int] = None
    low_complexity_filter: bool = True
    reward: Optional[int] = None
    penalty: Optional[int] = None
    gapcosts: Optional[str] = None
    matrix: Optional[str] = None
    comp_based_stats: Optional[int] = Field(None, ge=0, le=3)
    entrez_query: Optional[str] = None

    @field_validator("database")
    @classmethod
    def _db(cls, v: str) -> str:
        if not DATABASE_RE.match(v):
            raise ValueError("database name contains unsupported characters")
        return v

    @field_validator("entrez_query")
    @classmethod
    def _entrez(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        v = " ".join(v.split())
        if not v:
            return None
        if not ENTREZ_RE.match(v):
            raise ValueError("entrez_query contains unsupported characters")
        return v

    @model_validator(mode="after")
    def _fill_and_check(self) -> "SearchParams":
        p = self.program
        if self.word_size is None:
            self.word_size = DEFAULT_WORD_SIZE[p]
        if self.word_size not in WORD_SIZES[p]:
            raise ValueError(f"word_size {self.word_size} not allowed for {p}: {sorted(WORD_SIZES[p])}")

        if p in ("blastn", "megablast"):
            if self.reward is None and self.penalty is None:
                self.reward, self.penalty = DEFAULT_REWARD_PENALTY[p]
            if (self.reward, self.penalty) not in REWARD_PENALTY:
                raise ValueError(f"reward/penalty {self.reward},{self.penalty} not allowed")
            self.gapcosts = self.gapcosts or DEFAULT_GAPCOSTS[p]
            if self.gapcosts not in NUCL_GAPCOSTS:
                raise ValueError(f"gapcosts '{self.gapcosts}' not allowed for {p}")
            if self.matrix or self.comp_based_stats is not None:
                raise ValueError("matrix/comp_based_stats apply to translated searches only")
        else:
            if self.reward is not None or self.penalty is not None:
                raise ValueError("reward/penalty apply to blastn/megablast only")
            self.matrix = (self.matrix or "BLOSUM62").upper()
            if self.matrix not in MATRICES:
                raise ValueError(f"matrix '{self.matrix}' not allowed")
            if p == "blastx":
                self.gapcosts = self.gapcosts or DEFAULT_GAPCOSTS[p]
                if self.gapcosts not in PROT_GAPCOSTS:
                    raise ValueError(f"gapcosts '{self.gapcosts}' not allowed for blastx")
                if self.comp_based_stats is None:
                    self.comp_based_stats = 2
            else:  # tblastx: ungapped, no composition statistics
                if self.gapcosts is not None or self.comp_based_stats is not None:
                    raise ValueError("tblastx takes no gapcosts or comp_based_stats")
        return self

    def canonical(self) -> dict:
        d = self.model_dump()
        d["expect"] = float(f"{self.expect:.6g}")  # 0.05 and 5e-2 batch together
        return d

    def batch_key(self) -> str:
        """Queries with the same batch key can share one Blast.cgi submission."""
        blob = json.dumps(self.canonical(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(blob.encode()).hexdigest()[:32]

    def to_put_params(self) -> dict[str, str]:
        """Blast.cgi CMD=Put form fields, minus QUERY/email/tool."""
        p = self.program
        out = {
            "CMD": "Put",
            "PROGRAM": "blastn" if p == "megablast" else p,
            "DATABASE": self.database,
            "EXPECT": f"{self.expect:.6g}",
            "HITLIST_SIZE": str(self.hitlist_size),
            "WORD_SIZE": str(self.word_size),
        }
        if p == "megablast":
            out["MEGABLAST"] = "on"
        if p in ("blastn", "megablast"):
            # 'mL' masks low-complexity regions for seeding only (NCBI blastn default)
            out["FILTER"] = "mL" if self.low_complexity_filter else "F"
            out["NUCL_REWARD"] = str(self.reward)
            out["NUCL_PENALTY"] = str(self.penalty)
            out["GAPCOSTS"] = self.gapcosts
        else:
            out["FILTER"] = "L" if self.low_complexity_filter else "F"
            out["MATRIX"] = self.matrix
            if self.gapcosts:
                out["GAPCOSTS"] = self.gapcosts
            if self.comp_based_stats is not None:
                out["COMPOSITION_BASED_STATISTICS"] = str(self.comp_based_stats)
        if self.entrez_query:
            out["ENTREZ_QUERY"] = self.entrez_query
        return out


def query_cache_key(batch_key: str, sequence: str) -> str:
    """Identity of one (search parameters, sequence) pair: the unit of caching and dedup."""
    return hashlib.sha256(f"{batch_key}\n{sequence}".encode()).hexdigest()
