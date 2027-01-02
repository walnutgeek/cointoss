"""What the import wizard decides, kept out of its Streamlit script (`cointoss_import_wizard.app`).

Positions arrive as rows with the columns of the reconstruct notebook's holdings CSV,
`ticker, source, quantity, cost_per_share`, several rows for several purchases of one ticker.
Each distinct ticker at its
source is resolved among `search`'s Instrument Candidates as the notebook resolves it, and
each row becomes one `synthetic` Trade of a Portable Portfolio at noon UTC on its date, which
for a row with a cost per share may be picked from its Plausible Date Ranges
(`cointoss_import_wizard.dates`).
The functions here are plain, so they are tested without Streamlit or a server.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import math
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, ClassVar, NamedTuple

from pydantic import BaseModel, ConfigDict, ValidationError, field_validator

from cointoss.instrument import InstrumentId, Source, normalize_symbol
from cointoss.portable import PortableHeader, PortableInstrument, PortablePortfolio, PortableTrade
from cointoss.portfolio import TradeKind
from cointoss.search_model import InstrumentCandidate
from cointoss_import_wizard.dates import PlausibleRange, basis_label

__all__ = [
    "COLUMNS",
    "TRADE_TIME",
    "PositionRow",
    "PositionError",
    "RowDate",
    "TickerKey",
    "candidate_label",
    "matching",
    "parse_positions",
    "portable_portfolio",
    "read_csv",
    "ticker_keys",
    "trade_for",
]

COLUMNS = ("ticker", "source", "quantity", "cost_per_share")
"""A position row's columns, as in the reconstruct notebook's `holdings-sample.csv`."""

TRADE_TIME = dt.time(12, tzinfo=dt.UTC)
"""The time of day each Trade is dated at, as the reconstruct notebook dates them."""


class TickerKey(NamedTuple):
    """A ticker, normalized, at its source: what one `search` resolves for every row naming it."""

    ticker: str
    source: Source


class RowDate(NamedTuple):
    """The date a row's Trade gets, and the Plausible Date Range it was picked from, if any."""

    on: dt.date
    picked_from: PlausibleRange | None = None


class PositionError(ValueError):
    """Rows that make no `PositionRow`, each named by its 1-based row number."""


