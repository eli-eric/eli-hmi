"""A zone's real archiver.

Every zone archives its PVs with the Cassandra PV Archiver, which answers the
JSON archive-access protocol 1.0 on port 9812 (`/archive-access/api/1.0`).
Its successor, the Data Archiver, keeps that protocol frozen byte for byte
because CS-Studio's Data Browser depends on it, so a client of 1.0 survives
the migration. It needs no credentials.

Timestamps travel as JSON integers in nanoseconds. Above 2**53 a browser's
`JSON.parse` silently changes them, which is the protocol's known defect;
Python's integers are exact, so it is read here, on the server, and handed on
in seconds.
"""

from __future__ import annotations

import time
from typing import Any
from urllib.parse import quote

import httpx

from core.archiver.samples import (
    ArchivedSample,
    ArchiverHealth,
    ArchiverUnavailable,
    NotArchived,
)

#: Nanoseconds in a second: the protocol's time unit, and ours.
NS = 1_000_000_000


def archive_access_url(raw: str) -> str:
    """An archiver's address as `CpvaArchiver` wants it.

    Accepts it as CS-Studio's Data Browser shows it under Archive Info,
    `json:http://host:9812/archive-access/api/1.0`, since that is where an
    engineer will copy it from. Raises `ValueError` for anything that is not
    an http(s) address.
    """
    url = raw.strip().removeprefix("json:").rstrip("/")
    if not url.startswith(("http://", "https://")):
        raise ValueError(f"{raw!r} is not an http:// or https:// address")
    return url


class CpvaArchiver:
    """A zone's archiver, read over the archive-access protocol 1.0."""

    def __init__(
        self,
        url: str,
        *,
        timeout: float = 10.0,
        health_seconds: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.url = archive_access_url(url)
        self._http = httpx.AsyncClient(timeout=timeout, transport=transport)
        #: How long one answer to `health()` stands.
        self._health_seconds = health_seconds
        self._health: tuple[float, ArchiverHealth] | None = None

    async def samples(
        self, pv: str, start: float, end: float, *, count: int | None = None
    ) -> list[ArchivedSample]:
        """`pv`'s samples between `start` and `end`, seconds since the epoch.

        Without `count` they are the raw samples. With it the archiver picks
        the decimation level whose density comes closest to `count` samples
        over the range, so a chart can ask for about as many as it has pixels.
        """
        params = {"start": round(start * NS), "end": round(end * NS)}
        if count is not None:
            params["count"] = count
        try:
            response = await self._http.get(
                # Every reserved character encoded: the server form-decodes the
                # path, so a `+` sent as itself would arrive as a space.
                f"{self.url}/archive/1/samples/{quote(pv, safe='')}",
                params=params,
            )
        except httpx.HTTPError as exc:
            raise ArchiverUnavailable(f"archiver at {self.url} did not answer: {exc}") from exc
        if response.status_code == 404:
            raise NotArchived(f"{pv} is not archived by {self.url}")
        if response.status_code != 200:
            raise ArchiverUnavailable(
                f"archiver at {self.url} answered {response.status_code} for {pv}"
            )
        return [_sample(item) for item in response.json()]

    async def health(self) -> ArchiverHealth:
        """Whether the archiver answers, by asking for its list of archives —
        the cheapest question the protocol has. One answer stands for
        `health_seconds`, however many dashboards ask."""
        now = time.monotonic()
        if self._health is not None and now - self._health[0] < self._health_seconds:
            return self._health[1]
        try:
            response = await self._http.get(f"{self.url}/archive/", timeout=2.0)
            response.raise_for_status()
            took = time.monotonic() - now
            health = ArchiverHealth(ok=True, detail=f"answering in {took * 1000:.0f} ms")
        except httpx.HTTPError as exc:
            health = ArchiverHealth(ok=False, detail=f"not answering: {exc}")
        self._health = (now, health)
        return health

    async def aclose(self) -> None:
        """Close the connection pool; at shutdown."""
        await self._http.aclose()


#: The protocol's severity levels, as the EPICS severity codes `PvSample` uses.
SEVERITIES = {"OK": 0, "MINOR": 1, "MAJOR": 2, "INVALID": 3}


def _sample(item: dict[str, Any]) -> ArchivedSample:
    """One sample of the protocol's JSON."""
    severity = item["severity"]
    kind = item["type"].lower()
    spread = kind == "minmaxdouble"
    return ArchivedSample(
        time=item["time"] / NS,
        value=_value(kind, item["value"]) if severity["hasValue"] else None,
        severity=SEVERITIES.get(severity["level"].upper(), 3),
        status=item["status"],
        minimum=float(item["minimum"]) if spread else None,
        maximum=float(item["maximum"]) if spread else None,
    )


def _value(kind: str, value: list[Any]) -> Any:
    """A sample's value. Scalars only: the first element of the array.

    `double` and `minMaxDouble` may be strings, for what a JSON number cannot
    hold — `NaN`, `Infinity`, `-inf` in any case — which `float()` reads as is.
    `enum` is the state's index.
    """
    if not value:
        return None
    first = value[0]
    if kind in ("double", "minmaxdouble"):
        return float(first)
    if kind in ("long", "enum"):
        return int(first)
    return first
