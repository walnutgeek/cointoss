# cointoss

[![CI](https://github.com/walnutgeek/cointoss/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/walnutgeek/cointoss/actions/workflows/ci.yml)
[![Docs](https://github.com/walnutgeek/cointoss/actions/workflows/docs.yml/badge.svg?branch=main)](https://walnutgeek.github.io/cointoss/)

Crypto and stock portfolio tracker and research platform.

Built on [lythonic](https://github.com/walnutgeek/lythonic) (SQLite ORM, DAG
composition, CLI) and [woodglue](https://github.com/walnutgeek/woodglue)
(async server, Caddy integration).

[Documentation](https://walnutgeek.github.io/cointoss/) (design records and API reference) |
[Privacy](https://walnutgeek.github.io/cointoss/privacy/)

A running instance sweeps CoinGecko `markets` once a day, shortly after 00:00 UTC, records
the configured universes (by default `cg-top-100`: enter at rank 100, exit at 120) and the
day's bar per coin (close, volume, market cap), and serves the result over JSON-RPC on
`127.0.0.1`.

## Install

From a checkout, with [uv](https://docs.astral.sh/uv/):

```bash
uv sync --all-extras
```

This puts `cointoss` and woodglue's `wgl` in `.venv/bin`. Run them with `uv run`, or by
absolute path, as the systemd unit does.

From PyPI, `uv tool install 'cointoss[ui]'`. The `ui` extra (pandas and Streamlit) is what the
Dataset explorer needs; without it the API is served as before.

## Initialize

```bash
uv run cointoss init --systemd
```

This creates the data directory and writes into it:

- `cointoss.yaml`: the declared universes; `top_n`, the width of the listing each sweep
  fetches; and `bar_window_hours` (default 3), how long after 00:00 UTC a sweep still writes
  the day's bars.
- `woodglue.yaml`: the `cointoss` namespace with its API exposed and its engine running, the
  daily sweep trigger (`5 0 * * *`, UTC), host `127.0.0.1`, port `5321`, and auth on. When
  Streamlit is installed, also the Dataset explorer as `uis.explore` (see [Explore](#explore)).
- `cointoss.db`, with the declared universes stored.
- `auth.db`, holding the bearer token.

With `--systemd` it also writes `~/.config/systemd/user/cointoss.service`, pointing at this
checkout's `.venv/bin`. The template is `src/cointoss/cointoss.service`.

`init` is idempotent. It never overwrites a config or unit file that already exists, so edit
them freely, and re-run `init` to validate them. Changes take effect when the service restarts.

### A second instance on the same host

`--unit NAME` installs the unit as `NAME.service` (only with `--systemd`). `--port N` and
`--schedule CRON` (5-field, UTC) set the port and the `daily_sweep` schedule in a newly
written `woodglue.yaml`. For example, a dev checkout beside an instance installed from PyPI,
each with its own virtualenv:

```bash
cointoss init --systemd                                  # the installed instance: cointoss.service
uv run cointoss init --systemd --data-dir ~/.local/share/cointoss-dev \
  --unit cointoss-dev --port 5322 --schedule "35 0 * * *"
systemctl --user daemon-reload && systemctl --user enable --now cointoss-dev
```

Give each instance its own `--data-dir`, unit name and port. A different schedule keeps the
two from calling CoinGecko at the same minute. A schedule that first fires later than
`bar_window_hours` after 00:00 UTC is accepted with a warning: those sweeps record membership
but no bars. If `woodglue.yaml` already exists, `init` keeps it and says which of `--port` and
`--schedule` it differs from.

## Start

```bash
systemctl --user daemon-reload && systemctl --user enable --now cointoss
loginctl enable-linger "$USER"    # keep it running while you are logged out
```

The unit runs `wgl --data=<data dir> start` in the foreground and restarts it on failure.
If the daily sweep was missed while the service was down, it fires once when the server
starts. The sweep does nothing if today is already swept.

Without systemd, run `make serve` or `uv run wgl --data ~/.local/share/cointoss start`.

## Check

```bash
uv run cointoss status             # server, last Evaluation Run per universe, last bar
journalctl --user -u cointoss -e   # service log (without systemd: wgl.log in the data dir)
```

The API needs the bearer token:

```bash
TOKEN=$(uv run cointoss token)
curl -s http://127.0.0.1:5321/rpc \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"cointoss.data:universes","params":{}}'
```

The other methods are `cointoss.data:members` (`universe`, `date`), `changes` (`universe`,
`start`, `end`), `bars` (`instrument_id`, `start`, `end`), `universes_of` (`instrument_id`,
`start`, `end`) and `runs` (`universe`, `limit`). Dates are `YYYY-MM-DD`. A request the store
cannot answer is a JSON-RPC error: `-32001` for an unknown universe or Instrument, or a date
with nothing stored; `-32002` before `init`; `-32602` for a malformed parameter.

`cointoss.data:search` (`query`, `source`, `limit`) lists Instrument Candidates: stored
Instruments first, then Yahoo's lookup, then CoinGecko's coin list, each marked with its
`instrument_id`, `has_bars` and `first_bar` when stored here. It stores nothing.

For exploring, `cointoss.data:datasets` lists the Datasets -- `instruments`, `industries`,
`bars`, `returns`, `membership`, `changes`, `runs`, and `trades`, `positions` and
`portfolio_value`, which hold only the caller's own Portfolios -- each with its typed columns
and the JSON Schema of its params,
and `cointoss.data:frame` (`dataset`, `params`) returns one as a long table (`columns` plus
row-major `data`), at most 250,000 rows:

```bash
curl -s http://127.0.0.1:5321/rpc \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"cointoss.data:frame","params":{"dataset":"returns",
       "params":{"start":"2026-10-01","end":"2026-10-31","universe":"cg-top-10"}}}'
```

From Python, with the `ui` extra, `await cointoss.datasets.load(client, "bars", start=...,
end=...)` returns a pandas DataFrame with its date columns typed.

To replace the token with a new one (the old one stops working at once):

```bash
uv run wgl --data ~/.local/share/cointoss token --new
```

## Explore

With the `ui` extra, woodglue serves a Streamlit Dataset explorer at `/ui/explore/`, e.g.
http://127.0.0.1:5321/ui/explore/. Sign in to woodglue, pick a Dataset, set its parameters
and press Load; it shows the table, a chart (one line per Instrument, cumulative for returns),
a pivot of dates by Instrument, and CSV downloads. It reads only through `datasets` and `frame`,
as the signed-in User, so it shows what their Grants allow and never opens `cointoss.db`.

`init` adds it to a new `woodglue.yaml`:

```yaml
uis:
  explore:
    kind: streamlit
    app: /path/to/site-packages/cointoss/explorer_app.py
    label: Explore
    grants: [call cointoss]
```

`app` is the absolute path of the script in the environment that runs `wgl`, which woodglue
runs it with (`python -m streamlit run`). `init` never edits an existing `woodglue.yaml`: if
it has no `explore` UI, `init` prints the entry to paste in; if its `app` no longer exists
(say, after reinstalling under another Python), `init` names this install's script. Restart
the service after editing.

The admin can open it. Anyone else needs a Role with `view ui:explore` and `call cointoss`.
`grants` limits what the app can do as any viewer to calling the cointoss namespace.
`call cointoss` reaches only the namespace's read nodes: the sweep is not callable over
JSON-RPC, firing its trigger needs `trigger cointoss`, and the portfolio writes need
`write cointoss`, which the `portfolio` Role holds and no `call` pattern reaches.

## Notebook

On dev, JupyterLab can run beside the explorer at `/ui/notebook/`, for questions the explorer's
widgets do not anticipate. It needs the `notebook` extra (JupyterLab, pandas, matplotlib),
which the `ui` extra does not include:

```bash
uv sync --extra notebook   # or `make install`, which installs every extra
uv run cointoss init       # prints the entry below when JupyterLab is installed
```

`init` never adds it: a kernel runs any code as the service user. Add the entry it prints
under `uis:` in `woodglue.yaml` and restart:

```yaml
uis:
  notebook:
    command:
    - /path/to/.venv/bin/python
    - -m
    - cointoss.notebook
    - --port={port}
    - --base-path={base_path}
    label: Notebook
    grants: [call cointoss]
```

woodglue runs it, fills in the port and `/ui/notebook`, and proxies to it once the viewer is
signed in. JupyterLab listens on 127.0.0.1 with its own token and password off. Only the admin
should open it: give no other Role `view ui:notebook` (or `view ui:*`); `init` warns of one.
Notebooks live in `notebooks/` in the data directory, starting with `cointoss-starter.ipynb`;
`notebooks/examples/` holds worked examples, such as `reconstruct-portfolio.ipynb`, which turns
a holdings CSV with no dates into a Portable Portfolio of dated Trades.

A kernel reads through the API, never `cointoss.db`, as the instance's admin unless
`$COINTOSS_URL` and `$COINTOSS_TOKEN` say otherwise. `frame` reads a Dataset into pandas;
`call` calls any node of the cointoss namespace and returns its own models:

```python
from cointoss.client import call, datasets, frame

frame("bars", start="2026-01-01", end="2026-03-31", instruments=["crypto.native.btc"])
call("search", query="NVDA")  # a list of InstrumentCandidate
```

## Extensions

An Extension is a separate Python package that adds its own woodglue namespace, UIs, or both
(ADR-0012). Installing one changes nothing until it is enabled: `cointoss init` lists every
installed Extension and prints the entries `woodglue.yaml` lacks for it, and never writes them.

### Enabling one

```bash
uv pip install some-cointoss-extension   # or `uv tool install --with ...` beside a released cointoss
uv run cointoss init
```

For an Extension not yet configured, `init` prints something like:

```
extension sample (A sample Extension): not configured; to enable it, add to woodglue.yaml:
  namespaces:
    sample:
      expose_api: true
      entries:
      - type: fragment
        gref: sample_extension:SampleApp
        nsref: 'data:'
  uis:
    sample:
      kind: streamlit
      app: package:sample_extension/app.py
      grants: [call cointoss, write cointoss, call sample]
  auth:
    roles:
      sample: [view ui:sample, call cointoss, write cointoss, call sample]
warning: woodglue.yaml: no Role but admin may open uis.sample; it needs view ui:sample, ...
```

Merge the entries into `woodglue.yaml`, give the Role to the Users who should have it
(`wgl user`), and restart the service. Once every entry is present under its name, `init`
says `configured`; it keeps warning while no Role but `admin` holds `view ui:<name>` with each of
the UI's `grants`.

### The import wizard

The cointoss wheel carries one Extension, `import_wizard`: a Streamlit wizard at
`/ui/import_wizard/` that turns a list of holdings into a new Portfolio, as the reconstruct
notebook does, for Users who will not open a notebook. It needs the `ui` extra. `init` prints
its entries until they are added:

```yaml
namespaces:
  import_wizard:
    expose_api: true
    entries:
      - type: fragment
        gref: cointoss_import_wizard.nodes:ImportWizardApp
        nsref: 'data:'
uis:
  import_wizard:
    kind: streamlit
    app: package:cointoss_import_wizard/app.py
    grants: [call cointoss, write cointoss, call import_wizard]
    label: Import portfolio
auth:
  roles:
    import_wizard: [view ui:import_wizard, call cointoss, write cointoss, call import_wizard]
```

Give the `import_wizard` Role to the `portfolio` Users who should have it. The wizard acts as
its viewer, through `cointoss.client` with their Delegated Token, in five steps:

1. **Positions.** Paste a CSV, or edit the table, with the columns `ticker, source, quantity,
   cost_per_share` (cost optional), as in `holdings-sample.csv`. Source is `yahoo` for a stock,
   `coingecko` for a coin; several lots of a ticker are several rows.
2. **Resolve.** `search` per ticker; the candidate whose symbol is the ticker, stored with
   bars first, is picked, and you choose when there are several.
3. **Load history.** `ensure_history` per Instrument, run as Operations, with progress.
4. **Purchase dates.** A row with a cost per share lists its Plausible Date Ranges, from the
   wizard's own node `import_wizard.data:plausible_dates`: runs of sessions whose low-high
   range, widened by 1%, holds the price, most recent first, retried unadjusted across splits,
   else the nearest closes. The row takes the closest session of the range you pick, the most
   recent by default. A row without a cost takes one default date, today UTC unless changed.
   Any row may be given another date.
5. **Review and import.** Portfolio name, kind and custodian. Each row becomes a `synthetic`
   Trade at 12:00 UTC on its date costing the row's total, when its cost per share is known,
   its note naming the range its date came from. Import it as a new Portfolio (a name you
   already hold is refused), or download the Portable Portfolio JSON for
   `cointoss portfolio import`.

It only creates Portfolios; adding to an existing one is not offered. Without the namespace
entry, or for a viewer without `call import_wizard`, step 4 warns and every row takes the
default date.

### Writing one

A package registers its manifest, a `cointoss.extension.Extension`, under the
`cointoss.extensions` entry point group:

```toml
[project.entry-points."cointoss.extensions"]
sample = "sample_extension:EXTENSION"
```

```python
from woodglue.config import UiEntry

from cointoss.extension import Extension

EXTENSION = Extension(
    name="sample",                             # its namespace, and its UIs' prefix
    summary="A sample Extension.",
    namespace="sample_extension:SampleApp",    # a NamespaceFragment, or None for UIs only
    uis={"sample": UiEntry(kind="streamlit", app="package:sample_extension/app.py",
                           grants=["call cointoss", "write cointoss", "call sample"])},
    roles={"sample": ["view ui:sample", "call cointoss", "write cointoss", "call sample"]},
)
```

The rules:

- **API only.** An Extension reaches cointoss as whoever is using it: a UI through
  `cointoss.client` with its Delegated Token, a node through woodglue's in-process client.
  It never imports `cointoss.store` or opens `cointoss.db`, not even through what it imports.
  It may import `cointoss.extension`, `cointoss.client` and models such as
  `cointoss.portable`, `cointoss.instrument.InstrumentId`, `cointoss.search_model` and
  `cointoss.history_model`.
- **Async nodes.** A node calling cointoss is async and reads through
  `current_mount.get().client()`, e.g. `await frame_data(client, "bars", start=..., end=...)`
  from `cointoss.client`, with method names as over HTTP (`cointoss.data:frame`). It re-raises
  a `WoodglueRpcError` from that client as an `RpcError` with the same code, message and
  `data`; woodglue would report it escaping as an internal error.
- **Its own namespace.** Its nodes are `<name>.<node>`, never under `cointoss`, and its UIs are
  named `<name>` or `<name>_<more>`.
- **Its own state** only in its own SQLite file, at `current_mount.get().state_path("...")`.
- **cointoss never imports it**, which a test checks.

`src/cointoss_import_wizard` is a worked example: the manifest in `__init__.py`, the decisions
in plain functions (`wizard.py`, `dates.py`), its namespace (`nodes.py`), and the Streamlit
script (`app.py`) taking its client as a parameter so `streamlit.testing` can drive it against
a served instance.

## Pause the daily sweep

```bash
curl -s http://127.0.0.1:5321/rpc \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"system.deactivate_trigger",
       "params":{"namespace":"cointoss","name":"daily_sweep"}}'
```

The trigger stays paused across restarts. Resume it with `system.activate_trigger` and the
same params. A sweep missed while paused is not caught up.

## Sweep by hand

```bash
uv run cointoss sweep            # today's (UTC) sweep; a no-op if already done
uv run cointoss sweep --force    # re-fetch today's listing anyway
```

A sweep records CoinGecko's current listing for today (UTC), so it cannot run for a past date.
A day's bar is its price at 00:00 UTC, so bars are written only by a sweep within
`bar_window_hours` of midnight; a later sweep records membership and says `no bars`. A
re-sweep never replaces a bar already stored for the day. Days without bars are left for a
future backfill.

Only one sweep runs at a time per data directory, and `cointoss backup` holds the same lock
while it copies. A manual sweep that finds the lock held exits at once with `another sweep
holds .../sweep.lock`. The scheduled sweep waits up to 10 minutes for it instead, so a backup
taken at sweep time delays the day's sweep rather than skipping it.

## Sweep stocks

```bash
uv run cointoss sweep-stocks          # the latest US session; a no-op if already done
uv run cointoss sweep-stocks --force  # resolve and retry again anyway
```

The stock sweep evaluates `yahoo-industries`, the union of Yahoo's top and fastest-growing
companies in each of its industries, about 2,600 US tickers, and resolves each new ticker to an
Instrument through OpenFIGI. It runs on its own trigger, `weekday_stock_sweep`, at 22:30 UTC on
weekdays, after the US close; an existing `woodglue.yaml` needs the trigger added, which
`cointoss init` prints. The first run asks OpenFIGI about every ticker and takes about ten
minutes without a key; set `OPENFIGI_API_KEY` in the service's environment for larger batches
and a higher rate. Tickers OpenFIGI does not know are kept unresolved and retried each run.
Each run also records which sector and industry Yahoo lists each stock under, in the
`yahoo-industry` Exposure Series, when that changed; the `industries` Dataset reads it.

Each run then fetches the stocks' daily bars from Yahoo: the whole history of a stock new to
it, and a trailing ten-day window for the rest, reaching back to a stock's latest stored bar
after a long downtime. A split or dividend in the window re-fetches the stock's whole history
and overwrites it. A stock that leaves every universe keeps its bars until 30 days pass with
none. `cointoss backfill` runs the same fetch, for a stock sweep that did not run.

## Where the data lives

The data directory is `--data-dir`, else `$COINTOSS_HOME`, else `~/.local/share/cointoss`.
The server takes it from `wgl --data`, which the unit sets, along with `COINTOSS_HOME`. If you
move the directory, delete the unit and re-run `init --data-dir NEW --systemd`. A
`woodglue.yaml` written before woodglue 0.0.7 names the directory in the fragment's
`init.data_dir`. That still works, but it overrides `wgl --data`, so remove it before moving.

| File | What |
| --- | --- |
| `cointoss.db` | Everything cointoss knows: Instruments, universes, membership, runs, bars. |
| `cointoss.yaml`, `woodglue.yaml` | Configuration. |
| `auth.db` | API tokens. |
| `mounts/` | woodglue engine state: triggers, DAG runs, cache. Rebuildable. |
| `wgl.log`, `wgl.pid` | Server log (only when not under systemd, which logs to the journal) and pid. |
| `sweep.lock` | Held while a sweep or a backup runs. Safe to delete when neither is. |

## Backup

`cointoss.db` is the only file that cannot be rebuilt. `cointoss backup` copies it, with
`cointoss.yaml` and `woodglue.yaml`, into a new directory, while the service runs:

```bash
uv run cointoss backup /path/to/backups/$(date -u +%Y%m%dT%H%M%SZ)
```

It copies the database with SQLite's online backup, so the copy is consistent even with writes
in flight, and waits up to 10 minutes for a sweep in progress to finish. It writes a
`manifest.json` recording the cointoss version, the database's schema version and the UTC time.
It never copies `auth.db`: a backup is data, not credentials. Naming and pruning backups is
up to you.

To restore, into a data directory whose server is stopped and which has no `cointoss.db` (move
an existing one aside first):

```bash
systemctl --user stop cointoss
uv run cointoss restore /path/to/backups/20261023T120000Z
uv run cointoss init             # creates a token if the directory has no auth.db
systemctl --user start cointoss
```

`restore` replaces the configs with the backup's and removes `init.data_dir` from a
`woodglue.yaml` written before woodglue 0.0.7, so the restored instance serves its own
directory. It refuses a backup whose schema is newer than the installed cointoss reads; to
roll back an upgrade, restore a backup taken before it with the older version installed.

## Upgrade

Install the new version and restart the service; there is no separate migration command.

```bash
uv tool upgrade cointoss          # or, from a checkout: git pull && uv sync --all-extras
systemctl --user restart cointoss
```

`cointoss.db` records the schema version that wrote it. On open, cointoss compares that with
the version it ships:

- Equal: it opens as usual. New tables and indexes are created if absent.
- Older: it first copies the database next to itself as `cointoss.db.v<old>-<UTC time>.bak`,
  then runs the migration steps in order and records each version reached. A step missing on
  the way refuses the open and touches nothing.
- Newer: it refuses to open, so an older cointoss never writes into a file it does not
  understand.

The copy is kept until you delete it. To undo a migration, stop the service, install the older
version, and move the copy back to `cointoss.db`. Taking a `cointoss backup` before an upgrade
is still worthwhile, since it also keeps the configs.

For developers: a new table only needs adding to `TABLES` in `cointoss.store`. Changing an
existing durable table needs a `Migration` step appended to `MIGRATIONS` and `SCHEMA_VERSION`
raised to match; rebuildable tables (bars, corporate actions, restatements, run logs) may be
dropped and backfilled instead. See ADR-0008.

## Development

```bash
make install   # Install dependencies
make lint      # Run linters
make test      # Run tests
make serve     # Run woodglue in the foreground against $COINTOSS_HOME
```
