"""MCP tools for Claude (stdio). Started per session via `ssh wow-ah podman exec -i wow-ah wow-ah mcp`."""
from __future__ import annotations

import datetime as dt
import re

from mcp.server import MCPServer

from . import db, recs, scoring, trades
from . import realm as realm_ah
from .scoring import gold

mcp = MCPServer(
    "wow-ah",
    instructions=(
        "World of Warcraft EU auction house advisor for region-wide commodities "
        "(consumables, crafting reagents). Prices are returned in gold (g). "
        "Use buy_list for 'what should I buy with N gold'; item_report / order_book_cost "
        "for a single item; realm_item for non-commodities (recipes, gear, pets) on a realm; "
        "status to check data freshness."
    ),
)


def _resolve(con, item: str) -> tuple[int | None, dict | None]:
    matches = scoring.resolve_item(con, item)
    if not matches or matches[0][0] is None:
        return None, {"error": f"no commodity matching {item!r}"}
    if len(matches) > 1:
        return None, {"ambiguous": [{"item_id": i, "name": n} for i, n in matches]}
    return matches[0][0], None


@mcp.tool()
def buy_list(
    budget_gold: float,
    min_margin: float = 0.05,
    hold_days: float = 3.0,
    max_items: int = 6,
    max_share_per_item: float = 0.4,
    market_share: float = 0.15,
    categories: list[str] | None = None,
    exclude_item_ids: list[int] | None = None,
    min_profit_gold: float | None = None,
    expansions: list[str] | None = None,
    quality: list[str] | None = None,
    log: bool = True,
) -> dict:
    """Rank commodities to buy now for flipping, within a gold budget.

    For each pick: how many to buy and the max price to pay, plus a sell ladder (tranches
    with list price, units ahead in the queue and expected hours to sell), break-even
    price and a quick-exit price. The buy depth is chosen by comparing buying only the
    cheapest levels with buying deeper to remove cheap competition. Your own listings
    (Journalator postings matched to snapshot auctions) are never offered for buying;
    a pick you already list shows them in `own_listings`.

    budget_gold: gold to invest. min_margin: minimum net profit after the 5% AH cut
    (0.05 = 5%). hold_days: how long you are willing to hold before selling.
    max_items / max_share_per_item: spread of the budget. market_share: max units as a
    fraction of region daily sales x hold_days. categories: optional Blizzard item
    class/subclass names to restrict to (e.g. ["Herb", "Consumable", "Metal & Stone"]);
    default is consumables, tradeskill reagents, gems and enhancements.
    expansions: optional expansion filter by name, alias or ID, e.g. ["Midnight"],
    ["tww", "df"], ["current"] (newest expansion). Default: all expansions.
    quality: optional crafting-quality filter: ranks ["1"], ["2"] or ["gold"] (highest rank),
    ["silver"], ["bronze"]. Midnight reagents have 2 ranks (R1 silver, R2 gold), Dragonflight
    and The War Within 3. Each rank is its own item; names carry it ("Arcanoweave R2").
    log: record the picks in the recommendation journal (see `review`); at most one model
    entry per item per 12 h. Use log=False for what-if calls with unrealistic parameters.
    """
    with db.connect(read_only=True) as con:
        result = scoring.buy_list(
            con, budget_gold, min_margin, hold_days, max_items, max_share_per_item,
            market_share, categories, exclude_item_ids, min_profit_gold, expansions,
            quality,
        )
    if log and result.get("picks"):
        params = {"budget_gold": budget_gold, "min_margin": min_margin, "hold_days": hold_days,
                  "categories": categories, "expansions": expansions, "quality": quality}
        try:
            with db.connect() as con:
                result["journal_rec_ids"] = recs.log_picks(con, result, params)
        except Exception as e:  # the buy list itself must not fail on the journal
            result["journal_error"] = str(e)
    return result


@mcp.tool()
def sell_plan(item: str, quantity: int, avg_cost_gold: float, hold_days: float = 3.0,
              max_price_paid_gold: float | None = None, includes_own_listings: bool = True) -> dict:
    """Sell ladder for units you hold (or are about to buy): tranches with list price,
    units ahead in the queue and expected hours to sell, plus break-even and quick-exit.

    max_price_paid_gold: if you bought after the latest snapshot (`snapshot_utc`), the
    highest unit price you paid; snapshot listings at or below it are treated as gone.
    Leave empty if the snapshot already reflects your purchase.
    includes_own_listings: True (default) when `quantity` counts the units you already
    list on the AH; your listings (Journalator postings matched to snapshot auctions) are
    then taken out of the book. False when `quantity` is extra units on top of them, so
    your listings stay ahead in the queue as competition.
    """
    with db.connect(read_only=True) as con:
        item_id, err = _resolve(con, item)
        return err or scoring.sell_plan(con, item_id, quantity, avg_cost_gold, hold_days, max_price_paid_gold,
                                        includes_own_listings)


