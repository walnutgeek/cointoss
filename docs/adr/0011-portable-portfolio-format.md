# Portable Portfolio: a Vendor-Neutral Envelope, Not a System of Record

Status: accepted, 2026-12-11.

Context: ADR-0001 makes a Portfolio's Trades its system of record, kept in one instance's `cointoss.db`. Real holdings live on int, and a Portfolio entered there may need to move to dev, to a fresh instance, or to another person's instance. `cointoss backup` copies a whole instance, every User's Portfolios and every Instrument with it, and `restore` only fills an empty one, so it cannot move one Portfolio into an instance that already holds others. Ids are instance-local: a Portfolio's and a Trade's are row ids, and an owner is a woodglue User id that means nothing elsewhere. An Instrument Id is different: ADR-0004 made it immutable and readable, but two instances minting independently may still disagree about an Id (a Qualifier minted in a different order), or one may not hold the Instrument at all.

Decision:
- One Portfolio travels as a **Portable Portfolio**: a JSON envelope `{"cointoss_portfolio_version": 1, "portfolio": {...}, "trades": [...]}`, defined by the pydantic models in `cointoss.portable`, which export and import share. A reader refuses another version and any unknown field.
- It is not a system of record (that is a Backup) and not a Snapshot (it captures no prices). It carries what is held, not how the record came to be: voided Trades are dropped, and with them the correction history ADR-0001's amendment keeps.
- Nothing an instance assigns travels: no Portfolio id or owner, no Trade id or Portfolio id. The importer owns what it imports. The header is `name`, `kind` and `custodian`.
- A Trade carries `traded_at` (UTC), `quantity`, `kind`, and `cost` and `note` when it has them; an absent `cost` or `note` is omitted rather than written as `null`.
- A Trade names its Instrument by Instrument Id first, the Survivor's after Supersession is folded. Beside it is a human-readable fallback: `symbol`, the Instrument's Identity Source's current Ticker History record, or the Id's symbol component when that source recorded none, and `source`, the Identity Source. The CoinGecko id (`coingecko_id`) and anchor FIGI (`figi`) are added when the Instrument has them. The symbol is a lease from one vendor (ADR-0004's amendment by ADR-0009), so it is only a fallback; the External References are identity.
- Export is `export_portfolio` on the cointoss namespace, owner-only and behind the `write` Required Action the portfolio writes need, since it hands over every Trade; `cointoss portfolio export` is its client, writing to stdout or `--out`.

Considered Options:
- A Backup of one Portfolio. A Backup is a whole database, and restore into a live instance would have to merge Instruments, Users and ids, which is import by another name.
- Carrying the voided Trades with their `voided_at`. Faithful, but it turns the format into a second system of record whose importer must replay voids; the source instance keeps that history.
- Naming the Instrument by ticker and source alone, as a broker CSV does. Vendor-specific and a lease, so a renamed or reused ticker would land on the wrong Instrument; the Id is the portable key ADR-0004 chose.
- Including every External Reference and the whole Ticker History. More for an importer to reconcile than it can use; the CoinGecko id and FIGI are what `cointoss.ingest` already resolves by.

Consequences: A Portfolio moves between instances without its owner or ids, and an importer needs no woodglue state from the source. An importer resolves by Id first; how it falls back to the External References and the symbol is import's decision (#47), and an Instrument it pins from them may get a different Id from the source's. The void history stays only on the source instance. A change to the format is a new version, so an older reader refuses a newer file rather than misreading it.
