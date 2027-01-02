"""The portable form of a Portfolio: a versioned JSON envelope for moving it between instances.

Implements ADR-0011. A Portable Portfolio carries what a Portfolio holds, its name, kind and
custodian and its standing Trades, and nothing an instance assigns: no Portfolio or Trade id, no
owner, no voided Trade. It is not a system of record, which is a `Backup`, and not a Snapshot,
since it captures no prices.

Each Trade names its Instrument by Instrument Id, which is portable because it is immutable and
readable (ADR-0004). Beside it are a fallback for an instance that does not hold that Id: the
symbol the Instrument's Identity Source calls it now, with that source, and its CoinGecko id and
anchor FIGI when it has them. The symbol is not identity; an importer resolves by Id first.

`cointoss.app`'s `export_portfolio` builds one from the store; the models here are the format,
shared with import, and a field that is absent here is absent from the JSON rather than `null`.
`ImportOutcome` is what `import_portfolio` answers, here so a client, an Extension included,
can type it without importing `cointoss.app`.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import UTC, date, datetime
from typing import Any, ClassVar, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    SerializationInfo,
    SerializerFunctionWrapHandler,
    field_serializer,
    field_validator,
    model_serializer,
)

from cointoss.instrument import (
    ExternalReference,
    Instrument,
    InstrumentId,
    Source,
    TickerRecord,
)
from cointoss.portfolio import (
    Portfolio,
    PortfolioKind,
    Trade,
    TradeKind,
    check_cost,
    check_quantity,
)
from cointoss.prices import as_utc

__all__ = [
    "PORTABLE_VERSION",
    "ImportOutcome",
    "PortableHeader",
    "PortableInstrument",
    "PortablePortfolio",
    "PortableTrade",
    "Remapping",
    "portable_instrument",
    "to_portable",
]

PORTABLE_VERSION = 1
"""The `cointoss_portfolio_version` this module writes and reads."""


class _Portable(BaseModel):
    """Frozen, refusing unknown fields, so a misspelt key in a hand-edited file is an error."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid")


class _OmitsNone(_Portable):
    """Leaves out an optional field that is None, rather than writing it as `null`."""

    @model_serializer(mode="wrap")
    def _omit_none(
        self, handler: SerializerFunctionWrapHandler, _info: SerializationInfo
    ) -> dict[str, Any]:
        return {k: v for k, v in handler(self).items() if v is not None}


class PortableHeader(_Portable):
    """A Portfolio as it travels: what it is called and what kind, never who owns it."""

    name: str
    kind: PortfolioKind
    custodian: str | None = None


class PortableInstrument(_OmitsNone):
    """The Instrument a Trade is in: its Id, and what to resolve it by where the Id is unknown.

    `symbol` is the Identity Source's current ticker, or the Id's symbol component when that
    source has recorded none; `source` is the Identity Source either way.
    """

    id: InstrumentId
    symbol: str
    source: Source
    coingecko_id: str | None = None
    figi: str | None = None


class PortableTrade(_OmitsNone):
    """A standing Trade, without the ids its instance gave it or its Portfolio."""

    instrument: PortableInstrument
    traded_at: datetime
    quantity: float
    kind: TradeKind
    cost: float | None = None
    note: str | None = None

    @field_validator("traded_at")
    @classmethod
    def _in_utc(cls, value: datetime) -> datetime:
        return as_utc(value)

    @field_serializer("traded_at", when_used="json")
    def _offset(self, value: datetime) -> str:
        """ISO 8601 with a `+00:00` offset, as `datetime.isoformat` writes it, not pydantic's `Z`."""
        return value.isoformat()

    @field_validator("quantity")
    @classmethod
    def _nonzero(cls, value: float) -> float:
        return check_quantity(value)

    @field_validator("cost")
    @classmethod
    def _cost(cls, value: float | None) -> float | None:
        return None if value is None else check_cost(value)


class PortablePortfolio(_Portable):
    """The envelope: a format version, one Portfolio, and its standing Trades in trade order."""

    cointoss_portfolio_version: Literal[1] = PORTABLE_VERSION
    portfolio: PortableHeader
    trades: list[PortableTrade]


def portable_instrument(instrument: Instrument) -> PortableInstrument:
    """`instrument` as a Trade names it in a Portable Portfolio."""
    tickers = instrument.ticker_history_from(instrument.identity_source)
    return PortableInstrument(
        id=instrument.id,
        symbol=tickers[-1].symbol if tickers else instrument.id.symbol,
        source=instrument.identity_source,
        coingecko_id=instrument.provider_id(Source.COINGECKO),
        figi=next((r.value for r in instrument.references if r.is_anchor_figi), None),
    )


def to_portable(
    portfolio: Portfolio, trades: Iterable[Trade], instruments: Mapping[InstrumentId, Instrument]
) -> PortablePortfolio:
    """`portfolio` with its `trades`, voided ones dropped, as a Portable Portfolio.

    `instruments` holds at least every Instrument a standing Trade names, by the Id the Trade
    carries; the Trades come in the order given.
    """
    standing = [t for t in trades if not t.voided]
    named = {i: portable_instrument(instruments[i]) for i in {t.instrument_id for t in standing}}
    return PortablePortfolio(
        portfolio=PortableHeader(
            name=portfolio.name, kind=portfolio.kind, custodian=portfolio.custodian
        ),
        trades=[
            PortableTrade(
                instrument=named[t.instrument_id],
                traded_at=t.traded_at,
                quantity=t.quantity,
                kind=t.kind,
                cost=t.cost,
                note=t.note,
            )
            for t in standing
        ],
    )


