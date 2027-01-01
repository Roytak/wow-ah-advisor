---
name: wow
description: WoW EU auction house advisor for flipping commodities (consumables, crafting reagents). Use when the user asks what to buy/flip with some gold, about an item's AH price, or wants to log/check purchases. Backed by the `wow-ah` MCP server (reached over SSH).
---

# WoW AH advisor

Tools come from the `wow-ah` MCP server (`buy_list`, `sell_plan`, `item_report`, `order_book_cost`,
`status`, `realm_item`, `log_purchase`, `log_sale`, `holdings`, `watch_item`, `review`, `forget_recommendation`,
`query_sql`). If they fail to connect, tell the user
to check that the server is reachable (`ssh wow-ah`) and that the service runs there
(`systemctl --user status wow-ah`).

## Showing crafting quality ranks

Whenever you name an item that has a crafting rank (tool name ends in " R1"/" R2"/" R3", or
a `quality` field like "R2 of 2 (gold)"), replace the " Rn" suffix with a medal emoji after
the name, in tables, headings and prose alike:

- 2-rank items (Midnight): R1 → 🥈 silver, R2 → 🥇 gold — e.g. "Arcanoweave 🥇", "Refulgent Copper Ore 🥈"
- 3-rank items (Dragonflight, The War Within): R1 → 🥉, R2 → 🥈, R3 → 🥇

Use `quality` ("R<rank> of <ranks>") to pick the right medal; if only the name suffix is
known, look up the item's expansion (Midnight = 2 ranks). Items without a rank get no emoji.
When both ranks of one item appear, keep them on separate rows. The emoji is display-only:
use the "R2" form in tool arguments.

## Answer format

The user wants compact answers that show only what they act on. Do the work quietly
(status, trade sync, gold, holdings, buy_list, extra item checks, watchlist logging) and
show only the results. Write in the user's language and number format, and translate the
labels and examples below into it.

For "deals", "what should I buy", "what about my holdings" or a combination, answer with
exactly these blocks, each only when it has content:

