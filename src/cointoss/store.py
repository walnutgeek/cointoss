"""The SQLite store: one database file, opened safely, versioned explicitly.

Implements ADR-0008. This is the only module in cointoss that touches SQL. Every table is a
`lythonic.state.DbModel` with a surrogate integer primary key and `(AK)` on its natural key,
and `Schema` assembles them.

`lythonic.state` issues no pragmas -- `open_sqlite_db` is a bare `sqlite3.connect` -- so the
`REFERENCES` clauses its DDL generates are documentation rather than constraints, and the
default rollback journal gives none of the reader concurrency the layout assumes. `Store`
therefore opens its own connection and sets `foreign_keys` and `journal_mode` itself.

`DbFile.check()` carries a `TODO` where migration belongs, so the version lives here instead:
a `SchemaVersion` row records what wrote the file, and opening compares it against
`SCHEMA_VERSION`. Equal proceeds, older migrates through `MIGRATIONS` in order, newer is
refused -- an old binary must not write into a file it does not understand. Before an older
file is touched it is copied aside, next to itself, so a failed or wrong step can be undone.

Every table is classified durable or rebuildable in `TABLES`, because only durable tables ever
need a migration written: bars, corporate actions, restatements and run logs can be dropped and
re-fetched, while definitions, revisions and the instrument registry have no source to
re-derive them from.

The identity tables are the first domain tables here. `Instrument`, `InstrumentReference` and
`TickerRecord` are decomposed into rows rather than kept as a payload on the Instrument,
because resolution by reference and resolution by symbol both query them directly. Mint order
is what makes them durable: ids are minted from the first symbol seen in `mint_seq` order, so a
registry rehydrated from these rows must remint nothing.

Later tickets add their tables to `TABLES` and nothing else changes.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Any, NamedTuple, Self

from lythonic.exposure import ExposureMatrix
from lythonic.state import DbModel, Schema, execute_sql
from lythonic.symmetric import SymmetricMatrix
from lythonic.universe import Universe
from pydantic import Field
from typing_extensions import override

from cointoss.instrument import (
    AmbiguousSymbol,
    ExternalReference,
    FigiResolution,
    Instrument,
    InstrumentId,
    InstrumentRegistry,
    InstrumentType,
    ReferenceKind,
    Scope,
    Source,
    SupersessionCycle,
    TickerRecord,
    normalize_symbol,
)
from cointoss.portfolio import (
    Portfolio,
    PortfolioKind,
    PortfolioPosition,
    Trade,
    TradeKind,
    UserId,
    derive_positions,
)
from cointoss.prices import (
    Bar,
    CorporateAction,
    CorporateActionKind,
    Restatement,
    as_utc,
    detect_restatements,
    is_provisional,
)
from cointoss.risk import (
    CovarianceSeries,
    DateOccupied,
    DeclaredCovariance,
    Estimator,
    ReturnFrequency,
    RiskModel,
    RiskModelRevision,
    RiskParameters,
)
from cointoss.series import (
    DatedMatrix,
    DatedUniverse,
    EntryOrder,
    ExposureSemantics,
    ExposureSeries,
    NotYetStarted,
    UniverseSeries,
)
from cointoss.universe import (
    EvaluationRun,
    Listing,
    MemberRole,
    RuleKind,
    RunOutcome,
    UniverseDefinition,
    UniverseDefinitionRevision,
    UniverseMemberRecord,
    UniverseParameters,
    UnknownRevision,
    resolved_members,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

log = logging.getLogger(__name__)


__all__ = [
    "INDEXES",
    "MIGRATIONS",
    "SCHEMA",
    "SCHEMA_VERSION",
    "TABLES",
    "BarRow",
    "CorporateActionRow",
    "CovarianceEntryRow",
    "DuplicatePortfolio",
    "EvaluationRunRow",
    "ExposureEntryRow",
    "Index",
    "InstrumentReferenceRow",
    "InstrumentRow",
    "Migration",
    "MigrationGap",
    "Persistence",
    "PortfolioRow",
    "RestatementRow",
    "RiskModelRevisionRow",
    "RiskModelRow",
    "SchemaTooNew",
    "SchemaVersion",
    "Store",
    "StoreError",
    "UnknownInstrument",
    "UnknownUniverse",
    "TickerRecordRow",
    "TooManyRows",
    "TradeAlreadyVoided",
    "TradeRow",
    "UnknownPortfolio",
    "UnknownTrade",
    "backup_database",
    "UniverseDefinitionRow",
    "UniverseEntryRow",
    "UniverseMemberRow",
    "UniverseMembershipRow",
    "UniverseRevisionRow",
    "BarRecord",
    "ClosePair",
    "MembershipInterval",
]


class StoreError(Exception):
    """Something is wrong with the database file itself, not with the data in it."""


class SchemaTooNew(StoreError):
    """The file was written by a newer schema than this build knows how to read."""


class MigrationGap(StoreError):
    """No ordered path of migration steps leads from the stored version to this one."""


class UnknownInstrument(StoreError):
    """A member pins an Instrument Id the store does not hold."""


class TooManyRows(StoreError):
    """A bulk read matched more rows than the caller's limit; `count` is how many it matched."""

    count: int
    limit: int

    def __init__(self, count: int, limit: int) -> None:
        super().__init__(f"{count} rows match, more than the limit of {limit}")
        self.count = count
        self.limit = limit


class UnknownUniverse(StoreError):
    """A Universe Definition name the store does not hold."""


class Persistence(StrEnum):
    """Whether a table's contents can be re-derived, per ADR-0008.

    Only `DURABLE` tables need a migration written. `REBUILDABLE` ones are re-fetchable from a
    source, so an awkward schema change drops and backfills them. `META` is the store's own
    bookkeeping.
    """

    DURABLE = "durable"
    REBUILDABLE = "rebuildable"
    META = "meta"


class SchemaVersion(DbModel["SchemaVersion"]):
    """One row per version this file has ever been at; the highest is the current one."""

    schema_version_id: int = Field(default=-1, description="(PK)")
    version: int = Field(description="(AK) Schema version the file was brought to")
    applied_at: datetime = Field(description="When the file reached this version")


class InstrumentRow(DbModel["InstrumentRow"]):
    """An Instrument's own fields. `instrument_id` is the minted slug, unique by constraint.

    The Python class is named for the row and the table for the entity, because
    `cointoss.instrument.Instrument` is the value type this row projects and the two must be
    distinguishable in this module.

    `scope` and `superseded_by` are stored as plain text: `Scope` and `InstrumentId` are `str`
    subclasses that `lythonic.types` does not register, and both parse back from their text.
    `price_sources` is comma-separated for the same reason -- there is no list column type.
    """

    instrument_row_id: int = Field(default=-1, description="(PK)")
    instrument_id: str = Field(description="(AK) Minted Instrument Id")
    type: InstrumentType = Field(description="Instrument type")
    scope: str = Field(description="Authority under which the symbol is unique")
    symbol: str = Field(description="Display symbol, as the Identity Source reports it")
    mint_seq: int = Field(description="Position in mint order, which ids depend on")
    minted_at: date = Field(description="Observation date the Instrument was minted from")
    identity_source: Source = Field(description="Source the display name and symbol come from")
    price_sources: str = Field(description="Ordered Price Sources, comma separated")
    name: str | None = Field(default=None, description="Display name")
    issuer_name: str | None = Field(default=None, description="Issuer, when a source reports one")
    figi_resolution: FigiResolution = Field(description="Outcome of the FIGI attempt")
    superseded_by: str | None = Field(default=None, description="Instrument Id that survives")

    @classmethod
    @override
    def get_table_name(cls) -> str:
        return "Instrument"


class InstrumentReferenceRow(DbModel["InstrumentReferenceRow"]):
    """One External Reference. A row rather than a payload, because identity queries it."""

    instrument_reference_id: int = Field(default=-1, description="(PK)")
    instrument: int = Field(
        description="(FK:Instrument.instrument_row_id)(AK) Instrument the reference identifies"
    )
    kind: ReferenceKind = Field(description="(AK) Kind of external identifier")
    value: str = Field(description="(AK) The identifier itself")
    qualifier: str = Field(description="(AK) Namespace: provider, chain, or empty for a FIGI")

    @classmethod
    @override
    def get_table_name(cls) -> str:
        return "InstrumentReference"


class TickerRecordRow(DbModel["TickerRecordRow"]):
    """One stretch of Ticker History, as reported by one source. `valid_to` null means current.

    The natural key ends at `valid_from`: one source cannot open two records for the same
    symbol on the same day, while two sources naming the asset differently, and two Instruments
    holding the same symbol over disjoint periods, are both expected.
    """

    ticker_record_id: int = Field(default=-1, description="(PK)")
    instrument: int = Field(
        description="(FK:Instrument.instrument_row_id)(AK) Instrument that held the symbol"
    )
    source: Source = Field(description="(AK) Source that reported the symbol")
    symbol: str = Field(description="(AK) Symbol as that source spells it")
    valid_from: date = Field(description="(AK) First date the record covers")
    scope: str = Field(description="Scope the symbol was reported under")
    valid_to: date | None = Field(default=None, description="First date it no longer covers")

    @classmethod
    @override
    def get_table_name(cls) -> str:
        return "TickerRecord"


class ExposureEntryRow(DbModel["ExposureEntryRow"]):
    """One dated entry of an Exposure Series, matrix and all.

    ADR-0008 stores a matrix whole rather than as one row per cell. The cross-cutting query
    that earns decomposition -- which universes held an instrument -- has no counterpart here;
    nobody asks which matrices had a given cell above a threshold, and an N-by-N matrix spread
    over N-squared-over-two rows per date is how a small database becomes a large one.

    The Series header repeats on every entry. There are few of them, and it keeps an entry
    self-describing: its declared semantics travel with the matrix they give meaning to.
    """

    exposure_entry_id: int = Field(default=-1, description="(PK)")
    series_name: str = Field(description="(AK) Exposure Series this entry belongs to")
    as_of: date = Field(description="(AK) Date the matrix came into force")
    targets: str = Field(description="Fixed Target axis, comma separated")
    semantics: ExposureSemantics = Field(description="Declared meaning of the values")
    rows_sum_to_one: bool = Field(description="Whether rows are constrained to sum to one")
    matrix: ExposureMatrix = Field(description="The matrix itself, stored whole as JSON")

    @classmethod
    @override
    def get_table_name(cls) -> str:
        return "ExposureEntry"


class RiskModelRow(DbModel["RiskModelRow"]):
    """A Risk Model's identity. Its recipe lives entirely in its revisions."""

    risk_model_id: int = Field(default=-1, description="(PK)")
    name: str = Field(description="(AK) Risk Model name")

    @classmethod
    @override
    def get_table_name(cls) -> str:
        return "RiskModel"


class RiskModelRevisionRow(DbModel["RiskModelRevisionRow"]):
    """One recorded edit to a Risk Model, holding the whole recipe in force after it.

    The revision log is persisted because a Covariance Series holds its Risk Model rather than
    merely naming it, and because ADR-0005's Revision Stamp is uninterpretable without the
    parameters it points at. `RiskParameters` is decomposed into columns rather than stored as
    a payload: it is a flat, closed set of five fields, and a stamp resolving to a recipe is
    the one thing a reader of an old entry actually needs to query.
    """

    risk_model_revision_id: int = Field(default=-1, description="(PK)")
    model: int = Field(description="(FK:RiskModel.risk_model_id)(AK) Model the edit belongs to")
    revision: int = Field(description="(AK) Position in the revision sequence")
    changed_at: date = Field(description="Date the edit was made")
    changed: str = Field(description="Fields the edit touched, comma separated")
    estimator: Estimator = Field(description="Estimator in force after the edit")
    universe: str | None = Field(default=None, description="Universe reference")
    lookback: int | None = Field(default=None, description="Lookback, in return periods")
    frequency: ReturnFrequency | None = Field(default=None, description="Return frequency")
    source: str | None = Field(default=None, description="Source, for an external estimator")

    @classmethod
    @override
    def get_table_name(cls) -> str:
        return "RiskModelRevision"


class CovarianceEntryRow(DbModel["CovarianceEntryRow"]):
    """One declared covariance: a matrix, a date, and the revision it was declared under.

    `revision` is ADR-0005's Revision Stamp. It is a plain integer rather than a foreign key to
    `RiskModelRevision`, because the pair `(model, revision)` already resolves there and a
    second path to the same fact is a second thing that can disagree.
    """

    covariance_entry_id: int = Field(default=-1, description="(PK)")
    model: int = Field(description="(FK:RiskModel.risk_model_id)(AK) Model that declared it")
    as_of: date = Field(description="(AK) Date the covariance is declared for")
    revision: int = Field(description="Risk Model revision it was produced under")
    matrix: SymmetricMatrix = Field(description="The matrix itself, stored whole as JSON")

    @classmethod
    @override
    def get_table_name(cls) -> str:
        return "CovarianceEntry"


