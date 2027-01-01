# wow-ah-advisor

A personal World of Warcraft (EU retail) auction house advisor for flipping
**region-wide commodities**: consumables, crafting reagents, ore, herbs, fish.
It answers questions like *"I have 100k gold, what should I buy today and where do I
sell it?"* through an AI assistant, via [MCP](https://modelcontextprotocol.io/) tools and
an agent skill.

It is two things in one container:

- a **collector** that downloads the EU commodity auction house snapshot every hour
  (Blizzard API), plus TradeSkillMaster region statistics, Undermine price history and
  item metadata, and keeps them in DuckDB;
- an **MCP server** (stdio) with tools such as `buy_list`, `sell_plan`, `item_report`,
  `holdings` and `review`, which any MCP client calls to build and check recommendations.

> This is a hobby project built for one player's workflow. It works for me, but it is
> not a polished product: expect rough edges, EU-only defaults and no support.

## How it works

```
server (rootless podman, systemd --user)
 └─ container wow-ah  (`wow-ah serve`)
     ├─ collector: Blizzard commodities (hourly), TSM CSVs, item metadata,
     │             wago.tools game data, Undermine backfill, pruning of raw data
     └─ /data: ah.duckdb + raw/<snapshot>.parquet (kept 30 days)
          ▲
          │ ssh -T wow-ah podman exec -i wow-ah wow-ah mcp     (stdio MCP, no open ports)
 laptop: MCP client (AI assistant) ── MCP server `wow-ah` + `wow` skill
```

The buy-list model, in short:

- **Fair value**: median of TSM's average sale price, market value and 60-day
  historical price and of recent daily medians, capped near the last week's prices.
- **Queue model**: the commodity AH sells the cheapest units first, so a listing at
  price P sells only after every cheaper unit. The time to sell comes from the hourly
  demand minus the rate at which competitors post below P, both measured from the
  snapshot history.
- **Sold vs. cancelled**: an auction that disappears while a cheaper one stays listed
  was cancelled or expired, not bought. Partly bought auctions vanish from the API
  within ~2 hours although they are still on the AH, so they are not counted as sales.
- **Sell ladder**: tranches at increasing prices sized to sell within ~6 h, ~24 h and the
  holding window, with break-even and quick-exit prices.
- **Buy depth and ranking**: for each item, try buying up to each cheap price level and
  keep the depth with the best ladder profit; rank items by expected profit × confidence
  and fill the budget greedily.
- **Recommendation journal**: every buy or skip call is replayed against what the market
  actually did afterwards, so model changes can be judged on outcomes.

