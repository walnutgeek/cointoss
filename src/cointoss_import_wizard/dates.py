"""Plausible Date Ranges: when a row's cost per share could have been paid, from stored bars.

A broker's cost per share is often an average over several buys, so no date is certain. A
session matches when its low-high range, widened by a tolerance, holds the price; a close-only
source (CoinGecko) has only its close. Consecutive matching sessions form one range, most
recent first; sessions are the bars stored, so a stock's weekend, or any date with no bar, does
not break a range. `close`, `high` and `low` are compared, never `adj_close`.

Stored stock prices are split-adjusted. A price matching nothing is tried again as one paid
before each later split, divided by the splits since (`Basis.UNADJUSTED`). A price matching
still nothing gets the `NEAREST` sessions whose close is nearest it, each a range of one.

This is the reconstruct notebook's matching (`cointoss/examples/reconstruct-portfolio.ipynb`),
in plain Python over the rows `frame` sends rather than pandas, which the server need not have.
The notebook keeps its own copy.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable, Sequence
from enum import StrEnum
from typing import Any, ClassVar, NamedTuple

from lythonic.frame import FrameData
from pydantic import BaseModel, ConfigDict

__all__ = [
    "DEFAULT_TOLERANCE",
    "NEAREST",
    "Basis",
    "PlausibleRange",
    "Session",
    "Split",
    "UnadjustedTry",
    "basis_label",
    "matching_ranges",
    "nearest",
    "plausible_ranges",
    "range_label",
    "sessions_of",
    "splits_of",
    "unadjusted",
]

DEFAULT_TOLERANCE = 0.01
"""How far each session's low-high range is widened, as a fraction: 1%."""

NEAREST = 3
"""Sessions offered for a price that matches nothing."""


class Basis(StrEnum):
    """How a range's sessions relate to the price asked about."""

    AS_GIVEN = "as given"
    UNADJUSTED = "if unadjusted"
    """The price divided by `factor`, the splits since, matched sessions before the split."""
    NEAREST = "nearest close"
    """Nothing matched; the session's close is among the nearest the price."""


class PlausibleRange(BaseModel):
    """Consecutive stored sessions from `first` to `last` when a price could have been paid.

    `closest_date` is the session among them whose close is nearest the price, `closest_close`
    that close. `factor` is what the price was divided by for `Basis.UNADJUSTED`, else 1.
    """

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    first: dt.date
    last: dt.date
    sessions: int
    closest_date: dt.date
    closest_close: float
    basis: Basis = Basis.AS_GIVEN
    factor: float = 1.0


class Session(NamedTuple):
    """One stored bar: its session's date, low, high and close; no low or high when close-only."""

    date: dt.date
    low: float | None
    high: float | None
    close: float


class Split(NamedTuple):
    """A split: its date and ratio, new shares per old."""

    date: dt.date
    ratio: float


class UnadjustedTry(NamedTuple):
    """A price paid before `before` is `factor` times the stored, split-adjusted one."""

    factor: float
    before: dt.date


def _column(frame: FrameData, name: str) -> int:
    return frame.columns.index(name)


def _day(value: Any) -> dt.date:
    return value if isinstance(value, dt.date) else dt.date.fromisoformat(str(value))


def sessions_of(bars: FrameData) -> list[Session]:
    """The sessions of a `bars` frame for one Instrument, in date order; a bar with no close is
    skipped.

    >>> bars = FrameData(columns=["date", "low", "high", "close"], data=[
    ...     ["2024-03-02", None, None, 11.0], ["2024-03-01", 9.0, 12.0, 10.0], ["2024-03-03", 1, 2, None]])
    >>> [(s.date.day, s.low, s.close) for s in sessions_of(bars)]
    [(1, 9.0, 10.0), (2, None, 11.0)]
    """
    at, low, high, close = (_column(bars, c) for c in ("date", "low", "high", "close"))
    found = [
        Session(
            _day(row[at]),
            None if row[low] is None else float(row[low]),
            None if row[high] is None else float(row[high]),
            float(row[close]),
        )
        for row in bars.data
        if row[close] is not None
    ]
    return sorted(found, key=lambda s: s.date)


def splits_of(actions: FrameData) -> list[Split]:
    """Each split of a `corporate_actions` frame.

    >>> splits_of(FrameData(columns=["date", "kind", "value"], data=[
    ...     ["2024-06-10", "split", 10.0], ["2024-03-01", "dividend", 0.01]]))
    [Split(date=datetime.date(2024, 6, 10), ratio=10.0)]
    """
    at, kind, value = (_column(actions, c) for c in ("date", "kind", "value"))
    return [Split(_day(row[at]), float(row[value])) for row in actions.data if row[kind] == "split"]


def _closest(sessions: Sequence[Session], price: float) -> Session:
    """The session whose close is nearest `price`, the earliest on a tie."""
    return min(sessions, key=lambda s: abs(s.close - price))