class UniverseDefinitionRow(DbModel["UniverseDefinitionRow"]):
    """A Universe Definition's identity. Its recipe lives in its revisions and member rows."""

    universe_definition_id: int = Field(default=-1, description="(PK)")
    name: str = Field(description="(AK) Universe Definition name")

    @classmethod
    @override
    def get_table_name(cls) -> str:
        return "UniverseDefinition"


class UniverseRevisionRow(DbModel["UniverseRevisionRow"]):
    """One recorded edit to a Universe Definition.

    Only the rule is stored here. Inclusions and Exclusions are member rows, and the sets
    on `UniverseParameters` are their resolved projection -- storing both would be two places
    for one fact, and the member rows are the ones that carry provenance.

    `rule_kind` says which rule the revision holds, null for none, and is what a read goes by:
    the ranks are read only for a rank band and `listings` only for a Listing Rule.
    """

    universe_revision_id: int = Field(default=-1, description="(PK)")
    definition: int = Field(
        description="(FK:UniverseDefinition.universe_definition_id)(AK) Definition edited"
    )
    revision: int = Field(description="(AK) Position in the revision sequence")
    changed_at: date = Field(description="Date the edit was made")
    changed: str = Field(description="Fields the edit touched, comma separated")
    enter_rank: int | None = Field(default=None, description="Rank at which a member is admitted")
    exit_rank: int | None = Field(default=None, description="Rank past which a member is dropped")
    rule_kind: RuleKind | None = Field(default=None, description="Which rule the recipe holds")
    listings: str | None = Field(
        default=None, description="Lists a Listing Rule admits from, comma separated"
    )

    @classmethod
    @override
    def get_table_name(cls) -> str:
        return "UniverseRevision"


class UniverseMemberRow(DbModel["UniverseMemberRow"]):
    """One hand-pinned member, in the words it was typed in.

    Versioned by revision rather than by date -- the same interval trick as membership, one
    axis over -- so a revision need not copy the whole override set. Removal sets
    `removed_in_revision` instead of deleting, which is why the natural key carries
    `added_in_revision`: removing and re-adding one ticker is two records, not one rewritten.

    `instrument` is null while resolution has not succeeded. That null is the whole unresolved
    queue: there is no second table, because a second place to record the same fact is a second
    place for it to be wrong.
    """

    universe_member_id: int = Field(default=-1, description="(PK)")
    definition: int = Field(
        description="(FK:UniverseDefinition.universe_definition_id)(AK) Definition it belongs to"
    )
    role: MemberRole = Field(description="(AK) Whether the member is forced in or held out")
    source: Source = Field(description="(AK) Source the symbol was typed against")
    symbol_as_typed: str = Field(description="(AK) Symbol exactly as the researcher wrote it")
    added_in_revision: int = Field(description="(AK) Revision the member was added in")
    instrument: int | None = Field(
        default=None,
        description="(FK:Instrument.instrument_row_id) Instrument pinned at edit time",
    )
    removed_in_revision: int | None = Field(
        default=None, description="Revision the member was removed in"
    )

    @classmethod
    @override
    def get_table_name(cls) -> str:
        return "UniverseMember"


class UniverseEntryRow(DbModel["UniverseEntryRow"]):
    """One Universe Series entry: a date the membership changed, and the revision behind it.

    The intervals say who was a member; this says when the Series moved and under which recipe.
    Both are needed. An entry that only closed intervals, and a first entry with nobody in it,
    have no interval row of their own to carry a Revision Stamp or mark where the Series
    begins, so without this row "nothing qualified" would read as "not yet started". It is
    durable for the same reason the intervals are: hysteresis makes neither re-derivable.
    """

    universe_entry_id: int = Field(default=-1, description="(PK)")
    definition: int = Field(
        description="(FK:UniverseDefinition.universe_definition_id)(AK) Definition it belongs to"
    )
    as_of: date = Field(description="(AK) Date the membership changed")
    revision: int = Field(description="Definition revision the entry was produced under")

    @classmethod
    @override
    def get_table_name(cls) -> str:
        return "UniverseEntry"


class UniverseMembershipRow(DbModel["UniverseMembershipRow"]):
    """One Instrument's stretch inside a Universe Series. `valid_to` null means still a member.

    Half-open, `[valid_from, valid_to)`, so a member dropped on a date is absent on that date,
    matching `UniverseSeries.as_of`, whose entry is in force from its own date onward.
    """

    universe_membership_id: int = Field(default=-1, description="(PK)")
    definition: int = Field(
        description="(FK:UniverseDefinition.universe_definition_id)(AK) Definition it belongs to"
    )
    instrument: int = Field(description="(FK:Instrument.instrument_row_id)(AK) The member")
    valid_from: date = Field(description="(AK) First date the Instrument is a member")
    valid_to: date | None = Field(default=None, description="First date it no longer is")

    @classmethod
    @override
    def get_table_name(cls) -> str:
        return "UniverseMembership"


class EvaluationRunRow(DbModel["EvaluationRunRow"]):
    """One execution of a Universe Definition. Liveness, not truth: see `EvaluationRun`."""

    evaluation_run_id: int = Field(default=-1, description="(PK)")
    definition: int = Field(
        description="(FK:UniverseDefinition.universe_definition_id)(AK) Definition evaluated"
    )
    run_at: datetime = Field(description="(AK) When the job executed")
    revision: int = Field(description="Definition revision it ran under")
    source_asof: date = Field(description="Date of the source data the membership is for")
    outcome: RunOutcome = Field(description="Whether a Series entry was written")
    n_admitted: int = Field(description="Instruments that joined")
    n_dropped: int = Field(description="Instruments that left")
    n_unresolved: int = Field(description="Standing members with no Instrument to evaluate")

    @classmethod
    @override
    def get_table_name(cls) -> str:
        return "EvaluationRun"


class BarRow(DbModel["BarRow"]):
    """One session's prices for one Instrument, as one source last reported them.

    Source is part of the natural key rather than a tiebreak (ADR-0009), so two vendors
    disagreeing about a close each keep their row and the choice between them is made at read
    time through the Instrument's Price Sources.
    """

    bar_id: int = Field(default=-1, description="(PK)")
    instrument: int = Field(description="(FK:Instrument.instrument_row_id)(AK) Instrument priced")
    source: Source = Field(description="(AK) Source that reported the bar")
    bar_date: date = Field(description="(AK) Session date, in the venue's own calendar")
    close: float = Field(description="Close, the only price every source supplies")
    open: float | None = Field(default=None, description="Open, null for a close-only source")
    high: float | None = Field(default=None, description="High, null for a close-only source")
    low: float | None = Field(default=None, description="Low, null for a close-only source")
    adj_close: float | None = Field(default=None, description="Dividend-adjusted close")
    volume: float | None = Field(default=None, description="Traded volume")
    market_cap: float | None = Field(default=None, description="Market cap, where reported")
    fetched_at: datetime = Field(description="When the stored vintage was fetched")

    @classmethod
    @override
    def get_table_name(cls) -> str:
        return "Bar"


class CorporateActionRow(DbModel["CorporateActionRow"]):
    """One dividend or split, the only record of why a stored price history changed."""

    corporate_action_id: int = Field(default=-1, description="(PK)")
    instrument: int = Field(
        description="(FK:Instrument.instrument_row_id)(AK) Instrument the action applies to"
    )
    source: Source = Field(description="(AK) Source that reported the action")
    action_date: date = Field(description="(AK) First session at the new terms")
    kind: CorporateActionKind = Field(description="(AK) Dividend or split")
    value: float = Field(description="Amount per share for a dividend, ratio for a split")

    @classmethod
    @override
    def get_table_name(cls) -> str:
        return "CorporateAction"


class RestatementRow(DbModel["RestatementRow"]):
    """One field of a stored Bar a re-fetch changed with no Corporate Action to explain it."""

    restatement_id: int = Field(default=-1, description="(PK)")
    instrument: int = Field(
        description="(FK:Instrument.instrument_row_id)(AK) Instrument whose bar changed"
    )
    source: Source = Field(description="(AK) Source whose bar changed")
    bar_date: date = Field(description="(AK) Session date of the changed bar")
    field: str = Field(description="(AK) Bar field that changed")
    detected_at: datetime = Field(description="(AK) Fetch time of the vintage that changed it")
    old: float | None = Field(default=None, description="Value before the re-fetch")
    new: float | None = Field(default=None, description="Value after the re-fetch")

    @classmethod
    @override
    def get_table_name(cls) -> str:
        return "Restatement"


class UnknownPortfolio(StoreError):
    """A Portfolio id the store does not hold."""


class DuplicatePortfolio(StoreError):
    """The owner already holds a Portfolio of that name."""


class UnknownTrade(StoreError):
    """A Trade id the store does not hold."""


class TradeAlreadyVoided(StoreError):
    """A Void is final: voiding a voided Trade again would overwrite when it was retired."""


class PortfolioRow(DbModel["PortfolioRow"]):
    """A Portfolio and its owner.

    The owner is a woodglue User id held by value: Users live in woodglue's own database, which
    no foreign key here can reach.
    """

    portfolio_id: int = Field(default=-1, description="(PK)")
    owner: str = Field(description="(AK) woodglue User id of the owner")
    name: str = Field(description="(AK) Portfolio name, unique per owner")
    kind: PortfolioKind = Field(description="Real, paper or what-if")
    custodian: str | None = Field(default=None, description="Broker or wallet holding it")

    @classmethod
    @override
    def get_table_name(cls) -> str:
        return "Portfolio"


class TradeRow(DbModel["TradeRow"]):
    """One single-leg Trade, under the Instrument it was recorded against.

    No natural key: two identical fills at one moment are two Trades. A Void sets `voided_at`
    and nothing else, so the row stays as entered.
    """

    trade_id: int = Field(default=-1, description="(PK)")
    portfolio: int = Field(description="(FK:Portfolio.portfolio_id) Portfolio it belongs to")
    instrument: int = Field(description="(FK:Instrument.instrument_row_id) Instrument traded")
    traded_at: datetime = Field(description="When it was traded, in UTC")
    quantity: float = Field(description="Signed quantity: positive in, negative out")
    kind: TradeKind = Field(description="Provenance of the Trade")
    cost: float | None = Field(default=None, description="Total USD paid or received")
    note: str | None = Field(default=None, description="Free-text note")
    voided_at: datetime | None = Field(default=None, description="When it was voided")

    @classmethod
    @override
    def get_table_name(cls) -> str:
        return "Trade"


# Every table in the database, with the classification that decides whether a schema change
# must migrate it or may drop and backfill it. Later tickets add their tables here; this
# mapping is both the schema and the ADR-0008 classification, so the two cannot drift.
TABLES: dict[type[DbModel[Any]], Persistence] = {
    SchemaVersion: Persistence.META,
    InstrumentRow: Persistence.DURABLE,
    InstrumentReferenceRow: Persistence.DURABLE,
    TickerRecordRow: Persistence.DURABLE,
    UniverseDefinitionRow: Persistence.DURABLE,
    UniverseRevisionRow: Persistence.DURABLE,
    UniverseMemberRow: Persistence.DURABLE,
    UniverseEntryRow: Persistence.DURABLE,
    UniverseMembershipRow: Persistence.DURABLE,
    EvaluationRunRow: Persistence.REBUILDABLE,
    ExposureEntryRow: Persistence.DURABLE,
    RiskModelRow: Persistence.DURABLE,
    RiskModelRevisionRow: Persistence.DURABLE,
    CovarianceEntryRow: Persistence.DURABLE,
    BarRow: Persistence.REBUILDABLE,
    CorporateActionRow: Persistence.REBUILDABLE,
    RestatementRow: Persistence.REBUILDABLE,
    PortfolioRow: Persistence.DURABLE,
    TradeRow: Persistence.DURABLE,
}

SCHEMA = Schema(list(TABLES))


class Index(NamedTuple):
    """A secondary index, and the table it needs in the schema before it can be created."""

    table: str
    ddl: str


# The alternative keys lead with the Instrument, so neither supports a lookup that starts from
# what the caller actually has: a symbol, or an external identifier. These do. Membership is
# the same shape: its key leads with the Definition then the Instrument, while a point read
# starts from a Definition and a date.
#
# `universes_containing` starts from an Instrument alone, which neither membership index leads
# with.
#
# Supersession is chased forwards through the Instrument's alternative key, but gathering
# everything superseded into a survivor walks `superseded_by` backwards, which nothing else
# indexes.
INDEXES: tuple[Index, ...] = (
    Index(
        "Instrument",
        "CREATE INDEX IF NOT EXISTS Instrument_by_superseded_by ON Instrument (superseded_by)",
    ),
    Index(
        "TickerRecord",
        "CREATE INDEX IF NOT EXISTS TickerRecord_by_symbol "
        "ON TickerRecord (source, symbol, valid_from)",
    ),
    Index(
        "InstrumentReference",
        "CREATE INDEX IF NOT EXISTS InstrumentReference_by_value "
        "ON InstrumentReference (kind, value, qualifier)",
    ),
    Index(
        "UniverseMembership",
        "CREATE INDEX IF NOT EXISTS UniverseMembership_by_date "
        "ON UniverseMembership (definition, valid_from, valid_to)",
    ),
    Index(
        "UniverseMembership",
        "CREATE INDEX IF NOT EXISTS UniverseMembership_by_instrument "
        "ON UniverseMembership (instrument, valid_from, valid_to)",
    ),
    # Trade has no alternative key, so nothing else leads with its Portfolio.
    Index("Trade", "CREATE INDEX IF NOT EXISTS Trade_by_portfolio ON Trade (portfolio, traded_at)"),
)

