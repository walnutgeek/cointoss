"""Where a client sends its calls, and as whom: shared by `cointoss.cli` and `cointoss.client`."""

from __future__ import annotations

from typing import NamedTuple

__all__ = ["Endpoint"]


class Endpoint(NamedTuple):
    """A server's base URL, and the bearer token to send it; None for what `wgl login` stored."""

    url: str
    token: str | None
