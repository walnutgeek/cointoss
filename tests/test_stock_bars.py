"""Stock bars (#40), through `cointoss.stock_bars.stock_bars`.

Yahoo is a fake standing in for `get_prices_batch` where `cointoss.stock_bars` calls it. Each
ticker has a synthetic economic value per weekday, smooth so a return never jumps, and Yahoo's
answer depends on the day it is asked, as the real one does: a split or a dividend dated on or
before that day has rescaled the history before it, and the session still trading that day is
in the answer too. Nothing touches the network.
"""

from __future__ import annotations

import math
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import pytest

from cointoss import FrameData
from cointoss.backfill import backfill
from cointoss.instrument import (
    FigiResolution,
    InstrumentId,
    InstrumentRegistry,
    InstrumentType,
    Observation,
    Source,
)
from cointoss.prices import CorporateActionKind
from cointoss.sources.yahoofinance import NoSuchTicker
from cointoss.stock_bars import StockBarsReport, stock_bars
from cointoss.store import Store
from cointoss.universe import (
    Listing,
    MemberRole,
    UniverseDefinition,
    UniverseMemberRecord,
    UniverseParameters,
)

FIRST = date(2026, 1, 5)
UNIVERSE = "stocks"
AAA = InstrumentId("stock.us.aaa")
BBB = InstrumentId("stock.us.bbb")


def weekdays(start: date, end: date) -> list[date]:
    days = (start + timedelta(days=n) for n in range((end - start).days + 1))
    return [d for d in days if d.weekday() < 5]


