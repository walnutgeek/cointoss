"""`InstrumentCandidate`, what `search` lists (`cointoss.search`), apart from the search itself.

A model only, so a client or an Extension can type `search`'s answer without importing the
store (ADR-0012); `cointoss.search` re-exports it.
"""

from __future__ import annotations

import datetime as dt
from typing import ClassVar

from pydantic import BaseModel, ConfigDict

from cointoss.instrument import InstrumentId, Source

__all__ = ["InstrumentCandidate"]


class InstrumentCandidate(BaseModel):
    """A symbol at a source that may name an Instrument, with the one it is when stored.

    `kind` is `stock` or `crypto` for a stored Instrument or a coin, and Yahoo's own quote
    type otherwise (`etf`, `mutualfund`, `index`, `future`, `currency`). `has_bars` and
    `first_bar` describe the stored Instrument's bars, dated by session, so a caller can tell
    whether `ensure_history` is needed; an unstored candidate has none.
    """

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    source: Source
    symbol: str
    name: str | None = None
    kind: str
    exchange: str | None = None
    coingecko_id: str | None = None
    instrument_id: InstrumentId | None = None
    has_bars: bool = False
    first_bar: dt.date | None = None