class PositionRow(BaseModel):
    """One row the wizard takes: a positive quantity of `ticker` at `source`, and what a share
    cost, if known. A row of input, not a Portfolio Position.
    """

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    ticker: str
    source: Source
    quantity: float
    cost_per_share: float | None = None

    @field_validator("ticker")
    @classmethod
    def _ticker(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("a ticker is required")
        return value.strip()

    @field_validator("quantity")
    @classmethod
    def _quantity(cls, value: float) -> float:
        if not math.isfinite(value) or value <= 0:
            raise ValueError(f"must be a positive number, got {value:g}")
        return value

    @field_validator("cost_per_share")
    @classmethod
    def _cost(cls, value: float | None) -> float | None:
        if value is not None and (not math.isfinite(value) or value < 0):
            raise ValueError(f"must be a number not below 0, got {value:g}")
        return value

    @property
    def key(self) -> TickerKey:
        return TickerKey(normalize_symbol(self.ticker), self.source)

    @property
    def cost(self) -> float | None:
        """The row's total USD cost, when its cost per share is known."""
        return None if self.cost_per_share is None else self.quantity * self.cost_per_share


def read_csv(text: str) -> list[dict[str, str]]:
    """Rows of a pasted CSV with a header row; `PositionError` when it lacks a column.

    >>> read_csv("ticker,source,quantity\\nBTC,coingecko,2\\n")
    [{'ticker': 'BTC', 'source': 'coingecko', 'quantity': '2', 'cost_per_share': ''}]
    >>> read_csv("ticker,qty\\nBTC,2\\n")
    Traceback (most recent call last):
    ...
    cointoss_import_wizard.wizard.PositionError: the CSV lacks the columns quantity, source
    >>> read_csv("  ")
    Traceback (most recent call last):
    ...
    cointoss_import_wizard.wizard.PositionError: the CSV is empty
    """
    if not text.strip():
        raise PositionError("the CSV is empty")
    reader = csv.DictReader(io.StringIO(text.strip()))
    header = [name.strip() for name in reader.fieldnames or ()]
    missing = sorted({"ticker", "source", "quantity"} - set(header))
    if missing:
        raise PositionError(f"the CSV lacks the columns {', '.join(missing)}")
    rows: list[dict[str, str]] = []
    for raw in reader:
        row = {k.strip(): (v or "").strip() for k, v in raw.items() if k is not None}
        rows.append({column: row.get(column, "") for column in COLUMNS})
    return rows


def _blank(value: Any) -> bool:
    """Whether a cell is empty: None, NaN (pandas's empty number) or blank text."""
    if value is None:
        return True
    if isinstance(value, float):
        return math.isnan(value)
    return isinstance(value, str) and not value.strip()


def parse_positions(rows: Iterable[Mapping[str, Any]]) -> list[PositionRow]:
    """The `PositionRow`s `rows` make, skipping wholly empty rows; `PositionError` lists every bad one.

    A cell may be text, as from a CSV, or a number, as from an edited table; an empty cost is
    unknown. Sources are matched case-insensitively.

    >>> parse_positions([
    ...     {"ticker": "BTC", "source": "CoinGecko", "quantity": "0.5", "cost_per_share": ""},
    ...     {"ticker": None, "source": None, "quantity": float("nan"), "cost_per_share": None},
    ...     {"ticker": "NVDA", "source": "yahoo", "quantity": 40, "cost_per_share": 24.85},
    ... ])  # doctest: +NORMALIZE_WHITESPACE
    [PositionRow(ticker='BTC', source=<Source.COINGECKO: 'coingecko'>, quantity=0.5, cost_per_share=None),
     PositionRow(ticker='NVDA', source=<Source.YAHOO: 'yahoo'>, quantity=40.0, cost_per_share=24.85)]
    >>> parse_positions([
    ...     {"ticker": "BTC", "source": "binance", "quantity": "1"},
    ...     {"ticker": "ETH", "source": "coingecko", "quantity": "-1", "cost_per_share": "x"},
    ... ])
    Traceback (most recent call last):
    ...
    cointoss_import_wizard.wizard.PositionError: row 1: source must be yahoo or coingecko; row 2: quantity must be a positive number, got -1; cost_per_share must be a number
    """
    positions: list[PositionRow] = []
    errors: list[str] = []
    for n, row in enumerate(rows, start=1):
        cells = {column: row.get(column) for column in COLUMNS}
        if all(_blank(v) for v in cells.values()):
            continue
        fields = {k: (None if _blank(v) else v) for k, v in cells.items()}
        if isinstance(fields["source"], str):
            fields["source"] = fields["source"].strip().lower()
        try:
            positions.append(PositionRow.model_validate(fields))
        except ValidationError as exc:
            errors.append(f"row {n}: {'; '.join(_problem(e) for e in exc.errors())}")
    if errors:
        raise PositionError("; ".join(errors))
    return positions


def _problem(error: Mapping[str, Any]) -> str:
    field = ".".join(str(part) for part in error["loc"])
    match error["type"]:
        case "enum":
            return f"{field} must be {' or '.join(s.value for s in Source)}"
        case "missing" | "string_type" if field == "ticker":
            return "ticker is required"
        case "missing":
            return f"{field} is required"
        case "float_parsing" | "float_type":
            return f"{field} must be a number"
        case _:
            return f"{field} {str(error['msg']).removeprefix('Value error, ')}"


def ticker_keys(positions: Sequence[PositionRow]) -> list[TickerKey]:
    """Each distinct ticker at its source, in the order the rows first name it.

    >>> p = PositionRow(ticker="btc", source=Source.COINGECKO, quantity=1)
    >>> ticker_keys([p, p.model_copy(update={"ticker": "BTC"})])
    [TickerKey(ticker='BTC', source=<Source.COINGECKO: 'coingecko'>)]
    """
    return list(dict.fromkeys(p.key for p in positions))


def matching(candidates: Sequence[InstrumentCandidate], ticker: str) -> list[InstrumentCandidate]:
    """The candidates whose symbol is `ticker`, stored ones with bars first, as the notebook picks.

    The sort is stable, so `search`'s own order breaks ties.

    >>> def c(symbol, **kw):
    ...     return InstrumentCandidate(source="coingecko", symbol=symbol, kind="crypto", **kw)
    >>> found = [c("ETHW"), c("eth", coingecko_id="bridged"), c("ETH", instrument_id="crypto.native.eth", has_bars=True)]
    >>> [(x.symbol, x.coingecko_id) for x in matching(found, "eth")]
    [('ETH', None), ('eth', 'bridged')]
    """
    wanted = normalize_symbol(ticker)
    same = [c for c in candidates if normalize_symbol(c.symbol) == wanted]
    return sorted(same, key=lambda c: (c.instrument_id is None, not c.has_bars))


def candidate_label(candidate: InstrumentCandidate) -> str:
    """How the wizard shows a candidate to pick among.

    >>> candidate_label(InstrumentCandidate(
    ...     source="coingecko", symbol="eth", name="Ethereum", kind="crypto",
    ...     coingecko_id="ethereum", instrument_id="crypto.native.eth", has_bars=True,
    ...     first_bar="2015-08-08"))
    'eth - Ethereum; crypto; CoinGecko ethereum; stored as crypto.native.eth, bars since 2015-08-08'
    >>> candidate_label(InstrumentCandidate(source="yahoo", symbol="NVDA", kind="stock", exchange="NMS"))
    'NVDA; stock; NMS; not stored'
    """
    parts = [
        candidate.symbol if candidate.name is None else f"{candidate.symbol} - {candidate.name}"
    ]
    parts.append(candidate.kind)
    if candidate.exchange:
        parts.append(candidate.exchange)
    if candidate.coingecko_id:
        parts.append(f"CoinGecko {candidate.coingecko_id}")
    if candidate.instrument_id is None:
        parts.append("not stored")
    elif candidate.first_bar is not None:
        parts.append(f"stored as {candidate.instrument_id}, bars since {candidate.first_bar}")
    else:
        parts.append(f"stored as {candidate.instrument_id}, no bars")
    return "; ".join(parts)


def trade_for(
    position: PositionRow,
    candidate: InstrumentCandidate,
    instrument_id: InstrumentId,
    on: dt.date,
    picked_from: PlausibleRange | None = None,
) -> PortableTrade:
    """The `synthetic` Trade one row becomes, at noon UTC on `on`, costing the row's total.

    Its note names the row, and `picked_from`, the Plausible Date Range `on` was picked from.

    >>> row = PositionRow(ticker="BTC", source="coingecko", quantity=2, cost_per_share=102.5)
    >>> btc = InstrumentCandidate(source="coingecko", symbol="btc", kind="crypto", coingecko_id="bitcoin")
    >>> t = trade_for(row, btc, InstrumentId("crypto.native.btc"), dt.date(2024, 3, 2))
    >>> t.traded_at.isoformat(), t.kind.value, t.cost, t.instrument.coingecko_id
    ('2024-03-02T12:00:00+00:00', 'synthetic', 205.0, 'bitcoin')
    >>> t.note
    'import wizard: BTC at coingecko, 2 at 102.5 per share'
    >>> matched = PlausibleRange(first=dt.date(2024, 3, 1), last=dt.date(2024, 3, 4), sessions=3,
    ...     closest_date=dt.date(2024, 3, 2), closest_close=102.0)
    >>> trade_for(row, btc, InstrumentId("crypto.native.btc"), dt.date(2024, 3, 2), matched).note
    'import wizard: BTC at coingecko, 2 at 102.5 per share; date from 2024-03-01..2024-03-04, as given'
    """
    paid = "" if position.cost_per_share is None else f" at {position.cost_per_share:g} per share"
    if picked_from is not None:
        paid += f"; date from {picked_from.first}..{picked_from.last}, {basis_label(picked_from)}"
    return PortableTrade(
        instrument=PortableInstrument(
            id=instrument_id,
            symbol=candidate.symbol,
            source=candidate.source,
            coingecko_id=candidate.coingecko_id,
        ),
        traded_at=dt.datetime.combine(on, TRADE_TIME),
        quantity=position.quantity,
        kind=TradeKind.SYNTHETIC,
        cost=position.cost,
        note=f"import wizard: {position.ticker} at {position.source}, {position.quantity:g}{paid}",
    )


def portable_portfolio(
    header: PortableHeader, trades: Iterable[PortableTrade]
) -> PortablePortfolio:
    """A Portable Portfolio of `trades`, in trade order; rows on one date keep their order."""
    return PortablePortfolio(portfolio=header, trades=sorted(trades, key=lambda t: t.traded_at))
