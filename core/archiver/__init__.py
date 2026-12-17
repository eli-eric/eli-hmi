"""What a PV did before this process was watching it: the zone's archiver.

    samples.py   ArchivedSample, and the errors: NotArchived, ArchiverUnavailable
    cpva.py      the real archiver, over the archive-access protocol 1.0
    sim.py       history made up for the simulator's PVs

Every archiver answers `await archiver.samples(pv, start, end, count=None)`
with a list of `ArchivedSample`, times in seconds since the epoch.
"""

from core.archiver.cpva import CpvaArchiver, archive_access_url
from core.archiver.samples import (
    ArchivedSample,
    ArchiverError,
    ArchiverHealth,
    ArchiverUnavailable,
    NotArchived,
)
from core.archiver.sim import SimArchiver

__all__ = [
    "ArchivedSample",
    "ArchiverError",
    "ArchiverHealth",
    "ArchiverUnavailable",
    "CpvaArchiver",
    "NotArchived",
    "SimArchiver",
    "archive_access_url",
]
