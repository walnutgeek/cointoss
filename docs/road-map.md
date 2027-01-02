# Road Map

Where cointoss is, where it is going, and what has to be decided before it gets there. Updated
as directions change. Decisions that survive belong in `docs/adr/`; vocabulary belongs in
`CONTEXT.md`. This file holds the parts that are still moving.

Last updated: 2027-01-01, at `2691e4c`.

## Where we are

Twelve ADRs. 790 tests, lint clean. Released as v0.0.1 and v0.0.2 on PyPI. The persistence layer
(issue #5, ADR-0007, 0008 and 0009) is built: identity, Universe Definitions, membership intervals,
Evaluation Runs, matrix entries and price history all persist, and every read folds supersession.

Two instances run on one host as `systemd --user` units (#23), each sweeping CoinGecko daily:

| Instance | Unit | Code | Bars since |
| --- | --- | --- | --- |
| dev | `cointoss` | this checkout's `.venv` | 2026-10-01 |
| int | `cointoss-int` | the released package (`uv tool`) | 2026-10-06 |

Both are backed up daily by a timer in the deployment repo (net00), which calls `cointoss backup`
where the build has it (#24); `cointoss restore` puts a backup into a stopped instance. Auth is woodglue's `AuthStore` (0.0.9): a built-in admin User
whose bearer token `cointoss token` prints; no Identity Provider is configured yet.

### Built

| Module | What it owns |
| --- | --- |
| `cointoss.instrument` | Instrument identity. Immutable `{type}.{scope}.{symbol}` ids, resolution by External Reference, supersession, Ticker History. ADR-0004. |
| `cointoss.series` | `UniverseSeries` and `ExposureSeries` over lythonic value types. Step lookup, whole values per date. ADR-0003. |
| `cointoss.risk` | `RiskModel` with a revision log, `CovarianceSeries` declared and never recomputed. Exact-date lookup. ADR-0005. |
| `cointoss.sources.openfigi` | OpenFIGI v3 batch mapping, paced to the rate limit, a 429 optionally sent again (#39). Uncached, deliberately. ADR-0006. |
| `cointoss.sources.yahoofinance` | `get_info`, `get_prices`, batched `get_prices_batch` (#40), `lookup`, and each industry's top and fastest-growing companies (`industry_listings`, #38), and the industries themselves (`industries`, #42). Cached. |
| `cointoss.sources.coingecko` | Coin list, markets, detail, OHLC, market chart. Cached. |
| `cointoss.universe` | `UniverseDefinition` with a revision log, Inclusions and Exclusions, pure evaluation of a rank band or a Listing Rule (#38). ADR-0007. |
| `cointoss.prices` | `Bar`, `CorporateAction`, `Restatement`, source mapping, split-aware restatement detection. ADR-0009. A Yahoo `adj_close` below zero is read as null and a row making no valid Bar is skipped, both reported, rather than failing the frame (#45). |
| `cointoss.store` | The only module that touches SQL. Eighteen tables, enforced pragmas, `SchemaVersion` with migrations. Membership by date or Instrument, bars resolved through Price Sources and dated by the session closed (Session Offset). Schema version 3 stores each Universe Definition revision's rule kind (#38). ADR-0008. |
| `cointoss.portfolio` | `Portfolio` owned by a User, single-leg `Trade` voided rather than deleted, `PortfolioPosition` derived on read with average cost (#32). Stored as `Portfolio` and `Trade`, schema version 2. ADR-0001. |
| `cointoss.portable` | The Portable Portfolio (#46): one Portfolio's standing Trades as a versioned JSON envelope, each Instrument by Id with its Identity Source ticker, CoinGecko id and FIGI as fallback. No ids, owner or voided Trades. The models export and import (#47) share. ADR-0011. |
| `cointoss.datasets` | Datasets read through `frame` (#27, ADR-0010): `instruments`, `industries` (#42), `bars`, `returns`, `corporate_actions` (#51), `membership`, `changes`, `runs`, and the owned `trades`, `positions` and `portfolio_value`, each holding only the caller's Portfolios and valued at resolved closes (#34). `load` into pandas for the explorer. What a client needs, the column types, `load` and `typed_frame`, is in `cointoss.dataset_model`, which imports no store (#56). |
| `cointoss.client` | Calling an instance synchronously from a notebook or script (#44, #50, #52), a woodglue `SyncWoodglueClient` subclass, so its Operations (`submit`, `wait`) come with it: `frame` reads a Dataset into a typed DataFrame, `datasets` lists them, and `call` calls any node, its result typed by the server's OpenAPI spec and its errors woodglue's typed classes. `frame_data` and `typed` read a Dataset over any woodglue client, in-process included, for an Extension's node (#56). Imports no store; a `Client` given a URL and a token loads none. |
| `cointoss.ingest` | Pinning a typed ticker: the mandatory FIGI attempt, resolve or mint, retrying an unresolved Instrument. ADR-0004. The daily market sweep (#19): CoinGecko `markets` to Instruments, membership and the day's bars with market cap, written only within the bar window after 00:00 UTC and never over a bar already stored. An Inclusion the listing leaves out is fetched by its CoinGecko id (#33). |
| `cointoss.backfill` | History backfill (#26): every coin ever a member gets a bar for each date with no stored one, from CoinGecko `market_chart` (90 to 365 days) and, for a coin whose Yahoo pair (a hand-kept ticker, `{SYMBOL}-USD`, or a suffixed ticker Yahoo search lists, #36) agrees with CoinGecko within 3% in median over 30 sessions, from Yahoo `period="max"` before today UTC. An accepted pair is a Yahoo External Reference and Ticker History; nothing stored is overwritten. ADR-0009. Then stock bars, through `cointoss.stock_bars` (#40). Or only the Instruments a caller names, member or not (#49); each failure is reported under its source. |
| `cointoss.stocks` | The stock sweep (#39): Yahoo's industry lists into `yahoo-industries` membership, once per US session. Tickers pinned by Ticker History at `yahoo`, else through one batched FIGI call minting `stock.us.*`; then every unresolved stock's FIGI attempt retried. A golden FIGI file of 19 tricky tickers replays offline. Each stock's Yahoo sector and industry into the `yahoo-industry` Exposure Series, appended only on change (#42). Then the stocks' bars (`cointoss.stock_bars`). |
| `cointoss.stock_bars` | Stock bars (#40): Yahoo `period="max"` for a stock with no bar, else a ten-day window reaching back to its latest bar, writing the sessions not stored; a new split or dividend in the window re-fetches and overwrites the whole history. Current members and standing Inclusions of every universe (#41), and former members with a bar in the last 30 days. Batched `yf.download`, run by the stock sweep and by `backfill`, or for the stocks a caller names instead (#49). Sessions skipped as invalid are counted in the report; a history with no valid session fails (#45). |
| `cointoss.history` | One Instrument's whole history now (#49): the backfill run for it alone, a stock's Yahoo `period="max"` or trailing window, a coin's CoinGecko window and its Yahoo pair on price agreement. Missing dates only; an Instrument with any bar is not fetched unless `refresh` (#53). `HistoryOutcome`: the Id, whether it was minted, whether it was fetched, bars written, the span of its resolved bars, and each source's failure. |
| `cointoss.search` | Instrument Candidates for a query (#48): stored Instruments by Ticker History symbol or name, folded to the Survivor, then Yahoo `lookup`, then CoinGecko's coin list (kept in process for six hours), each marked with its Instrument, `has_bars` and `first_bar` when stored. A read: pins nothing, no FIGI call. `limit` caps each source. `InstrumentCandidate` lives in `cointoss.search_model`, and `HistoryOutcome` in `cointoss.history_model`, so a client types them without the store (#56). |
| `cointoss.config` | Universe Declarations in config, reconciled into stored Universe Definitions (#20). `Settings`: the data directory (`--data-dir`, `COINTOSS_HOME`, `~/.local/share/cointoss`), its `cointoss.db` and optional `cointoss.yaml` with `top_n` and `bar_window_hours` (#21). |
| `cointoss.app` | The `CointossApp` namespace fragment (#21): a `sweep` node on a daily cron trigger, idempotent within a UTC day and serialised by a lock file, a `backfill` node on its own daily trigger an hour later, taking the lock for each write, a `stock_sweep` node on a weekday trigger after the US close (#39), and read nodes `members`, `changes`, `bars`, `universes_of`, `runs`, `universes` and `search` (#48, `cointoss.search`) served over woodglue JSON-RPC. Portfolio writes `create_portfolio`, `add_trade`, `void_trade` behind the `portfolio` Role's `call cointoss.portfolio` Grant, owner-only, a traded Instrument held in `portfolio-held` (#33), and `list_portfolios`, `export_portfolio` (#46) and `import_portfolio` (#47) behind the same Grant. Import resolves each Trade's Instrument by the file's Id, else its symbol on the trade date, else pins or mints it as `add_trade` does, reports each Id it remapped, and creates nothing if any Trade names no Instrument. `ensure_history` (#49), behind `write` too, pins an Instrument as `add_trade` does and fills its missing bars now, through `cointoss.history`, without holding it in `portfolio-held`. |
| `cointoss.extension` | Extensions (#54, ADR-0012): the `Extension` manifest (name, summary, optional fragment, UIs, suggested Roles), `discover()` through the `cointoss.extensions` entry point group, skipping a broken one, and what `init` prints: the `woodglue.yaml` entries an Extension lacks (`missing_config`) and its UIs no Role but `admin` may open with their Grants (`uncovered_uis`). Never writes a config; cointoss never imports an Extension. |
| `cointoss.cli` | The `cointoss` command (#22): `init` writes `cointoss.yaml`, `woodglue.yaml` and the store, idempotently, and with `--systemd` the `systemd --user` unit; `sweep` runs today's sweep through the fragment's node, with no date to choose; `backfill [--days N]` runs the backfill node; `sweep-stocks [--force]` runs the stock sweep, and `init` reports a missing stock trigger (#39); `status` and `token`. `init --unit`, `--port` and `--schedule` let instances run side by side (#23). `portfolio create`, `trade add` and `trade void` call the portfolio writes over JSON-RPC with a bearer token, against the local instance or any `--url` (#33); `portfolio list` prints the Portfolios the token's User owns; `portfolio export [--out PATH]` writes a Portable Portfolio as JSON (#46), and `portfolio import PATH [--name N]` reads one, from stdin for `-`, into a new Portfolio, listing each Id remapping (#47). `init` lists installed Extensions and prints the entries each lacks (#54). |
| `cointoss_import_wizard` | The sample Extension (#55, ADR-0012), a top-level package in the cointoss wheel registered under `cointoss.extensions`: a Streamlit wizard at `/ui/import_wizard/` that takes positions as a pasted CSV or an edited table, resolves each ticker with `search`, loads each Instrument's history with `ensure_history` as Operations, dates each row with a cost from its Plausible Date Ranges (#56), and imports a new Portfolio of `synthetic` Trades at noon UTC on a date per row, or downloads the Portable Portfolio. Its namespace `import_wizard` serves `plausible_dates`, reading bars and splits through woodglue's in-process client as the Caller. Calls cointoss only through `cointoss.client` with the viewer's Delegated Token; its decisions are plain functions in `wizard.py` and `dates.py`; none of it loads `cointoss.store`, which a test checks. |

### Not built

Everything that makes it a system rather than a library:

- **Missed days have no membership.** A day the machine was down for is never swept, so it has
  no Evaluation Run or membership; the daily backfill (#26) fills its bars, and those of a sweep
  later than the bar window, but membership is not backfilled (ADR-0008 amendment).
- **No crypto retry runner.** The stock sweep retries every unresolved stock each run (#39);
  nothing runs the unresolved retry queue for crypto.
- **No returns.** Nothing turns prices into returns, so no covariance can be computed; the only
  way one enters the system today is a vendor import.
- **No Portfolio Snapshot.** Positions and value are derived on read from the Trades (#34);
  `PortfolioSnapshot` is deferred until replaying them is slow.

## Direction

Stand up a running cointoss instance that accumulates market data on a schedule, maps it to
stable Instrument identity, maintains universes per source, derives returns, and thereby has
everything in place for portfolio tracking and risk estimation.

The shape of it:

```
Yahoo Finance ─┐                    ┌─ UniverseSeries "yahoo-listed"
               ├─ ingest ─ Instrument ─┤
CoinGecko ─────┘   (FIGI-anchored)  └─ UniverseSeries "coingecko-listed"
                        │
                        ├─ price history ─ returns ─ CovarianceSeries
                        └─ Portfolio / Trade ─ Position ─ valuation
```

Nothing in that diagram is speculative about the parts already built — identity, universes and
declared covariance exist and are tested. Storage is built too. What is missing is the plumbing that feeds
it.

## What a running instance needs

lythonic already supplies most of the machinery, which is worth knowing before designing any of
it:

- **`lythonic.state`** is a SQLite ORM: `DbModel`, `DbConfig`, `DbFile`, `Schema`, alternative
  keys. This is the persistence answer; there is no need to choose a database.
- **`lythonic.compose.engine`** loads an `EngineConfig` from `lyth.yaml` and resolves three
  stores: `cache.db`, `dags.db`, `triggers.db`.
- **`lythonic.compose.namespace`** registers fragments and nodes, and applies cache config.
  Both source adapters are already `NamespaceFragment`s with `@nsnode(tags=["api"])`.
- **`lythonic.compose.trigger`** runs cron-scheduled polls against registered DAGs.
- **`lythonic.compose.dag_runner`** executes DAGs with provenance.
- **woodglue** serves it: apps, service, mount, CLI, UI.

So "run an instance" is mostly configuration and wiring, plus the genuinely new pieces: the
ingest sweep and returns.

## Proposed build order

Each step is independently useful and leaves the system working. Priority is a running instance
early, because accumulated history is the one thing that cannot be produced later.

1. **Persistence for what exists.** Done (#5). `cointoss.store` to ADR-0008, with a seeded
   property test keeping the store's diff-and-close honest against `UniverseSeries.append`.
2. **Universe Definitions.** Done. ADR-0007's recipe, revision log, Inclusions and Exclusions, the
   pure evaluator, and pinning a typed ticker.
3. **Price storage.** Done (#16). ADR-0009's Bars, Corporate Actions and Restatements.
4. **MVP: a running crypto instance (#18).** Done, running since 2026-09-30. CoinGecko only. A daily sweep shortly after 00:00
   UTC turns `markets` into Instruments, `cg-top-100` membership (enter 100, exit 120,
   configurable) and the day's bars; a woodglue namespace serves it over JSON-RPC on 127.0.0.1;
   `cointoss init`, `woodglue.yaml`, cron triggers and a `systemd --user` unit keep it running.
   Tickets #19-#23; a second, integration instance runs the released package since 2026-10-06.
5. **Next milestone: explorable data on int.** Decided 2026-10-23. Three weeks of bars is too
   little to analyse, and the UI should not be tied to the datasets that exist today. In order:
   1. **Backup and restore (#24).** Done. Protects the history before anything else touches it.
   2. **History backfill.** Moved to step 6 and widened to Yahoo (#26).
   3. **A generic dataset API (#27, ADR-0010).** Done. On the cointoss namespace: `datasets()` names
      each dataset, its columns and its params' JSON Schema, `frame(dataset, params)` returns it as
      a table. First datasets: instruments, bars, returns derived on read, membership, universe
      changes and runs. A new collection (Yahoo, portfolio) becomes a new dataset, not new UI code.
   4. **A Streamlit explorer (#28).** Done. Served by woodglue at `/ui/explore/` (`kind: streamlit`). It reads
      only through the dataset API with the viewer's Delegated Token, never `cointoss.db`, and its
      `grants` limit it to the read methods. Pick a dataset, filter, chart, pivot, download.
   5. **Google and GitHub sign-in on int (#29)**, with int staying tailnet-only: no Tailscale
      Funnel. int is the Tailscale Service `svc:cointoss-int`; guests are invited to the tailnet
      and granted only that Service on port 443, and Google or GitHub says who they are. Anyone who
      signs in becomes a User with no Roles (pending) until the admin approves or disables them.
      Registering the OAuth apps is manual; `woodglue.yaml` gets the providers, `public_url`,
      admission (`anyone`, with no default Roles) and roles.
6. **Yahoo crypto bars.** Decided 2026-10-30. Years of history for valuing a portfolio and
   for returns, beyond CoinGecko's 365-day window. In order:
   1. **Session Offset on read (#31).** Done. CoinGecko's bar stamped D+1 closes D; resolved
      reads (`bars_for`, `member_bars`, the `bars` and `returns` datasets) date each bar by the
      session it closes, so a per-date fallback splices like with like (ADR-0009 amendment).
      Reads of one source keep the stamped date.
   2. **History backfill (#26).** Done. One `backfill` for both sources, filling only dates with no
      stored bar: CoinGecko `market_chart` for its window, and Yahoo `period="max"` for coins whose
      Yahoo pair (hand-kept, `{SYMBOL}-USD`, or found by search, #36) passes a price-agreement check against CoinGecko. Price Sources stay
      Yahoo first. On demand (`cointoss backfill`) and daily, on its own trigger an hour
      after the sweep; an existing `woodglue.yaml` needs the trigger added, which `init` reports.
7. **Crypto portfolio.** Decided 2026-10-30 (ADR-0001 amendment). Independent of step 6 until
   valuation. Single-leg trades with no cash leg, UTC timestamps, voided rather than deleted,
   average cost, each Portfolio owned by a User, USD only, no Snapshot yet. Real holdings live on
   int, so it ships in a release.
   1. **Storage (#32).** Done. `Portfolio` and `Trade` tables, positions on read.
   2. **Writes (#33).** Done. `create_portfolio`, `add_trade` and `void_trade` over JSON-RPC,
      each requiring woodglue's Required Action `write` (#37), which the `portfolio` Role and
      `admin` hold and no `call` Grant, the explorer's Delegated Token included, reaches; the caller owns what it creates and touches only its
      own. `cointoss portfolio create`, `trade add` and `trade void` are clients of them. A traded
      Instrument is an Inclusion of `portfolio-held`, which the sweep evaluates and prices,
      fetching by CoinGecko id an Inclusion the `markets` listing leaves out.
   3. **Datasets (#34).** Done. `trades`, `positions` and `portfolio_value`, each the caller's own
      only: an owned Dataset is read for the Caller's User id, as a write is, and another User's
      Portfolio named in its params is `NotFound`. A position on D is valued at the close `bars`
      shows for D; without one its close and value are null, and a Portfolio's value on that date
      is null with the unpriced positions counted, never a partial sum, and it has no row
      before its first Trade. The explorer charts `portfolio_value` with no new UI code (ADR-0010
      amendment).
   4. **Moving a Portfolio between instances.** Decided 2026-12-11 (ADR-0011). A Portable
      Portfolio: one Portfolio as a versioned, vendor-neutral JSON envelope, not a system of
      record. Done. Export (#46): `export_portfolio` and `cointoss portfolio export`. Import
      (#47): `import_portfolio` and `cointoss portfolio import` read the same models into a
      Portfolio the importer owns, resolving each Instrument by Id, else symbol, else pinning
      or minting it, and creating nothing unless every Trade resolves (ADR-0011 amendment).
8. **Stocks from Yahoo's industry lists.** Decided 2026-11-28 (ADR-0007 and ADR-0009
   amendments). The universe exists to resolve tickers into Instruments and collect bars; ranking
   spaces and companies, and theme ETFs (Yahoo shows only an ETF's top ten holdings), wait. The
   curated, Inclusion-only stock universe is dropped. In order:
   1. **Listing Rule (#38).** Done. A second rule kind: `yahoo-industries` is the union of Yahoo's top
      (up to 50) and fastest-growing (5) companies in each of 145 industries, about 2,600 US
      tickers. Absent from every list means out; no hysteresis.
   2. **Stock sweep (#39).** Done. `stock_sweep` on its own trigger, `weekday_stock_sweep` at
      22:30 UTC on weekdays, and `cointoss sweep-stocks`. Idempotent within a US session (the
      latest weekday whose 16:00 New York close has passed). Fetches outside the sweep lock and
      writes inside it. Resolves tickers through FIGI (no key needed; about ten minutes on a
      first run), retries unresolved stocks, and carries a golden-file FIGI test.
   3. **Stock bars (#40).** Done. `period="max"` for a new member, then a trailing ten-day window for
      current members and former members with a bar in the last 30 days, reaching back to a
      stock's latest bar after a longer downtime, so no gap forms whichever of the stock sweep
      and `backfill` runs first. A new split or dividend in the window re-fetches and overwrites
      history. No exchange calendar.
   4. **Stocks in `portfolio-held` (#41).** Done. Each Inclusion priced from its own Price Sources,
      so a paper trade in any stock brings it in: `add_trade` and `cointoss trade add --source
      yahoo` pin a Yahoo ticker through FIGI, the CoinGecko sweep leaves a stock Inclusion alone,
      and stock bars cover every standing Inclusion, so the next stock sweep fetches its whole
      history before any sweep records it as a member.
   5. **`yahoo-industry` Exposure Series (#42).** Done. Instruments against Yahoo's industries,
      each keyed `{sector}/{industry}`, as unscaled scores; the axis is the industries Yahoo had
      on the first run, and a listing outside it is logged and left out. An Instrument off every
      list keeps the industries it was last listed under, so boundary churn, which membership
      records already, appends nothing; an entry is appended only when a stock is listed for
      the first time or moves. The `industries` Dataset reads the entry in force on a date,
      filtered by sector or industry, so the explorer filters by industry with no new UI code.
9. **Notebook API and examples.** Decided 2026-12-12. Notebooks reach more than Datasets through
   a generic typed `call`, and example notebooks show what it is for. Workflow logic such as
   reconstructing trades from a holdings CSV stays in the notebook; cointoss adds only
   primitives it cannot do client-side. In order:
   1. **`search` (#48).** Done. Instrument Candidates from stored Instruments, Yahoo `lookup`
      and CoinGecko's coin list. A read: pins nothing, no FIGI call. `limit` caps each source's
      candidates, so a long Yahoo answer cannot crowd out the coins.
   2. **`ensure_history` (#49).** Done. Pins an Instrument as `add_trade` does and fills its
      missing bars now, behind `write`, without holding it in `portfolio-held`. `backfill` and
      `stock_bars` take the Instruments to fill, so the node reuses them; bars of an Instrument
      never traded go stale. An Instrument with any bar is returned unfetched unless `refresh`
      (#53): the backfill fetches before it knows what is missing, at CoinGecko's rate limit.
   3. **`Client.call` (#50).** Done. Pydantic models in and out, typed by the server's OpenAPI
      spec. The generic parts are woodglue's (0.0.12): a blocking client usable in Jupyter,
      return types beyond one model, any-typed params, typed errors, and URL and token from a
      UI process's environment (walnutgeek/woodglue#42-#46). `cointoss.cli.resolve_endpoint`
      still resolves the server and token, since it sends the local admin token only to the
      local instance.
   4. **Reconstruct a portfolio (#51).** Done. An example notebook turning `ticker, source,
      quantity, cost_per_share` into dated `synthetic` Trades: plausible date ranges from
      bars, the user picks, a Portable Portfolio is written and optionally imported. Shipped
      with a sample CSV and copied into `notebooks/examples/`. Splits come from a new
      `corporate_actions` Dataset; the CSV and the matching stay in the notebook.
   5. **Slow calls as Operations (#52).** Done. A first `ensure_history` outlasts the client's
      20 s timeout at CoinGecko's rate limit. woodglue 0.0.13's Operations
      (walnutgeek/woodglue#47) cover it with no cointoss-side store: `Client` is now a
      `SyncWoodglueClient`, so `submit` and `wait` are woodglue's, `call` and `submit` qualify a
      bare node name, and the reconstruct example submits every `ensure_history` and waits.
10. **Extensions.** Decided 2026-12-27, in grilling (ADR-0012). An Extension is a
   separate Python package, found through the `cointoss.extensions` entry point, whose manifest
   (`cointoss.extension.Extension`) names its own woodglue namespace, if any, its UIs (any
   `UiEntry`) and suggested Roles. It reaches cointoss only through the API as the Caller: a UI
   with its Delegated Token through `cointoss.client`, a node through woodglue's in-process client
   under `current_caller` (walnutgeek/woodglue#48), so a node-to-node call carries exactly the
   Caller's Grants. It never imports `cointoss.store`; its own state, if any, is its own SQLite
   file. `cointoss init` prints an installed Extension's snippets and never writes them. In order:
   1. **The standard (#54).** Done. ADR-0012, `cointoss.extension` (manifest, discovery, `init`
      snippets and Role warnings), and a test that cointoss never imports an Extension. An
      Extension whose entry point does not load is reported by `init` and skipped.
   2. **Import portfolio wizard (#55).** Done. The sample, `cointoss_import_wizard`, a
      top-level package in the cointoss wheel: a Streamlit wizard for `portfolio` users that
      takes positions (`ticker, source, quantity, cost_per_share`), resolves them with
      `search`, loads history with `ensure_history` as Operations, and imports a new Portfolio
      of `synthetic` Trades or downloads the Portable Portfolio. One date for every row, today
      UTC unless changed, overridable per row. UI only; `init` prints its entries.
   3. **Purchase-date matching (#56).** Done. The wizard's own `import_wizard` namespace with
      `plausible_dates`, an async node reading bars and splits as the Caller through woodglue's
      in-process client (woodglue 0.0.14), and the wizard step that picks each row's date from
      its Plausible Date Ranges, the most recent range's closest session by default. The
      reconstruct notebook keeps its own copy. The models an Extension imports moved to
      modules that load no store, and `cointoss.client` loads none either.
11. **Returns, stored.** Whatever representation the estimator needs, beyond the derived-on-read
   dataset of step 5.
12. **The estimator.** Closes ADR-0005's gap so a covariance can be computed rather than only
    imported.
13. **The FIGI mapping cache.** ADR-0006's `(universe_name, as_of)` key.

## Settled in grilling

Storage, universes and price history were grilled on 2026-09-27 and closed. The reasoning lives in
the ADRs; what follows is only the index, so nothing here is re-litigated from memory.

- **Blob or table, and where the append boundary sits** - ADR-0008. Different answers per Series
  type, and the value type stops being the storage unit.
- **One database or several** - ADR-0008. One `cointoss.db`; split only if a backfill actually
  blocks.
- **Migrations** - ADR-0008. cointoss's own `SchemaVersion`, plus a durable/rebuildable split so
  only hand-authored tables ever need one.
- **Is a source universe a `UniverseSeries`?** - ADR-0007. The word covered two concepts. A
  Universe Definition is the recipe; a Universe Series is what it produced.
- **Adjusted or unadjusted** - ADR-0009. The question was malformed: Yahoo's "unadjusted" OHLC is
  already split-adjusted and raw is unobtainable. Splits leave returns invariant, so the worry was
  misplaced; dividends do not, so `close` and `adj_close` are both stored.
- **What is a bar, and vendor disagreement** - ADR-0009. Session date in the venue's own calendar,
  keyed by source so disagreement is recorded rather than resolved.

Yahoo crypto bars and the crypto portfolio were grilled on 2026-10-30 and closed:

- **CoinGecko and Yahoo crypto bars a day apart** - ADR-0009 amendment. A Session Offset per
  source, applied on read; storage untouched.
- **Linking a coin to its Yahoo pair** - ADR-0009 amendment. `{SYMBOL}-USD`, accepted on price
  agreement with CoinGecko, recorded as an External Reference. No FIGI involved.
- **Trades, voids, ownership, cost basis, cash** - ADR-0001 amendment.

The stock universe was grilled on 2026-11-28 and closed:

- **What builds a stock universe** - ADR-0007 amendment. A Listing Rule over Yahoo's industry
  lists, no hysteresis, plus `portfolio-held`.
- **Stock bars, splits and dividends** - ADR-0009 amendment. Full history once, a trailing
  window daily, overwrite on a Corporate Action; never-overwrite stays CoinGecko's.

Extensions were grilled on 2026-12-27 and closed:

- **What an Extension is and how it reaches cointoss** - ADR-0012. A package by entry point,
  its own namespace, API only as the Caller, opt-in wiring printed by `init`.

## Still open

- **A Grant ceiling per Extension namespace.** ADR-0012: an Extension's node calling cointoss
  carries exactly its Caller's Grants, so an Extension can do whatever its user can. A ceiling
  limiting what one namespace's nodes may call, whoever the Caller, is a possible follow-up.
- **Where Streamlit is installed.** int runs the released package as a `uv tool`; Streamlit and
  pandas probably belong in an optional extra (`cointoss[ui]`) so the API-only install stays small.
- **Triage of pending Users (#29).** int is tailnet-only, so only invited guests can reach it, and
  anyone who signs in starts with no Roles. Docs and the Console stay on behind sign-in. woodglue
  has no User status yet, so "pending" is inferred (a person with no Roles who is not disabled)
  and triage happens through `wgl user`; a status and a Console page are asked for in
  walnutgeek/woodglue#23.
- **Delisting versus absence.** Absence from a source is not the same fact as a delisting, and
  nothing yet distinguishes them. ADR-0007 drops an instrument from membership either way. Step 8
  sidesteps it for bars: a stock keeps its daily refetch until 30 days pass with no bar, so a
  delisted one stops by itself. Membership still cannot say which of the two happened.
- **Screening spaces and ranking companies.** Deferred 2026-11-28. Sketch from grilling: theme
  ETFs' holdings and Yahoo industries as Exposure Series; a space scored by its ETF's or industry
  index's price momentum computed from stored bars; vendor growth figures stored as dated
  snapshots, since none is point-in-time. Full ETF holdings need issuer CSVs.
- **A fixed `days` for `market_chart`.** Mostly settled by #19: a CoinGecko bar is the date's
  first (00:00) point, so hourly and daily windows agree, except on the first day of an hourly
  window, which has no 00:00 point. `cointoss.backfill` refuses fewer than 90 days and writes
  only days with a point at exactly 00:00 (#26).
- **Backfills.** `record_membership` refuses a `when` earlier than the latest Evaluation Run, so
  evaluating a past date after a later one is not supported (ADR-0008 amendment).
- **Unfolded reads.** `corporate_actions_for`, `restatements_for` and the action lookup in
  `upsert_bars` do not fold supersession; `bars_for` consults only the Survivor's Price Sources.
- **A review queue for flagged identity.** Registry flags, ambiguous FIGI answers and refused
  anchors are only logged.
- **`save_universe` silently discards** Inclusion and Exclusion sets that arrive without member
  rows. Probably should raise.
- **Restatement noise.** Tolerance is `1e-6` relative. Since #40 a dividend dated after a bar
  explains its `adj_close` falling relative to an unchanged `close`, so a stock's re-fetch after
  a dividend files nothing; the tolerance may still need loosening once real re-fetches run.
- **ADR-0008's schema block** omits `ExposureEntry`, `CovarianceEntry`, `RiskModel` and
  `RiskModelRevision`.
- **Full sweep versus incremental.** What triggers each, and at what cadence the unresolved retry
  queue runs given OpenFIGI's coverage lag.
- **Returns.** Representation (`FrameData`, a `KeyedVector` per date, a new Series type, or
  something the estimator owns privately); stored or derived; simple or log; and what happens
  across a gap, a halt, or a chain split.
- **Lot-based tax accounting.** ADR-0001 defers it with "lot as synthetic Instrument" as the
  sketch - worth testing against ADR-0004's grammar now that identity exists, since a synthetic
  instrument would need an Instrument Id and a Scope.
- **Exact arithmetic.** ADR-0008 stores prices as `float` because `lythonic.state` registers no
  `Decimal`. Fine for returns; revisit if `Trade` accounting ever needs a ledger.

## Parked

Recorded so they are not rediscovered as new:

- **`Issuer` as an entity, keyed by LEI.** ADR-0004 defers it; grouping GOOG and GOOGL is an
  `ExposureSeries` today. Revisit when fundamentals are ingested, since an `ExposureSeries` has
  nowhere to hang issuer attributes.
- **Correcting a declared covariance.** ADR-0005 leaves a wrong covariance permanent, and
  `CovarianceSeries.correct()` raises to make that surface. Revisit with a real instance of the
  problem.
- **`RiskModel` versioning by minting new identities.** Rejected for now in favour of the
  revision counter.
- **Bridged tokens and share classes** are several Instruments each, grouped by an
  `ExposureSeries` rather than collapsed.
- **`InstrumentId` at matrix axes.** `lythonic.Universe` is keyed by `str`, so an `InstrumentId`
  degrades to its string form exactly where the type safety would matter most. Fixing it
  properly means asking whether `Universe` should be generic over its key type — a lythonic
  question, not a cointoss one.
- **Rule-based universe construction beyond market-cap rank.** Screens on fundamentals, index
  constituents. Partly taken out of Parked 2026-11-28: ADR-0007 now offers a Listing Rule beside
  the rank band (step 8). Screens are still parked.
- **Review queue for universe changes.** Rule proposes, human approves. ADR-0007 notes it is
  strictly buildable on top of what was decided, since `UniverseSeries.change()` already yields the
  diff such a queue would show.
- **Bitemporal price history.** ADR-0009 keeps one vintage plus `fetched_at` and a Restatement log.
  Revisit if a restatement ever turns out to matter.
- **Exchange calendars.** ADR-0009 stores no session time, so bars on one date are not
  contemporaneous across venues. A lead-lag correction needs a calendar table, not a bar column.
