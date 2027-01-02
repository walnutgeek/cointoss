"""The import wizard's Streamlit script, served by woodglue at `/ui/import_wizard/`.

Five steps, each kept in Streamlit's session state so a rerun does not repeat a call:

- **Positions.** Paste a CSV, or edit the table, with the columns `ticker, source, quantity,
  cost_per_share` (cost optional); several lots of a ticker are several rows.
- **Resolve.** One `search` per ticker at its source; the first candidate whose symbol is the
  ticker, stored with bars first, is picked, and the viewer chooses when there are several.
- **Load history.** One `ensure_history` per Instrument, submitted as an Operation and waited
  on, with progress. Operation ids are fixed per wizard session, so a rerun waits on the same
  Operations rather than submitting again.
- **Purchase dates.** A date for every row. A row with a cost per share gets its Plausible
  Date Ranges from `import_wizard.data:plausible_dates`, one call per Instrument and price,
  and takes the closest session of the one picked, the most recent by default. A row without
  a cost, or whose ranges cannot be had, takes one default date, today UTC. Any row may be
  given another date.
- **Review and import.** Portfolio name, kind and custodian; then `import_portfolio` into a
  new Portfolio, or the Portable Portfolio downloaded as JSON.

It reaches cointoss and its own namespace only through `cointoss.client`, with the Delegated
Token woodglue forwards for the viewer and `WOODGLUE_URL`, so it can do exactly what the
viewer could. What it decides is in `cointoss_import_wizard.wizard` and
`cointoss_import_wizard.dates`. `render` takes the viewer and a client factory, so a test can
drive it against any instance.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import uuid
from collections.abc import Callable
from functools import partial
from typing import Any, cast

import pandas as pd
import streamlit as st
from tornado.httpclient import HTTPClientError
from woodglue.rpc_errors import Conflict, WoodglueRpcError
from woodglue.ui_support import TOKEN_HEADER, ViewingUser, current_user

from cointoss.client import Client
from cointoss.history_model import HistoryOutcome
from cointoss.instrument import InstrumentId, Source
from cointoss.portable import ImportOutcome, PortableHeader, PortablePortfolio
from cointoss.portfolio import PortfolioKind
from cointoss.search_model import InstrumentCandidate
from cointoss_import_wizard import NAME
from cointoss_import_wizard.dates import DEFAULT_TOLERANCE, PlausibleRange, range_label
from cointoss_import_wizard.wizard import (
    COLUMNS,
    PositionError,
    PositionRow,
    RowDate,
    TickerKey,
    candidate_label,
    matching,
    parse_positions,
    portable_portfolio,
    read_csv,
    ticker_keys,
    trade_for,
)

ClientFactory = Callable[[], Client]

STEPS = ("Positions", "Resolve", "Load history", "Purchase dates", "Review and import")
POSITIONS, RESOLVE, HISTORY, DATES, REVIEW = range(len(STEPS))

PLAUSIBLE_DATES = f"{NAME}.data:plausible_dates"

SEARCH_LIMIT = 10
"""Candidates per source: enough to pick from once filtered to the ticker, as the notebook asks."""
DEFAULT_NAME = "imported"
CSV_SAMPLE = "ticker,source,quantity,cost_per_share\nNVDA,yahoo,40,24.85\nBTC,coingecko,0.25,61250"

API_ERRORS = (WoodglueRpcError, HTTPClientError, OSError)
"""What a refused or failed call raises: a JSON-RPC error, an HTTP one, or no connection."""

# Session state written by one step and read by the next; going back clears what follows.
TABLE = "table"
TABLE_VERSION = "table_version"
STEP = "step"
RUN = "run"
LOADED_POSITIONS = "positions"
CANDIDATES = "candidates"
PICKED = "picked"
HISTORIES = "histories"
RANGES = "ranges"
CHOSEN = "chosen"
IMPORTED = "imported"
DOWNSTREAM = {
    # A new run id, so a ticker picked anew is not sent under its earlier Operation's id.
    POSITIONS: (CANDIDATES, PICKED, RUN, HISTORIES, RANGES, CHOSEN, IMPORTED),
    RESOLVE: (PICKED, RUN, HISTORIES, RANGES, CHOSEN, IMPORTED),
    HISTORY: (HISTORIES, RANGES, CHOSEN, IMPORTED),
    DATES: (CHOSEN, IMPORTED),
    REVIEW: (IMPORTED,),
}

Ranges = list[PlausibleRange] | str
"""A row's Plausible Date Ranges, or why they could not be had."""


