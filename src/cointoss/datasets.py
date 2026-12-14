"""Datasets: named, typed, long-form tables read through the `frame` node (ADR-0010).

A `Dataset` is a definition in code: a name, a description, a pydantic params model, its
columns, and a reader that turns the store and validated params into rows. `DATASETS` is the
registry the `datasets` and `frame` nodes on `cointoss.app.CointossApp` serve, so adding a
Dataset means adding one definition here, plus a store read if no existing one fits. Nothing
here touches SQL: rows come through `cointoss.store` (ADR-0008).

Every Dataset is long, one row per fact with a fixed column list, and every column declares a
type and a role so a client can pick axes and series without guessing from names. Rows about
an Instrument carry its survivor's `instrument_id` and current `symbol`; the rest of its
attributes are in the `instruments` Dataset.

woodglue serializes a node's pydantic result with `model_dump(mode="json")`, so a date reaches
a JSON-RPC client as an ISO string. `load` reads the column types `datasets` publishes and puts
them back on a pandas DataFrame. pandas is imported only there, from the `ui` extra.

An `OwnedDataset` holds a User's own records, the Portfolios: it is read for one
owner, the caller's User id, which the app passes and no param can set, and a Portfolio named
in its params that the owner does not hold is `UnknownPortfolio`, as one that does not exist.

A response holds at most `ROW_CAP` rows. The cap is read when a frame is read, so a test can
patch it. Over it is `TooManyRows` naming the matching count; there is no paging.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Generic, Self, TypeVar, cast

from lythonic.frame import FrameData
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, ValidationError, model_validator

from cointoss.instrument import InstrumentId, Source
from cointoss.portfolio import Portfolio, PortfolioPosition, Trade, UserId, derive_positions
from cointoss.sources.yahoofinance import SECTORS
from cointoss.stocks import YAHOO_INDUSTRY
from cointoss.store import Store, TooManyRows, UnknownInstrument, UnknownPortfolio

if TYPE_CHECKING:
    import pandas as pd
    from woodglue.client import WoodglueClient

__all__ = [
    "DATASETS",
    "ROW_CAP",
    "Column",
    "ColumnRole",
    "ColumnType",
    "Dataset",
    "DatasetView",
    "InvalidParams",
    "OwnedDataset",
    "UnknownDataset",
    "columns_of",
    "describe",
    "load",
    "lookup",
    "typed_frame",
]

ROW_CAP = 250_000
"""The most rows one `frame` call returns."""

DEFAULT_NAMESPACE = "cointoss.data"
"""The JSON-RPC method prefix `cointoss init` mounts the fragment under."""


class UnknownDataset(LookupError):
    """No Dataset by that name."""


class InvalidParams(ValueError):
    """Params a Dataset's model refused, with the first error on one line."""


class ColumnType(StrEnum):
    DATE = "date"
    DATETIME = "datetime"
    STR = "str"
    FLOAT = "float"
    INT = "int"
    BOOL = "bool"


class ColumnRole(StrEnum):
    """What a column is for: the time axis, the thing a row is about, a value, or a label."""

    TIME = "time"
    ENTITY = "entity"
    MEASURE = "measure"
    ATTRIBUTE = "attribute"


