"""Importing a Portable Portfolio through the cointoss namespace: `import_portfolio`.

The source instance is `tests/test_app_portfolio.py`'s, swept on day 1 so it holds the top 120
coins; the target is a fresh store holding nothing, or the source itself. CoinGecko, OpenFIGI
and the clock are patched as there.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import pytest
import yaml
from lythonic.compose.namespace import Namespace
from woodglue.access import Caller

from cointoss.app import BadRequest, Conflict, NotFound, fragment_entry
from cointoss.instrument import InstrumentId
from cointoss.portable import PortablePortfolio
from cointoss.portfolio import PORTFOLIO_HELD
from cointoss.store import Store
from tests.test_app_portfolio import ALICE, BOB, BTC, CONFIG, DAY1_AT, NEO, acting_as, market

AFTER = DAY1_AT + timedelta(hours=1)
LATER = DAY1_AT.date() + timedelta(days=1)


def _home(tmp: str) -> Path:
    home = Path(tmp)
    (home / "cointoss.yaml").write_text(yaml.safe_dump(CONFIG))
    Store(home / "cointoss.db").close()
    return home


@pytest.fixture
async def source() -> AsyncIterator[tuple[Namespace, Path]]:
    """An instance after the day-1 sweep, which lists the top 120 coins."""
    with TemporaryDirectory() as tmp:
        home = _home(tmp)
        namespace = Namespace.from_dict([fragment_entry(data_dir=home)])
        with market(DAY1_AT):
            await namespace.get("data:sweep")()
        yield namespace, home


@pytest.fixture
def target() -> Iterator[tuple[Namespace, Path]]:
    """A fresh instance: a store holding no Instrument at all."""
    with TemporaryDirectory() as tmp:
        home = _home(tmp)
        yield Namespace.from_dict([fragment_entry(data_dir=home)]), home


def call(ns: Namespace, caller: Caller, node: str, **kwargs: Any) -> Any:
    with acting_as(caller):
        return ns.get(f"data:{node}")(**kwargs)


async def acall(ns: Namespace, caller: Caller, node: str, **kwargs: Any) -> Any:
    with market(AFTER), acting_as(caller):
        return await ns.get(f"data:{node}")(**kwargs)


async def test_a_portfolio_exported_from_one_store_imports_into_a_fresh_one(
    source: tuple[Namespace, Path], target: tuple[Namespace, Path]
):
    src, src_home = source
    portfolio = call(src, ALICE, "create_portfolio", name="main", kind="paper", custodian="Kraken")
    trades = [
        await acall(
            src,
            ALICE,
            "add_trade",
            portfolio_id=portfolio.id,
            instrument=instrument,
            quantity=quantity,
            cost=100.0,
        )
        for instrument, quantity in [(BTC, 0.5), ("neo", 10.0), (BTC, -0.2), (BTC, 40.0)]
    ]
    call(src, ALICE, "void_trade", trade_id=trades[-1].id)
    exported = call(src, ALICE, "export_portfolio", portfolio_id=portfolio.id).model_dump_json()

    dst, dst_home = target
    portable = PortablePortfolio.model_validate_json(exported)
    outcome = await acall(dst, BOB, "import_portfolio", portable=portable)

    imported = outcome.portfolio
    assert (imported.owner, imported.name, imported.kind, imported.custodian) == (
        "usr_bob",
        "main",
        "paper",
        "Kraken",
    )
    assert len(outcome.trades) == 3
    assert outcome.remapped == []
    with Store(src_home / "cointoss.db") as before, Store(dst_home / "cointoss.db") as after:
        positions = before.positions_at(portfolio.id, LATER)
        assert [p.instrument_id for p in positions] == [BTC, NEO]
        assert after.positions_at(imported.id, LATER) == positions
        assert after.require_universe(PORTFOLIO_HELD).parameters.inclusions == {
            InstrumentId(BTC),
            InstrumentId(NEO),
        }


def envelope(*instruments: dict[str, Any], name: str = "moved") -> PortablePortfolio:
    """A hand-written Portable Portfolio with one Trade of a unit in each Instrument."""
    return PortablePortfolio.model_validate(
        {
            "cointoss_portfolio_version": 1,
            "portfolio": {"name": name, "kind": "real"},
            "trades": [
                {
                    "instrument": {"source": "coingecko", **named},
                    "traded_at": "2026-09-30T12:00:00+00:00",
                    "quantity": 1.0,
                    "kind": "real",
                }
                for named in instruments
            ],
        }
    )


async def test_the_targets_resolution_wins_and_every_remapping_is_reported(
    source: tuple[Namespace, Path],
):
    ns, home = source
    portable = envelope(
        # Unknown Id, but the symbol is held here on the trade date.
        {"id": "crypto.native.bitcoin", "symbol": "BTC", "coingecko_id": "bitcoin"},
        {"id": "crypto.native.bitcoin", "symbol": "BTC"},
        # Unknown Id and symbol: minted, and held so the sweep prices it.
        {"id": "crypto.native.neo_2", "symbol": "NEO", "coingecko_id": "neo"},
        # A stored Id whose CoinGecko id says it is another coin is not adopted.
        {"id": BTC, "symbol": "ETH", "coingecko_id": "ethereum"},
        {"id": BTC, "symbol": "BTC", "coingecko_id": "bitcoin"},
    )

    outcome = await acall(ns, ALICE, "import_portfolio", portable=portable)

    assert [t.instrument_id for t in outcome.trades] == [BTC, BTC, NEO, "crypto.native.eth", BTC]
    assert [(r.file_id, r.target_id) for r in outcome.remapped] == [
        ("crypto.native.bitcoin", BTC),
        ("crypto.native.neo_2", NEO),
        (BTC, "crypto.native.eth"),
    ]
    with Store(home / "cointoss.db") as store:
        assert NEO in store.require_universe(PORTFOLIO_HELD).parameters.inclusions


async def test_any_trade_naming_nothing_here_aborts_the_import_and_all_are_reported(
    source: tuple[Namespace, Path],
):
    ns, home = source
    portable = envelope(
        {"id": "crypto.native.bianrensheng", "symbol": "币安人生"},
        {"id": "crypto.native.neo", "symbol": "NEO", "coingecko_id": "neo"},
        {"id": "crypto.native.nothing", "symbol": "!!!"},
    )

    with pytest.raises(NotFound) as refused:
        await acall(ns, ALICE, "import_portfolio", portable=portable)

    assert str(refused.value).startswith("nothing imported: 2 of 3 trades name no Instrument here:")
    assert refused.value.data == [
        {
            "trade": 1,
            "id": "crypto.native.bianrensheng",
            "symbol": "币安人生",
            "source": "coingecko",
            "reason": "observation symbol is empty after normalisation",
        },
        {
            "trade": 3,
            "id": "crypto.native.nothing",
            "symbol": "!!!",
            "source": "coingecko",
            "reason": "observation symbol is empty after normalisation",
        },
    ]
    assert "\n  trade 3: crypto.native.nothing (!!! at coingecko): " in str(refused.value)
    with Store(home / "cointoss.db") as store:
        assert store.portfolios_of("usr_alice") == []
        assert store.load_universe(PORTFOLIO_HELD) is None
        # The resolvable Instrument was minted on the way, and stays.
        assert store.load_instrument(NEO) is not None


async def test_the_name_is_the_files_or_the_one_given_and_must_be_free(
    source: tuple[Namespace, Path],
):
    ns, _ = source
    portable = envelope({"id": BTC, "symbol": "BTC"}, name="main")
    call(ns, ALICE, "create_portfolio", name="main")

    with pytest.raises(Conflict, match="'main'"):
        await acall(ns, ALICE, "import_portfolio", portable=portable)
    with pytest.raises(BadRequest, match="name"):
        await acall(ns, ALICE, "import_portfolio", portable=portable, name="  ")
    renamed = await acall(ns, ALICE, "import_portfolio", portable=portable, name=" copy ")
    assert renamed.portfolio.name == "copy"
    theirs = await acall(ns, BOB, "import_portfolio", portable=portable)
    assert (theirs.portfolio.owner, theirs.portfolio.name) == ("usr_bob", "main")
