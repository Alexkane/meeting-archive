"""Provider adapters, structured as the GoF Adapter pattern (object adapter form).

Participants, in the book's terms:

* **Target** – :class:`~meeting_archive.adapters.base.MeetingSource`, the one
  interface the archive (the **Client**: ``Store.sync_from`` and the CLI)
  knows how to use.
* **Adaptee** – each provider's own, incompatible interface, used as is:
  :class:`~meeting_archive.adapters.jamie_csv.JamieExport` (rows of Jamie's
  CSV export) and :class:`~meeting_archive.adapters.granola_api.GranolaClient`
  (Granola's REST API).
* **Adapter** – :class:`~meeting_archive.adapters.jamie_csv.JamieCsvAdapter`
  and :class:`~meeting_archive.adapters.granola_api.GranolaApiAdapter`. Each
  implements ``MeetingSource`` and holds its adaptee by composition,
  translating the provider's records into :class:`~meeting_archive.store.Meeting`.

Supporting a new note-taker means writing a new Adaptee/Adapter pair; the
store, CLI and everything downstream stay unchanged.
"""

from .base import MeetingSource

__all__ = ["MeetingSource"]