class Column(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    name: str
    type: ColumnType
    role: ColumnRole
    description: str


class DatasetView(BaseModel):
    """A Dataset as `datasets` lists it: its columns and the JSON Schema of its params."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    name: str
    description: str
    columns: list[Column]
    params: dict[str, Any]


P = TypeVar("P", bound=BaseModel)
Rows = Sequence[Sequence[Any]]


@dataclass(frozen=True)
class _Definition(Generic[P]):
    """What every Dataset declares; a subclass adds `rows` and `read`."""

    name: str
    description: str
    params: type[P]
    columns: tuple[Column, ...]

    def parse(self, params: dict[str, Any] | None) -> P:
        """Validate raw params, raising `InvalidParams` with the first error on one line."""
        try:
            return self.params.model_validate(params or {})
        except ValidationError as exc:
            first = exc.errors()[0]
            where = ".".join(str(part) for part in first["loc"])
            message = first["msg"] if not where else f"{where}: {first['msg']}"
            raise InvalidParams(f"{self.name} params: {message}") from None

    def _frame(self, found: Rows) -> FrameData:
        """`found` as a frame, raising `TooManyRows` past `ROW_CAP`."""
        data = [list(row) for row in found]
        if len(data) > ROW_CAP:
            raise TooManyRows(len(data), ROW_CAP)
        return FrameData(columns=[c.name for c in self.columns], data=data)

    def view(self) -> DatasetView:
        return DatasetView(
            name=self.name,
            description=self.description,
            columns=list(self.columns),
            params=self.params.model_json_schema(),
        )


@dataclass(frozen=True)
class Dataset(_Definition[P]):
    """A Dataset anyone with the namespace's Grant reads in full.

    `rows` returns each row's values in `columns` order.
    """

    rows: Callable[[Store, P], Rows]

    def read(self, store: Store, params: P) -> FrameData:
        """The Dataset as a frame, raising `TooManyRows` past `ROW_CAP`."""
        return self._frame(self.rows(store, params))


@dataclass(frozen=True)
class OwnedDataset(_Definition[P]):
    """A Dataset of one User's records, which `read` cannot be called without.

    `rows` returns the owner's rows, each row's values in `columns` order.
    """

    rows: Callable[[Store, P, UserId], Rows]

    def read(self, store: Store, params: P, owner: UserId) -> FrameData:
        """The Dataset as `owner` holds it, raising `TooManyRows` past `ROW_CAP`."""
        return self._frame(self.rows(store, params, owner))


AnyDataset = Dataset[Any] | OwnedDataset[Any]


def _iso_date(value: Any) -> Any:
    """Accept a date as `YYYY-MM-DD` text only, as JSON carries it, or a date already parsed."""
    if isinstance(value, dt.date) and not isinstance(value, dt.datetime):
        return value
    if not isinstance(value, str):
        raise ValueError("expected a date as YYYY-MM-DD text")
    try:
        return dt.date.fromisoformat(value)
    except ValueError:
        raise ValueError(f"{value!r} is not a date as YYYY-MM-DD") from None


IsoDate = Annotated[
    dt.date, BeforeValidator(_iso_date), Field(json_schema_extra={"format": "date"})
]


class _Params(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", frozen=True)


class InstrumentParams(_Params):
    instruments: list[str] | None = Field(
        default=None, description="Instrument Ids to list; every stored Instrument if omitted"
    )


class IndustryParams(_Params):
    date: IsoDate | None = Field(
        default=None, description="Date the industries are in force on; the latest if omitted"
    )
    sector: str | None = Field(
        default=None, description="Yahoo sector key to narrow to, such as technology"
    )
    industry: str | None = Field(
        default=None,
        description="Yahoo industry key to narrow to, such as semiconductors; an unknown one "
        "matches nothing",
    )

    @model_validator(mode="after")
    def _known_sector(self) -> Self:
        if self.sector is not None and self.sector not in SECTORS:
            raise ValueError(f"no sector {self.sector!r}; known: {', '.join(SECTORS)}")
        return self


class _RangeParams(_Params):
    start: IsoDate = Field(description="First date of the range, inclusive (YYYY-MM-DD)")
    end: IsoDate = Field(description="Last date of the range, inclusive (YYYY-MM-DD)")

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.end < self.start:
            raise ValueError(f"end {self.end} precedes start {self.start}")
        return self


_INSTRUMENTS = "Instrument Ids to narrow to, each read as its survivor; all if omitted"


class PriceParams(_RangeParams):
    instruments: list[str] | None = Field(default=None, description=_INSTRUMENTS)
    source: Source | None = Field(
        default=None,
        description="Read only this source's bars, under their stamped dates, instead of the "
        "Price Sources",
    )
    universe: str | None = Field(
        default=None, description="Keep a row only if its Instrument was a member on its date"
    )
    ever: bool = Field(
        default=False,
        description="With `universe`, keep members on any date of the range instead",
    )

    @model_validator(mode="after")
    def _ever_needs_universe(self) -> Self:
        if self.ever and self.universe is None:
            raise ValueError("ever applies only with a universe")
        return self


class ActionParams(_RangeParams):
    instruments: list[str] = Field(
        min_length=1, description="Instrument Ids to read, as stored: not folded to survivors"
    )


class MembershipParams(_RangeParams):
    universe: str | None = Field(default=None, description="One universe; all if omitted")
    instruments: list[str] | None = Field(default=None, description=_INSTRUMENTS)


class RunParams(_RangeParams):
    universe: str | None = Field(default=None, description="One universe; all if omitted")


_PORTFOLIO_DOC = "Name of one of your Portfolios; all of them if omitted"


class _PortfolioParams(_Params):
    """Mixed in first, so its field follows the dates in the schema and the explorer's form."""

    portfolio: str | None = Field(default=None, description=_PORTFOLIO_DOC)


class _DateParams(_Params):
    date: IsoDate = Field(description="Date to hold the positions at, to its end in UTC")


class TradeParams(_PortfolioParams):
    pass


class PositionParams(_PortfolioParams, _DateParams):
    pass


class ValueParams(_PortfolioParams, _RangeParams):
    pass


def _ids(instruments: list[str] | None) -> list[InstrumentId] | None:
    return None if instruments is None else [InstrumentId(i) for i in instruments]


def _col(name: str, type_: ColumnType, role: ColumnRole, description: str) -> Column:
    return Column(name=name, type=type_, role=role, description=description)


T, E, M, A = ColumnRole.TIME, ColumnRole.ENTITY, ColumnRole.MEASURE, ColumnRole.ATTRIBUTE
DATE, DATETIME, STR, FLOAT, INT = (
    ColumnType.DATE,
    ColumnType.DATETIME,
    ColumnType.STR,
    ColumnType.FLOAT,
    ColumnType.INT,
)
INSTRUMENT_ID = _col("instrument_id", STR, E, "Instrument Id, of the survivor where superseded")
SYMBOL = _col("symbol", STR, A, "The Instrument's current symbol")


def _instrument_rows(store: Store, params: InstrumentParams) -> list[tuple[Any, ...]]:
    instruments = store.load_instruments()
    if params.instruments is not None:
        wanted = set(params.instruments)
        missing = wanted - {str(i.id) for i in instruments}
        if missing:
            raise UnknownInstrument(f"{', '.join(sorted(missing))} not stored")
        instruments = [i for i in instruments if str(i.id) in wanted]
    return [
        (
            str(i.id),
            i.symbol,
            i.name,
            i.type.value,
            str(i.scope),
            i.issuer_name,
            i.identity_source.value,
            ",".join(s.value for s in i.price_sources),
            i.figi_resolution.value,
            i.minted_at,
            None if i.superseded_by is None else str(i.superseded_by),
        )
        for i in sorted(instruments, key=lambda i: str(i.id))
    ]


def _industry_rows(store: Store, params: IndustryParams) -> list[tuple[Any, ...]]:
    series = store.exposure_series_at(YAHOO_INDUSTRY, params.date)
    if series is None:
        return []
    (entry,) = series.entries
    survivors = store.fold_survivors(InstrumentId(s) for s in entry.matrix.subjects)
    symbols = _symbols(store, survivors.values())
    # A set: an Instrument and one superseded by it can both be subjects.
    found: set[tuple[str, str, str]] = set()
    for subject, survivor in survivors.items():
        for target in entry.matrix.exposures_of(subject):
            sector, industry = target.split("/", 1)
            if params.sector in (None, sector) and params.industry in (None, industry):
                found.add((sector, industry, survivor))
    return [
        (instrument_id, symbols[InstrumentId(instrument_id)], sector, industry, entry.as_of)
        for sector, industry, instrument_id in sorted(found)
    ]


def _bar_rows(store: Store, params: PriceParams) -> list[tuple[Any, ...]]:
    return [
        (
            b.bar_date,
            str(b.instrument_id),
            b.symbol,
            b.source.value,
            b.open,
            b.high,
            b.low,
            b.close,
            b.adj_close,
            b.volume,
            b.market_cap,
            b.fetched_at,
        )
        for b in store.resolved_bars(
            params.start,
            params.end,
            instruments=_ids(params.instruments),
            source=params.source,
            universe=params.universe,
            ever=params.ever,
            limit=ROW_CAP,
        )
    ]


def _action_rows(store: Store, params: ActionParams) -> list[tuple[Any, ...]]:
    rows: list[tuple[Any, ...]] = []
    for named in sorted(set(params.instruments)):
        instrument = store.load_instrument(InstrumentId(named))
        if instrument is None:
            raise UnknownInstrument(f"{named} not stored")
        rows += [
            (
                a.action_date,
                str(a.instrument_id),
                instrument.symbol,
                a.source.value,
                a.kind.value,
                a.value,
            )
            for a in store.corporate_actions_for(instrument.id, params.start, params.end)
        ]
    return sorted(rows, key=lambda r: (r[0], r[1]))


def _return_rows(store: Store, params: PriceParams) -> list[tuple[Any, ...]]:
    return [
        (
            p.bar_date,
            str(p.instrument_id),
            p.symbol,
            p.source.value,
            p.prev_date,
            (p.bar_date - p.prev_date).days,
            p.close,
            # A zero close cannot start a return; None says so where inf would mislead.
            None if p.prev_close == 0 else p.close / p.prev_close - 1.0,
        )
        for p in store.close_pairs(
            params.start,
            params.end,
            instruments=_ids(params.instruments),
            source=params.source,
            universe=params.universe,
            ever=params.ever,
            limit=ROW_CAP,
        )
    ]


def _membership_rows(store: Store, params: MembershipParams) -> list[tuple[Any, ...]]:
    return [
        (m.universe, str(m.instrument_id), m.symbol, m.valid_from, m.valid_to)
        for m in store.membership_intervals(
            params.start, params.end, universe=params.universe, instruments=_ids(params.instruments)
        )
        # An interval closed on `start` ended before the range; it reaches `changes` only.
        if m.valid_to is None or m.valid_to > params.start
    ]


def _change_rows(store: Store, params: MembershipParams) -> list[tuple[Any, ...]]:
    changes: list[tuple[Any, ...]] = []
    for m in store.membership_intervals(
        params.start, params.end, universe=params.universe, instruments=_ids(params.instruments)
    ):
        if params.start <= m.valid_from:
            changes.append((m.valid_from, m.universe, str(m.instrument_id), m.symbol, "joined"))
        if m.valid_to is not None and m.valid_to <= params.end:
            changes.append((m.valid_to, m.universe, str(m.instrument_id), m.symbol, "left"))
    return sorted(changes)


def _run_rows(store: Store, params: RunParams) -> list[tuple[Any, ...]]:
    names = store.universe_names() if params.universe is None else [params.universe]
    return sorted(
        (
            r.source_asof,
            r.definition,
            r.run_at,
            r.revision,
            r.outcome.value,
            r.n_admitted,
            r.n_dropped,
            r.n_unresolved,
        )
        for name in names
        for r in store.load_evaluation_runs(name)
        if params.start <= r.source_asof <= params.end
    )


def _held(store: Store, owner: UserId, name: str | None) -> list[tuple[Portfolio, list[Trade]]]:
    """`owner`'s Portfolios, or the one named, each with its Trades in trade order.

    Another User's Portfolio named reads as one not stored.
    """
    portfolios = store.portfolios_of(owner)
    if name is not None:
        portfolios = [p for p in portfolios if p.name == name]
        if not portfolios:
            raise UnknownPortfolio(f"no portfolio {name!r} of yours")
    return [(p, store.trades_of(p.id)) for p in portfolios]


def _open(positions: list[PortfolioPosition]) -> list[PortfolioPosition]:
    """The positions held at a nonzero quantity: a closed one is neither listed nor valued."""
    return [pos for pos in positions if pos.quantity != 0]


def _symbols(store: Store, instruments: Iterable[InstrumentId]) -> dict[InstrumentId, str]:
    symbols: dict[InstrumentId, str] = {}
    for i in set(instruments):
        instrument = store.load_instrument(i)
        assert instrument is not None, "a Trade's or a survivor's Instrument is stored"
        symbols[i] = instrument.symbol
    return symbols


def _trade_rows(store: Store, params: TradeParams, owner: UserId) -> list[tuple[Any, ...]]:
    held = _held(store, owner, params.portfolio)
    symbols = _symbols(store, (t.instrument_id for _, trades in held for t in trades))
    return [
        (
            t.traded_at,
            p.name,
            t.id,
            str(t.instrument_id),
            symbols[t.instrument_id],
            t.kind.value,
            t.quantity,
            t.cost,
            t.note,
            t.voided_at,
        )
        for p, trades in held
        for t in trades
    ]


def _closes(
    store: Store, instruments: Iterable[InstrumentId], start: dt.date, end: dt.date
) -> dict[tuple[dt.date, InstrumentId], tuple[float, Source]]:
    """The resolved close, and its source, for each Instrument and session it has a Bar for."""
    wanted = sorted(set(instruments))
    if not wanted:
        return {}
    return {
        (b.bar_date, b.instrument_id): (b.close, b.source)
        # Unlimited: the caller's rows are bounded by its dates and Portfolios, not by Bars.
        for b in store.resolved_bars(start, end, instruments=wanted)
    }


def _position_rows(store: Store, params: PositionParams, owner: UserId) -> list[tuple[Any, ...]]:
    when = params.date
    held = [
        (p, _open(derive_positions(trades, when)))
        for p, trades in _held(store, owner, params.portfolio)
    ]
    instruments = [pos.instrument_id for _, positions in held for pos in positions]
    closes = _closes(store, instruments, when, when)
    symbols = _symbols(store, instruments)
    rows: list[tuple[Any, ...]] = []
    for p, positions in held:
        for pos in positions:
            close, source = closes.get((when, pos.instrument_id), (None, None))
            rows.append(
                (
                    when,
                    p.name,
                    str(pos.instrument_id),
                    symbols[pos.instrument_id],
                    pos.quantity,
                    pos.average_cost,
                    close,
                    None if close is None else pos.quantity * close,
                    None if source is None else source.value,
                )
            )
    return rows


def _value_rows(store: Store, params: ValueParams, owner: UserId) -> list[tuple[Any, ...]]:
    held = _held(store, owner, params.portfolio)
    dates = [
        params.start + dt.timedelta(days=offset)
        for offset in range((params.end - params.start).days + 1)
    ]
    open_at: dict[tuple[dt.date, str], list[PortfolioPosition]] = {}
    for when in dates:
        for p, trades in held:
            positions = derive_positions(trades, when)
            # Empty only before the first Trade not voided, as closed positions are still listed.
            # No row then: a value of zero would chart as a jump from nothing.
            if positions:
                open_at[when, p.name] = _open(positions)
    instruments = {pos.instrument_id for found in open_at.values() for pos in found}
    closes = _closes(store, instruments, params.start, params.end)
    rows: list[tuple[Any, ...]] = []
    for (when, name), held_open in open_at.items():
        priced = [
            pos.quantity * closes[when, pos.instrument_id][0]
            for pos in held_open
            if (when, pos.instrument_id) in closes
        ]
        unpriced = len(held_open) - len(priced)
        value = None if unpriced else sum(priced, 0.0)
        rows.append((when, name, value, len(held_open), unpriced))
    return rows


DATASETS: dict[str, AnyDataset] = {
    d.name: d
    for d in (
        Dataset(
            name="instruments",
            description="Every stored Instrument, superseded ones included, by Instrument Id.",
            params=InstrumentParams,
            columns=(
                _col("instrument_id", STR, E, "Instrument Id, as minted"),
                SYMBOL,
                _col("name", STR, A, "Display name"),
                _col("type", STR, A, "Instrument type: crypto or stock"),
                _col("scope", STR, A, "Authority under which the symbol is unique"),
                _col("issuer_name", STR, A, "Issuer, where a source reports one"),
                _col("identity_source", STR, A, "Source whose name and symbol are taken"),
                _col("price_sources", STR, A, "Price Sources in preference order, comma separated"),
                _col("figi_resolution", STR, A, "Outcome of anchoring to a FIGI"),
                _col("minted_at", DATE, A, "Observation date the Instrument was minted from"),
                _col("superseded_by", STR, A, "Instrument Id this one was found to be, if any"),
            ),
            rows=_instrument_rows,
        ),
        Dataset(
            name="industries",
            description=(
                "The industry and sector Yahoo lists each stock under on `date`, one row per "
                "Instrument and industry, from the `yahoo-industry` Exposure Series. A stock no "
                "longer on any industry's lists keeps the industry it was last listed under."
            ),
            params=IndustryParams,
            columns=(
                INSTRUMENT_ID,
                SYMBOL,
                _col("sector", STR, A, "Yahoo sector key"),
                _col("industry", STR, A, "Yahoo industry key"),
                _col(
                    "as_of",
                    DATE,
                    A,
                    "Session of the entry in force: the last sweep changing any industry",
                ),
            ),
            rows=_industry_rows,
        ),
        Dataset(
            name="bars",
            description=(
                "One Bar per Instrument and date, resolved through its Price Sources unless "
                "`source` names one. Resolved Bars are dated by the session they close, so "
                "CoinGecko's Bar stamped D+1 is D's (Session Offset); with `source`, Bars carry "
                "the date that source stamped."
            ),
            params=PriceParams,
            columns=(
                _col("date", DATE, T, "Session closed; the stamped date with `source`"),
                INSTRUMENT_ID,
                SYMBOL,
                _col("source", STR, A, "Source the Bar came from"),
                _col("open", FLOAT, M, "Open, null for a close-only source"),
                _col("high", FLOAT, M, "High, null for a close-only source"),
                _col("low", FLOAT, M, "Low, null for a close-only source"),
                _col("close", FLOAT, M, "Close"),
                _col("adj_close", FLOAT, M, "Dividend-adjusted close, where reported"),
                _col("volume", FLOAT, M, "Traded volume"),
                _col("market_cap", FLOAT, M, "Market cap, where reported"),
                _col("fetched_at", DATETIME, A, "When the stored vintage was fetched"),
            ),
            rows=_bar_rows,
        ),
        Dataset(
            name="returns",
            description=(
                "Simple close-to-close returns, derived on read, between the Bars `bars` gives "
                "for a date and for the Instrument's previous date with one. A date whose Bar "
                "comes from another source than the previous one has no return: sources are "
                "never spliced. A gap gives one return over the whole gap, and the first date "
                "of the range has one from the Bar before it."
            ),
            params=PriceParams,
            columns=(
                _col("date", DATE, T, "Date of the later close, dated as in `bars`"),
                INSTRUMENT_ID,
                SYMBOL,
                _col("source", STR, A, "Source both closes came from"),
                _col("prev_date", DATE, A, "Date of the earlier close, dated as in `bars`"),
                _col("gap_days", INT, A, "Days between the two closes; 1 when consecutive"),
                _col("close", FLOAT, M, "The later close"),
                _col("simple_return", FLOAT, M, "close / previous close - 1"),
            ),
            rows=_return_rows,
        ),
        Dataset(
            name="corporate_actions",
            description=(
                "Each split and dividend a source reported for the named Instruments, one row "
                "per action and source. Read per Instrument as stored, not folded through "
                "Supersession."
            ),
            params=ActionParams,
            columns=(
                _col("date", DATE, T, "Date of the action"),
                INSTRUMENT_ID,
                SYMBOL,
                _col("source", STR, A, "Source that reported it"),
                _col("kind", STR, A, "split or dividend"),
                _col(
                    "value", FLOAT, M, "A split's ratio (new shares per old), a dividend's amount"
                ),
            ),
            rows=_action_rows,
        ),
        Dataset(
            name="membership",
            description="One row per stretch an Instrument spent in a universe, in force in the range.",
            params=MembershipParams,
            columns=(
                _col("universe", STR, A, "Universe Definition name"),
                INSTRUMENT_ID,
                SYMBOL,
                _col("valid_from", DATE, T, "First date a member"),
                _col("valid_to", DATE, A, "First date no longer a member; null while a member"),
            ),
            rows=_membership_rows,
        ),
        Dataset(
            name="changes",
            description="One row per date an Instrument joined or left a universe in the range.",
            params=MembershipParams,
            columns=(
                _col("date", DATE, T, "Date of the change; a leaver is absent from this date"),
                _col("universe", STR, A, "Universe Definition name"),
                INSTRUMENT_ID,
                SYMBOL,
                _col("change", STR, A, "joined or left"),
            ),
            rows=_change_rows,
        ),
        Dataset(
            name="runs",
            description="Evaluation Runs whose source data is dated in the range.",
            params=RunParams,
            columns=(
                _col("source_asof", DATE, T, "Date of the source data evaluated"),
                _col("universe", STR, E, "Universe Definition name"),
                _col("run_at", DATETIME, A, "When the job executed"),
                _col("revision", INT, A, "Definition revision it ran under"),
                _col("outcome", STR, A, "changed or unchanged"),
                _col("n_admitted", INT, M, "Instruments that joined"),
                _col("n_dropped", INT, M, "Instruments that left"),
                _col("n_unresolved", INT, M, "Standing members with no Instrument"),
            ),
            rows=_run_rows,
        ),
        OwnedDataset(
            name="trades",
            description=(
                "Every Trade in your Portfolios, by Portfolio name then trade order, voided ones "
                "included and flagged by `voided_at`. Instruments are reported as their survivors."
            ),
            params=TradeParams,
            columns=(
                _col("traded_at", DATETIME, T, "When the Trade happened, in UTC"),
                _col("portfolio", STR, A, "Portfolio name"),
                _col("trade_id", INT, A, "Trade id, which `void_trade` takes"),
                INSTRUMENT_ID,
                SYMBOL,
                _col("kind", STR, A, "real, synthetic or opening_balance"),
                _col("quantity", FLOAT, M, "Signed quantity: positive bought, negative sold"),
                _col("cost", FLOAT, M, "Total USD paid or received, where known"),
                _col("note", STR, A, "Free text entered with the Trade"),
                _col("voided_at", DATETIME, A, "When the Trade was voided; null if it stands"),
            ),
            rows=_trade_rows,
        ),
        OwnedDataset(
            name="positions",
            description=(
                "Your open positions at the end of `date` (UTC), one per Portfolio and "
                "Instrument, from the Trades not voided; a position netted to zero is closed and "
                "omitted. The close is the Bar `bars` gives for `date`, "
                "through the Price Sources with the Session Offset applied; without one, close "
                "and value are null rather than zero or an earlier close."
            ),
            params=PositionParams,
            columns=(
                _col("date", DATE, T, "Date the positions are held at"),
                _col("portfolio", STR, A, "Portfolio name"),
                INSTRUMENT_ID,
                SYMBOL,
                _col("quantity", FLOAT, M, "Quantity held; negative when short"),
                _col(
                    "average_cost",
                    FLOAT,
                    M,
                    "Average cost per unit in USD of the costed acquisitions held; null when "
                    "none carried a cost or the position is not long",
                ),
                _col("close", FLOAT, M, "Close of the session `date`, null without a Bar"),
                _col("value", FLOAT, M, "quantity * close in USD, null without a Bar"),
                _col("source", STR, A, "Source the close came from"),
            ),
            rows=_position_rows,
        ),
        OwnedDataset(
            name="portfolio_value",
            description=(
                "Each of your Portfolios' value in USD at the end of each date in the range, "
                "its positions valued as `positions` values them. A date on which any open "
                "position has no close has a null value, never a partial sum, and `unpriced` "
                "counts those positions. A Portfolio has no row before its first Trade not "
                "voided, rather than a value of zero."
            ),
            params=ValueParams,
            columns=(
                _col("date", DATE, T, "Date valued"),
                _col("portfolio", STR, E, "Portfolio name"),
                _col("value", FLOAT, M, "Sum of quantity * close in USD; null if any unpriced"),
                _col("positions", INT, M, "Open positions: Instruments held at a nonzero quantity"),
                _col("unpriced", INT, M, "Open positions with no close on the date"),
            ),
            rows=_value_rows,
        ),
    )
}


def lookup(name: str) -> AnyDataset:
    try:
        return DATASETS[name]
    except KeyError:
        raise UnknownDataset(f"no Dataset {name!r}; known: {', '.join(DATASETS)}") from None


def describe() -> list[DatasetView]:
    return [d.view() for d in DATASETS.values()]


_PANDAS_DTYPES = {
    ColumnType.STR: "string",
    ColumnType.FLOAT: "float64",
    ColumnType.INT: "Int64",
    ColumnType.BOOL: "boolean",
}


async def load(
    client: WoodglueClient,
    name: str,
    /,
    *,
    namespace: str = DEFAULT_NAMESPACE,
    **params: Any,
) -> pd.DataFrame:
    """Read a Dataset over JSON-RPC into a pandas DataFrame with its column types applied.

    Async, because `WoodglueClient.call` is; a sync caller such as Streamlit wraps it in
    `asyncio.run`. Calls `datasets` for the column types, then
    `frame`. A `date` column becomes naive `datetime64` at midnight and a `datetime` column
    UTC-aware `datetime64`, so both chart and resample directly; a nullable `int` or `bool`
    column uses pandas' nullable dtype. `namespace` is the method prefix the fragment is
    mounted under. A JSON-RPC error raises `woodglue.rpc_errors.WoodglueRpcError`.

    Needs pandas, from the `ui` extra.
    """
    described: list[DatasetView] = await client.call(
        f"{namespace}:datasets", return_type=list[DatasetView]
    )
    frame: FrameData = await client.call(
        f"{namespace}:frame", return_type=FrameData, dataset=name, params=params
    )
    return typed_frame(frame, columns_of(described, name))


def columns_of(described: Iterable[DatasetView], name: str) -> list[Column]:
    """The columns `described` gives Dataset `name`, none when it is not listed."""
    return next((d.columns for d in described if d.name == name), list[Column]())


def typed_frame(frame: FrameData, columns: Iterable[Column]) -> pd.DataFrame:
    """`frame` as a pandas DataFrame with `columns`' types applied, as `load` describes.

    Needs pandas, from the `ui` or `notebook` extra.
    """
    import pandas as pd

    df = frame.pd.frame()
    for column in columns:
        if column.name not in df.columns:
            continue
        values = cast("pd.Series", df[column.name])
        if column.type is ColumnType.DATE:
            df[column.name] = pd.to_datetime(values, format="ISO8601")
        elif column.type is ColumnType.DATETIME:
            df[column.name] = pd.to_datetime(values, format="ISO8601", utc=True)
        else:
            df[column.name] = values.astype(_PANDAS_DTYPES[column.type])
    return df