def next_weekday(day: date) -> date:
    day += timedelta(days=1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return day


@dataclass
class Listed:
    """One ticker's economic value and actions; `delisted` is its last session."""

    level: float
    splits: dict[date, float] = field(default_factory=dict)
    dividends: dict[date, float] = field(default_factory=dict)
    delisted: date | None = None

    def value(self, day: date) -> float:
        return self.level * (1 + 0.1 * math.sin(day.toordinal() / 7))

    def quoted(self, day: date) -> float:
        """The price the exchange printed on `day`, before any later split."""
        factor = math.prod(r for s, r in self.splits.items() if s > day)
        return self.value(day) * factor


@dataclass
class FakeYahoo:
    """`get_prices_batch` as of `today`, recording every call."""

    today: date
    listed: dict[str, Listed]
    calls: list[tuple[list[str], str | None, date | None]] = field(default_factory=list)

    def __call__(
        self, tickers: list[str], *, period: str | None = None, start: date | None = None
    ) -> dict[str, FrameData | NoSuchTicker]:
        self.calls.append((list(tickers), period, start))
        return {t: self.frame(t, start) for t in tickers}

    def frame(self, ticker: str, start: date | None) -> FrameData | NoSuchTicker:
        listed = self.listed.get(ticker)
        if listed is None or (listed.delisted is not None and listed.delisted < self.today):
            return NoSuchTicker(ticker)
        sessions = weekdays(FIRST, self.today)
        splits = {d: r for d, r in listed.splits.items() if d <= self.today}
        dividends = {d: v for d, v in listed.dividends.items() if d <= self.today}
        rows: list[list[Any]] = []
        for day in sessions:
            factor = math.prod(r for s, r in splits.items() if s > day)
            close = listed.quoted(day) / factor
            adj = close
            for ex, amount in dividends.items():
                if ex > day:
                    before = sessions[sessions.index(ex) - 1]
                    adj *= 1 - amount / (listed.quoted(before) / factor)
            if start is not None and day < start:
                continue
            volume = 1e6 * factor
            rows.append(
                [day.isoformat(), close, close * 1.01, close * 0.99, close, adj, volume]
                + [dividends.get(day, 0.0), splits.get(day, 0.0)]
            )
        columns = ["date", "Open", "High", "Low", "Close", "Adj Close", "Volume"]
        return FrameData(columns=[*columns, "Dividends", "Stock Splits"], data=rows)


@pytest.fixture
def store() -> Iterator[Store]:
    with TemporaryDirectory() as tmp, Store(Path(tmp) / "cointoss.db") as opened:
        yield opened


@pytest.fixture(autouse=True)
def no_pacing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("cointoss.stock_bars.YAHOO_INTERVAL", 0.0)


@pytest.fixture
def yahoo(monkeypatch: pytest.MonkeyPatch) -> FakeYahoo:
    fake = FakeYahoo(today=FIRST, listed={"AAA": Listed(100.0), "BBB": Listed(40.0)})
    monkeypatch.setattr("cointoss.stock_bars.get_prices_batch", fake)
    return fake


def stocks(store: Store, *symbols: str) -> None:
    registry = InstrumentRegistry()
    for symbol in symbols:
        result = registry.observe(
            Observation(
                type=InstrumentType.STOCK,
                symbol=symbol,
                scope="us",
                observed_at=FIRST,
                source=Source.YAHOO,
                figi_resolution=FigiResolution.NOT_FOUND,
            )
        )
        assert result.instrument is not None
        store.save_instrument(result.instrument)


def members(store: Store, day: date, *ids: InstrumentId) -> None:
    if store.load_universe(UNIVERSE) is None:
        parameters = UniverseParameters(listings=frozenset({Listing.YAHOO_INDUSTRY_TOP}))
        store.save_universe(UniverseDefinition.create(UNIVERSE, parameters, day))
    store.record_membership(UNIVERSE, day, ids)


async def run(store: Store, yahoo: FakeYahoo, session: date, **kwargs: Any) -> StockBarsReport:
    """A run after `session`'s close; Yahoo then already shows the next session trading."""
    yahoo.today = next_weekday(session)
    at = datetime.combine(yahoo.today, time(15, 0), UTC)
    return await stock_bars(store, at, session, **kwargs)


def yahoo_bars(store: Store, instrument_id: InstrumentId) -> dict[date, Any]:
    return {
        b.bar_date: b
        for b in store.bars_for(instrument_id, date.min, date.max, source=Source.YAHOO)
    }


async def test_a_new_member_gets_its_whole_history_and_nothing_after_the_session(
    store: Store, yahoo: FakeYahoo
):
    stocks(store, "AAA")
    session = date(2026, 11, 20)
    members(store, session, AAA)

    report = await run(store, yahoo, session)

    assert yahoo.calls == [(["AAA"], "max", None)]
    held = yahoo_bars(store, AAA)
    assert sorted(held) == weekdays(FIRST, session)
    assert (report.targets, report.full, report.bars) == (1, [AAA], len(held))
    assert report.failed == {} and report.restatements == 0


async def test_a_daily_run_writes_only_the_missing_sessions(store: Store, yahoo: FakeYahoo):
    stocks(store, "AAA")
    friday = date(2026, 11, 20)
    members(store, friday, AAA)
    await run(store, yahoo, friday)
    before = yahoo_bars(store, AAA)

    monday = date(2026, 11, 23)
    report = await run(store, yahoo, monday)

    assert yahoo.calls[-1] == (["AAA"], None, monday - timedelta(days=10))
    assert (report.full, report.bars) == ([], 1)
    after = yahoo_bars(store, AAA)
    assert sorted(after) == [*sorted(before), monday]
    assert all(after[d].fetched_at == before[d].fetched_at for d in before)


async def test_a_split_in_the_window_rewrites_history_without_a_restatement_or_a_jump(
    store: Store, yahoo: FakeYahoo
):
    split_day = date(2026, 11, 18)
    yahoo.listed["AAA"].splits[split_day] = 4.0
    stocks(store, "AAA")
    members(store, date(2026, 11, 13), AAA)
    await run(store, yahoo, date(2026, 11, 13))
    early = date(2026, 11, 2)
    assert yahoo_bars(store, AAA)[early].close == pytest.approx(
        yahoo.listed["AAA"].value(early) * 4
    )

    session = date(2026, 11, 20)
    report = await run(store, yahoo, session)

    assert [c[1:] for c in yahoo.calls[1:]] == [(None, session - timedelta(days=10)), ("max", None)]
    assert report.full == [AAA] and report.actions == 1 and report.restatements == 0
    held = yahoo_bars(store, AAA)
    assert held[early].close == pytest.approx(yahoo.listed["AAA"].value(early))
    assert held[early].volume == pytest.approx(4e6)
    (action,) = store.corporate_actions_for(AAA, date.min, date.max)
    assert (action.action_date, action.kind, action.value) == (
        split_day,
        CorporateActionKind.SPLIT,
        4.0,
    )
    assert store.restatements_for(AAA) == []
    returns = {
        p.bar_date: p.close / p.prev_close - 1
        for p in store.close_pairs(date(2026, 11, 1), session, instruments=[AAA])
    }
    assert abs(returns[split_day]) < 0.05

    # The next day's window shows the split again, now stored, so only the new session is written.
    again = await run(store, yahoo, date(2026, 11, 23))
    assert (again.full, again.bars) == ([], 1)


async def test_a_dividend_in_the_window_lowers_earlier_adj_close_and_leaves_close(
    store: Store, yahoo: FakeYahoo
):
    ex_day = date(2026, 11, 18)
    yahoo.listed["AAA"].dividends[ex_day] = 1.0
    stocks(store, "AAA")
    members(store, date(2026, 11, 13), AAA)
    await run(store, yahoo, date(2026, 11, 13))
    before = yahoo_bars(store, AAA)

    report = await run(store, yahoo, date(2026, 11, 20))

    assert report.full == [AAA] and report.actions == 1
    after = yahoo_bars(store, AAA)
    for day, old in before.items():
        assert after[day].close == pytest.approx(old.close)
        assert after[day].adj_close < old.adj_close
    assert store.restatements_for(AAA) == []
    (action,) = store.corporate_actions_for(AAA, date.min, date.max)
    assert (action.kind, action.value) == (CorporateActionKind.DIVIDEND, 1.0)


async def test_a_former_member_is_fetched_until_thirty_days_pass_with_no_bar(
    store: Store, yahoo: FakeYahoo
):
    stocks(store, "AAA", "BBB")
    start = date(2026, 10, 1)
    members(store, start, AAA, BBB)
    await run(store, yahoo, start)
    left = date(2026, 10, 2)
    members(store, left, BBB)
    yahoo.listed["AAA"].delisted = date(2026, 10, 9)

    # Both still trade: AAA, no longer a member, keeps getting bars.
    await run(store, yahoo, date(2026, 10, 5))
    assert max(yahoo_bars(store, AAA)) == date(2026, 10, 5)

    # Delisted after 2026-10-09: Yahoo has no history, and AAA's last bar ages.
    report = await run(store, yahoo, date(2026, 10, 30))
    assert "AAA" in yahoo.calls[-1][0] and AAA in report.failed
    assert max(yahoo_bars(store, AAA)) == date(2026, 10, 5)

    report = await run(store, yahoo, date(2026, 11, 5))
    assert all("AAA" not in c[0] for c in yahoo.calls[-1:])
    assert report.targets == 1 and AAA not in report.failed


async def test_a_window_reaches_back_to_the_latest_bar_after_a_long_gap(
    store: Store, yahoo: FakeYahoo
):
    stocks(store, "AAA")
    members(store, date(2026, 10, 1), AAA)
    await run(store, yahoo, date(2026, 10, 1))

    session = date(2026, 11, 2)
    report = await run(store, yahoo, session)

    assert yahoo.calls[-1] == (["AAA"], None, date(2026, 10, 1))
    assert report.bars == len(weekdays(date(2026, 10, 2), session))
    assert sorted(yahoo_bars(store, AAA)) == weekdays(FIRST, session)


async def test_a_batch_that_raises_fails_its_stocks_and_writes_nothing(
    store: Store, yahoo: FakeYahoo, monkeypatch: pytest.MonkeyPatch
):
    def broken(*_: object, **_kwargs: object) -> dict[str, Any]:
        raise ConnectionError("reset by peer")

    stocks(store, "AAA", "BBB")
    members(store, date(2026, 11, 20), AAA, BBB)
    monkeypatch.setattr("cointoss.stock_bars.get_prices_batch", broken)
    report = await run(store, yahoo, date(2026, 11, 20))
    assert sorted(report.failed) == [AAA, BBB]
    assert "reset by peer" in report.failed[AAA]
    assert yahoo_bars(store, AAA) == {}


async def test_crypto_members_are_not_stock_targets(store: Store, yahoo: FakeYahoo):
    registry = InstrumentRegistry()
    result = registry.observe(
        Observation(
            type=InstrumentType.CRYPTO,
            symbol="BTC",
            scope="native",
            observed_at=FIRST,
            source=Source.YAHOO,
        )
    )
    assert result.instrument is not None
    store.save_instrument(result.instrument)
    members(store, date(2026, 11, 20), result.instrument.id)
    report = await run(store, yahoo, date(2026, 11, 20))
    assert report.targets == 0 and yahoo.calls == []


async def test_the_backfill_fills_stock_bars_for_the_latest_session_closed(
    store: Store, yahoo: FakeYahoo
):
    stocks(store, "AAA")
    friday = date(2026, 11, 20)
    members(store, friday, AAA)
    yahoo.today = date(2026, 11, 23)

    # Sunday evening in New York: Friday is the latest session closed.
    report = await backfill(store, datetime(2026, 11, 23, 1, 0, tzinfo=UTC))

    assert report.targets == 0
    assert report.stocks.session == friday and report.stocks.full == [AAA]
    assert max(yahoo_bars(store, AAA)) == friday


async def test_stocks_with_differing_latest_bars_share_one_batch(store: Store, yahoo: FakeYahoo):
    stocks(store, "AAA", "BBB")
    members(store, date(2026, 10, 1), AAA)
    await run(store, yahoo, date(2026, 10, 1))
    members(store, date(2026, 10, 8), AAA, BBB)
    # Yahoo fails AAA that day, so its latest bar stays a week behind BBB's.
    yahoo.listed["AAA"].delisted = date(2026, 10, 1)
    await run(store, yahoo, date(2026, 10, 8))
    yahoo.listed["AAA"].delisted = None

    session = date(2026, 11, 2)
    report = await run(store, yahoo, session)

    assert yahoo.calls[-1] == (["AAA", "BBB"], None, date(2026, 10, 1))
    assert report.bars == len(weekdays(date(2026, 10, 2), session)) + len(
        weekdays(date(2026, 10, 9), session)
    )
    for instrument_id in (AAA, BBB):
        assert sorted(yahoo_bars(store, instrument_id)) == weekdays(FIRST, session)


async def test_a_standing_inclusion_is_covered_before_any_membership_and_an_exclusion_is_not(
    store: Store, yahoo: FakeYahoo
):
    stocks(store, "AAA", "BBB")
    session = date(2026, 11, 20)
    parameters = UniverseParameters(inclusions=frozenset({AAA, BBB}), exclusions=frozenset({BBB}))
    records = [
        UniverseMemberRecord(role=role, source=Source.YAHOO, symbol_as_typed=s, instrument_id=i)
        for role, s, i in [
            (MemberRole.INCLUSION, "AAA", AAA),
            (MemberRole.INCLUSION, "BBB", BBB),
            (MemberRole.EXCLUSION, "BBB", BBB),
        ]
    ]
    store.save_universe(UniverseDefinition.create("held", parameters, session), records)

    report = await run(store, yahoo, session)

    assert yahoo.calls == [(["AAA"], "max", None)]
    assert (report.targets, report.full) == (1, [AAA])


async def test_named_instruments_are_the_only_targets_member_or_not(store: Store, yahoo: FakeYahoo):
    stocks(store, "AAA", "BBB")
    session = date(2026, 11, 20)
    members(store, session, BBB)

    report = await run(store, yahoo, session, instruments=[AAA])

    assert yahoo.calls == [(["AAA"], "max", None)]
    assert (report.targets, report.full) == (1, [AAA])
    assert yahoo_bars(store, BBB) == {}


def broken_closes(yahoo: FakeYahoo, rows: slice) -> Any:
    """`yahoo`, with a negative close on the `rows` of AAA's frame."""

    def fetch(tickers: list[str], **kwargs: Any) -> dict[str, FrameData | NoSuchTicker]:
        frames = yahoo(tickers, **kwargs)
        frame = frames["AAA"]
        assert isinstance(frame, FrameData)
        for row in frame.data[rows]:
            row[frame.columns.index("Close")] = -1.0
        return frames

    return fetch


async def test_a_dividend_above_the_prior_close_keeps_the_history_without_its_adj_close(
    store: Store, yahoo: FakeYahoo
):
    """Yahoo's back-adjustment goes negative before such a dividend; the closes still stand."""
    ex = date(2026, 6, 1)
    yahoo.listed["AAA"] = Listed(100.0, dividends={ex: 150.0})
    stocks(store, "AAA")
    session = date(2026, 11, 20)
    members(store, session, AAA)

    report = await run(store, yahoo, session)

    held = yahoo_bars(store, AAA)
    assert sorted(held) == weekdays(FIRST, session)
    assert all(b.adj_close is None for d, b in held.items() if d < ex)
    assert all(b.adj_close is not None for d, b in held.items() if d >= ex)
    assert report.failed == {} and report.invalid_bars == {}


async def test_an_invalid_session_is_skipped_and_counted_and_the_rest_written(
    store: Store, yahoo: FakeYahoo, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr("cointoss.stock_bars.get_prices_batch", broken_closes(yahoo, slice(0, 1)))
    stocks(store, "AAA")
    session = date(2026, 11, 20)
    members(store, session, AAA)

    report = await run(store, yahoo, session)

    assert sorted(yahoo_bars(store, AAA)) == weekdays(FIRST, session)[1:]
    assert report.invalid_bars == {AAA: 1}
    assert report.failed == {}


async def test_a_history_with_no_valid_session_fails(
    store: Store, yahoo: FakeYahoo, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr("cointoss.stock_bars.get_prices_batch", broken_closes(yahoo, slice(None)))
    stocks(store, "AAA")
    session = date(2026, 11, 20)
    members(store, session, AAA)

    report = await run(store, yahoo, session)

    assert yahoo_bars(store, AAA) == {}
    assert "no valid session" in report.failed[AAA]