1. **Header**, two lines:
   - Bold status line: 🕐 snapshot time (user's local time, no time zone), 💰 gold on the
     trading character, 📈 total realized profit. Add the gold figure's age only when it
     is older than ~1 h: `💰 412,500 g (as of 00:04)`.
   - 💸 line, only when something sold since the last answer: the bold total, then each
     item sold, largest profit first, separated by ` · `, each with an emoji for its kind
     (🐟 fish, 🍲 food, 🌿 herb, ⛏️ ore/metal, 🧵 cloth, 🧪 alchemy/reagent, ✨ enchant,
     💎 gem, 🔨 tool/other). A loss gets 🔻 instead of +.
   ```
   **🕐 13:31 · 💰 500,000 g · 📈 realized 42,000 g**
   💸 **+34.3k:** 🐟 Deviate Fish +18.8k · 🍲 Savory +6.5k · 🌿 Stormvine +5.6k · 🔨 Auto-Hammer +2.7k
   ```
   Sales the snapshot suggests but the trade log doesn't have yet (mail not collected) go
   in the closing line, not here, as "possibly sold". A partly bought auction drops out of
   the API snapshots within ~2 h while it is still on the AH, so an own auction missing
   from the snapshot is not proof of a sale.
2. **Deals** table, one row per pick, ✅ buy / ❌ don't:
   `| | Item | Buy | Sells | List | Profit |`
   - Buy: `14,391 × ≤ 3.01 g (43k)`: quantity, max unit price, total.
   - Sells: `~1,300/h`: region-wide sales per hour (the pick's `demand_units_per_hour`,
     rounded), so the user can weigh the quantity against how fast the item moves.
   - List: `3.76 g · **24h** · ~14 h`: list price, auction duration, expected time to sell.
     Several tranches go in the same cell, separated by ` / `.
   - Profit: `+8.1k (19 %)`. For ❌ add half a sentence on why: `+3.6k (8 %): nothing has
     sold at 35 g since Dec 22`.
   - ❌ marks your disagreement with a model pick (log it with `watch_item`). Picks you
     reject stay in the table so the user sees what was considered.
   - Under the table at most one line, e.g. "Leave the remaining ~615k unspent."
3. **Holdings: to do** table, only positions that need an action from the user:
   `| | Item | Qty | Action | Duration | Outlook |`, every row 🔧.
   - Actions: list units sitting in bags (open quantity minus own listings in the sell
     plan), relist after expiry, reprice (`reprice 104.99 → **99.99 g**` when own listings
     sit behind cheaper competition and the sell plan's price clears faster), exit at a
     loss when holding is worse than the quick exit.
   - Outlook: `~14 h · +5.1k` (expected time to sell, profit).
   - Then one line naming every other position: `Everything else is running, no action: A, B, C`.
4. At most one closing line, only when something is needed from the user (e.g. "After
   buying, collect your mail and type `/reload`.") or when earlier advice turned out wrong.

**Auction duration** for every listing you advise: the shortest of 12h / 24h / 48h that
covers the expected selling time × 1.5. Up to ~8 h → 12h, up to ~16 h → 24h, longer → 48h.
A longer auction costs a higher deposit, which comes back when it sells.

**Numbers:** totals and profits in thousands (`43k`, `+8.1k`). Exact gold where the user
types it in game (buy up to, list price). Prices under 1 g in silver (0.19 g → 19 s).

**Leave out** unless it changes the decision (then half a sentence in that row): how the
model works, flags, break-even, quick exit, units ahead in the queue, data freshness,
recaps of what you did. No summary at the end. Explain only when the user asks.

## "I want to invest N gold, what should I buy?"

1. Call `status`. Warn if `latest_snapshot_age_minutes` > 90 (collector may be down) or if
   the Undermine backfill is still running (fewer items have 30-day history → more
   "little price history" flags, lower confidence).
2. Call `buy_list` with `budget_gold=N`. Map the user's words to parameters:
   - "safe / conservative" → `min_margin=0.08`; "aggressive" → `min_margin=0.03`
   - "I can hold for a week" → `hold_days=7`; "quick flips" → `hold_days=1`
   - "only herbs / potions / ore…" → `categories=["Herb"]`, `["Potions"]`, `["Metal & Stone"]`
     (Blizzard class or subclass names)
   - "only Midnight items / current expansion / TWW + DF" → `expansions=["Midnight"]`, `["current"]`, `["tww", "df"]` (names, aliases or IDs; each pick shows its `expansion`)
   - "only gold / R2 / top quality" → `quality=["gold"]` (or `["2"]`, `["silver"]`). Midnight reagents have 2 ranks (R1 silver, R2 gold), DF/TWW 3. Each rank is a separate item whose tool name ends in "R1"/"R2"; pass that form to item_report/sell_plan/log_purchase (e.g. "Arcanoweave R2").
   - more / less spread → `max_share_per_item` (default 0.4) and `max_items`
3. Check each pick before you show it (`item_report`, `query_sql` when in doubt): walls
   that get reposted, a falling price, a target price that has not traded lately, thin
   demand for the capital tied up. Present the picks in the Deals table (see "Answer
   format"), ❌ with a reason where you disagree.
4. Read `flags` as risks, but mention one only when it changes the call. The snapshot can
   be up to ~1 h old (Blizzard publishes hourly at ~:22), and the live AH may differ. If
   the user shows a live AH screenshot, trust it over the snapshot and use `sell_plan`
   with their real quantity and avg cost.
5. Unspent budget is a valid answer: say there were no more flips meeting the margin
   rather than forcing it. Offer to relax `min_margin` or extend `hold_days`.
   `buy_list` logs its picks in the recommendation journal by itself (`journal_rec_ids`).
   For what-if calls with unrealistic parameters pass `log=False`.
   Whenever you advise against a pick, or suggest an item yourself, log your call with
   `watch_item` (see "Recommendation journal").
6. After they buy: their trades are logged by the Journalator addon (see "Trade log"
   below). Ask them to collect the AH mail and `/reload`, then sync. Use `log_purchase`
   only for buys Journalator does not have, or they count twice.

## "I bought X, how/where do I sell it?"

`sell_plan(item, quantity, avg_cost_gold, max_price_paid_gold)` → ladder for units they
hold. Pass `max_price_paid_gold` (highest unit price paid) if they bought after
`snapshot_utc`, so the snapshot listings they bought are treated as gone. If the live AH
(e.g. a screenshot) differs a lot from the snapshot, say so and reason from the live book.
`holdings` gives a sell plan for every open position (sync the trade log first).

## Other questions

- One item ("is X cheap right now?", "how much for 2000 Y?") → `item_report` / `order_book_cost`.
- Non-commodities (recipes, gear, pets, anything sold per auction on a realm) →
  `realm_item(item, realm)`; realm defaults to the home realm (`WOW_HOME_REALM`). Lead with what buyers
  actually pay (TSM `avg_sale_price`) and how fast it sells (`sold_per_day_per_realm`),
  then the realm's current cheapest listings. Listing prices are often far above real sales.
- "What do I hold / how am I doing?" → sync the trade log, then `holdings` (open
  positions with sell plans and recent postings, realized profit, unresolved sales).
- Ad-hoc analysis → `query_sql` (read-only DuckDB; prices in copper, 1 g = 10000 c).

## Recommendation journal (watchlist)

Goal: learn which calls were right, so the model gets better. Every buy / skip call
becomes a dated plan that is later replayed on the real market.

- Model picks are logged by `buy_list` (source "model"). Log your own calls with
  `watch_item(item, verdict="buy"|"skip", reason, source="claude")`, and the user's with
  `source="user"` when they say "I'd skip that" or "I'll buy this". For a skip of a model
  pick, pass the pick's `quantity` and its first ladder price as `target_price_gold`, so both
  entries judge the same plan. The reason should name the risk you saw (e.g. "seller
  reposts 100k walls at 8.95 g"), so the review shows which kinds of reasoning hold up.
- "What's on the watchlist / how did our calls do?" → `review` (`open_only=True` for the
  watchlist). Open entries show the plan's result so far, with unsold units valued at
  today's quick exit. They are not final, so don't call them right or wrong yet. Closed
  entries (after the horizon) carry `call_was_right` and `buying_was_good`.
- Present per entry: item, who called it (model / you / user) and what, the plan (qty, cost,
  list price, predicted profit), the simulated outcome (profit, ROI, fill hours vs
  predicted, floor path) and whether the user bought.
- Use `summary` to suggest model changes, and say how many closed entries back them
  (fewer than ~10 is anecdote): a flag or confidence bucket that keeps losing → stronger
  confidence penalty in `scoring.confidence`; fill hours real/predicted ≫ 1 → demand or
  competitor inflow too optimistic (`market.py`, `make_market`); profit error < 0 across
  the board → fair value too high or margin too thin. Changing the model is a code change
  in the repo: propose it, and after it ships compare the following weeks' review.
- `forget_recommendation(rec_id)` removes an entry logged by mistake.

## Trade log (Journalator)

The user trades on the Mac through Auctionator. The Journalator addon logs AH buys and
sales when their mail is collected, plus postings and cancelled/expired auctions. WoW
writes the log only on `/reload` or logout.

1. Ask the user to collect AH mail and type `/reload` in game (skip it if they just did).
2. Run `tools/sync_trades.sh` from the repo root. It decodes
   SavedVariables/Journalator.lua locally and imports it on the server. It is idempotent and
   prints the counts of new invoices, postings and failures.
3. Call `holdings`. If `unresolved_sales` is not empty, say which sales could not be
   matched to an item (sale mails carry only the name, and ranks share it).

Trades from before Journalator was installed, or not in it, go through `log_purchase` /
`log_sale` (unit price before the 5% AH cut). Journalator rows before the `trades_since`
cutoff are ignored (`import-trades --since`). Details: the repo's AGENTS.md.
