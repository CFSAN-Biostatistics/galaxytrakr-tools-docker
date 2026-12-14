"""Blast.cgi client. Every request goes through one process-wide pacer.

The pacer is the only place requests leave the proxy, so "at most one request
every 10 s" holds across Put, status polls and result fetches alike. A 429,
5xx or network error pauses *all* traffic with exponential backoff.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass
from typing import Awaitable, Callable, Optional

import httpx

from .config import Settings

INFO_BLOCK_RE = re.compile(r"QBlastInfoBegin(.*?)QBlastInfoEnd", re.S)
RID_RE = re.compile(r"^\s*RID\s*=\s*(\S+)\s*$", re.M)
RTOE_RE = re.compile(r"^\s*RTOE\s*=\s*(\d+)\s*$", re.M)
STATUS_RE = re.compile(r"^\s*Status\s*=\s*(\w+)\s*$", re.M)
HITS_RE = re.compile(r"^\s*ThereAreHits\s*=\s*yes\s*$", re.M)
ERROR_RE = re.compile(r'class="error[^"]*"[^>]*>(.*?)</', re.S | re.I)
TAG_RE = re.compile(r"<[^>]+>")


class NcbiError(Exception):
    """The server answered, but not with what the protocol promises."""


class NcbiUnavailable(Exception):
    """Transient: throttled, server error, or network failure. Traffic is paused."""


@dataclass(frozen=True)
class SearchStatus:
    status: str  # WAITING | READY | FAILED | UNKNOWN
    has_hits: bool = False


class Pacer:
    """Global minimum spacing between requests, plus a shared backoff pause."""

    def __init__(
        self,
        min_interval: float,
        backoff_initial: float,
        backoff_max: float,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self.min_interval = min_interval
        self.backoff_initial = backoff_initial
        self.backoff_max = backoff_max
        self._clock = clock
        self._sleep = sleep
        self._lock = asyncio.Lock()
        self._last: Optional[float] = None
        self._paused_until = 0.0
        self._backoff = 0.0

    @property
    def paused_for(self) -> float:
        return max(0.0, self._paused_until - self._clock())

    async def __aenter__(self):
        await self._lock.acquire()
        try:
            now = self._clock()
            wait = self._paused_until - now
            if self._last is not None:
                wait = max(wait, self._last + self.min_interval - now)
            if wait > 0:
                await self._sleep(wait)
            self._last = self._clock()
        except BaseException:
            self._lock.release()
            raise
        return self

    async def __aexit__(self, exc_type, exc, tb):
        if isinstance(exc, NcbiUnavailable):
            self._backoff = min(self.backoff_max, max(self.backoff_initial, self._backoff * 2))
            self._paused_until = self._clock() + self._backoff
        elif exc is None:
            self._backoff = 0.0
        # Count the request from when it finished, not when it started: a
        # slow response must not let the next request out early.
        self._last = self._clock()
        self._lock.release()
        return False


class NcbiClient:
    def __init__(self, settings: Settings, pacer: Pacer, transport: Optional[httpx.AsyncBaseTransport] = None):
        self.settings = settings
        self.pacer = pacer
        auth = None
        if settings.ncbi_username:
            auth = httpx.BasicAuth(settings.ncbi_username, settings.ncbi_password)
        self._http = httpx.AsyncClient(
            timeout=settings.http_timeout,
            auth=auth,
            transport=transport,
            headers={"User-Agent": f"{settings.ncbi_tool} (BLAST URL API client)"},
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    def _ident(self) -> dict[str, str]:
        ident = {"tool": self.settings.ncbi_tool}
        if self.settings.ncbi_email:
            ident["email"] = self.settings.ncbi_email
        return ident

    async def _request(self, method: str, data: dict[str, str]) -> httpx.Response:
        async with self.pacer:
            try:
                if method == "POST":
                    resp = await self._http.post(self.settings.ncbi_base_url, data=data)
                else:
                    resp = await self._http.get(self.settings.ncbi_base_url, params=data)
            except httpx.TransportError as e:
                raise NcbiUnavailable(f"network error: {e!r}") from e
            if resp.status_code == 429 or resp.status_code >= 500:
                raise NcbiUnavailable(f"HTTP {resp.status_code}")
            if resp.status_code >= 400:
                raise NcbiError(f"HTTP {resp.status_code}: {_snippet(resp.text)}")
            return resp

    async def put(self, put_params: dict[str, str], fasta: str) -> tuple[str, int]:
        """Submit a search. Returns (RID, RTOE seconds)."""
        resp = await self._request("POST", {**put_params, "QUERY": fasta, **self._ident()})
        return parse_put_response(resp.text)

    async def status(self, rid: str) -> SearchStatus:
        resp = await self._request(
            "GET", {"CMD": "Get", "FORMAT_OBJECT": "SearchInfo", "RID": rid, **self._ident()}
        )
        return parse_status_response(resp.text)

    async def fetch_json(self, rid: str) -> dict:
        resp = await self._request(
            "GET",
            {"CMD": "Get", "FORMAT_OBJECT": "Alignment", "FORMAT_TYPE": "JSON2_S", "RID": rid, **self._ident()},
        )
        try:
            return json.loads(resp.text)
        except json.JSONDecodeError as e:
            raise NcbiError(f"result for {rid} is not JSON: {_snippet(resp.text)}") from e


def _snippet(text: str, n: int = 300) -> str:
    return " ".join(TAG_RE.sub(" ", text).split())[:n]


def parse_put_response(text: str) -> tuple[str, int]:
    """Pull RID and RTOE from the Put page. The page is HTML, not a contract: fail loudly."""
    block = INFO_BLOCK_RE.search(text)
    rid = RID_RE.search(block.group(1)) if block else None
    rtoe = RTOE_RE.search(block.group(1)) if block else None
    if not (rid and rtoe):
        err = ERROR_RE.search(text)
        detail = _snippet(err.group(1)) if err else _snippet(text)
        raise NcbiError(f"no RID/RTOE in submission response: {detail}")
    return rid.group(1), int(rtoe.group(1))


def parse_status_response(text: str) -> SearchStatus:
    if not text.strip():
        return SearchStatus("WAITING")  # NCBI sometimes sends an empty page mid-search
    m = STATUS_RE.search(text)
    if not m:
        raise NcbiError(f"no Status line in SearchInfo response: {_snippet(text)}")
    status = m.group(1).upper()
    if status not in ("WAITING", "READY", "FAILED", "UNKNOWN"):
        raise NcbiError(f"unexpected status {status!r}")
    return SearchStatus(status, bool(HITS_RE.search(text)))
