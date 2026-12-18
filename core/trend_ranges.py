"""The time ranges a trend shows: the trend dialog's buttons, the Data
Browser's, and a Data Browser link's `?range=`.

One list, so the range chosen in the dialog is always one the Data Browser
opens with (OPHMI-61). The templates get it as the `trend_ranges` Jinja
global, and draw its buttons with `trend_ranges.html`.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Range:
    """One of the time ranges a trend shows: its name in a link, its length,
    and its button's label."""

    name: str
    seconds: int
    label: str


#: Named in a link as `?range=24h`.
RANGES = (
    Range("10m", 600, "10 min"),
    Range("1h", 3600, "1 h"),
    Range("24h", 86400, "24 h"),
    Range("7d", 604800, "7 d"),
)
DEFAULT_RANGE = "1h"
BY_NAME = {r.name: r for r in RANGES}