SCHEMA_VERSION = 3

# The ids of every Instrument superseded, directly or through a chain, into the survivor bound
# as the parameter, and the survivor's own. Seeded with the bare id rather than its row, since
# `superseded_by` may name a survivor not yet stored. Walks `superseded_by` backwards; UNION
# rather than UNION ALL keeps a cycle from recursing forever.
_FAMILY_CTE = (
    "WITH RECURSIVE family(instrument_id) AS (SELECT ? UNION "
    "SELECT i.instrument_id FROM Instrument i JOIN family f ON i.superseded_by = f.instrument_id)"
)


def _fold_cte(survivors: int | None = None) -> str:
    """The CTE pairing each stored Instrument's row with its survivor's row and its mint order.

    The bulk reads behind Datasets fold every row they touch, so they chase every chain at once
    rather than one Instrument at a time. `chase` walks forwards along `superseded_by` as in
    `members_at`; a member is paired only with a stored, unsuperseded end, so a chain that
    cycles or ends at an Instrument not stored pairs with nothing (see `_broken_chains`).
    `survivors` is how many survivor row ids the CTE takes as parameters to narrow to, so a read
    for a few Instruments seeks their bars rather than visiting every one. MATERIALIZED because
    a read uses `fold` more than once and it must be computed once.
    """
    narrow = "" if survivors is None else f" AND s.instrument_row_id IN ({_marks(survivors)})"
    return (
        "WITH RECURSIVE chase(member, current) AS ("
        "SELECT instrument_id, instrument_id FROM Instrument UNION "
        "SELECT c.member, i.superseded_by FROM chase c "
        "JOIN Instrument i ON i.instrument_id = c.current WHERE i.superseded_by IS NOT NULL), "
        "fold(member_row, survivor_row, mint_seq) AS MATERIALIZED ("
        "SELECT m.instrument_row_id, s.instrument_row_id, m.mint_seq FROM chase c "
        "JOIN Instrument m ON m.instrument_id = c.member "
        f"JOIN Instrument s ON s.instrument_id = c.current WHERE s.superseded_by IS NULL{narrow})"
    )


def _marks(n: int) -> str:
    """`n` comma-separated SQL parameter marks.

    >>> _marks(3)
    '?, ?, ?'
    """
    return ", ".join("?" * n)


# A Bar's position in its survivor's Price Sources, 0 when the source is not among them. The
# commas around both sides keep one source name from matching inside another.
_SOURCE_RANK = "instr(',' || s.price_sources || ',', ',' || b.source || ',')"

# The session a Bar `b` closes, its stamped date less its source's Session Offset (ADR-0009).
_SESSION_DATE = (
    "CASE b.source "
    + "".join(
        f"WHEN '{s.value}' THEN date(b.bar_date, '-{s.session_offset} days') "
        for s in Source
        if s.session_offset
    )
    + "ELSE b.bar_date END"
)
_MAX_SESSION_OFFSET = max(s.session_offset for s in Source)


class BarRecord(NamedTuple):
    """One resolved Bar from a bulk read, under its survivor's id and current symbol."""

    bar_date: date
    instrument_id: InstrumentId
    symbol: str
    source: Source
    open: float | None
    high: float | None
    low: float | None
    close: float
    adj_close: float | None
    volume: float | None
    market_cap: float | None
    fetched_at: datetime


class ClosePair(NamedTuple):
    """Two consecutive stored closes of one Instrument from one source."""

    bar_date: date
    instrument_id: InstrumentId
    symbol: str
    source: Source
    prev_date: date
    prev_close: float
    close: float


class MembershipInterval(NamedTuple):
    """One survivor's stretch in a universe, `[valid_from, valid_to)`; `valid_to` None is open."""

    universe: str
    instrument_id: InstrumentId
    symbol: str
    valid_from: date
    valid_to: date | None


def _rule_of(row: UniverseRevisionRow) -> dict[str, Any]:
    """The `UniverseParameters` fields a stored revision's rule fills, by its `rule_kind`."""
    match row.rule_kind:
        case RuleKind.RANK_BAND:
            return {"enter_rank": row.enter_rank, "exit_rank": row.exit_rank}
        case RuleKind.LISTING:
            return {"listings": frozenset(Listing(v) for v in (row.listings or "").split(",") if v)}
        case None:
            return {}


class Migration(NamedTuple):
    """One ordered step, bringing a file up to `to_version`."""

    to_version: int
    apply: Callable[[sqlite3.Connection], None]