@mcp.tool()
def item_report(item: str) -> dict:
    """Everything known about one commodity (name or item ID): live order book, fair
    value and its inputs, TSM demand stats, 30-day daily and 48-hour hourly prices."""
    with db.connect(read_only=True) as con:
        item_id, err = _resolve(con, item)
        return err or scoring.item_report(con, item_id)


@mcp.tool()
def realm_item(item: str, realm: str | None = None) -> dict:
    """Price of a non-commodity item (recipe, gear, pet, ...) on one realm's auction house,
    fetched live from the Blizzard API (cached 15 min). Name or item ID; realm slug
    defaults to the home realm (Draenor). Returns the realm's current listings grouped by
    buyout price, plus TSM's region-wide stats: avg_sale_price (what buyers actually paid),
    market_value (typical listing price), sale_rate and sold_per_day per realm.
    Commodities (reagents, consumables) are region-wide: use item_report for them."""
    with db.connect(read_only=True) as con:
        return realm_ah.realm_item(con, item, realm)


@mcp.tool()
def order_book_cost(item: str, quantity: int) -> dict:
    """Cost of buying `quantity` units of a commodity right now from the latest snapshot
    (your own listings excluded)."""
    with db.connect(read_only=True) as con:
        item_id, err = _resolve(con, item)
        return err or scoring.order_book_cost(con, item_id, quantity)


@mcp.tool()
def status() -> dict:
    """Data freshness and collection progress."""
    with db.connect(read_only=True) as con:
        snap = con.execute(
            "select max(snapshot_ts), count(*), min(snapshot_ts) from snapshots"
        ).fetchone()
        now = dt.datetime.now(dt.timezone.utc)
        return {
            "latest_snapshot_utc": snap[0].isoformat() if snap[0] else None,
            "latest_snapshot_age_minutes": round((now - snap[0]).total_seconds() / 60) if snap[0] else None,
            "snapshots_collected": snap[1],
            "collecting_since_utc": snap[2].isoformat() if snap[2] else None,
            "tsm_commodities_updated": str(con.execute("select max(updated_at) from tsm_commodities").fetchone()[0]),
            "tsm_region_updated": str(con.execute("select max(updated_at) from tsm_region").fetchone()[0]),
            "item_metadata": dict(con.execute("select coalesce(status,'?'), count(*) from items group by 1").fetchall()),
            "undermine_backfill": dict(con.execute("select status, count(*) from um_backfill group by 1").fetchall()),
            "undermine_daily_rows": con.execute("select count(*) from um_daily").fetchone()[0],
        }


@mcp.tool()
def log_purchase(item: str, quantity: int, unit_price_gold: float, note: str | None = None) -> dict:
    """Record a purchase by hand (for holdings / profit tracking). Only for buys the
    Journalator import does not have (mail not collected yet, or before it was
    installed), or they count twice."""
    with db.connect() as con:
        item_id, err = _resolve(con, item)
        if err:
            return err
        con.execute(
            "insert into purchases (item_id, quantity, unit_price, note) values (?, ?, ?, ?)",
            [item_id, quantity, round(unit_price_gold * scoring.CPG), note],
        )
        return {"ok": True, "item_id": item_id, "quantity": quantity, "unit_price_g": unit_price_gold}


@mcp.tool()
def log_sale(item: str, quantity: int, unit_price_gold: float, note: str | None = None) -> dict:
    """Record a sale by hand: unit price before the 5% AH cut. Only for sales the
    Journalator import does not have (e.g. before it was installed), or they count twice."""
    with db.connect() as con:
        item_id, err = _resolve(con, item)
        if err:
            return err
        con.execute(
            "insert into sales (item_id, quantity, unit_price, note) values (?, ?, ?, ?)",
            [item_id, quantity, round(unit_price_gold * scoring.CPG), note],
        )
        return {"ok": True, "item_id": item_id, "quantity": quantity, "unit_price_g": unit_price_gold}


