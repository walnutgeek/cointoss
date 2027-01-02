"""`HistoryOutcome`, what `ensure_history` answers (`cointoss.history`), apart from the fetch.

A model only, so a client or an Extension can type `ensure_history`'s answer without importing
the store (ADR-0012); `cointoss.history` re-exports it.
"""

from __future__ import annotations

from datetime import date
from typing import ClassVar

from pydantic import BaseModel, ConfigDict

from cointoss.instrument import InstrumentId, Source

__all__ = ["HistoryOutcome"]


class HistoryOutcome(BaseModel):
    """What `ensure_history` did for one Instrument.

    `minted` says whether naming it stored a new Instrument. `fetched` says whether the backfill
    ran; it does not for an Instrument with bars unless refreshed. `bars_written` counts every bar
    written at either source. `first_date` and `last_date` span the Instrument's resolved bars
    after the fetch, dated by the session each closes; both are None with no bar. `failed` maps
    a source whose history was not had this time to why: a fetch that failed, a Yahoo pair
    refused, or no identifier at that source.
    """

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    instrument_id: InstrumentId
    minted: bool
    fetched: bool
    bars_written: int
    first_date: date | None
    last_date: date | None
    failed: dict[Source, str]
