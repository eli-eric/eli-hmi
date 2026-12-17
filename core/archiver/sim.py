"""History made up for the simulator's PVs, so a trend can be built and tested
on a laptop with no archiver behind it.

Like the simulator itself (`core.epics.sim_backend`), it knows nothing about
any device: a PV's history moves inside the band its component declared and
trips the alarm limits it declared, because it is drawn from the same
`SimSpec`.

The history is a function of the PV and the time and of nothing else: asking
twice, or zooming into a range already shown, gets the same curve, as it would
from a real archiver. It is not the live drift's past: the simulator's random
walk keeps no record, so the trend's newest archived point and the live value
need not meet.
"""

from __future__ import annotations

import math
import time
import zlib

from core.archiver.samples import ArchivedSample, ArchiverHealth, NotArchived

#: Points a decimated sample is drawn from: enough for its minimum and maximum
#: to look like a period's, few enough that a year's trend is instant.
POINTS_PER_PERIOD = 12
#: Raw samples one answer may hold before it is decimated anyway. A real
#: archiver would send them all; a simulator that took a minute to would only
#: be in the way.
MAX_RAW = 20_000


class SimArchiver:
    """History for every PV the simulator holds, one sample a tick."""

    #: What `/monitor` names as the archiver.
    url = "simulated"

    def __init__(self, backend, *, tick_seconds: float = 1.0):
        self._backend = backend
        self._tick = tick_seconds

    async def samples(
        self, pv: str, start: float, end: float, *, count: int | None = None
    ) -> list[ArchivedSample]:
        spec = self._backend.spec(pv)
        if spec is None:
            raise NotArchived(f"{pv} is not in the simulator")
        end = min(end, time.time())
        if end < start:
            return []
        if not spec.drifts:
            return [self._held(spec, start)]
        ticks = (end - start) / self._tick
        if count is None and ticks > MAX_RAW:
            count = MAX_RAW
        if count is None or ticks <= count:
            return [self._raw(spec, t) for t in self._ticks(start, end, self._tick)]
        width = self._tick * math.ceil(ticks / count)
        # A period starts before the range ends, or there would be one more
        # than `count` whenever the range lines up with the periods.
        starts = self._ticks(start, end, width, end_too=False)
        return [self._period(spec, t, min(t + width, end)) for t in starts]

    async def health(self) -> ArchiverHealth:
        return ArchiverHealth(ok=True, detail="history made up by the simulator")

    async def aclose(self) -> None:
        """Nothing to close; here because a real archiver has a connection."""

    # ---------------------------------------------------------------- the curve

    def _ticks(self, start: float, end: float, step: float, *, end_too: bool = True) -> list[float]:
        """Multiples of `step` from `start` up to `end` — and including it
        unless `end_too` is false — so the same instant falls on the same
        sample however the range is asked for."""
        first = math.ceil(start / step)
        last = math.floor(end / step) if end_too else math.ceil(end / step) - 1
        return [n * step for n in range(first, last + 1)]

    def _value(self, spec, t: float) -> float:
        """Somewhere in the band: a slow swell, a faster wave and a little
        noise, each phase taken from the PV's name so neighbours differ."""
        key = zlib.crc32(spec.name.encode())
        phase = key / 0xFFFFFFFF * 2 * math.pi
        swell = math.sin(2 * math.pi * t / 7200 + phase)
        wave = math.sin(2 * math.pi * t / 600 + 3 * phase)
        noise = zlib.crc32(f"{key}:{round(t / self._tick)}".encode()) / 0xFFFFFFFF * 2 - 1
        shape = 0.6 * swell + 0.3 * wave + 0.1 * noise
        middle, half = (spec.low + spec.high) / 2, (spec.high - spec.low) / 2
        value = middle + half * shape
        return int(round(value)) if spec.kind == "int" else value

    def _raw(self, spec, t: float) -> ArchivedSample:
        value = self._value(spec, t)
        severity, status = spec.alarm(value)
        return ArchivedSample(time=t, value=value, severity=severity, status=status or "NO_ALARM")

    def _held(self, spec, t: float) -> ArchivedSample:
        """A PV that changes only when written: the state it is in now. An
        enum or a bool by its index, as the archiver stores one; a record
        that never ran has no value at all."""
        value = spec.value
        if value is not None and spec.kind in ("bool", "enum"):
            value = int(value)
        severity, status = spec.alarm(value)
        return ArchivedSample(time=t, value=value, severity=severity, status=status or "NO_ALARM")

    def _period(self, spec, start: float, end: float) -> ArchivedSample:
        """One decimated sample for [start, end): its mean, extremes and the
        worst alarm in it."""
        step = max(self._tick, (end - start) / POINTS_PER_PERIOD)
        points = [self._raw(spec, t) for t in self._ticks(start, end, step, end_too=False)] or [
            self._raw(spec, start)
        ]
        values = [point.value for point in points]
        worst = max(points, key=lambda point: point.severity)
        low, high = min(values), max(values)
        return ArchivedSample(
            time=start,
            # Clamped: a mean of equal floats can land a rounding error outside.
            value=min(high, max(low, sum(values) / len(values))),
            severity=worst.severity,
            status=worst.status,
            minimum=low,
            maximum=high,
        )
