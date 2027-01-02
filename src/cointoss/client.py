"""Calling a running instance synchronously: for a notebook, or a script.

    from cointoss.client import call, datasets, frame
    frame("bars", start="2026-01-01", end="2026-03-31", instruments=["crypto.native.btc"])
    call("search", query="NVDA")

`call(method, **params)` calls any node of the cointoss namespace and returns its result as the
node's own types: `call("list_portfolios")` is a `list[Portfolio]`, and a model passed as a
param, such as `call("import_portfolio", portable=pp)`, is sent as JSON. The types come from
the server's OpenAPI spec (woodglue's `x-global-ref`), fetched on the first call; a
`return_type` given explicitly wins. An error the node raises is raised again as woodglue's
typed class (`woodglue.rpc_errors`), such as `NotFound` or `Conflict`, each also a
`WoodglueRpcError`.

`frame(name, **params)` is one Dataset as a pandas DataFrame with its column types applied
(`cointoss.datasets.typed_frame`). `datasets()` is the `datasets` node's answer as plain
dicts, each Dataset's name, description, columns and params JSON Schema. All go through the
API, never `cointoss.db` (ADR-0010), so an owned Dataset holds the Portfolios of whoever the
token names.

The server and token are resolved as the CLI's portfolio commands resolve them
(`cointoss.cli.resolve_endpoint`): `$COINTOSS_URL`, else the local instance's `woodglue.yaml`;
`$COINTOSS_TOKEN`, else the local instance's admin token when calling it, else what `wgl login`
stored. A notebook kernel has no other credential: the Delegated Token woodglue sends JupyterLab
arrives in request headers the kernel never sees. `Client` takes all three explicitly.

Calls block, inside a running event loop too, as in a Jupyter kernel: `Client` is woodglue's
`SyncWoodglueClient`, which runs its own loop in a thread. Close a `Client`, or use it as a
context manager; the module functions open and close one per call. Needs pandas, from the
`notebook` or `ui` extra.

What is cointoss's own, method names qualified with the namespace (`qualified`) and a Dataset
read (`frame_data`, `typed`), works over any woodglue client, so an Extension's node shares it
through woodglue's in-process client (ADR-0012):

    from woodglue.mount import current_mount

    bars = await frame_data(current_mount.get().client(), "bars", start=..., end=...)

This module imports no store, and a `Client` given both a URL and a token loads none: only
resolving them from the local instance imports `cointoss.cli`. An Extension's UI process thus
never loads `cointoss.store`.

A node slower than an HTTP round trip, such as `ensure_history`'s first fetch, runs as a
woodglue Operation, kept by the server until its result is read:

    with Client() as c:
        ops = [c.submit("ensure_history", instrument=s) for s in ("BTC", "ETH")]
        outcomes = [c.wait(op.id) for op in ops]  # each a typed HistoryOutcome
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from lythonic.frame import FrameData
from typing_extensions import override
from woodglue.client import BaseSyncWoodglueClient, BaseWoodglueClient, SyncWoodglueClient
from woodglue.operations import Operation

from cointoss.dataset_model import DEFAULT_NAMESPACE, DatasetView, columns_of, typed_frame
from cointoss.endpoint import Endpoint

if TYPE_CHECKING:
    import pandas as pd

__all__ = [
    "Client",
    "Endpoint",
    "call",
    "datasets",
    "frame",
    "frame_data",
    "qualified",
    "typed",
]


def qualified(namespace: str, method: str) -> str:
    """`method` as the server names it: a bare node name is qualified with `namespace`.

    >>> qualified("cointoss.data", "search")
    'cointoss.data:search'
    >>> qualified("cointoss.data", "system.list_operations")
    'system.list_operations'
    >>> qualified("cointoss.data", "cointoss.data:frame")
    'cointoss.data:frame'
    """
    return method if "." in method or ":" in method else f"{namespace}:{method}"


async def frame_data(
    client: BaseWoodglueClient, name: str, /, *, namespace: str = DEFAULT_NAMESPACE, **params: Any
) -> FrameData:
    """Dataset `name` read with `params` through any async woodglue client, as sent: no pandas.

    A date column holds ISO text. A refused read raises woodglue's typed error.
    """
    return await client.call(
        qualified(namespace, "frame"), return_type=FrameData, dataset=name, params=params
    )


def typed(
    client: BaseSyncWoodglueClient,
    name: str,
    /,
    *,
    namespace: str = DEFAULT_NAMESPACE,
    **params: Any,
) -> pd.DataFrame:
    """Dataset `name` read with `params` through any blocking woodglue client, typed as
    `cointoss.dataset_model.typed_frame` types it. Needs pandas.
    """
    described: list[DatasetView] = client.call(
        qualified(namespace, "datasets"), return_type=list[DatasetView]
    )
    data: FrameData = client.call(
        qualified(namespace, "frame"), return_type=FrameData, dataset=name, params=params
    )
    return typed_frame(data, columns_of(described, name))


def _endpoint(url: str | None, token: str | None, data_dir: Path | None) -> Endpoint:
    if url and token:
        return Endpoint(url, token)
    # Imported here: `cointoss.cli` loads the store, which a caller naming both never needs.
    from cointoss.cli import resolve_endpoint
    from cointoss.config import resolve_data_dir

    return resolve_endpoint(resolve_data_dir(data_dir).expanduser().absolute(), url, token)


class Client(SyncWoodglueClient):
    """woodglue's blocking client for a server and token resolved as the module docstring says.

    Any of `url`, `token` and `data_dir` left out is resolved that way. A bare node name given to
    `call` or `submit` is qualified with `namespace`; a name holding a `.` or `:`, such as
    `system.list_operations`, is sent as given. Everything else, `wait`, `get_operation` and the
    rest of woodglue's Operations API included, is `SyncWoodglueClient`'s own.
    """

    endpoint: Endpoint
    namespace: str

    def __init__(
        self,
        url: str | None = None,
        token: str | None = None,
        *,
        data_dir: Path | None = None,
        namespace: str = DEFAULT_NAMESPACE,
    ) -> None:
        self.endpoint = _endpoint(url, token, data_dir)
        self.namespace = namespace
        super().__init__(self.endpoint.url, token=self.endpoint.token)

    @override
    def call(
        self,
        method: str,
        *,
        return_type: Any = None,
        resolver: Callable[[str], type | None] | None = None,
        **kwargs: Any,
    ) -> Any:
        """Node `method` called with `kwargs`, its result typed.

        `return_type` None takes the type the server's spec declares; any other annotation
        overrides it, and `Any` returns raw JSON.
        """
        return super().call(
            qualified(self.namespace, method), return_type=return_type, resolver=resolver, **kwargs
        )

    @override
    def submit(self, method: str, /, operation_id: str | None = None, **params: Any) -> Operation:
        """Node `method` started in the background; `wait(op.id)` returns its typed result."""
        return super().submit(qualified(self.namespace, method), operation_id, **params)

    def datasets(self) -> list[dict[str, Any]]:
        """Every Dataset: its name, description, columns and params JSON Schema."""
        return self.call("datasets", return_type=list[dict[str, Any]])

    def frame(self, name: str, /, **params: Any) -> pd.DataFrame:
        """Dataset `name` read with `params`, as a DataFrame typed by `cointoss.datasets.typed_frame`.

        A `date` param may be given as a `datetime.date`.
        """
        return typed(self, name, namespace=self.namespace, **params)

    @override
    def __enter__(self) -> Client:
        super().__enter__()
        return self


def call(method: str, /, *, return_type: Any = None, **params: Any) -> Any:
    """Node `method` of the instance the environment names; see `Client.call`."""
    with Client() as client:
        return client.call(method, return_type=return_type, **params)


def datasets() -> list[dict[str, Any]]:
    """Every Dataset of the instance the environment names; see `Client.datasets`."""
    with Client() as client:
        return client.datasets()


def frame(name: str, /, **params: Any) -> pd.DataFrame:
    """Dataset `name` from the instance the environment names; see `Client.frame`."""
    with Client() as client:
        return client.frame(name, **params)
