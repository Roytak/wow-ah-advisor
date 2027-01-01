# AGENTS.md

Personal WoW EU commodity auction house advisor: a collector plus MCP tools, running as
one container on a small Linux server (SSH host alias `wow-ah`, or set `WOW_AH_HOST`). Read DESIGN.md for architecture, data sources and
the buy-list model.

## Layout

- `src/wow_ah/`: collector jobs (`blizzard`, `tsm`, `undermine`, `gamedata`), model
  (`scoring`, `market`), own trades (`trades`), recommendation journal (`recs`), live realm
  (non-commodity) auctions (`realm`), MCP tools
  (`mcp_server`), CLI (`cli`).
- `src/wow_ah/journalator.py`: standard-library-only decoder for the Journalator
  addon's log. It runs on the Mac, not in the container.
- `tools/sync_trades.sh`: Mac → server trade import (Journalator log plus our auctions as
  the game listed them, from Syndicator via `src/wow_ah/syndicator.py`).
- `tools/gold.py`: current gold per character, guild bank and warband bank, read on the
  Mac from the Syndicator addon (Baganator). Standard library only: `python3 -I tools/gold.py`.
- `deploy/`: `deploy.sh` (rsync, build, restart), `test.sh` (tests in the container on the server).
- `skills/wow/SKILL.md`: the `/wow` Claude skill (tool workflow and answer format).
  `~/.claude/skills/wow` is a symlink to this folder, so edits here take effect directly.
- `tests/`: pytest. Run with `deploy/test.sh`. DuckDB is not installed on the Mac. The
  decoder tests also run locally with plain `python3`.

## Conventions

- Prices are stored in copper (1 g = 10,000 c). The MCP tools return gold.
- Schema lives in `db.SCHEMA` and runs on every read-write connect. Add tables with
  `create ... if not exists`. Avoid `ALTER` on tables that have keys.
- DuckDB has one writer process at a time. Open connections briefly via `db.connect()`.
- Don't commit data, secrets or personal trade logs.

## Budget

Unless the user names a budget, use **all the gold on the trading character** as
`budget_gold`: the character in `journal_postings.character`, read with `tools/gold.py`.
Don't count the other characters, the warband bank, the guild bank, or gold tied up in
auctions. Syndicator writes the gold on `/reload` or logout, so check `file_mtime_utc` and
say how old the figure is.

## Own trades (holdings and profit)

The user buys and sells through Auctionator. The **Journalator** addon logs AH buys and
sales when their mail is collected, postings when created, and cancelled or expired
auctions. WoW writes the log to disk only on `/reload` or logout.

1. The user collects their mail and types `/reload`.
2. Run `tools/sync_trades.sh`. It decodes
   `WTF/Account/*/SavedVariables/Journalator.lua` in the WoW `_retail_` folder (`$WOW_DIR`,
   default `/Applications/World of Warcraft/_retail_` on macOS)
   and pipes the JSON to `wow-ah import-trades` on the server. The import is idempotent; records
   are keyed by a hash.
3. The `holdings` MCP tool then shows open positions (bought − sold, average cost) with
   sell plans and recent postings, plus realized profit.

Details:
- Sale mails name the item but carry no item ID, and crafting ranks share a name.
  `trades.resolve_sales` assigns the ID from the character's own latest posting of that
  name, then from what was bought, then from a unique item name. Unresolved sales are
  listed in `holdings`.
- `import-trades --since <ISO time>` (stored in kv `trades_since`) ignores older
  Journalator rows, such as test buys or trades already logged by hand.
- Use `log_purchase` / `log_sale` only for trades Journalator does not have: mail not
  collected yet, or trades from before it was installed. Otherwise they count twice.
- Journalator storage: `JOURNALATOR_ARCHIVE` Archivist stores, encoded as LibSerialize,
  then raw DEFLATE, then LibDeflate EncodeForPrint. The addon's own copies of these libs
  are in `Interface/AddOns/Journalator/Embeds/Archivist/libs`.
