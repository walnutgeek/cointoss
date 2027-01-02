"""The `import_wizard` namespace: `plausible_dates`, the wizard's one node.

Mounted as the Extension's own namespace (ADR-0012), from the entry `cointoss init` prints:

```yaml
namespaces:
  import_wizard:
    expose_api: true
    entries:
      - type: fragment
        gref: "cointoss_import_wizard.nodes:ImportWizardApp"
        nsref: "data:"
```

so it is served as `import_wizard.data:plausible_dates`, behind `call import_wizard`. It reads
cointoss's `bars` and `corporate_actions` Datasets through woodglue's in-process client, as
the Caller: a Caller without `call cointoss` gets the access error a direct read would. It
keeps no state and never imports the store.
"""

from __future__ import annotations

import datetime as dt
import math
from functools import partial

from lythonic.compose.namespace import NamespaceFragment, nsnode
from woodglue.mount import current_mount
from woodglue.rpc_errors import InvalidParams, RpcError, WoodglueRpcError

from cointoss.client import frame_data
from cointoss_import_wizard.dates import (
    DEFAULT_TOLERANCE,
    PlausibleRange,
    plausible_ranges,
    sessions_of,
    splits_of,
)

__all__ = ["HISTORY_START", "ImportWizardApp"]

HISTORY_START = dt.date(1970, 1, 1)
"""The first date read: before any bar a source gives, so an Instrument's whole history."""


class ImportWizardApp(NamespaceFragment):
    """The import wizard's nodes."""

    @nsnode(tags=["api"])
    async def plausible_dates(
        self, instrument_id: str, price: float, tolerance: float = DEFAULT_TOLERANCE
    ) -> list[PlausibleRange]:
        """When a share of `instrument_id` could have cost `price`: its Plausible Date Ranges.

        Read from its stored bars, each session's low-high range widened by `tolerance` (a
        fraction), with an unadjusted retry across its splits and the nearest closes when
        nothing matches (`cointoss_import_wizard.dates`). Most recent first; empty when it has
        no bars. An unknown Instrument is `NotFound`, as cointoss reports it.
        """
        if not math.isfinite(price) or price <= 0:
            raise InvalidParams(f"price must be a positive number, got {price:g}")
        if not math.isfinite(tolerance) or not 0 <= tolerance < 1:
            raise InvalidParams(f"tolerance must be at least 0 and below 1, got {tolerance:g}")
        client = current_mount.get().client()
        end = dt.datetime.now(dt.UTC).date()
        read = partial(
            frame_data, client, start=HISTORY_START, end=end, instruments=[instrument_id]
        )
        try:
            bars = await read("bars")
            actions = await read("corporate_actions")
        except WoodglueRpcError as exc:
            # Passed on as cointoss raised it; woodglue reports an escaping client error as
            # an internal one.
            raise RpcError(exc.code, exc.message, data=exc.data) from None
        return plausible_ranges(sessions_of(bars), splits_of(actions), price, tolerance)
