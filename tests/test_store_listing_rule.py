"""The rule kind through the public seam of `cointoss.store` (ADR-0007, amended 2026-11-28).

A Universe Definition's rule is a rank band, a Listing Rule or none, and the stored revision says
which. The migration test builds a version-2 file by writing it with the shipped schema and then
removing what version 3 added, which leaves exactly the columns version 2 had.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from cointoss.instrument import (
    ExternalReference,
    FigiResolution,
    InstrumentId,
    InstrumentRegistry,
    InstrumentType,
    Observation,
    Source,
)
from cointoss.portfolio import PORTFOLIO_HELD
from cointoss.store import SCHEMA_VERSION, SchemaVersion, Store
from cointoss.universe import (
    Listing,
    MemberRole,
    RuleKind,
    UniverseDefinition,
    UniverseMemberRecord,
    UniverseParameters,
    evaluate,
)

D1, D2 = date(2026, 11, 1), date(2026, 11, 28)
TOP, GROWTH = Listing.YAHOO_INDUSTRY_TOP, Listing.YAHOO_INDUSTRY_GROWTH


@pytest.fixture
def db_path() -> Iterator[Path]:
    with TemporaryDirectory() as tmp:
        yield Path(tmp) / "cointoss.db"


def coins(store: Store, *symbols: str) -> list[InstrumentId]:
    """Store one native coin per symbol, so members have real Instruments to point at."""
    registry = InstrumentRegistry()
    ids: list[InstrumentId] = []
    for symbol in symbols:
        outcome = registry.observe(
            Observation(
                type=InstrumentType.CRYPTO,
                symbol=symbol,
                scope="native",
                observed_at=D1,
                source=Source.COINGECKO,
                references=(ExternalReference.provider_id("coingecko", symbol.lower()),),
                figi_resolution=FigiResolution.NOT_FOUND,
            )
        )
        assert outcome.instrument is not None
        store.save_instrument(outcome.instrument)
        ids.append(outcome.instrument.id)
    return ids


def pin(role: MemberRole, symbol: str, instrument_id: InstrumentId, revision: int):
    return UniverseMemberRecord(
        role=role,
        source=Source.COINGECKO,
        symbol_as_typed=symbol,
        instrument_id=instrument_id,
        added_in_revision=revision,
    )


def rule_kinds(path: Path, name: str) -> list[str | None]:
    with closing(sqlite3.connect(path)) as conn:
        rows = conn.execute(
            "SELECT r.rule_kind FROM UniverseRevision r JOIN UniverseDefinition d "
            "ON r.definition = d.universe_definition_id WHERE d.name = ? ORDER BY r.revision",
            (name,),
        )
        return [row[0] for row in rows]


def test_a_listing_rule_round_trips_and_its_kind_is_stored(db_path: Path):
    industries = UniverseDefinition.create(
        "yahoo-industries", UniverseParameters(listings=frozenset({TOP, GROWTH})), D1
    )
    with Store(db_path) as store:
        store.save_universe(industries)
        assert store.load_universe("yahoo-industries") == industries
    assert rule_kinds(db_path, "yahoo-industries") == ["listing"]


def test_a_revision_changing_the_rule_kind_reads_back_per_revision(db_path: Path):
    switched = UniverseDefinition.create(
        "top", UniverseParameters(enter_rank=100, exit_rank=120), D1
    ).edited(D2, enter_rank=None, exit_rank=None, listings=frozenset({TOP}))
    held = UniverseDefinition.create(PORTFOLIO_HELD, UniverseParameters(), D1)
    with Store(db_path) as store:
        store.save_universe(switched)
        store.save_universe(held)
        loaded = store.load_universe("top")
        assert loaded == switched
        assert loaded is not None
        assert [loaded.parameters_at(r).rule_kind for r in (1, 2)] == [
            RuleKind.RANK_BAND,
            RuleKind.LISTING,
        ]
    assert rule_kinds(db_path, "top") == ["rank_band", "listing"]
    assert rule_kinds(db_path, PORTFOLIO_HELD) == [None]


def _downgrade_to_version_2(path: Path) -> None:
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("ALTER TABLE UniverseRevision DROP COLUMN rule_kind")
        conn.execute("ALTER TABLE UniverseRevision DROP COLUMN listings")
        conn.execute("DELETE FROM SchemaVersion")
        conn.execute(
            "INSERT INTO SchemaVersion (version, applied_at) VALUES (2, '2026-11-01T00:00:00')"
        )
        conn.commit()


def test_a_version_2_store_migrates_and_its_definitions_evaluate_as_before(db_path: Path):
    with Store(db_path) as store:
        btc, eth, sol = coins(store, "BTC", "ETH", "SOL")
        top = UniverseDefinition.create(
            "cg-top-100", UniverseParameters(enter_rank=2, exit_rank=3), D1
        ).edited(D2, exclusions=frozenset({sol}))
        held = UniverseDefinition.create(
            PORTFOLIO_HELD, UniverseParameters(inclusions=frozenset({eth})), D1
        )
        store.save_universe(top, [pin(MemberRole.EXCLUSION, "SOL", sol, 2)])
        store.save_universe(held, [pin(MemberRole.INCLUSION, "ETH", eth, 1)])
        assert store.load_universe("cg-top-100") == top
        assert store.load_universe(PORTFOLIO_HELD) == held
    ranked = (sol, btc, eth)
    before = {d.name: evaluate(d.parameters, ranked, previous={eth}) for d in (top, held)}
    _downgrade_to_version_2(db_path)

    with Store(db_path) as store:
        assert store.migration_backup is not None
        assert [row.version for row in SchemaVersion.select(store.conn)] == [2, SCHEMA_VERSION]
        loaded_top = store.load_universe("cg-top-100")
        loaded_held = store.load_universe(PORTFOLIO_HELD)
    assert loaded_top == top
    assert loaded_held == held
    assert loaded_top is not None and loaded_held is not None
    after = {
        d.name: evaluate(d.parameters, ranked, previous={eth}) for d in (loaded_top, loaded_held)
    }
    assert after == before == {"cg-top-100": {btc, eth}, PORTFOLIO_HELD: {eth}}
    assert rule_kinds(db_path, "cg-top-100") == ["rank_band", "rank_band"]
    assert rule_kinds(db_path, PORTFOLIO_HELD) == [None]
