"""The import wizard: a sample cointoss Extension turning a list of holdings into a Portfolio.

A Streamlit wizard at `/ui/import_wizard/`, following the reconstruct notebook
(`cointoss/examples/reconstruct-portfolio.ipynb`) without a notebook: positions pasted or
edited, each ticker resolved with `search`, its history loaded with `ensure_history` as
Operations, and a new Portfolio of `synthetic` Trades imported with `import_portfolio` or
downloaded as a Portable Portfolio. Meant for `portfolio` users, not the admin only.

It ships in the cointoss wheel as a top-level package so cointoss never imports it (ADR-0012),
registered under the `cointoss.extensions` entry point; `cointoss init` prints its entries. It
reaches cointoss only through `cointoss.client`, with the viewer's Delegated Token. It has no
namespace yet: purchase-date matching (#56) adds `import_wizard.plausible_dates`, which its
UI's `call import_wizard` Grant anticipates.
"""

from __future__ import annotations

from woodglue.config import UiEntry, UiKind

from cointoss.extension import Extension

__all__ = ["EXTENSION", "NAME"]

NAME = "import_wizard"
GRANTS = ["call cointoss", "write cointoss", f"call {NAME}"]
"""What the wizard's Delegated Token may do: read, `search`, `ensure_history` and import."""

EXTENSION = Extension(
    name=NAME,
    summary="Turn a list of holdings into a Portfolio.",
    uis={
        NAME: UiEntry(
            kind=UiKind.streamlit,
            app="package:cointoss_import_wizard/app.py",
            label="Import portfolio",
            grants=GRANTS,
        )
    },
    roles={NAME: [f"view ui:{NAME}", f"call {NAME}", "call cointoss", "write cointoss"]},
)