def _message(exc: Exception) -> str:
    return exc.message if isinstance(exc, WoodglueRpcError) else f"{type(exc).__name__}: {exc}"


def _go(step: int) -> None:
    """Move to `step`, forgetting what it and later steps worked out."""
    for key in DOWNSTREAM[step]:
        st.session_state.pop(key, None)
    st.session_state[STEP] = step
    st.rerun()


def _empty_table() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "ticker": pd.Series(dtype="string"),
            "source": pd.Series(dtype="string"),
            "quantity": pd.Series(dtype="float"),
            "cost_per_share": pd.Series(dtype="float"),
        }
    )


def _table_from_csv(text: str) -> pd.DataFrame:
    """The table a pasted CSV fills, checked and normalized; `PositionError` for a bad row."""
    positions = parse_positions(read_csv(text))
    return pd.DataFrame([p.model_dump(mode="json") for p in positions], columns=list(COLUMNS))


def _positions_step() -> None:
    st.write(
        "Paste a CSV with the columns `ticker, source, quantity, cost_per_share`, or edit the "
        "table. Source is `yahoo` for a stock, `coingecko` for a coin; cost per share may be "
        "left empty. Several lots of a ticker are several rows."
    )
    # Prefilled rather than a placeholder: placeholder text looks like input but submits as empty.
    text = st.text_area("CSV", value=CSV_SAMPLE, key="csv")
    if st.button("Use this CSV", key="use_csv"):
        try:
            st.session_state[TABLE] = _table_from_csv(text)
        except PositionError as exc:
            st.error(str(exc))
        else:
            # A new editor key drops the edits made to the table it replaces.
            st.session_state[TABLE_VERSION] = st.session_state.get(TABLE_VERSION, 0) + 1
    table = st.session_state.get(TABLE)
    edited: pd.DataFrame = st.data_editor(
        _empty_table() if table is None else table,
        num_rows="dynamic",
        hide_index=True,
        column_config={
            "ticker": st.column_config.TextColumn("ticker", required=True),
            "source": st.column_config.SelectboxColumn(
                "source", options=[s.value for s in Source], required=True
            ),
            "quantity": st.column_config.NumberColumn("quantity", min_value=0, required=True),
            "cost_per_share": st.column_config.NumberColumn("cost_per_share", min_value=0),
        },
        key=f"table.{st.session_state.get(TABLE_VERSION, 0)}",
    )
    if st.button("Next: resolve", type="primary", key="to_resolve"):
        rows = cast(list[dict[str, Any]], edited.to_dict("records"))
        try:
            positions = parse_positions(rows)
        except PositionError as exc:
            st.error(str(exc))
            return
        if not positions:
            st.error("no positions: paste a CSV or fill in the table")
            return
        st.session_state[LOADED_POSITIONS] = positions
        _go(RESOLVE)


def _search(
    client: ClientFactory, keys: list[TickerKey]
) -> dict[TickerKey, list[InstrumentCandidate]]:
    found: dict[TickerKey, list[InstrumentCandidate]] = {}
    with st.spinner("Searching..."), client() as c:
        for key in keys:
            listed: list[InstrumentCandidate] = c.call(
                "search",
                query=key.ticker,
                source=key.source.value,
                limit=SEARCH_LIMIT,
                return_type=list[InstrumentCandidate],
            )
            found[key] = matching(listed, key.ticker)
    return found


def _label_at(candidates: list[InstrumentCandidate], index: int) -> str:
    return candidate_label(candidates[index])