def matching_ranges(
    sessions: Sequence[Session],
    price: float,
    tolerance: float,
    basis: Basis = Basis.AS_GIVEN,
    factor: float = 1.0,
) -> list[PlausibleRange]:
    """Runs of consecutive `sessions` whose widened low-high range holds `price`, latest first.

    >>> def s(day, low, high, close=None):
    ...     return Session(dt.date(2024, 3, day), low, high, close or (low + high) / 2)
    >>> found = matching_ranges(
    ...     [s(1, 9, 11), s(2, 10, 12), s(4, 11, 13), s(5, 20, 22), s(6, 12.1, 14)], 12.0, 0.01)
    >>> [(r.first.day, r.last.day, r.sessions, r.closest_date.day) for r in found]
    [(6, 6, 1, 6), (2, 4, 2, 4)]

    A close-only session matches on its close alone:

    >>> [r.first.day for r in matching_ranges([Session(dt.date(2024, 3, 1), None, None, 100.5)], 100, 0.01)]
    [1]
    """
    ranges: list[PlausibleRange] = []
    run: list[Session] = []

    def close_run() -> None:
        if run:
            closest = _closest(run, price)
            ranges.append(
                PlausibleRange(
                    first=run[0].date,
                    last=run[-1].date,
                    sessions=len(run),
                    closest_date=closest.date,
                    closest_close=closest.close,
                    basis=basis,
                    factor=factor,
                )
            )
            run.clear()

    for session in sorted(sessions, key=lambda s: s.date):
        low = session.close if session.low is None else session.low
        high = session.close if session.high is None else session.high
        if low * (1 - tolerance) <= price <= high * (1 + tolerance):
            run.append(session)
        else:
            close_run()
    close_run()
    return sorted(ranges, key=lambda r: r.last, reverse=True)


def nearest(sessions: Sequence[Session], price: float, n: int = NEAREST) -> list[PlausibleRange]:
    """The `n` sessions whose close is nearest `price`, nearest first, each a range of one.

    >>> found = nearest([Session(dt.date(2024, 3, d), None, None, c) for d, c in ((1, 5), (2, 9), (3, 7))], 8, 2)
    >>> [(r.closest_date.day, r.basis.value) for r in found]
    [(2, 'nearest close'), (3, 'nearest close')]
    """
    # Sorted by date first: the sort by distance is stable, so a tie goes to the earlier date.
    by_date = sorted(sessions, key=lambda s: s.date)
    by_distance = sorted(by_date, key=lambda s: abs(s.close - price))
    return [
        PlausibleRange(
            first=s.date,
            last=s.date,
            sessions=1,
            closest_date=s.date,
            closest_close=s.close,
            basis=Basis.NEAREST,
        )
        for s in by_distance[:n]
    ]


def unadjusted(splits: Iterable[Split]) -> list[UnadjustedTry]:
    """One try per split, latest first, each `factor` the product of the splits since.

    >>> unadjusted([Split(dt.date(2021, 7, 20), 4.0), Split(dt.date(2024, 6, 10), 10.0)])
    [UnadjustedTry(factor=10.0, before=datetime.date(2024, 6, 10)), UnadjustedTry(factor=40.0, before=datetime.date(2021, 7, 20))]
    """
    tries: list[UnadjustedTry] = []
    factor = 1.0
    for split in sorted(splits, key=lambda s: s.date, reverse=True):
        factor *= split.ratio
        tries.append(UnadjustedTry(factor, split.date))
    return tries


def plausible_ranges(
    sessions: Sequence[Session],
    splits: Iterable[Split],
    price: float,
    tolerance: float = DEFAULT_TOLERANCE,
) -> list[PlausibleRange]:
    """The Plausible Date Ranges of `price` among `sessions`, as the module describes.

    The ranges as given; else those of each unadjusted try, latest split first; else the
    nearest closes. Empty only without sessions.

    >>> bars = [Session(dt.date(2024, 6, d), None, None, c) for d, c in ((7, 120.0), (10, 121.0), (11, 125.0))]
    >>> [(r.first.day, r.basis.value, r.factor) for r in plausible_ranges(bars, [Split(dt.date(2024, 6, 10), 10.0)], 1200)]
    [(7, 'if unadjusted', 10.0)]
    >>> [r.closest_date.day for r in plausible_ranges(bars, [], 124)]
    [11]
    >>> [(r.closest_date.day, r.basis.value) for r in plausible_ranges(bars, [], 500)][:2]
    [(11, 'nearest close'), (10, 'nearest close')]
    """
    found = matching_ranges(sessions, price, tolerance)
    if found:
        return found
    for factor, before in unadjusted(splits):
        earlier = [s for s in sessions if s.date < before]
        found += matching_ranges(earlier, price / factor, tolerance, Basis.UNADJUSTED, factor)
    return found or nearest(sessions, price)


def range_label(found: PlausibleRange) -> str:
    """How the wizard shows a range to pick from, and notes the one a Trade's date came from.

    >>> r = PlausibleRange(first=dt.date(2024, 3, 2), last=dt.date(2024, 3, 4), sessions=2,
    ...     closest_date=dt.date(2024, 3, 4), closest_close=102.25)
    >>> range_label(r)
    '2024-03-04, close 102.25; 2024-03-02..2024-03-04, 2 sessions, as given'
    >>> range_label(r.model_copy(update={"basis": Basis.UNADJUSTED, "factor": 4.0, "sessions": 1}))
    '2024-03-04, close 102.25; 2024-03-02..2024-03-04, 1 session, if unadjusted, price / 4'
    """
    span = f"{found.first}..{found.last}, {found.sessions} session"
    span += "" if found.sessions == 1 else "s"
    return f"{found.closest_date}, close {found.closest_close:g}; {span}, {basis_label(found)}"


def basis_label(found: PlausibleRange) -> str:
    """A range's basis, with the factor the price was divided by when unadjusted.

    >>> r = PlausibleRange(first=dt.date(2024, 3, 2), last=dt.date(2024, 3, 2), sessions=1,
    ...     closest_date=dt.date(2024, 3, 2), closest_close=1.0, basis="if unadjusted", factor=40)
    >>> basis_label(r), basis_label(r.model_copy(update={"basis": Basis.NEAREST}))
    ('if unadjusted, price / 40', 'nearest close')
    """
    if found.basis is Basis.UNADJUSTED:
        return f"{found.basis.value}, price / {found.factor:g}"
    return found.basis.value