@mcp.tool()
def holdings() -> dict:
    """What you still hold, with a current sell ladder each, plus realized profit.

    Combines hand-logged purchases/sales (log_purchase / log_sale) with the imported
    Journalator log (synced from the Mac by tools/sync_trades.sh; buys and sales appear
    once their AH mail is collected). Open = bought - sold at average cost. Each open
    item also lists your recent postings from Journalator. The sell plan covers all open
    units, listed or not: your own listings are taken out of the snapshot book.
    """
    with db.connect(read_only=True) as con:
        snap = scoring.latest_snapshot(con)
        pos = trades.positions(con)
        since = pos["since"] or dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)
        # highest unit price paid after the snapshot: the snapshot still lists what was bought
        after_snap = dict(con.execute(
            """
            select item_id, max(unit) from (
              select item_id, ts, unit_price as unit from purchases
              union all
              select item_id, ts, value / quantity from journal_invoices
              where kind = 'buyer' and item_id is not null and ts >= $2
            ) where ts > $1 group by 1
            """,
            [snap[0] if snap else None, since],
        ).fetchall()) if snap else {}
        own = scoring.Own.load(con, snap[0], snap[1]) if snap else None
        out = []
        for it in pos["items"]:
            if not it["open"]:
                continue
            item_id, avg = it["item_id"], it["avg_cost_c"]
            paid = after_snap.get(item_id)
            plan = scoring.sell_plan(
                con, item_id, it["open"], avg / scoring.CPG,
                max_price_paid_gold=paid / scoring.CPG if paid else None, own=own,
            ) if snap else {}
            out.append({
                "item_id": item_id,
                "name": it["name"],
                "quantity": it["open"],
                "bought": it["bought"],
                "sold": it["sold"],
                "avg_cost_g": gold(avg),
                "first_bought_utc": it["first_buy"].isoformat() if it["first_buy"] else None,
                "last_bought_utc": it["last_buy"].isoformat() if it["last_buy"] else None,
                "recent_postings": trades.recent_postings(con, item_id, it["first_buy"]),
                "sell_plan": plan,
            })
        return {"holdings": out} | trades.summary(con)


@mcp.tool()
def watch_item(item: str, verdict: str, reason: str, source: str = "claude",
               quantity: int | None = None, target_price_gold: float | None = None,
               horizon_days: float = 7.0) -> dict:
    """Put a buy / skip call on the watchlist, to be checked against what the market does.

    verdict: "buy" or "skip". reason: why, in one sentence (e.g. "seller reposts 100k walls
    at 8.95 g"). source: "claude" for your own call, "user" for the user's. The plan is
    taken from the current order book: buy `quantity` (default: the model's cap) and sell
    at `target_price_gold`, or on the model's ladder at fair value. After `horizon_days`
    the plan is replayed on the real market: a skip was right if the plan would have lost
    money. buy_list picks are logged automatically (source "model").
    """
    with db.connect() as con:
        item_id, err = _resolve(con, item)
        return err or recs.watch(con, item_id, verdict, source, reason, quantity, target_price_gold, horizon_days)


@mcp.tool()
def review(days: float = 30, item: str | None = None, open_only: bool = False) -> dict:
    """The recommendation journal: every buy_list pick and watch_item call of the last
    `days`, with the prediction next to what the market did since (the plan replayed hour
    by hour: simulated profit, fill times, floor path), whether the user bought, and for
    closed entries whether the call was right. `summary` aggregates closed entries by
    source/verdict, confidence, flag and decision, plus calibration (profit error, real vs
    predicted fill hours): use it to find what the model gets wrong.
    """
    with db.connect(read_only=True) as con:
        item_id = None
        if item:
            item_id, err = _resolve(con, item)
            if err:
                return err
        return recs.review(con, days, item_id, open_only)


@mcp.tool()
def forget_recommendation(rec_id: int) -> dict:
    """Delete a journal entry logged by mistake (e.g. a what-if buy_list call)."""
    with db.connect() as con:
        return recs.forget(con, rec_id)


_READ_ONLY = re.compile(r"^\s*(with|select|describe|show|summarize|from)\b", re.I)


@mcp.tool()
def query_sql(sql: str, limit: int = 200) -> dict:
    """Read-only DuckDB SQL over the collected data. Tables: snapshots, commodity_hourly
    (item_id, snapshot_ts, min_price, total_qty, listings, price_p10; prices in copper),
    commodity_sold_est, items, tsm_commodities, tsm_region, tsm_region_hist, um_daily
    (item_id, day, price, quantity), purchases, sales (hand-logged), journal_invoices
    (Journalator AH buys/sales: kind buyer|seller, value total, consignment = AH cut),
    journal_postings, journal_failures, item_quality (item_id, rank, ranks),
    recommendations (journal: plan JSON in copper), rec_outcomes (outcome JSON),
    item_expansion (item_id, expansion_id:
    0 Classic ... 9 Dragonflight, 10 The War Within, 11 Midnight, 12 The Last Titan; <0 unset). 1 gold = 10000 copper."""
    if not _READ_ONLY.match(sql):
        return {"error": "only read-only queries (SELECT/WITH/DESCRIBE/SHOW/SUMMARIZE)"}
    with db.connect(read_only=True) as con:
        cur = con.execute(sql)
        cols = [d[0] for d in cur.description]
        rows = cur.fetchmany(limit)
        return {"columns": cols, "rows": [[str(v) if isinstance(v, (dt.date, dt.datetime)) else v for v in r] for r in rows]}


def main() -> None:
    mcp.run("stdio")