def _resolve_step(client: ClientFactory) -> None:
    positions: list[PositionRow] = st.session_state[LOADED_POSITIONS]
    keys = ticker_keys(positions)
    if CANDIDATES not in st.session_state:
        try:
            st.session_state[CANDIDATES] = _search(client, keys)
        except API_ERRORS as exc:
            st.error(_message(exc))
            if st.button("Back", key="back"):
                _go(POSITIONS)
            return
    candidates: dict[TickerKey, list[InstrumentCandidate]] = st.session_state[CANDIDATES]

    picked: dict[TickerKey, InstrumentCandidate] = {}
    for key in keys:
        ticker, source = key
        found = candidates[key]
        if not found:
            st.error(f"{ticker} at {source}: no candidate; fix the ticker or its source")
        elif len(found) == 1:
            st.write(f"**{ticker}** at {source}: {candidate_label(found[0])}")
            picked[key] = found[0]
        else:
            index: int = st.selectbox(
                f"{ticker} at {source}: {len(found)} candidates",
                range(len(found)),
                format_func=partial(_label_at, found),
                key=f"pick.{ticker}.{source}",
            )
            picked[key] = found[index]

    back, forward = st.columns(2)
    if back.button("Back", key="back"):
        _go(POSITIONS)
    if forward.button(
        "Next: load history", type="primary", disabled=len(picked) < len(keys), key="to_history"
    ):
        st.session_state[PICKED] = picked
        _go(HISTORY)


def _load_histories(
    client: ClientFactory, picked: dict[TickerKey, InstrumentCandidate]
) -> tuple[dict[TickerKey, HistoryOutcome], dict[TickerKey, str]]:
    """Each picked Instrument's `ensure_history` outcome, or why it failed."""
    run: str = st.session_state.setdefault(RUN, uuid.uuid4().hex)
    progress = st.progress(0.0, text="Loading history...")
    outcomes: dict[TickerKey, HistoryOutcome] = {}
    failed: dict[TickerKey, str] = {}
    with client() as c:
        operations = {
            key: c.submit(
                "ensure_history",
                # Fixed per wizard session: a rerun meets the Operation it already started.
                operation_id=f"{NAME}-{run}-{key.source}-{key.ticker}",
                instrument=str(candidate.instrument_id or candidate.symbol),
                source=candidate.source.value,
                coingecko_id=candidate.coingecko_id,
            )
            for key, candidate in picked.items()
        }
        for n, (key, operation) in enumerate(operations.items(), start=1):
            try:
                outcomes[key] = c.wait(operation.id, return_type=HistoryOutcome)
            except API_ERRORS as exc:
                failed[key] = _message(exc)
            progress.progress(n / len(operations), text=f"Loaded {n} of {len(operations)}")
    progress.empty()
    return outcomes, failed


def _history_step(client: ClientFactory) -> None:
    picked: dict[TickerKey, InstrumentCandidate] = st.session_state[PICKED]
    if HISTORIES not in st.session_state:
        try:
            outcomes, failed = _load_histories(client, picked)
        except API_ERRORS as exc:
            outcomes, failed = {}, {key: _message(exc) for key in picked}
        if failed:
            for (ticker, source), why in failed.items():
                st.error(f"{ticker} at {source}: {why}")
            back, retry = st.columns(2)
            if back.button("Back", key="back"):
                _go(RESOLVE)
            if retry.button("Try again", key="retry"):
                st.session_state.pop(RUN, None)
                st.rerun()
            return
        st.session_state[HISTORIES] = outcomes
    outcomes = st.session_state[HISTORIES]

    rows = [
        {
            "ticker": ticker,
            "source": str(source),
            "instrument_id": str(outcome.instrument_id),
            "bars_from": outcome.first_date,
            "bars_to": outcome.last_date,
            "bars_written": outcome.bars_written,
        }
        for (ticker, source), outcome in outcomes.items()
    ]
    st.dataframe(pd.DataFrame(rows), hide_index=True)
    for (ticker, _), outcome in outcomes.items():
        for source, why in outcome.failed.items():
            st.warning(f"{ticker}: no history from {source}: {why}")
        if outcome.first_date is None:
            st.warning(f"{ticker}: no bars, so its positions will have no value")

    back, forward = st.columns(2)
    if back.button("Back", key="back"):
        _go(RESOLVE)
    if forward.button("Next: purchase dates", type="primary", key="to_dates"):
        _go(DATES)