Optionally it also tracks **your own trades**: the [Journalator](https://www.curseforge.com/wow/addons/journalator)
addon's log (decoded locally by a standard-library-only Python script) and your live
auctions from [Syndicator](https://www.curseforge.com/wow/addons/syndicator) are imported
to show open positions, sell plans and realized profit.

## Data sources

| Source | Used for | Needs |
|---|---|---|
| [Blizzard Game Data API](https://develop.battle.net/) | commodity order book (hourly), item names and classes, realm auctions | API client ID and secret (free) |
| [TradeSkillMaster public data](https://public-data.tradeskillmaster.com/) | market value, sale rate, sold per day, average sale price | nothing |
| [wago.tools](https://wago.tools/) DB2 tables | item expansion and crafting quality rank | nothing |
| [Undermine Exchange API](https://undermine.exchange/) | daily price history | API key (optional, personal use) |

Respect each source's terms. The collector deletes raw Blizzard snapshots after 30 days.

## Setup

Requirements: a Linux machine with podman (or Docker) that can run 24/7, and an MCP client
(an AI assistant or agent that supports MCP) on your own computer with SSH access to it.

1. **Secrets** on the server, one value per file (mode 600):

   ```
   ~/.config/wow-ah/secrets/blizzard_client_id
   ~/.config/wow-ah/secrets/blizzard_client_secret
   ~/.config/wow-ah/secrets/undermine_api_key      # optional
   ```

   Alternatively pass them as environment variables (`BLIZZARD_CLIENT_ID`, ...).

2. **Local settings**: copy [`.env.example`](.env.example) to `.env` (not in git). The
   scripts use the SSH host `WOW_AH_HOST` (default `wow-ah`: add it to `~/.ssh/config`,
   or pass the host as the first argument).

3. **Deploy** from the repo root: `deploy/deploy.sh`. It rsyncs the repo, builds the
   image, installs the Quadlet unit [`deploy/wow-ah.container`](deploy/wow-ah.container)
   and restarts `wow-ah.service`. Enable lingering (`loginctl enable-linger`) so the user
   service keeps running after you log out. Data lands in `~/wow-ah-data`.

   Without podman/Quadlet, the equivalent is:

   ```
   docker build -t wow-ah .
   docker run -d --name wow-ah -v ~/wow-ah-data:/data \
     -v ~/.config/wow-ah/secrets:/run/secrets/wow-ah:ro wow-ah serve
   ```

4. **Connect your MCP client** to the server. The MCP server speaks stdio over SSH, so
   register this command as a stdio server in your client's configuration:

   ```
   ssh -T wow-ah podman exec -i wow-ah wow-ah mcp
   ```

   For clients that use the common JSON format:

   ```json
   {
     "mcpServers": {
       "wow-ah": {
         "command": "ssh",
         "args": ["-T", "wow-ah", "podman", "exec", "-i", "wow-ah", "wow-ah", "mcp"]
       }
     }
   }
   ```

   Optionally install the skill [`skills/wow`](skills/wow/SKILL.md) (a `SKILL.md` in the
   Agent Skills format) in your assistant's skills folder. It tells the assistant how to
   combine the tools and how to format answers. It reflects my own preferences (compact
   tables with emoji); adapt it to yours.

5. Give the collector a day or two: the demand and competitor models need a few dozen
   hourly snapshots, and the Undermine backfill runs gradually.

Settings via environment variables: `WOW_REGION` (default `eu`), `WOW_LOCALE`
(`en_GB`), `WOW_HOME_REALM` (`draenor`, used by `realm_item`), `WOW_DATA_DIR`,
`WOW_SECRETS_DIR`, `LOG_LEVEL`.

## Usage

Ask your assistant in plain language, for example *"I want to invest 200k gold, only Midnight
reagents"*, *"how do I sell 3,000 Arcanoweave I bought at 12 g?"* or *"how are my
holdings?"*. Under the hood these map to MCP tools:

| Tool | Purpose |
|---|---|
| `buy_list` | what to buy with a budget (filters: categories, expansions, crafting quality) |
| `sell_plan` | sell ladder for units you hold |
| `item_report`, `order_book_cost` | one item: price history and stats, cost of buying N units now |
| `realm_item` | non-commodities (recipes, gear, pets) on a realm |
| `holdings`, `log_purchase`, `log_sale` | your positions and realized profit |
| `watch_item`, `review`, `forget_recommendation` | recommendation journal |
| `status`, `query_sql` | data freshness, read-only SQL over the DuckDB |

There is also a small CLI in the container:

```
wow-ah buy 100000 --expansion midnight     # print a buy list
wow-ah run <job>                           # run one collector job now
wow-ah import-trades < payload.json        # import own trades
```

### Own trades (optional)

With Journalator and Syndicator installed, type `/reload` in game (WoW writes addon data
only on reload or logout), then run `tools/sync_trades.sh`. It decodes the addon files
from the WoW folder and imports them on the server; the import is idempotent. They look in
the World of Warcraft folder given by `WOW_DIR` in `.env` (default: the standard install
location on macOS or Windows), or take the `.lua` files as arguments. `tools/gold.py` prints the gold per character from Syndicator.

## Development

- Python ≥ 3.12, dependencies pinned in `requirements.lock`. Prices are stored in
  copper (1 g = 10,000 c); MCP tools return gold.
- Tests: `deploy/test.sh` runs pytest inside the container image on the server. The
  Journalator and Syndicator decoder tests also run locally with plain `python3`.
- [AGENTS.md](AGENTS.md) holds conventions for coding agents working in the repo.

## License

[MIT](LICENSE). Not affiliated with or endorsed by Blizzard Entertainment,
TradeSkillMaster, Undermine Exchange or the addon authors. World of Warcraft is a
trademark of Blizzard Entertainment.
