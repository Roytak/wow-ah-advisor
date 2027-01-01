# AGENTS.md

WoW EU commodity auction house advisor: a collector plus MCP tools, running as one
container on a small Linux server (SSH host alias `wow-ah`, or set `WOW_AH_HOST`).
README.md describes the architecture, data sources and the buy-list model.

## Layout

- `src/wow_ah/`: collector jobs (`blizzard`, `tsm`, `undermine`, `gamedata`), model
  (`scoring`, `market`), own trades (`trades`), recommendation journal (`recs`), live realm
  (non-commodity) auctions (`realm`), MCP tools (`mcp_server`), CLI (`cli`).
- `src/wow_ah/journalator.py`, `src/wow_ah/syndicator.py`: standard-library-only readers
  for the Journalator and Syndicator addon files. They run on the computer with the game,
  not in the container. The WoW install folder comes from `WOW_DIR` (see `.env.example`).
- `tools/sync_trades.sh`: trade import from the game computer to the server (Journalator
  log plus our auctions as the game listed them, from Syndicator).
- `tools/gold.py`: current gold per character, guild bank and warband bank, read from the
  Syndicator addon. Standard library only: `python3 -I tools/gold.py`.
- `deploy/`: `deploy.sh` (rsync, build, restart), `test.sh` (tests in the container on the server).
- `skills/wow/SKILL.md`: the `/wow` Claude skill (tool workflow and answer format).
- `tests/`: pytest. Run with `deploy/test.sh` (DuckDB need not be installed locally). The
  decoder tests also run locally with plain `python3`.
- Local, not in git: `.env` (settings for the scripts), `CLAUDE.local.md` (personal notes
  and preferences for Claude).

## Conventions

- Prices are stored in copper (1 g = 10,000 c). The MCP tools return gold.
- Schema lives in `db.SCHEMA` and runs on every read-write connect. Add tables with
  `create ... if not exists`. Avoid `ALTER` on tables that have keys.
- DuckDB has one writer process at a time. Open connections briefly via `db.connect()`.
- Don't commit data, secrets, personal trade logs, host names or character names.
- Everything committed is written in English.

## Own trades (holdings and profit)

The user buys and sells through Auctionator. The **Journalator** addon logs AH buys and
sales when their mail is collected, postings when created, and cancelled or expired
auctions. WoW writes the log to disk only on `/reload` or logout.

1. The user collects their mail and types `/reload`.
2. Run `tools/sync_trades.sh`. It decodes
   `_retail_/WTF/Account/*/SavedVariables/Journalator.lua` under `$WOW_DIR` and pipes the
   JSON to `wow-ah import-trades` on the server. The import is idempotent; records are
   keyed by a hash.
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
