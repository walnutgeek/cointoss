# Extensions: Separate Packages, Own Namespace, API Only

Status: accepted, 2026-12-27.

Context: Workflows such as reconstructing a Portfolio from a holdings CSV (the example notebook of #51) are wanted as UIs for people who will not open a notebook. Road map step 9 kept workflow logic out of cointoss: cointoss adds only primitives it cannot do client-side. Putting each workflow into `cointoss.app` would grow the namespace with nodes that are not primitives and give each workflow the store, so a bug in one could write anything. woodglue already serves any number of namespaces and UIs side by side, each UI with a Delegated Token limited by its `grants`, and since 0.0.14 a node can call another namespace's nodes as its Caller through an in-process client (walnutgeek/woodglue#48).

Decision:
- An **Extension** is a Python package discovered through the `cointoss.extensions` entry point group. Its entry point resolves to an **Extension Manifest**, a `cointoss.extension.Extension`: `name`, `summary`, `namespace` (the global ref of a fragment, or `None`), `uis` (`name` to any `woodglue.config.UiEntry`, a `package:` reference for `app` or `path` allowed) and `roles` (suggested Roles, each a list of Grants). `discover()` loads every installed manifest; one that fails to load, is not an `Extension`, or repeats a name is reported and skipped.
- `name` is the Extension's woodglue namespace name and the prefix of each UI's name (`name` or `name_<more>`). Lowercase letters, digits and `_`; `cointoss`, `explore`, `notebook` and `console` are reserved.
- Each Extension has its own woodglue namespace, mounted at `namespaces.<name>` with the fragment at `data:` as cointoss's is, never inside `cointoss`. A namespace is optional: an Extension may be UIs only.
- API only. An Extension reaches cointoss as the Caller: a UI with its Delegated Token through `cointoss.client`, a node through woodglue's in-process client under `current_caller`. It never imports `cointoss.store` or opens `cointoss.db`. What it may import is `cointoss.extension`, `cointoss.client` and models (`cointoss.portable`, `cointoss.instrument.InstrumentId`, and the like).
- Its own state, if any, lives only in its own SQLite file at `MountContext.state_path`, under `mounts/<name>/`.
- A node-to-node call carries exactly the Caller's Grants. A per-namespace ceiling, limiting what an Extension's nodes may call whoever the Caller is, is a possible follow-up.
- Wiring is opt-in. `cointoss init` lists each installed Extension and prints the `namespaces:`, `uis:` and suggested `auth.roles:` entries `woodglue.yaml` lacks for it, and never writes them, as with the notebook. An entry present under its name counts as configured however it was edited. `init` warns when no Role but `admin` holds `view ui:<name>` together with each of that UI's `grants`, since its Delegated Token would then lack what the UI needs for any non-admin viewer.
- cointoss never imports an Extension package; a test walks `cointoss`'s imports for the installed Extensions' packages and `cointoss_import_wizard`.

Considered Options:
- Workflows as nodes of the `cointoss` namespace. One namespace and one config entry, but every workflow gets the store and the fragment grows with non-primitives; an instance cannot leave one out.
- Extensions mounted inside the `cointoss` namespace (`cointoss.wizard.*`). Shares cointoss's Grants, so `call cointoss` would reach every Extension and a Role could not grant one without the others.
- Extensions importing `cointoss.store` for speed. Bypasses ownership and the Required Action `write` (ADR-0001's amendment), so an Extension bug could read or write another User's Portfolio; the in-process client makes the API path cheap enough.
- `init` writing the entries. Convenient, but it would edit a `woodglue.yaml` `init` otherwise never touches, and enable code the operator did not choose; printing them is the notebook's precedent.
- A plugin directory scanned for modules rather than entry points. Entry points are how installed packages announce themselves, work for wheels and editable installs alike, and need no cointoss-side path.

Consequences: A workflow ships and installs separately, or as a top-level package in the cointoss wheel, and an instance enables it by pasting what `init` prints. It can do exactly what its Caller could do through the API, so the Grants, ownership and Required Actions already enforced for the API hold for Extensions without new checks. An Extension cannot join cointoss data in SQL; what it needs beyond the existing nodes and Datasets is a new primitive in cointoss or a read through the API. The wiring check is by name, so an entry edited into something broken passes `init` and fails when woodglue starts.
