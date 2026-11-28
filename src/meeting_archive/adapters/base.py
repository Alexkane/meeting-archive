"""The Target interface of the Adapter pattern: :class:`MeetingSource`."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Iterator, Optional

from ..store import Meeting


class MeetingSource(ABC):
    """Target: anything the archive can pull meetings from.

    The archive depends only on this interface. Concrete adapters wrap a
    provider-specific adaptee and translate its data into :class:`Meeting`.
    """

    #: Short, stable provider name; becomes ``Meeting.source`` and the
    #: ``sync_runs.source`` key. Never change it once data has been archived.
    name: str

    @abstractmethod
    def meetings(self, since: Optional[str] = None) -> Iterator[Meeting]:
        """Yield meetings, optionally only those changed after ``since`` (ISO-8601 UTC).

        Sources that cannot filter by time (such as a one-off export file)
        ignore ``since`` and yield everything; the store skips unchanged
        meetings cheaply.
        """

    def describe(self) -> str:
        """One-line description of this source, recorded with each sync run."""
        return self.name