## Tests


def _instrument(
    instrument_id: str,
    identity_source: Source,
    tickers: Iterable[tuple[Source, str, int]] = (),
    references: Iterable[ExternalReference] = (),
) -> Instrument:
    """An Instrument with Ticker History `(source, symbol, year it began)`, each ending the next."""
    iid = InstrumentId(instrument_id)
    by_year = sorted(tickers, key=lambda t: t[2])
    history = [
        TickerRecord(
            source,
            symbol,
            iid.scope,
            date(year, 1, 1),
            next((date(y, 1, 1) for s, _, y in by_year if s is source and y > year), None),
        )
        for source, symbol, year in by_year
    ]
    return Instrument(
        id=iid,
        type=iid.type,
        scope=iid.scope,
        symbol=iid.symbol,
        mint_seq=1,
        minted_at=date(2020, 1, 1),
        identity_source=identity_source,
        price_sources=(identity_source,),
        references=list(references),
        ticker_history=history,
    )


_PORTFOLIO = Portfolio(id=7, owner="usr_alice", name="main", kind=PortfolioKind.REAL)


def _trade(instrument_id: str, quantity: float, **kwargs: Any) -> Trade:
    return Trade(
        id=1,
        portfolio_id=_PORTFOLIO.id,
        instrument_id=InstrumentId(instrument_id),
        traded_at=datetime(2024, 3, 1, 12, tzinfo=UTC),
        quantity=quantity,
        kind=TradeKind.REAL,
        **kwargs,
    )


def test_the_envelope_carries_standing_trades_and_omits_what_is_unknown() -> None:
    btc = _instrument(
        "crypto.native.btc",
        Source.COINGECKO,
        [(Source.COINGECKO, "BTC", 2020), (Source.YAHOO, "BTC-USD", 2021)],
        [ExternalReference.provider_id("coingecko", "bitcoin")],
    )
    aapl = _instrument(
        "stock.us.aapl",
        Source.YAHOO,
        [(Source.YAHOO, "AAPL", 2020)],
        [
            ExternalReference.composite_figi("BBG000B9XRY4"),
            ExternalReference.share_class_figi("BBG001S5N8V8"),
        ],
    )
    trades = [
        _trade("crypto.native.btc", 0.5, cost=15_000.0, note="first"),
        _trade("stock.us.aapl", 3.0),
        _trade("crypto.native.btc", 9.0, voided_at=datetime(2024, 3, 2, tzinfo=UTC)),
    ]

    portable = to_portable(_PORTFOLIO, trades, {btc.id: btc, aapl.id: aapl})

    assert portable.model_dump(mode="json") == {
        "cointoss_portfolio_version": 1,
        "portfolio": {"name": "main", "kind": "real", "custodian": None},
        "trades": [
            {
                "instrument": {
                    "id": "crypto.native.btc",
                    "symbol": "BTC",
                    "source": "coingecko",
                    "coingecko_id": "bitcoin",
                },
                "traded_at": "2024-03-01T12:00:00+00:00",
                "quantity": 0.5,
                "kind": "real",
                "cost": 15_000.0,
                "note": "first",
            },
            {
                "instrument": {
                    "id": "stock.us.aapl",
                    "symbol": "AAPL",
                    "source": "yahoo",
                    "figi": "BBG000B9XRY4",
                },
                "traded_at": "2024-03-01T12:00:00+00:00",
                "quantity": 3.0,
                "kind": "real",
            },
        ],
    }
    assert PortablePortfolio.model_validate_json(portable.model_dump_json()) == portable


def test_the_symbol_is_the_identity_sources_current_ticker_else_the_ids() -> None:
    renamed = _instrument(
        "stock.us.fb", Source.YAHOO, [(Source.YAHOO, "FB", 2012), (Source.YAHOO, "META", 2022)]
    )
    assert (portable_instrument(renamed).symbol, portable_instrument(renamed).source) == (
        "META",
        Source.YAHOO,
    )
    # A ticker from another source is not the Identity Source's account of the Instrument.
    elsewhere = _instrument(
        "crypto.native.neo", Source.COINGECKO, [(Source.YAHOO, "NEO-USD", 2021)]
    )
    assert portable_instrument(elsewhere).symbol == "NEO"
    unnamed = _instrument("crypto.eth.usdc_circle", Source.COINGECKO)
    assert (portable_instrument(unnamed).symbol, portable_instrument(unnamed).source) == (
        "USDC",
        Source.COINGECKO,
    )


def test_an_envelope_of_another_version_or_with_an_unknown_field_is_refused() -> None:
    header = {"name": "main", "kind": "paper"}
    envelopes: list[dict[str, Any]] = [
        {"cointoss_portfolio_version": 2, "portfolio": header, "trades": []},
        {"cointoss_portfolio_version": 1, "portfolio": {**header, "owner": "x"}, "trades": []},
    ]
    for envelope in envelopes:
        try:
            PortablePortfolio.model_validate(envelope)
            raise AssertionError(f"{envelope} should be refused")
        except ValueError:
            pass


class Remapping(BaseModel):
    """An Instrument Id a Portable Portfolio named, and the Id this instance resolved it to."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    file_id: InstrumentId
    target_id: InstrumentId


class ImportOutcome(BaseModel):
    """What `import_portfolio` created: the Portfolio, its Trades, and each Id it remapped.

    `remapped` holds every distinct pair whose Ids differ, in the order the file first names
    them; an Instrument adopted under the file's own Id is not listed.
    """

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    portfolio: Portfolio
    trades: list[Trade]
    remapped: list[Remapping]