def _plausible_ranges(
    client: ClientFactory, positions: list[PositionRow], ids: list[InstrumentId]
) -> dict[int, Ranges]:
    """Each row with a cost's ranges, one `plausible_dates` call per Instrument and price."""
    asked: dict[tuple[InstrumentId, float], Ranges] = {}
    rows: dict[int, Ranges] = {}
    with st.spinner("Matching purchase dates..."), client() as c:
        for n, (position, instrument_id) in enumerate(zip(positions, ids, strict=True)):
            if position.cost_per_share is None:
                continue
            key = (instrument_id, position.cost_per_share)
            if key not in asked:
                try:
                    asked[key] = c.call(
                        PLAUSIBLE_DATES,
                        instrument_id=str(instrument_id),
                        price=position.cost_per_share,
                        tolerance=DEFAULT_TOLERANCE,
                        return_type=list[PlausibleRange],
                    )
                except API_ERRORS as exc:
                    asked[key] = _message(exc)
            rows[n] = asked[key]
    return rows


def _range_at(ranges: list[PlausibleRange], index: int) -> str:
    return range_label(ranges[index])


def _dates_step(client: ClientFactory) -> None:
    positions: list[PositionRow] = st.session_state[LOADED_POSITIONS]
    outcomes: dict[TickerKey, HistoryOutcome] = st.session_state[HISTORIES]
    ids = [outcomes[p.key].instrument_id for p in positions]
    if RANGES not in st.session_state:
        try:
            st.session_state[RANGES] = _plausible_ranges(client, positions, ids)
        except API_ERRORS as exc:
            st.session_state[RANGES] = {
                n: _message(exc) for n, p in enumerate(positions) if p.cost_per_share is not None
            }
    found: dict[int, Ranges] = st.session_state[RANGES]

    st.write(
        "A row with a cost per share offers the runs of sessions whose low-high range, widened "
        f"by {DEFAULT_TOLERANCE:.0%}, holds its price, most recent first; it takes the closest "
        "session of the one picked. Each Trade is dated at 12:00 UTC."
    )
    default = st.date_input(
        "Date of rows without a matched date",
        value=dt.datetime.now(dt.UTC).date(),
        key="default_date",
    )
    chosen: list[RowDate] = []
    for n, position in enumerate(positions):
        cost = "" if position.cost_per_share is None else f" at {position.cost_per_share:g}"
        st.markdown(f"**row {n + 1}**: {position.quantity:g} {position.ticker}{cost}")
        ranges = found.get(n)
        matched: PlausibleRange | None = None
        if isinstance(ranges, str):
            st.warning(f"row {n + 1}: no purchase dates matched: {ranges}")
        elif ranges == []:
            st.warning(f"row {n + 1}: no bars to match its price against")
        elif ranges is not None:
            index: int = st.selectbox(
                f"row {n + 1}: {len(ranges)} plausible date ranges",
                range(len(ranges)),
                format_func=partial(_range_at, ranges),
                key=f"range.{n}",
            )
            matched = ranges[index]
        override = st.date_input(
            f"row {n + 1}: another date, left empty for "
            + ("the default date" if matched is None else "the matched one"),
            value=None,
            key=f"date.{n}",
        )
        if override is not None:
            chosen.append(RowDate(override))
        elif matched is not None:
            chosen.append(RowDate(matched.closest_date, matched))
        else:
            chosen.append(RowDate(default))

    back, forward = st.columns(2)
    if back.button("Back", key="back"):
        _go(HISTORY)
    if forward.button("Next: review", type="primary", key="to_review"):
        st.session_state[CHOSEN] = chosen
        _go(REVIEW)


