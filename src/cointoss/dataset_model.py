"""What a client needs of the Datasets (ADR-0010), apart from the store reads behind them.

The column and Dataset descriptions `datasets` lists, and `load` and `typed_frame`, which put
the column types back on a pandas DataFrame, so a client or an Extension reads Datasets without
importing the store (ADR-0012). `cointoss.datasets` defines the Datasets and re-exports these.

woodglue serializes a node's pydantic result with `model_dump(mode="json")`, so a date reaches
a JSON-RPC client as an ISO string. `load` reads the column types `datasets` publishes and puts
them back on a pandas DataFrame. pandas is imported only there, from the `ui` extra.
"""

from __future__ import annotations

from collections.abc import Iterable
from enum import StrEnum
from typing import TYPE_CHECKING, Any, ClassVar, cast

from lythonic.frame import FrameData
from pydantic import BaseModel, ConfigDict

if TYPE_CHECKING:
    import pandas as pd
    from woodglue.client import BaseWoodglueClient

__all__ = [
    "DEFAULT_NAMESPACE",
    "Column",
    "ColumnRole",
    "ColumnType",
    "DatasetView",
    "columns_of",
    "load",
    "typed_frame",
]

DEFAULT_NAMESPACE = "cointoss.data"
"""The JSON-RPC method prefix `cointoss init` mounts the fragment under."""


class ColumnType(StrEnum):
    DATE = "date"
    DATETIME = "datetime"
    STR = "str"
    FLOAT = "float"
    INT = "int"
    BOOL = "bool"


class ColumnRole(StrEnum):
    """What a column is for: the time axis, the thing a row is about, a value, or a label."""

    TIME = "time"
    ENTITY = "entity"
    MEASURE = "measure"
    ATTRIBUTE = "attribute"


class Column(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    name: str
    type: ColumnType
    role: ColumnRole
    description: str


class DatasetView(BaseModel):
    """A Dataset as `datasets` lists it: its columns and the JSON Schema of its params."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    name: str
    description: str
    columns: list[Column]
    params: dict[str, Any]


_PANDAS_DTYPES = {
    ColumnType.STR: "string",
    ColumnType.FLOAT: "float64",
    ColumnType.INT: "Int64",
    ColumnType.BOOL: "boolean",
}


async def load(
    client: BaseWoodglueClient,
    name: str,
    /,
    *,
    namespace: str = DEFAULT_NAMESPACE,
    **params: Any,
) -> pd.DataFrame:
    """Read a Dataset over JSON-RPC into a pandas DataFrame with its column types applied.

    Async, because `BaseWoodglueClient.call` is, over HTTP or in-process; a sync caller such as Streamlit wraps it in
    `asyncio.run`. Calls `datasets` for the column types, then
    `frame`. A `date` column becomes naive `datetime64` at midnight and a `datetime` column
    UTC-aware `datetime64`, so both chart and resample directly; a nullable `int` or `bool`
    column uses pandas' nullable dtype. `namespace` is the method prefix the fragment is
    mounted under. A JSON-RPC error raises `woodglue.rpc_errors.WoodglueRpcError`.

    Needs pandas, from the `ui` extra.
    """
    described: list[DatasetView] = await client.call(
        f"{namespace}:datasets", return_type=list[DatasetView]
    )
    frame: FrameData = await client.call(
        f"{namespace}:frame", return_type=FrameData, dataset=name, params=params
    )
    return typed_frame(frame, columns_of(described, name))


def columns_of(described: Iterable[DatasetView], name: str) -> list[Column]:
    """The columns `described` gives Dataset `name`, none when it is not listed."""
    return next((d.columns for d in described if d.name == name), list[Column]())


def typed_frame(frame: FrameData, columns: Iterable[Column]) -> pd.DataFrame:
    """`frame` as a pandas DataFrame with `columns`' types applied, as `load` describes.

    Needs pandas, from the `ui` or `notebook` extra.
    """
    import pandas as pd

    df = frame.pd.frame()
    for column in columns:
        if column.name not in df.columns:
            continue
        values = cast("pd.Series", df[column.name])
        if column.type is ColumnType.DATE:
            df[column.name] = pd.to_datetime(values, format="ISO8601")
        elif column.type is ColumnType.DATETIME:
            df[column.name] = pd.to_datetime(values, format="ISO8601", utc=True)
        else:
            df[column.name] = values.astype(_PANDAS_DTYPES[column.type])
    return df
