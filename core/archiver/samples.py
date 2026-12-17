"""What every archiver answers with: one sample type and three ways to fail.

Shared by the real client (`cpva`) and the simulator (`sim`), so a trend
cannot tell which one it is reading.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class ArchiverError(Exception):
    """The archiver could not give an answer."""


class NotArchived(ArchiverError):
    """The archiver does not know this PV: nobody archives it, or it is
    archived under another name. Not the same as a range with no samples,
    which is an empty answer."""


class ArchiverUnavailable(ArchiverError):
    """The archiver did not answer, or answered with an error of its own."""


@dataclass(frozen=True)
class ArchivedSample:
    """One archived reading."""

    #: Seconds since the epoch, as `PvSample.timestamp`.
    time: float
    #: The reading; for a decimated sample, the mean of its period.
    value: Any
    #: EPICS alarm severity, as `PvSample.severity`: 0 none … 3 invalid.
    severity: int = 0
    #: EPICS alarm status, in the archiver's words (`HIHI`, `NO_ALARM`, …).
    status: str = ""
    #: The extremes of a decimated sample's period; `None` for a raw sample.
    minimum: float | None = None
    maximum: float | None = None

    @property
    def decimated(self) -> bool:
        """Whether this stands for a period rather than one reading."""
        return self.minimum is not None


@dataclass(frozen=True)
class ArchiverHealth:
    """Whether an archiver answers, and in a few words how."""

    ok: bool
    detail: str