def _review_step(client: ClientFactory) -> None:
    positions: list[PositionRow] = st.session_state[LOADED_POSITIONS]
    picked: dict[TickerKey, InstrumentCandidate] = st.session_state[PICKED]
    outcomes: dict[TickerKey, HistoryOutcome] = st.session_state[HISTORIES]
    chosen: list[RowDate] = st.session_state[CHOSEN]

    name = st.text_input("Portfolio name", value=DEFAULT_NAME, key="name")
    kind = st.selectbox("Kind", [k.value for k in PortfolioKind], key="kind")
    custodian = st.text_input("Custodian (optional)", key="custodian")

    trades = [
        trade_for(p, picked[p.key], outcomes[p.key].instrument_id, row.on, row.picked_from)
        for p, row in zip(positions, chosen, strict=True)
    ]
    header = PortableHeader(
        name=name.strip(), kind=PortfolioKind(kind), custodian=custodian.strip() or None
    )
    portable = portable_portfolio(header, trades)
    st.dataframe(
        pd.DataFrame(
            [
                t.model_dump(mode="json", exclude={"instrument"})
                | {"instrument": str(t.instrument.id)}
                for t in portable.trades
            ]
        ),
        hide_index=True,
    )

    back, do_import, download = st.columns(3)
    if back.button("Back", key="back"):
        _go(DATES)
    download.download_button(
        "Download Portable Portfolio",
        json.dumps(portable.model_dump(mode="json"), indent=2) + "\n",
        file_name=f"{header.name or DEFAULT_NAME}.json",
        mime="application/json",
        key="download",
    )
    imported: ImportOutcome | None = st.session_state.get(IMPORTED)
    if do_import.button(
        "Import", type="primary", disabled=imported is not None or not header.name, key="import"
    ) and _import(client, portable):
        # Drawn again, with the button disabled once the Portfolio exists.
        st.rerun()
    if imported is not None:
        st.success(
            f"Portfolio {imported.portfolio.id}: {imported.portfolio.name}, "
            f"{len(imported.trades)} trades imported"
        )
        for remap in imported.remapped:
            st.info(f"{remap.file_id} imported as {remap.target_id}")
        if st.button("Start over", key="restart"):
            for key in list(st.session_state.keys()):
                del st.session_state[key]
            st.rerun()


def _import(client: ClientFactory, portable: PortablePortfolio) -> bool:
    """Whether `portable` was imported; the outcome is kept in session state, a failure shown."""
    try:
        with client() as c:
            outcome: ImportOutcome = c.call(
                "import_portfolio", portable=portable, return_type=ImportOutcome
            )
    except Conflict as exc:
        st.error(f"{exc.message}; choose another name")
        return False
    except API_ERRORS as exc:
        st.error(_message(exc))
        return False
    st.session_state[IMPORTED] = outcome
    return True


def render(user: ViewingUser | None, client: ClientFactory | None) -> None:
    st.set_page_config(page_title="Import portfolio")
    st.title("Import portfolio")
    if user is None or client is None:
        st.warning(f"Open the wizard through woodglue, at /ui/{NAME}/, signed in.")
        st.stop()
        return
    step: int = st.session_state.setdefault(STEP, POSITIONS)
    st.caption(f"Signed in as {user.name}. Step {step + 1} of {len(STEPS)}: {STEPS[step]}")
    if step == POSITIONS:
        _positions_step()
    elif step == RESOLVE:
        _resolve_step(client)
    elif step == HISTORY:
        _history_step(client)
    elif step == DATES:
        _dates_step(client)
    else:
        _review_step(client)


def main() -> None:
    headers = dict(st.context.headers)
    url = os.environ.get("WOODGLUE_URL")
    token = next((v for k, v in headers.items() if k.lower() == TOKEN_HEADER.lower()), None)

    def client() -> Client:
        return Client(url, token)

    # Without both, the client would fall back to `$COINTOSS_TOKEN` or the local admin token.
    render(current_user(headers), client if url and token else None)


if __name__ == "__main__":
    main()