def _add_portfolio_tables(conn: sqlite3.Connection) -> None:
    """Version 2 adds `Portfolio` and `Trade`, and changes no existing table.

    Opening creates absent tables before it migrates, so on a store opened with the shipped
    schema both already exist; the step creates them itself so it does not rely on that order.
    """
    existing = {
        row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    for table in (PortfolioRow, TradeRow):
        if table.get_table_name() not in existing:
            conn.execute(table.create_ddl())
    conn.commit()


def _add_rule_kind(conn: sqlite3.Connection) -> None:
    """Version 3 adds `rule_kind` and `listings` to `UniverseRevision` (ADR-0007, 2026-11-28).

    Every revision written before it is a rank band or no rule, told apart by `enter_rank`. A
    column already present is left alone, for a file whose table was created at version 3.
    """
    table = UniverseRevisionRow.get_table_name()
    columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    if "rule_kind" not in columns:
        kinds = ", ".join(f"'{k.value}'" for k in RuleKind)
        conn.execute(
            f"ALTER TABLE {table} ADD COLUMN rule_kind TEXT CHECK (rule_kind IN ({kinds}))"
        )
        conn.execute(
            f"UPDATE {table} SET rule_kind = ? WHERE enter_rank IS NOT NULL",
            (RuleKind.RANK_BAND.value,),
        )
    if "listings" not in columns:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN listings TEXT")
    conn.commit()


# Ordered. Append steps with strictly increasing `to_version` as the schema changes, and raise
# `SCHEMA_VERSION` to match.
MIGRATIONS: list[Migration] = [
    Migration(2, _add_portfolio_tables),
    Migration(3, _add_rule_kind),
]


def backup_database(source: Path, target: Path) -> int | None:
    """Copy the database at `source` into `target` with SQLite's online backup API.

    The copy is one consistent read of `source`, including what its WAL holds, while other
    connections go on writing. `source` is opened read-only, so it is neither created, migrated
    nor written. Returns the copy's schema version, None if it records none.
    """
    src = sqlite3.connect(f"{source.absolute().as_uri()}?mode=ro", uri=True)
    try:
        dst = sqlite3.connect(target)
        try:
            src.backup(dst)
            cursor = dst.cursor()
            try:
                execute_sql(cursor, f"SELECT max(version) FROM {SchemaVersion.get_table_name()}")
            except sqlite3.OperationalError:
                return None
            (version,) = cursor.fetchone()
            return version
        finally:
            dst.close()
    finally:
        src.close()


class Store:
    """The cointoss database, opened on a path and owning its connection.

    Opening creates whatever the schema needs and leaves the file at `version`, so there is no
    separate setup step. Use it as a context manager; the connection stays open until `close`,
    because a single owned connection is what makes the per-connection pragmas meaningful.

    `schema`, `version` and `migrations` are parameters rather than constants so that a test
    can drive the same open-and-check logic over a schema of its own.
    """

    path: Path
    conn: sqlite3.Connection
    schema: Schema
    version: int
    migrations: list[Migration]
    migration_backup: Path | None
    """The copy taken before this open migrated the file, None if it did not migrate."""

    def __init__(
        self,
        path: Path,
        *,
        schema: Schema = SCHEMA,
        version: int = SCHEMA_VERSION,
        migrations: list[Migration] | None = None,
    ) -> None:
        self.path = path
        self.schema = schema
        self.version = version
        self.migrations = MIGRATIONS if migrations is None else migrations
        self.migration_backup = None
        self.conn = self._connect()
        try:
            # Before creating tables, so the copy is the file exactly as the older build left it.
            self._back_up_before_migrating()
            self._create_missing_tables()
            self._create_indexes()
            self._check_version()
        except BaseException:
            self.conn.close()
            raise

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path)
        cursor = conn.cursor()
        # Neither pragma is set by lythonic. `foreign_keys` is per-connection and off by
        # default; `journal_mode` persists in the file but costs nothing to re-assert.
        execute_sql(cursor, "PRAGMA foreign_keys = ON")
        execute_sql(cursor, "PRAGMA journal_mode = WAL")
        cursor.close()
        return conn

    def _existing_tables(self) -> set[str]:
        cursor = self.conn.cursor()
        execute_sql(cursor, "SELECT name FROM sqlite_master WHERE type = 'table'")
        return {row[0] for row in cursor.fetchall()}

    def _create_missing_tables(self) -> None:
        # `Schema.create_tables` issues unconditional CREATE TABLE, which fails on reopen, so
        # the store creates only what is absent.
        existing = self._existing_tables()
        cursor = self.conn.cursor()
        for table in self.schema.tables:
            if table.get_table_name() not in existing:
                execute_sql(cursor, table.create_ddl())
        self.conn.commit()

    def _create_indexes(self) -> None:
        cursor = self.conn.cursor()
        for index in INDEXES:
            if index.table in self.schema.table_map:
                execute_sql(cursor, index.ddl)
        self.conn.commit()

    def _stored_version(self) -> int | None:
        if SchemaVersion.get_table_name() not in self._existing_tables():
            return None
        rows = SchemaVersion.select(self.conn)
        return max((row.version for row in rows), default=None)

    def _record_version(self, version: int) -> None:
        SchemaVersion(version=version, applied_at=datetime.now(UTC)).save(self.conn)
        self.conn.commit()

    def _check_version(self) -> None:
        stored = self._stored_version()
        if stored is None:
            self._record_version(self.version)
        elif stored > self.version:
            raise SchemaTooNew(
                f"{self.path} is at schema version {stored}, this build reads {self.version}"
            )
        elif stored < self.version:
            self._migrate(stored)

    def _back_up_before_migrating(self) -> None:
        stored = self._stored_version()
        if stored is None or stored >= self.version:
            return
        # Raises `MigrationGap` first, so a refused open leaves no copy behind.
        self._steps(stored)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        target = self.path.with_name(f"{self.path.name}.v{stored}-{stamp}.bak")
        backup_database(self.path, target)
        log.info(
            "%s is at schema version %d; copied to %s before migrating", self.path, stored, target
        )
        self.migration_backup = target

    def _migrate(self, stored: int) -> None:
        for step in self._steps(stored):
            step.apply(self.conn)
            self._record_version(step.to_version)

    def _steps(self, stored: int) -> list[Migration]:
        """The steps from `stored` to `version` in order, or `MigrationGap` if they fall short."""
        steps = sorted(
            (m for m in self.migrations if stored < m.to_version <= self.version),
            key=lambda m: m.to_version,
        )
        if not steps or steps[-1].to_version != self.version:
            reached = [m.to_version for m in steps]
            raise MigrationGap(
                f"{self.path} is at schema version {stored} and this build is at "
                f"{self.version}, but the steps available reach {reached}"
            )
        return steps

    # -- Identity --

    def save_instrument(self, instrument: Instrument) -> None:
        """Write an Instrument and replace its External References and Ticker History.

        Idempotent on the Instrument Id. The child rows are rewritten wholesale rather than
        diffed: absorbing an Observation closes an open Ticker History record in place, and
        neither a reference nor a ticker record has an identity outside its Instrument.
        """
        row = self._instrument_row(instrument.id)
        fields = self._instrument_fields(instrument)
        row = InstrumentRow(**fields) if row is None else row.model_copy(update=fields)
        row.save(self.conn)
        pk = row.instrument_row_id
        InstrumentReferenceRow.delete(self.conn, instrument=pk)
        TickerRecordRow.delete(self.conn, instrument=pk)
        for ref in instrument.references:
            InstrumentReferenceRow(
                instrument=pk, kind=ref.kind, value=ref.value, qualifier=ref.qualifier
            ).save(self.conn)
        for record in instrument.ticker_history:
            TickerRecordRow(
                instrument=pk,
                source=record.source,
                symbol=record.symbol,
                scope=str(record.scope),
                valid_from=record.valid_from,
                valid_to=record.valid_to,
            ).save(self.conn)
        self.conn.commit()

    def save_instruments(self, instruments: Iterable[Instrument]) -> None:
        """Write several Instruments. Supersession targets need not be saved first."""
        for instrument in instruments:
            self.save_instrument(instrument)

    def load_instrument(self, instrument_id: InstrumentId | str) -> Instrument | None:
        """Load one Instrument exactly as stored, Supersession unfolded.

        The stored `superseded_by` is handed back as it is, because the rehydrated registry
        needs the relation itself; `resolve_symbol` is the read that folds it.
        """
        row = self._instrument_row(instrument_id)
        return None if row is None else self._instrument_from(row)

    def load_instruments(self) -> list[Instrument]:
        """Every stored Instrument in mint order, superseded ones included."""
        rows = sorted(InstrumentRow.select(self.conn), key=lambda r: r.mint_seq)
        return [self._instrument_from(row) for row in rows]

    def load_registry(self) -> InstrumentRegistry:
        """Rehydrate the registry, minting nothing.

        `mint_seq` is stored and restored, so the registry resumes counting where it left off
        and every id stays the id it was minted as. This is why ADR-0008 classifies the
        registry durable even though it is derived from source data.
        """
        return InstrumentRegistry(self.load_instruments())

    def resolve_symbol(
        self,
        source: Source,
        symbol: str,
        as_of: date,
        *,
        scope: str | None = None,
    ) -> InstrumentId | None:
        """Resolve a symbol one source reported on a date, as one indexed lookup.

        A miss returns None rather than the nearest thing: a broker CSV naming a symbol that
        nothing held on that date is a miss. Two Instruments that held the symbol over disjoint
        periods are separated by the date; an overlap within one source on one date is a
        genuine ambiguity and is refused, as it is in `InstrumentRegistry.resolve_symbol`.
        `scope` narrows a symbol that two authorities both issue.

        Supersession is folded here, so a late merge is answered from the stored relation
        rather than by rewriting the Ticker History rows.
        """
        sql = (
            "SELECT i.instrument_id FROM TickerRecord t "
            "JOIN Instrument i ON i.instrument_row_id = t.instrument "
            "WHERE t.source = ? AND t.symbol = ? "
            "AND t.valid_from <= ? AND (t.valid_to IS NULL OR t.valid_to > ?)"
        )
        stamp = as_of.isoformat()
        args: list[Any] = [source.value, normalize_symbol(symbol), stamp, stamp]
        if scope is not None:
            sql += " AND t.scope = ?"
            args.append(scope)
        cursor = self.conn.cursor()
        execute_sql(cursor, sql, args)
        found = {self._survivor_id(InstrumentId(row[0])) for row in cursor.fetchall()}
        if not found:
            return None
        if len(found) > 1:
            raise AmbiguousSymbol(f"{symbol} at {source} on {as_of}: {sorted(found)}")
        return next(iter(found))

    def instruments_matching(self, query: str) -> list[InstrumentId]:
        """Survivors of the Instruments a search `query` names, for `cointoss.search`.

        First those whose Ticker History held `query` as a symbol at any source on any date,
        then those whose name contains it, ignoring case; each in mint order, and once.
        """
        cursor = self.conn.cursor()
        execute_sql(
            cursor,
            "SELECT i.instrument_id FROM TickerRecord t "
            "JOIN Instrument i ON i.instrument_row_id = t.instrument "
            "WHERE t.symbol = ? ORDER BY i.mint_seq",
            [normalize_symbol(query)],
        )
        by_symbol = [InstrumentId(row[0]) for row in cursor.fetchall()]
        execute_sql(
            cursor,
            "SELECT instrument_id FROM Instrument "
            "WHERE instr(lower(name), lower(?)) > 0 ORDER BY mint_seq",
            [query.strip()],
        )
        by_name = [InstrumentId(row[0]) for row in cursor.fetchall()]
        return list(dict.fromkeys(self._survivor_id(i) for i in by_symbol + by_name))

    def instrument_by_provider_id(self, source: Source, value: str) -> InstrumentId | None:
        """The survivor carrying `source`'s provider id `value`, if exactly one does."""
        cursor = self.conn.cursor()
        execute_sql(
            cursor,
            "SELECT i.instrument_id FROM InstrumentReference r "
            "JOIN Instrument i ON i.instrument_row_id = r.instrument "
            "WHERE r.kind = ? AND r.qualifier = ? AND r.value = ?",
            [ReferenceKind.PROVIDER_ID.value, source.value, value.strip()],
        )
        found = {self._survivor_id(InstrumentId(row[0])) for row in cursor.fetchall()}
        return next(iter(found)) if len(found) == 1 else None

    def _instrument_row(self, instrument_id: InstrumentId | str) -> InstrumentRow | None:
        return InstrumentRow.load_by_ak(self.conn, instrument_id=str(instrument_id))

    def _require_instrument(self, instrument_id: InstrumentId | str) -> InstrumentRow:
        row = self._instrument_row(instrument_id)
        if row is None:
            raise UnknownInstrument(f"{instrument_id} is not stored")
        return row

    @staticmethod
    def _instrument_fields(instrument: Instrument) -> dict[str, Any]:
        return {
            "instrument_id": str(instrument.id),
            "type": instrument.type,
            "scope": str(instrument.scope),
            "symbol": instrument.symbol,
            "mint_seq": instrument.mint_seq,
            "minted_at": instrument.minted_at,
            "identity_source": instrument.identity_source,
            "price_sources": ",".join(s.value for s in instrument.price_sources),
            "name": instrument.name,
            "issuer_name": instrument.issuer_name,
            "figi_resolution": instrument.figi_resolution,
            "superseded_by": None
            if instrument.superseded_by is None
            else str(instrument.superseded_by),
        }

    def _instrument_from(self, row: InstrumentRow) -> Instrument:
        scope = Scope(row.type, row.scope)
        references = sorted(
            InstrumentReferenceRow.select(self.conn, instrument=row.instrument_row_id),
            key=lambda r: r.instrument_reference_id,
        )
        records = sorted(
            TickerRecordRow.select(self.conn, instrument=row.instrument_row_id),
            key=lambda r: r.ticker_record_id,
        )
        return Instrument(
            id=InstrumentId(row.instrument_id),
            type=row.type,
            scope=scope,
            symbol=row.symbol,
            mint_seq=row.mint_seq,
            minted_at=row.minted_at,
            identity_source=row.identity_source,
            price_sources=tuple(Source(s) for s in row.price_sources.split(",")),
            name=row.name,
            issuer_name=row.issuer_name,
            references=[ExternalReference(r.kind, r.value, r.qualifier) for r in references],
            figi_resolution=row.figi_resolution,
            superseded_by=None if row.superseded_by is None else InstrumentId(row.superseded_by),
            ticker_history=[
                TickerRecord(r.source, r.symbol, r.scope, r.valid_from, r.valid_to) for r in records
            ],
        )

    def _fold_ids(self, instrument_ids: Iterable[InstrumentId]) -> dict[InstrumentId, InstrumentId]:
        """Each distinct id mapped to its survivor, chasing each chain once."""
        return {i: self._survivor_id(i) for i in set(instrument_ids)}

    def fold_survivors(
        self, instrument_ids: Iterable[InstrumentId]
    ) -> dict[InstrumentId, InstrumentId]:
        """Each distinct id mapped to its survivor, for a bulk read (ADR-0010 amendment).

        An id not stored, or whose Supersession chain cycles or ends at an Instrument not
        stored, is left out, with one warning naming every one left out.
        """
        broken = self._broken_chains()
        folded: dict[InstrumentId, InstrumentId] = {}
        skipped: set[InstrumentId] = set()
        for i in set(instrument_ids):
            if i in broken or self._instrument_row(i) is None:
                skipped.add(i)
            else:
                folded[i] = self._survivor_id(i)
        if skipped:
            log.warning(
                "skipping %s: not stored, or Supersession chain cycles or ends at an Instrument "
                "not stored",
                ", ".join(sorted(skipped)),
            )
        return folded

    def _family(self, survivor: InstrumentId) -> dict[int, tuple[InstrumentId, int]]:
        """The stored Instruments that fold into `survivor`, by row id, with their mint order."""
        cursor = self.conn.cursor()
        execute_sql(
            cursor,
            f"{_FAMILY_CTE} SELECT i.instrument_row_id, i.instrument_id, i.mint_seq "
            "FROM family f JOIN Instrument i ON i.instrument_id = f.instrument_id",
            [str(survivor)],
        )
        return {pk: (InstrumentId(i), seq) for pk, i, seq in cursor.fetchall()}

    def _survivor_id(self, instrument_id: InstrumentId) -> InstrumentId:
        """Chase a stored Supersession chain to its fixed point."""
        seen: set[InstrumentId] = set()
        current = instrument_id
        while True:
            row = self._instrument_row(current)
            if row is None or row.superseded_by is None:
                return current
            if current in seen:
                raise SupersessionCycle(f"supersession cycle through {sorted(seen)}")
            seen.add(current)
            current = InstrumentId(row.superseded_by)

    def save_universe(
        self, definition: UniverseDefinition, members: Iterable[UniverseMemberRecord] = ()
    ) -> None:
        """Persist a Definition, its revision log and its pinned members.

        The member records are the system of record for Inclusions and Exclusions; the sets on
        `UniverseParameters` are their resolved projection and are not written separately. A
        member whose `instrument_id` is None is stored with a null pin rather than rejected, so
        a cold registry delays membership instead of blocking the edit.
        """
        definition_id = self._universe_definition_id(definition.name)
        if definition_id is None:
            row = UniverseDefinitionRow(name=definition.name)
            row.save(self.conn)
            definition_id = row.universe_definition_id
        held = {r.revision for r in UniverseRevisionRow.select(self.conn, definition=definition_id)}
        for revision in definition.revisions:
            if revision.revision in held:
                continue
            UniverseRevisionRow(
                definition=definition_id,
                revision=revision.revision,
                changed_at=revision.changed_at,
                changed=",".join(revision.changed),
                enter_rank=revision.parameters.enter_rank,
                exit_rank=revision.parameters.exit_rank,
                rule_kind=revision.parameters.rule_kind,
                listings=",".join(sorted(revision.parameters.listings)) or None,
            ).save(self.conn)
        for record in members:
            self._save_universe_member(definition_id, record)
        self.conn.commit()
        self._warn_on_contradicting_members(definition)

    def _warn_on_contradicting_members(self, definition: UniverseDefinition) -> None:
        """Warn where an Instrument is both included and excluded at the current revision.

        Exclusions are applied last, so the Instrument is dropped and the Inclusion has no
        effect. That is unambiguous to the code and ambiguous to a reader, who cannot tell a
        deliberate override from a forgotten one. Removing the Inclusion states the same
        outcome and silences the warning.
        """
        records = self.load_universe_members(definition.name)
        revision = definition.revision
        contested = sorted(
            resolved_members(records, MemberRole.INCLUSION, revision)
            & resolved_members(records, MemberRole.EXCLUSION, revision)
        )
        if contested:
            log.warning(
                "%s revision %d: %s both included and excluded, so excluded; "
                "remove the Inclusion to settle it",
                definition.name,
                revision,
                ", ".join(contested),
            )

    def load_universe(self, name: str) -> UniverseDefinition | None:
        """Rebuild a Definition, its Inclusions and Exclusions projected from the member rows.

        Each revision's parameters are assembled from that revision's rule and the members
        in force at it, so the reconstructed Definition says what it said at the time rather
        than what it says now.
        """
        definition_id = self._universe_definition_id(name)
        if definition_id is None:
            return None
        records = self.load_universe_members(name)
        rows = sorted(
            UniverseRevisionRow.select(self.conn, definition=definition_id),
            key=lambda r: r.revision,
        )
        return UniverseDefinition(
            name=name,
            revisions=tuple(
                UniverseDefinitionRevision(
                    revision=row.revision,
                    changed_at=row.changed_at,
                    changed=tuple(f for f in row.changed.split(",") if f),
                    parameters=UniverseParameters(
                        **_rule_of(row),
                        inclusions=resolved_members(records, MemberRole.INCLUSION, row.revision),
                        exclusions=resolved_members(records, MemberRole.EXCLUSION, row.revision),
                    ),
                )
                for row in rows
            ),
        )

    def universe_names(self) -> list[str]:
        """The names of every stored Universe Definition, sorted, declared in config or not."""
        return sorted(row.name for row in UniverseDefinitionRow.select(self.conn))

    def load_universe_members(self, name: str) -> list[UniverseMemberRecord]:
        """Every member record ever added to a Definition, removed ones included."""
        definition_id = self._universe_definition_id(name)
        if definition_id is None:
            return []
        rows = sorted(
            UniverseMemberRow.select(self.conn, definition=definition_id),
            key=lambda r: (r.added_in_revision, r.symbol_as_typed),
        )
        return [self._member_from(row) for row in rows]

    def unresolved_members(self, name: str | None = None) -> list[UniverseMemberRecord]:
        """Members still awaiting an Instrument, across one Definition or all of them.

        The unresolved queue is this predicate, not a table: a member with no pin is the same
        fact as a member waiting to be resolved, and recording it twice invites disagreement.
        """
        filters: dict[str, Any] = {"instrument": None, "removed_in_revision": None}
        if name is not None:
            definition_id = self._universe_definition_id(name)
            if definition_id is None:
                return []
            filters["definition"] = definition_id
        return [self._member_from(row) for row in UniverseMemberRow.select(self.conn, **filters)]

    def _universe_definition_id(self, name: str) -> int | None:
        rows = UniverseDefinitionRow.select(self.conn, name=name)
        return rows[0].universe_definition_id if rows else None

    def _save_universe_member(self, definition_id: int, record: UniverseMemberRecord) -> None:
        """Insert or update one member row by its natural key. Does not commit."""
        instrument_row_id: int | None = None
        if record.instrument_id is not None:
            instrument_row_id = self._require_instrument(record.instrument_id).instrument_row_id
        UniverseMemberRow(
            definition=definition_id,
            role=record.role,
            source=record.source,
            symbol_as_typed=record.symbol_as_typed,
            added_in_revision=record.added_in_revision,
            instrument=instrument_row_id,
            removed_in_revision=record.removed_in_revision,
        ).save(self.conn)

    def _member_from(self, row: UniverseMemberRow) -> UniverseMemberRecord:
        instrument_id: InstrumentId | None = None
        if row.instrument is not None:
            stored = InstrumentRow.load_by_id(self.conn, row.instrument)
            if stored is not None:
                instrument_id = InstrumentId(stored.instrument_id)
        return UniverseMemberRecord(
            role=row.role,
            source=row.source,
            symbol_as_typed=row.symbol_as_typed,
            instrument_id=instrument_id,
            added_in_revision=row.added_in_revision,
            removed_in_revision=row.removed_in_revision,
        )

    # -- Universe Membership and Evaluation Runs, ADR-0007 and ADR-0008 --

    def record_membership(
        self,
        definition: str,
        when: date,
        members: Iterable[InstrumentId],
        *,
        revision: int | None = None,
        run_at: datetime | None = None,
    ) -> EvaluationRun:
        """Record what an evaluation produced for `when`, and that it ran.

        Never goes through `UniverseSeries.append`, but follows the same rule. The open
        intervals are diffed against `members`: the dropped are closed at `when`, the admitted
        opened from it, and a Series entry stamped with `revision` is written. A membership equal to
        the one in force writes no interval and no entry, only the Run, which is then the sole
        evidence the job is alive -- even under a newer revision, whose stamp then lives on the
        Run alone, as `UniverseSeries.append` keeps the stamp of the entry in force. The first
        evaluation always writes an entry, empty or not.

        The diff is taken after folding Supersession on both sides, so a member re-expressed
        under its survivor is not a change and dropping a survivor closes the intervals recorded
        under its predecessors. A newly admitted member's interval is opened under its survivor.

        `when` is the source data's as-of date; `run_at` is the wall clock and defaults to now.
        `revision` defaults to the Definition's latest.

        Refused with `EntryOrder`, and nothing written:

        - `when` before the latest Run or the latest entry. Hysteresis makes each evaluation
          depend on the membership before it, so a change slotted in behind a later run would
          contradict the input that run was computed from.
        - `when` equal to the latest entry's date with a different membership: two entries
          would claim one date. A repeat of the same result on that date is a heartbeat, and a
          change on a date only a quiet run has touched is accepted, as `append` accepts it.
        """
        definition_id = self._require_universe(definition)
        revisions = {
            r.revision for r in UniverseRevisionRow.select(self.conn, definition=definition_id)
        }
        stamp = max(revisions) if revision is None else revision
        if stamp not in revisions:
            raise UnknownRevision(f"{definition} has no revision {stamp}")
        wanted = self._survivor_row_ids(members)

        latest_entry = self._latest(UniverseEntryRow, "as_of", definition_id)
        latest_run = self._latest(EvaluationRunRow, "source_asof", definition_id)
        for latest in (latest_entry, latest_run):
            if latest is not None and when < latest:
                raise EntryOrder(f"{definition}: {when} precedes an evaluation for {latest}")

        # Open intervals grouped by survivor, so a member recorded under a since-superseded id
        # and now produced under its survivor is not a change.
        open_rows: dict[InstrumentId, list[UniverseMembershipRow]] = {}
        for row in UniverseMembershipRow.select(self.conn, definition=definition_id, valid_to=None):
            held = InstrumentRow.load_by_id(self.conn, row.instrument)
            assert held is not None  # the foreign key guarantees it
            survivor = self._survivor_id(InstrumentId(held.instrument_id))
            open_rows.setdefault(survivor, []).append(row)
        admitted = wanted.keys() - open_rows.keys()
        dropped = open_rows.keys() - wanted.keys()
        changed = latest_entry is None or bool(admitted or dropped)
        if changed and latest_entry == when:
            raise EntryOrder(f"{definition}: {when} already holds a different membership")

        run = EvaluationRun(
            definition=definition,
            revision=stamp,
            run_at=datetime.now(UTC) if run_at is None else run_at,
            source_asof=when,
            outcome=RunOutcome.CHANGED if changed else RunOutcome.UNCHANGED,
            n_admitted=len(admitted),
            n_dropped=len(dropped),
            n_unresolved=self._unresolved_at(definition, stamp),
        )
        try:
            for instrument in dropped:
                for row in open_rows[instrument]:
                    row.model_copy(update={"valid_to": when}).save(self.conn)
            for instrument in admitted:
                UniverseMembershipRow(
                    definition=definition_id, instrument=wanted[instrument], valid_from=when
                ).save(self.conn)
            if changed:
                UniverseEntryRow(definition=definition_id, as_of=when, revision=stamp).save(
                    self.conn
                )
            EvaluationRunRow(definition=definition_id, **self._run_fields(run)).save(self.conn)
        except BaseException:
            self.conn.rollback()
            raise
        self.conn.commit()
        return run

    def members_at(self, definition: str, when: date) -> Universe:
        """The membership of a universe on a date, as one indexed query.

        Builds no Series. A date before the first entry raises `NotYetStarted` rather than
        answering empty, so "not yet started" stays distinguishable from "nothing qualified".
        Members come back ordered by Instrument Id, since stored membership has no order of its
        own.

        Supersession is folded (ADR-0004): each member is reported as its survivor, once, however
        many of the recorded members turned out to be the same Instrument. The chase is a
        recursive step inside the same statement, seeded only from the members in force, so the
        read stays one indexed query. A chain that never ends raises `SupersessionCycle`.
        """
        stamp = when.isoformat()
        cursor = self.conn.cursor()
        # `chase` walks each member forwards along `superseded_by`; a row is terminal when its
        # id is not itself superseded, which also covers a survivor that is not stored. UNION
        # rather than UNION ALL is what stops a cycle from recursing forever.
        execute_sql(
            cursor,
            "WITH RECURSIVE chase(start, current) AS ("
            "SELECT i.instrument_id, i.instrument_id FROM UniverseDefinition d "
            "JOIN UniverseMembership m ON m.definition = d.universe_definition_id "
            "AND m.valid_from <= ? AND (m.valid_to IS NULL OR m.valid_to > ?) "
            "JOIN Instrument i ON i.instrument_row_id = m.instrument "
            "WHERE d.name = ? "
            "UNION "
            "SELECT c.start, i.superseded_by FROM chase c "
            "JOIN Instrument i ON i.instrument_id = c.current "
            "WHERE i.superseded_by IS NOT NULL) "
            "SELECT (SELECT MIN(e.as_of) FROM UniverseEntry e "
            "WHERE e.definition = d.universe_definition_id), c.start, c.current, "
            "NOT EXISTS (SELECT 1 FROM Instrument s "
            "WHERE s.instrument_id = c.current AND s.superseded_by IS NOT NULL) "
            "FROM UniverseDefinition d LEFT JOIN chase c "
            "WHERE d.name = ?",
            [stamp, stamp, definition, definition],
        )
        rows = cursor.fetchall()
        if not rows:
            raise UnknownUniverse(f"{definition} is not stored")
        started = rows[0][0]
        if started is None:
            raise NotYetStarted(f"{definition} has no entries")
        if when < date.fromisoformat(started):
            raise NotYetStarted(f"{definition} begins {started}, which is after {when}")
        starts = {start for _, start, _, _ in rows if start is not None}
        ended = {start: current for _, start, current, end in rows if start is not None and end}
        if starts - ended.keys():
            raise SupersessionCycle(f"supersession cycle through {sorted(starts - ended.keys())}")
        return Universe(sorted(set(ended.values())))

    def revision_at(self, definition: str, when: date) -> int:
        """The Definition revision the Series entry in force on `when` was produced under."""
        definition_id = self._require_universe(definition)
        cursor = self.conn.cursor()
        execute_sql(
            cursor,
            "SELECT revision FROM UniverseEntry WHERE definition = ? AND as_of <= ? "
            "ORDER BY as_of DESC LIMIT 1",
            [definition_id, when.isoformat()],
        )
        row = cursor.fetchone()
        if row is None:
            raise NotYetStarted(f"{definition} has no entry on or before {when}")
        return row[0]

    def load_evaluation_runs(self, definition: str) -> list[EvaluationRun]:
        """Every Evaluation Run of a Definition, in the order the jobs executed."""
        definition_id = self._require_universe(definition)
        rows = sorted(
            EvaluationRunRow.select(self.conn, definition=definition_id), key=lambda r: r.run_at
        )
        return [self._run_from(r, definition) for r in rows]

    def runs_on(self, definition: str, day: date) -> list[EvaluationRun]:
        """The Evaluation Runs of a Definition whose source data is for `day`, in run order."""
        definition_id = self._require_universe(definition)
        rows = sorted(
            EvaluationRunRow.select(self.conn, definition=definition_id, source_asof=day),
            key=lambda r: r.run_at,
        )
        return [self._run_from(r, definition) for r in rows]

    def universes_containing(
        self, instrument_id: InstrumentId | str, start: date, end: date
    ) -> tuple[str, ...]:
        """Names of the universes the Instrument was a member of on any day of `[start, end]`.

        The cross-cutting read ADR-0008 shaped the storage around: one indexed range query over
        membership intervals, building no Series. Both ends are inclusive, so a single-day range
        is a point query and "in 2024" is `(date(2024, 1, 1), date(2024, 12, 31))`. Against the
        half-open `[valid_from, valid_to)` intervals, that is overlap when `valid_from <= end`
        and `valid_to > start`, an open interval reaching every later date.

        Names come back sorted, each once however often the Instrument rejoined. An unstored
        Instrument raises `UnknownInstrument`, so a typo is not read as "in none".

        Supersession is folded (ADR-0004): the Instrument is first chased to its survivor, and
        membership recorded under the survivor or anything superseded into it counts. Asking
        with a superseded id therefore gives the same answer as asking with its survivor.
        """
        if end < start:
            raise ValueError(f"range end {end} precedes its start {start}")
        survivor = self._survivor_id(
            InstrumentId(self._require_instrument(instrument_id).instrument_id)
        )
        cursor = self.conn.cursor()
        execute_sql(
            cursor,
            # CROSS JOIN pins the family as the outer loop; left to itself the planner may
            # scan every Definition instead of seeking membership by Instrument.
            f"{_FAMILY_CTE} SELECT DISTINCT d.name FROM family f "
            "CROSS JOIN Instrument i ON i.instrument_id = f.instrument_id "
            "CROSS JOIN UniverseMembership m ON m.instrument = i.instrument_row_id "
            "JOIN UniverseDefinition d ON d.universe_definition_id = m.definition "
            "WHERE m.valid_from <= ? AND (m.valid_to IS NULL OR m.valid_to > ?) ORDER BY d.name",
            [str(survivor), end.isoformat(), start.isoformat()],
        )
        return tuple(name for (name,) in cursor.fetchall())

    def load_universe_series(self, name: str) -> UniverseSeries:
        """The whole Universe Series of a Definition, as the value object.

        The expensive path: it reads every entry and every interval the Definition has, where
        `members_at` answers one date with one indexed query. Use it only where a caller is
        typed on `UniverseSeries`. Each entry's members are ordered by Instrument Id and folded
        to their survivors, as `members_at` returns them, and each entry carries the Revision
        Stamp it was recorded with. A Definition never evaluated loads as a Series with no
        entries, whose `as_of` raises `NotYetStarted`.
        """
        definition_id = self._require_universe(name)
        stamps = {
            row.as_of: row.revision
            for row in UniverseEntryRow.select(self.conn, definition=definition_id)
        }
        cursor = self.conn.cursor()
        execute_sql(
            cursor,
            "SELECT i.instrument_id, m.valid_from, m.valid_to FROM UniverseMembership m "
            "JOIN Instrument i ON i.instrument_row_id = m.instrument "
            "WHERE m.definition = ? ORDER BY i.instrument_id",
            [definition_id],
        )
        fetched = cursor.fetchall()
        fold = self._fold_ids(InstrumentId(row[0]) for row in fetched)
        intervals = [
            (
                fold[InstrumentId(instrument_id)],
                date.fromisoformat(start),
                None if end is None else date.fromisoformat(end),
            )
            for instrument_id, start, end in fetched
        ]
        entries = tuple(
            DatedUniverse(
                as_of=when,
                universe=Universe(
                    sorted(
                        {
                            instrument_id
                            for instrument_id, start, end in intervals
                            if start <= when and (end is None or when < end)
                        }
                    )
                ),
                revision=stamps[when],
            )
            for when in sorted(stamps)
        )
        return UniverseSeries(name=name, entries=entries)

    def require_universe(self, name: str) -> UniverseDefinition:
        """`load_universe`, raising `UnknownUniverse` instead of returning None."""
        definition = self.load_universe(name)
        if definition is None:
            raise UnknownUniverse(f"{name} is not stored")
        return definition

    def _require_universe(self, name: str) -> int:
        definition_id = self._universe_definition_id(name)
        if definition_id is None:
            raise UnknownUniverse(f"{name} is not stored")
        return definition_id

    def _survivor_row_ids(self, members: Iterable[InstrumentId]) -> dict[InstrumentId, int]:
        """An evaluated membership folded to survivors, each with its surrogate key.

        Refuses any member not stored, and any survivor not stored, since a new interval can
        only be opened on a row.
        """
        found: dict[InstrumentId, int] = {}
        for instrument_id in members:
            self._require_instrument(instrument_id)
            survivor = self._survivor_id(InstrumentId(instrument_id))
            found[survivor] = self._require_instrument(survivor).instrument_row_id
        return found

    @staticmethod
    def _run_fields(run: EvaluationRun) -> dict[str, Any]:
        return run.model_dump(exclude={"definition"})

    @staticmethod
    def _run_from(row: EvaluationRunRow, definition: str) -> EvaluationRun:
        return EvaluationRun(
            definition=definition, **row.model_dump(exclude={"evaluation_run_id", "definition"})
        )

    def _latest(self, table: type[DbModel[Any]], column: str, definition_id: int) -> date | None:
        cursor = self.conn.cursor()
        execute_sql(
            cursor,
            f"SELECT MAX({column}) FROM {table.get_table_name()} WHERE definition = ?",
            [definition_id],
        )
        latest = cursor.fetchone()[0]
        return None if latest is None else date.fromisoformat(latest)

    def _unresolved_at(self, definition: str, revision: int) -> int:
        return sum(
            1
            for record in self.load_universe_members(definition)
            if record.instrument_id is None and record.covers(revision)
        )

    def save_exposure_series(self, series: ExposureSeries) -> None:
        """Write every entry of an Exposure Series that is not already stored.

        Entries already held are left alone rather than rewritten, so a re-save is a no-op and
        an entry on an occupied date is refused. That matches `ExposureSeries` itself, whose
        `_check_dates` treats two entries claiming one date as an error rather than a
        replacement.
        """
        targets = ",".join(series.targets)
        for entry in series.entries:
            stored = ExposureEntryRow.select(self.conn, series_name=series.name, as_of=entry.as_of)
            if stored:
                if stored[0].matrix != entry.matrix:
                    raise DateOccupied(f"{series.name}: {entry.as_of} is already declared")
                continue
            ExposureEntryRow(
                series_name=series.name,
                as_of=entry.as_of,
                targets=targets,
                semantics=series.semantics,
                rows_sum_to_one=series.rows_sum_to_one,
                matrix=entry.matrix,
            ).save(self.conn)
        self.conn.commit()

    def load_exposure_series(self, name: str) -> ExposureSeries | None:
        """Rebuild an Exposure Series from its rows. A Series with no entries is unknowable."""
        rows = sorted(ExposureEntryRow.select(self.conn, series_name=name), key=lambda r: r.as_of)
        if not rows:
            return None
        header = rows[0]
        return ExposureSeries(
            name=name,
            targets=Universe(header.targets.split(",")) if header.targets else Universe(()),
            semantics=header.semantics,
            rows_sum_to_one=header.rows_sum_to_one,
            entries=tuple(DatedMatrix(as_of=r.as_of, matrix=r.matrix) for r in rows),
        )

    def exposure_series_at(self, name: str, when: date | None = None) -> ExposureSeries | None:
        """An Exposure Series cut to its one entry in force on `when`, its latest if None.

        None when no entry is in force. Reads that one entry's matrix alone, so a Series of
        many large matrices is not loaded whole to read or extend its latest; appending to
        the cut Series and saving it writes only the new entry.
        """
        cursor = self.conn.cursor()
        execute_sql(
            cursor,
            "SELECT as_of FROM ExposureEntry WHERE series_name = ? AND as_of <= ? "
            "ORDER BY as_of DESC LIMIT 1",
            [name, (when or date.max).isoformat()],
        )
        found = cursor.fetchone()
        if found is None:
            return None
        (row,) = ExposureEntryRow.select(
            self.conn, series_name=name, as_of=date.fromisoformat(found[0])
        )
        return ExposureSeries(
            name=name,
            targets=Universe(row.targets.split(",")) if row.targets else Universe(()),
            semantics=row.semantics,
            rows_sum_to_one=row.rows_sum_to_one,
            entries=(DatedMatrix(as_of=row.as_of, matrix=row.matrix),),
        )

    def save_covariance_series(self, series: CovarianceSeries) -> None:
        """Write a Covariance Series: its Risk Model, the revision log, and the declarations.

        The model is persisted whole because `CovarianceSeries` holds a `RiskModel` rather than
        naming one, and because a Revision Stamp resolves to nothing without the log behind it.
        """
        model_id = self._save_risk_model(series.model)
        for entry in series.entries:
            stored = CovarianceEntryRow.select(self.conn, model=model_id, as_of=entry.as_of)
            if stored:
                if stored[0].matrix != entry.matrix or stored[0].revision != entry.revision:
                    raise DateOccupied(f"{series.model.name}: {entry.as_of} is already declared")
                continue
            CovarianceEntryRow(
                model=model_id,
                as_of=entry.as_of,
                revision=entry.revision,
                matrix=entry.matrix,
            ).save(self.conn)
        self.conn.commit()

    def load_covariance_series(self, name: str) -> CovarianceSeries | None:
        """Rebuild a Covariance Series, model and revision log included."""
        model = self.load_risk_model(name)
        if model is None:
            return None
        model_id = self._risk_model_id(name)
        rows = sorted(CovarianceEntryRow.select(self.conn, model=model_id), key=lambda r: r.as_of)
        return CovarianceSeries(
            model=model,
            entries=tuple(
                DeclaredCovariance(as_of=r.as_of, revision=r.revision, matrix=r.matrix)
                for r in rows
            ),
        )

    def save_risk_model(self, model: RiskModel) -> None:
        """Persist a Risk Model and its revision log on its own, without any declarations."""
        self._save_risk_model(model)
        self.conn.commit()

    def load_risk_model(self, name: str) -> RiskModel | None:
        """Rebuild a Risk Model from its revision rows, in revision order."""
        model_id = self._risk_model_id(name)
        if model_id is None:
            return None
        rows = sorted(
            RiskModelRevisionRow.select(self.conn, model=model_id), key=lambda r: r.revision
        )
        return RiskModel(
            name=name,
            revisions=tuple(
                RiskModelRevision(
                    revision=r.revision,
                    changed_at=r.changed_at,
                    changed=tuple(f for f in r.changed.split(",") if f),
                    parameters=RiskParameters(
                        estimator=r.estimator,
                        universe=r.universe,
                        lookback=r.lookback,
                        frequency=r.frequency,
                        source=r.source,
                    ),
                )
                for r in rows
            ),
        )

    def _risk_model_id(self, name: str) -> int | None:
        rows = RiskModelRow.select(self.conn, name=name)
        return rows[0].risk_model_id if rows else None

    def _save_risk_model(self, model: RiskModel) -> int:
        """Upsert the model row and append revisions not yet stored. Does not commit."""
        model_id = self._risk_model_id(model.name)
        if model_id is None:
            row = RiskModelRow(name=model.name)
            row.save(self.conn)
            model_id = row.risk_model_id
        held = {r.revision for r in RiskModelRevisionRow.select(self.conn, model=model_id)}
        for revision in model.revisions:
            if revision.revision in held:
                continue
            parameters = revision.parameters
            RiskModelRevisionRow(
                model=model_id,
                revision=revision.revision,
                changed_at=revision.changed_at,
                changed=",".join(revision.changed),
                estimator=parameters.estimator,
                universe=parameters.universe,
                lookback=parameters.lookback,
                frequency=parameters.frequency,
                source=parameters.source,
            ).save(self.conn)
        return model_id

    # -- Bars, Corporate Actions and Restatements, ADR-0009 --

    def upsert_bars(
        self, bars: Iterable[Bar], actions: Iterable[CorporateAction] = ()
    ) -> list[Restatement]:
        """Write bars and the Corporate Actions fetched with them, returning what was restated.

        Idempotent on `(instrument, source, bar_date)`: a bar already held is overwritten by the
        incoming vintage rather than duplicated, so a backfill may overlap freely. Before a
        stored bar is overwritten it is compared through `detect_restatements`, with every
        action on file for that Instrument and source as the explanation, and each unexplained
        change is written as a Restatement. `actions` are written first, so a split arriving in
        the same fetch as the rescaled history explains it.

        Two overwrites are not compared. A stored bar that `is_provisional` was fetched before
        its session closed, so its replacement is the day finishing rather than history being
        rewritten; filing it would put a false Restatement in the log on every daily run. An
        incoming vintage older than the stored one is skipped, so replaying an old fetch cannot
        roll the current vintage back.

        Every Instrument must already be stored, or `UnknownInstrument` is raised and nothing
        is written.
        """
        bars = list(bars)
        actions = list(actions)
        pks = {
            instrument_id: self._require_instrument(instrument_id).instrument_row_id
            for instrument_id in {b.instrument_id for b in bars}
            | {a.instrument_id for a in actions}
        }
        explanations: dict[tuple[int, Source], list[CorporateAction]] = {}
        written: list[Restatement] = []
        try:
            for action in actions:
                self._save_corporate_action(pks[action.instrument_id], action)
            for incoming in bars:
                pk = pks[incoming.instrument_id]
                held = BarRow.select(
                    self.conn, instrument=pk, source=incoming.source, bar_date=incoming.bar_date
                )
                row = BarRow(instrument=pk, **self._bar_fields(incoming))
                if held:
                    stored = self._bar_from(held[0], incoming.instrument_id)
                    if as_utc(incoming.fetched_at) < as_utc(stored.fetched_at):
                        continue
                    if not is_provisional(stored):
                        key = (pk, incoming.source)
                        if key not in explanations:
                            explanations[key] = self._actions(pk, incoming)
                        for change in detect_restatements(stored, incoming, explanations[key]):
                            self._save_restatement(pk, change)
                            written.append(change)
                    row = held[0].model_copy(update=self._bar_fields(incoming))
                row.save(self.conn)
        except BaseException:
            self.conn.rollback()
            raise
        self.conn.commit()
        return written

    def bars_for(
        self,
        instrument_id: InstrumentId | str,
        start: date,
        end: date,
        *,
        source: Source | None = None,
    ) -> list[Bar]:
        """The bars for one Instrument from `start` to `end` inclusive, one per date.

        Each date is resolved separately through the Instrument's Price Sources: the first
        source holding a bar for that date supplies it, so a coin Yahoo lists only from its
        listing date still has its earlier history from CoinGecko. Each bar says which source
        it came from. A bar from a source outside the Price Sources is kept but never chosen.

        Resolved bars are keyed by the session they close, not the date stamped on them (Session
        Offset, ADR-0009): CoinGecko's bar stamped D+1 is returned as D's, so a fallback between
        Yahoo and CoinGecko splices bars that close the same session. `start` and `end` bound
        the session.

        `source` bypasses the preference and reads that one source's bars as stored, under their
        stamped dates, which is how a disagreement between vendors is inspected.

        Supersession is folded (ADR-0004). The Instrument is chased to its survivor, whose Price
        Sources decide, and bars stored under anything superseded into it are candidates too;
        every bar returned carries the survivor's id. Source preference is applied first, so a
        predecessor's bar from a preferred source beats the survivor's from a fallback one.
        Where two of them hold a bar for one date from one source, the survivor's own wins,
        then the earliest-minted predecessor's.
        """
        asked = self._require_instrument(instrument_id)
        survivor = self._require_instrument(self._survivor_id(InstrumentId(asked.instrument_id)))
        family = self._family(InstrumentId(survivor.instrument_id))
        preference = (
            (source,)
            if source is not None
            else tuple(Source(s) for s in survivor.price_sources.split(","))
        )
        rank = {s: i for i, s in enumerate(preference)}
        lead = 0 if source is not None else max(s.session_offset for s in preference)

        def session(held: BarRow) -> date:
            return held.bar_date if source is not None else held.source.session_of(held.bar_date)

        def precedence(held: BarRow) -> tuple[int, bool, int]:
            return (
                rank[held.source],
                held.instrument != survivor.instrument_row_id,
                family[held.instrument][1],
            )

        chosen: dict[date, BarRow] = {}
        for held in BarRow.select(
            self.conn,
            instrument=list(family),
            source=list(preference),
            gte__bar_date=start,
            lte__bar_date=end + timedelta(days=lead),
        ):
            day = session(held)
            if not start <= day <= end:
                continue
            current = chosen.get(day)
            if current is None or precedence(held) < precedence(current):
                chosen[day] = held
        instrument = InstrumentId(survivor.instrument_id)
        return [
            self._bar_from(chosen[day], instrument).model_copy(update={"bar_date": day})
            for day in sorted(chosen)
        ]

    def instruments_with_bars(self, source: Source, day: date) -> set[InstrumentId]:
        """The Instruments, as stored, holding a bar from `source` for `day`."""
        cursor = self.conn.cursor()
        execute_sql(
            cursor,
            "SELECT i.instrument_id FROM Bar b JOIN Instrument i "
            "ON b.instrument = i.instrument_row_id WHERE b.source = ? AND b.bar_date = ?",
            (source.value, day.isoformat()),
        )
        return {InstrumentId(row[0]) for row in cursor.fetchall()}

    def latest_bar_dates(self, source: Source) -> dict[InstrumentId, date]:
        """Each survivor's latest bar date from `source`, as stamped; absent with no bar.

        Folded: a bar stored under a superseded Instrument counts for its survivor.
        """
        cursor = self.conn.cursor()
        execute_sql(
            cursor,
            f"{_fold_cte()} SELECT s.instrument_id, MAX(b.bar_date) FROM Bar b "
            "JOIN fold f ON f.member_row = b.instrument "
            "JOIN Instrument s ON s.instrument_row_id = f.survivor_row "
            "WHERE b.source = ? GROUP BY s.instrument_id",
            (source.value,),
        )
        return {InstrumentId(i): date.fromisoformat(d) for i, d in cursor.fetchall()}

    def first_bar_date(self, instrument_id: InstrumentId | str) -> date | None:
        """The first session `bars_for` would return a bar for; None with no bar.

        Folded as `bars_for` is, over the survivor's Price Sources, dated by Session Offset.
        """
        asked = self._require_instrument(instrument_id)
        survivor = self._require_instrument(self._survivor_id(InstrumentId(asked.instrument_id)))
        family = self._family(InstrumentId(survivor.instrument_id))
        preference = {Source(s) for s in survivor.price_sources.split(",")}
        cursor = self.conn.cursor()
        execute_sql(
            cursor,
            f"SELECT source, MIN(bar_date) FROM Bar WHERE instrument IN ({_marks(len(family))}) "
            "GROUP BY source",
            list(family),
        )
        sessions = [
            Source(s).session_of(date.fromisoformat(d))
            for s, d in cursor.fetchall()
            if Source(s) in preference
        ]
        return min(sessions, default=None)

    def latest_bar_date(self) -> date | None:
        """The latest date any bar is stored for, from any source; None before the first."""
        cursor = self.conn.cursor()
        execute_sql(cursor, "SELECT MAX(bar_date) FROM Bar")
        (latest,) = cursor.fetchone()
        return None if latest is None else date.fromisoformat(latest)

    def member_bars(
        self, definition: str, when: date, *, source: Source | None = None
    ) -> dict[InstrumentId, Bar | None]:
        """The resolved bar on `when` for every member of a universe on that date.

        Keys are survivors, as `members_at` returns them, and each bar is read through
        `bars_for`, so bars stored under a superseded id count. Every member is a key, and one
        with no bar from any of its Price Sources maps to None,
        so a gap in the aligned input is visible rather than silently narrowing the universe.
        A date before the universe's first entry raises `NotYetStarted`, as `members_at` does.

        The bar is the one closing the session `when`; with `source`, that source's bar stamped
        `when`, as `bars_for` reads them.
        """
        held: dict[InstrumentId, Bar | None] = {}
        for member in self.members_at(definition, when):
            instrument_id = InstrumentId(member)
            bars = self.bars_for(instrument_id, when, when, source=source)
            held[instrument_id] = bars[0] if bars else None
        return held

    # -- Bulk reads behind Datasets, ADR-0010 --
    #
    # Each reads many Instruments in one statement, folding Supersession through `_fold_cte`
    # rather than chasing one Instrument at a time. A read given a `limit` fetches one row past
    # it, and only when that row exists counts the whole match, so a read within the limit runs
    # one statement and one over it never holds more than `limit + 1` rows.
    #
    # An Instrument whose Supersession chain cycles or ends at an Instrument not stored has no
    # survivor to read it as. A bulk read skips it, and logs one warning naming it, rather than
    # failing a whole table over one Instrument; the single-Instrument reads still raise.

    def resolved_bars(
        self,
        start: date,
        end: date,
        *,
        instruments: Iterable[InstrumentId | str] | None = None,
        source: Source | None = None,
        universe: str | None = None,
        ever: bool = False,
        limit: int | None = None,
    ) -> list[BarRecord]:
        """Every Instrument's bars from `start` to `end` inclusive, as `bars_for` resolves them.

        One row per survivor and date, chosen as `bars_for` chooses (`_picked_cte`); `source`
        reads that one source instead. Resolved rows are dated by the session closed, `source`
        rows by the stamped date, as in `bars_for`; `start` and `end` bound that date. Rows are
        ordered by Instrument Id, then date.

        `instruments` narrows to those Instruments' survivors, refusing any not stored with
        `UnknownInstrument`. `universe` keeps a row only if its survivor was a member on the
        row's own date, or with `ever` on any date of the range; membership recorded under a
        predecessor counts, and an unstored universe raises `UnknownUniverse`. More than `limit`
        rows raises `TooManyRows`.
        """
        scope, args = self._bar_scope(start, end, instruments, universe)
        source_filter, source_args = self._source_filter(source)
        on, lead = self._session_date(source)
        member = self._member_filter(universe, ever, on, "f.survivor_row")
        ctes = f"{scope}, " + self._picked_cte(
            on,
            f"b.bar_date >= ? AND b.bar_date <= ? AND {on} >= ? AND {on} <= ? "
            f"AND {source_filter} AND {member}",
        )
        args += [
            start.isoformat(),
            (end + timedelta(days=lead)).isoformat(),
            start.isoformat(),
            end.isoformat(),
            *source_args,
        ]
        columns = (
            "p.bar_date, s.instrument_id, s.symbol, p.source, p.open, p.high, p.low, p.close, "
            "p.adj_close, p.volume, p.market_cap, p.fetched_at"
        )
        body = (
            "FROM picked p JOIN Instrument s ON s.instrument_row_id = p.survivor_row "
            "WHERE p.pick = 1"
        )
        rows = self._bounded(ctes, columns, body, "s.instrument_id, p.bar_date", args, limit)
        return [
            BarRecord(
                date.fromisoformat(day),
                InstrumentId(instrument_id),
                symbol,
                Source(source_name),
                open_,
                high,
                low,
                close,
                adj_close,
                volume,
                market_cap,
                datetime.fromisoformat(fetched_at),
            )
            for (
                day,
                instrument_id,
                symbol,
                source_name,
                open_,
                high,
                low,
                close,
                adj_close,
                volume,
                market_cap,
                fetched_at,
            ) in rows
        ]

    def close_pairs(
        self,
        start: date,
        end: date,
        *,
        instruments: Iterable[InstrumentId | str] | None = None,
        source: Source | None = None,
        universe: str | None = None,
        ever: bool = False,
        limit: int | None = None,
    ) -> list[ClosePair]:
        """Each resolved close from `start` to `end` with the resolved close before it.

        The closes are the Bars `resolved_bars` gives, one per survivor and date: through the
        Price Sources, or `source` alone. A pair joins a date's Bar with the survivor's previous
        resolved Bar however many days apart, and only when both came from one source: where
        the resolved source switches between them, that date has no pair, since a return across
        two vendors' prices would be partly a difference between vendors. The first pair in the
        range reaches back to the last Bar before `start`, so `start` has one. Both dates are
        dated as `resolved_bars` dates them: by the session closed, or with `source` as stamped.

        `instruments`, `universe` and `ever` narrow as in `resolved_bars`; the universe test is on
        the later date of the pair. Rows are ordered by Instrument Id, then date. More than
        `limit` rows raises `TooManyRows`.
        """
        scope, args = self._bar_scope(start, end, instruments, universe)
        source_filter, source_args = self._source_filter(source)
        # The earlier Bar of a pair may precede the range and the universe, so `picked` keeps
        # every Bar up to `end` of a survivor that was ever a member; the point-in-time test
        # waits for the pairs.
        on, lead = self._session_date(source)
        ever_member = self._member_filter(universe, True, on, "f.survivor_row")
        ctes = (
            f"{scope}, "
            + self._picked_cte(
                on, f"b.bar_date <= ? AND {on} <= ? AND {source_filter} AND {ever_member}"
            )
            + ", paired AS (SELECT survivor_row, source, bar_date, close, "
            "LAG(bar_date) OVER w AS prev_date, LAG(close) OVER w AS prev_close, "
            "LAG(source) OVER w AS prev_source FROM picked WHERE pick = 1 "
            "WINDOW w AS (PARTITION BY survivor_row ORDER BY bar_date))"
        )
        args += [
            (end + timedelta(days=lead)).isoformat(),
            end.isoformat(),
            *source_args,
            start.isoformat(),
        ]
        member = self._member_filter(universe, ever, "p.bar_date", "p.survivor_row")
        columns = (
            "p.bar_date, s.instrument_id, s.symbol, p.source, p.prev_date, p.prev_close, p.close"
        )
        body = (
            "FROM paired p JOIN Instrument s ON s.instrument_row_id = p.survivor_row "
            f"WHERE p.bar_date >= ? AND p.prev_source = p.source AND {member}"
        )
        rows = self._bounded(ctes, columns, body, "s.instrument_id, p.bar_date", args, limit)
        return [
            ClosePair(
                date.fromisoformat(day),
                InstrumentId(instrument_id),
                symbol,
                Source(source_name),
                date.fromisoformat(prev_date),
                prev_close,
                close,
            )
            for day, instrument_id, symbol, source_name, prev_date, prev_close, close in rows
        ]

    def membership_intervals(
        self,
        start: date,
        end: date,
        *,
        universe: str | None = None,
        instruments: Iterable[InstrumentId | str] | None = None,
    ) -> list[MembershipInterval]:
        """The membership intervals that begin, end or are in force within `[start, end]`.

        Inclusive at both ends of the range, so an interval closed on `start` is returned: its
        member left on a date inside the range. Folded to survivors, and a survivor's stretches
        that meet or overlap -- recorded under a predecessor, then under the survivor -- are
        merged into one, so they read as one stay rather than a leave and a rejoin.

        `universe` narrows to one universe, refusing an unstored one with `UnknownUniverse`;
        `instruments` to those Instruments' survivors, refusing any not stored. Ordered by
        universe, Instrument Id, then start.
        """
        definition = None if universe is None else self._require_universe(universe)
        survivors = self._survivor_rows(instruments)
        args: list[Any] = [*(survivors or []), end.isoformat(), start.isoformat()]
        sql = (
            f"{_fold_cte(None if survivors is None else len(survivors))} "
            "SELECT d.name, s.instrument_id, s.symbol, m.valid_from, m.valid_to "
            "FROM UniverseMembership m JOIN fold f ON f.member_row = m.instrument "
            "JOIN Instrument s ON s.instrument_row_id = f.survivor_row "
            "JOIN UniverseDefinition d ON d.universe_definition_id = m.definition "
            "WHERE m.valid_from <= ? AND (m.valid_to IS NULL OR m.valid_to >= ?)"
        )
        if definition is not None:
            sql += " AND m.definition = ?"
            args.append(definition)
        cursor = self.conn.cursor()
        execute_sql(cursor, f"{sql} ORDER BY d.name, s.instrument_id, m.valid_from", args)
        merged: list[MembershipInterval] = []
        for name, instrument_id, symbol, valid_from, valid_to in cursor.fetchall():
            interval = MembershipInterval(
                name,
                InstrumentId(instrument_id),
                symbol,
                date.fromisoformat(valid_from),
                None if valid_to is None else date.fromisoformat(valid_to),
            )
            last = merged[-1] if merged else None
            if (
                last is not None
                and (last.universe, last.instrument_id) == (name, interval.instrument_id)
                and (last.valid_to is None or last.valid_to >= interval.valid_from)
            ):
                reaches = (
                    None
                    if last.valid_to is None or interval.valid_to is None
                    else max(last.valid_to, interval.valid_to)
                )
                merged[-1] = last._replace(valid_to=reaches)
            else:
                merged.append(interval)
        return merged

    def _broken_chains(self) -> set[InstrumentId]:
        """Stored Instruments `_fold_cte` pairs with no survivor: their chain cycles or ends unstored."""
        cursor = self.conn.cursor()
        execute_sql(
            cursor,
            f"{_fold_cte()} SELECT instrument_id FROM Instrument "
            "WHERE instrument_row_id NOT IN (SELECT member_row FROM fold)",
        )
        return {InstrumentId(row[0]) for row in cursor.fetchall()}

    def _survivor_rows(self, instruments: Iterable[InstrumentId | str] | None) -> list[int] | None:
        """The survivors' row ids for Instruments a caller named; None when none were named.

        Refuses an Instrument not stored. Skips one with a broken chain, warning once per read
        with every one skipped: those named, or with nothing named every one in the store, since
        any of them could have been reached.
        """
        broken = self._broken_chains()
        if instruments is None:
            skipped, rows = broken, None
        else:
            named = {InstrumentId(self._require_instrument(i).instrument_id) for i in instruments}
            skipped = named & broken
            rows = sorted(
                {
                    self._require_instrument(self._survivor_id(i)).instrument_row_id
                    for i in named - broken
                }
            )
        if skipped:
            log.warning(
                "skipping %s: Supersession chain cycles or ends at an Instrument not stored",
                ", ".join(sorted(skipped)),
            )
        return rows

    def _bar_scope(
        self,
        start: date,
        end: date,
        instruments: Iterable[InstrumentId | str] | None,
        universe: str | None,
    ) -> tuple[str, list[Any]]:
        """The CTEs a bulk bar read starts from, with their arguments.

        `fold` narrowed to the survivors of `instruments`, and with a universe `spans`: its
        intervals in force on some date of the range, under their survivors.
        """
        definition = None if universe is None else self._require_universe(universe)
        survivors = self._survivor_rows(instruments)
        sql = _fold_cte(None if survivors is None else len(survivors))
        args: list[Any] = [*(survivors or [])]
        if definition is not None:
            sql += (
                ", spans AS MATERIALIZED (SELECT f.survivor_row, m.valid_from, m.valid_to "
                "FROM UniverseMembership m JOIN fold f ON f.member_row = m.instrument "
                "WHERE m.definition = ? AND m.valid_from <= ? "
                "AND (m.valid_to IS NULL OR m.valid_to > ?))"
            )
            args += [definition, end.isoformat(), start.isoformat()]
        return sql, args

    @staticmethod
    def _picked_cte(on: str, where: str) -> str:
        """The CTE ranking each survivor's candidate Bars per date; `pick = 1` is the chosen one.

        The precedence of `bars_for`: the survivor's Price Sources in order, then the survivor's
        own Bar before a predecessor's, then the earliest-minted predecessor's. `on` is the
        date a Bar is ranked and returned under, from `_session_date`. `where` filters the
        candidates, over `fold f`, `Bar b` and the survivor's row `s`.
        """
        return (
            f"picked AS (SELECT f.survivor_row, {on} AS bar_date, b.source, b.open, b.high, "
            "b.low, b.close, b.adj_close, b.volume, b.market_cap, b.fetched_at, "
            f"ROW_NUMBER() OVER (PARTITION BY f.survivor_row, {on} "
            f"ORDER BY {_SOURCE_RANK}, b.instrument != f.survivor_row, f.mint_seq) AS pick "
            "FROM fold f CROSS JOIN Bar b ON b.instrument = f.member_row "
            f"JOIN Instrument s ON s.instrument_row_id = f.survivor_row WHERE {where})"
        )

    @staticmethod
    def _member_filter(universe: str | None, ever: bool, on: str, survivor: str) -> str:
        """The condition `spans` puts on a row: a member on the date `on`, or with `ever` at all."""
        if universe is None:
            return "1"
        if ever:
            return f"{survivor} IN (SELECT survivor_row FROM spans)"
        return (
            f"EXISTS (SELECT 1 FROM spans x WHERE x.survivor_row = {survivor} "
            f"AND x.valid_from <= {on} AND (x.valid_to IS NULL OR x.valid_to > {on}))"
        )

    @staticmethod
    def _session_date(source: Source | None) -> tuple[str, int]:
        """The date a bulk read dates a Bar `b` by, with the most it can trail the stamped date.

        The session closed when resolving through Price Sources, the stamped date when reading
        one `source`. The lead lets a read bound the stamped `bar_date` too, which is indexed.
        """
        if source is None:
            return _SESSION_DATE, _MAX_SESSION_OFFSET
        return "b.bar_date", 0

    @staticmethod
    def _source_filter(source: Source | None) -> tuple[str, list[Any]]:
        if source is None:
            return f"{_SOURCE_RANK} > 0", []
        return "b.source = ?", [source.value]

    def _bounded(
        self,
        ctes: str,
        columns: str,
        body: str,
        order: str,
        args: list[Any],
        limit: int | None,
    ) -> list[Any]:
        """`{ctes} SELECT {columns} {body}` in `order`, raising `TooManyRows` past `limit`."""
        cursor = self.conn.cursor()
        query = f"{ctes} SELECT {columns} {body} ORDER BY {order}"
        if limit is None:
            execute_sql(cursor, query, args)
            return cursor.fetchall()
        execute_sql(cursor, f"{query} LIMIT ?", [*args, limit + 1])
        rows = cursor.fetchall()
        if len(rows) > limit:
            execute_sql(cursor, f"{ctes} SELECT COUNT(*) {body}", args)
            raise TooManyRows(cursor.fetchone()[0], limit)
        return rows

    def corporate_actions_for(
        self, instrument_id: InstrumentId | str, start: date, end: date
    ) -> list[CorporateAction]:
        """Every source's Corporate Actions for one Instrument, `start` to `end` inclusive."""
        row = self._require_instrument(instrument_id)
        held = CorporateActionRow.select(
            self.conn,
            instrument=row.instrument_row_id,
            gte__action_date=start,
            lte__action_date=end,
        )
        instrument = InstrumentId(row.instrument_id)
        return [
            self._action_from(r, instrument)
            for r in sorted(held, key=lambda r: (r.action_date, r.kind, r.source))
        ]

    def restatements_for(self, instrument_id: InstrumentId | str) -> list[Restatement]:
        """Every Restatement filed against one Instrument, in the order they were detected."""
        row = self._require_instrument(instrument_id)
        held = RestatementRow.select(self.conn, instrument=row.instrument_row_id)
        return [
            Restatement(
                instrument_id=InstrumentId(row.instrument_id),
                source=r.source,
                bar_date=r.bar_date,
                field=r.field,
                old=r.old,
                new=r.new,
                detected_at=r.detected_at,
            )
            for r in sorted(held, key=lambda r: r.restatement_id)
        ]

    def _actions(self, pk: int, bar: Bar) -> list[CorporateAction]:
        """The actions on file that can explain a change to `bar`: same Instrument and source."""
        return [
            self._action_from(r, bar.instrument_id)
            for r in CorporateActionRow.select(self.conn, instrument=pk, source=bar.source)
        ]

    def _save_corporate_action(self, pk: int, action: CorporateAction) -> None:
        """Insert or update one action by its natural key. Does not commit."""
        held = CorporateActionRow.select(
            self.conn,
            instrument=pk,
            source=action.source,
            action_date=action.action_date,
            kind=action.kind,
        )
        if held:
            row = held[0].model_copy(update={"value": action.value})
        else:
            row = CorporateActionRow(
                instrument=pk,
                source=action.source,
                action_date=action.action_date,
                kind=action.kind,
                value=action.value,
            )
        row.save(self.conn)

    def _save_restatement(self, pk: int, change: Restatement) -> None:
        RestatementRow(
            instrument=pk,
            source=change.source,
            bar_date=change.bar_date,
            field=change.field,
            detected_at=change.detected_at,
            old=change.old,
            new=change.new,
        ).save(self.conn)

    @staticmethod
    def _bar_fields(bar: Bar) -> dict[str, Any]:
        return bar.model_dump(exclude={"instrument_id"})

    @staticmethod
    def _bar_from(row: BarRow, instrument_id: InstrumentId) -> Bar:
        return Bar(instrument_id=instrument_id, **row.model_dump(exclude={"bar_id", "instrument"}))

    @staticmethod
    def _action_from(row: CorporateActionRow, instrument_id: InstrumentId) -> CorporateAction:
        return CorporateAction(
            instrument_id=instrument_id,
            source=row.source,
            action_date=row.action_date,
            kind=row.kind,
            value=row.value,
        )

    # -- Portfolios --

    def create_portfolio(
        self, owner: UserId, name: str, kind: PortfolioKind, custodian: str | None = None
    ) -> Portfolio:
        """Create a Portfolio owned by `owner`. A name is unique per owner, not globally."""
        if PortfolioRow.load_by_ak(self.conn, owner=owner, name=name) is not None:
            raise DuplicatePortfolio(f"{owner} already holds a portfolio named {name!r}")
        row = PortfolioRow(owner=owner, name=name, kind=kind, custodian=custodian).save(self.conn)
        self.conn.commit()
        return self._portfolio_from(row)

    def load_portfolio(self, portfolio_id: int) -> Portfolio | None:
        row = PortfolioRow.load_by_id(self.conn, portfolio_id)
        return None if row is None else self._portfolio_from(row)

    def portfolios_of(self, owner: UserId) -> list[Portfolio]:
        """The Portfolios `owner` holds, by name, and nobody else's."""
        rows = sorted(PortfolioRow.select(self.conn, owner=owner), key=lambda r: r.name)
        return [self._portfolio_from(row) for row in rows]

    def record_trade(
        self,
        portfolio_id: int,
        instrument_id: InstrumentId | str,
        traded_at: datetime,
        quantity: float,
        *,
        kind: TradeKind = TradeKind.REAL,
        cost: float | None = None,
        note: str | None = None,
    ) -> Trade:
        """Record a Trade as entered, under the Instrument named rather than its survivor.

        The Trade is validated before anything is written, and returned as `trades_of` would
        read it back.
        """
        if PortfolioRow.load_by_id(self.conn, portfolio_id) is None:
            raise UnknownPortfolio(f"portfolio {portfolio_id} is not stored")
        instrument = self._require_instrument(instrument_id)
        trade = Trade(
            id=-1,
            portfolio_id=portfolio_id,
            instrument_id=InstrumentId(instrument.instrument_id),
            traded_at=traded_at,
            quantity=quantity,
            kind=kind,
            cost=cost,
            note=note,
        )
        row = TradeRow(
            portfolio=portfolio_id,
            instrument=instrument.instrument_row_id,
            traded_at=trade.traded_at,
            quantity=trade.quantity,
            kind=trade.kind,
            cost=trade.cost,
            note=trade.note,
        ).save(self.conn)
        self.conn.commit()
        return self._trades_from([row])[0]

    def void_trade(self, trade_id: int, *, at: datetime | None = None) -> Trade:
        """Void a Trade at `at`, now by default. A Trade is voided once; again is refused."""
        row = TradeRow.load_by_id(self.conn, trade_id)
        if row is None:
            raise UnknownTrade(f"trade {trade_id} is not stored")
        if row.voided_at is not None:
            raise TradeAlreadyVoided(f"trade {trade_id} was voided at {row.voided_at}")
        row.voided_at = as_utc(datetime.now(UTC) if at is None else at)
        row.save(self.conn)
        self.conn.commit()
        return self._trades_from([row])[0]

    def load_trade(self, trade_id: int) -> Trade | None:
        row = TradeRow.load_by_id(self.conn, trade_id)
        return None if row is None else self._trades_from([row])[0]

    def trades_of(self, portfolio_id: int) -> list[Trade]:
        """Every Trade of a Portfolio in trade order, voided ones included and flagged.

        Instruments are reported as their survivors, as every read that returns Instruments is.
        """
        rows = sorted(
            TradeRow.select(self.conn, portfolio=portfolio_id),
            key=lambda r: (as_utc(r.traded_at), r.trade_id),
        )
        return self._trades_from(rows)

    def positions_at(self, portfolio_id: int, when: date) -> list[PortfolioPosition]:
        """A Portfolio's positions as of the end of `when` in UTC; see `derive_positions`."""
        return derive_positions(self.trades_of(portfolio_id), when)

    @staticmethod
    def _portfolio_from(row: PortfolioRow) -> Portfolio:
        return Portfolio(
            id=row.portfolio_id,
            owner=row.owner,
            name=row.name,
            kind=row.kind,
            custodian=row.custodian,
        )

    def _trades_from(self, rows: list[TradeRow]) -> list[Trade]:
        recorded: dict[int, InstrumentId] = {}
        for pk in {r.instrument for r in rows}:
            instrument = InstrumentRow.load_by_id(self.conn, pk)
            assert instrument is not None, "a Trade's Instrument is held by foreign key"
            recorded[pk] = InstrumentId(instrument.instrument_id)
        survivor = self._fold_ids(recorded.values())
        return [
            Trade(
                id=r.trade_id,
                portfolio_id=r.portfolio,
                instrument_id=survivor[recorded[r.instrument]],
                traded_at=r.traded_at,
                quantity=r.quantity,
                kind=r.kind,
                cost=r.cost,
                note=r.note,
                voided_at=r.voided_at,
            )
            for r in rows
        ]

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()
