"""MCP tools for Claude (stdio). Started per session via `ssh wow-ah podman exec -i wow-ah wow-ah mcp`."""
from __future__ import annotations

import datetime as dt
import re

from mcp.server import MCPServer

from . import db, scoring
from .scoring import gold

mcp = MCPServer(
    "wow-ah",
    instructions=(
        "World of Warcraft EU auction house advisor for region-wide commodities "
        "(consumables, crafting reagents). Prices are returned in gold (g). "
        "Use buy_list for 'what should I buy with N gold'; item_report / order_book_cost "
        "for a single item; status to check data freshness."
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
) -> dict:
    """Rank commodities to buy now for flipping, within a gold budget.

    For each pick: how many to buy and the max price to pay, plus a sell ladder (tranches
    with list price, units ahead in the queue and expected hours to sell), break-even
    price and a quick-exit price. The buy depth is chosen by comparing buying only the
    cheapest levels with buying deeper to remove cheap competition.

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
    """
    with db.connect(read_only=True) as con:
        return scoring.buy_list(
            con, budget_gold, min_margin, hold_days, max_items, max_share_per_item,
            market_share, categories, exclude_item_ids, min_profit_gold, expansions,
            quality,
        )


@mcp.tool()
def sell_plan(item: str, quantity: int, avg_cost_gold: float, hold_days: float = 3.0,
              max_price_paid_gold: float | None = None) -> dict:
    """Sell ladder for units you hold (or are about to buy): tranches with list price,
    units ahead in the queue and expected hours to sell, plus break-even and quick-exit.

    max_price_paid_gold: if you bought after the latest snapshot (`snapshot_utc`), the
    highest unit price you paid; snapshot listings at or below it are treated as gone.
    Leave empty if the snapshot already reflects your purchase. Assumes your units are
    not listed yet.
    """
    with db.connect(read_only=True) as con:
        item_id, err = _resolve(con, item)
        return err or scoring.sell_plan(con, item_id, quantity, avg_cost_gold, hold_days, max_price_paid_gold)


@mcp.tool()
def item_report(item: str) -> dict:
    """Everything known about one commodity (name or item ID): live order book, fair
    value and its inputs, TSM demand stats, 30-day daily and 48-hour hourly prices."""
    with db.connect(read_only=True) as con:
        item_id, err = _resolve(con, item)
        return err or scoring.item_report(con, item_id)


@mcp.tool()
def order_book_cost(item: str, quantity: int) -> dict:
    """Cost of buying `quantity` units of a commodity right now from the latest snapshot."""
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
    """Record a purchase you made (for holdings / profit tracking)."""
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
def holdings() -> dict:
    """Logged purchases per item with a current sell ladder for each."""
    with db.connect(read_only=True) as con:
        snap = scoring.latest_snapshot(con)
        rows = con.execute(
            """
            select item_id, sum(quantity), sum(quantity * unit_price) / sum(quantity),
                   min(ts), max(ts), max(unit_price) filter (where ts > ?)
            from purchases group by 1 order by 1
            """,
            [snap[0] if snap else None],
        ).fetchall()
        out = []
        for item_id, qty, avg, first, last, max_paid_after_snap in rows:
            # purchases after the snapshot: the snapshot still lists what was bought
            plan = scoring.sell_plan(
                con, item_id, int(qty), avg / scoring.CPG,
                max_price_paid_gold=max_paid_after_snap / scoring.CPG if max_paid_after_snap else None,
            ) if snap else {}
            out.append({
                "item_id": item_id,
                "quantity": int(qty),
                "avg_cost_g": gold(avg),
                "first_bought_utc": first.isoformat(),
                "last_bought_utc": last.isoformat(),
                "sell_plan": plan,
            })
        return {"holdings": out}


_READ_ONLY = re.compile(r"^\s*(with|select|describe|show|summarize|from)\b", re.I)


@mcp.tool()
def query_sql(sql: str, limit: int = 200) -> dict:
    """Read-only DuckDB SQL over the collected data. Tables: snapshots, commodity_hourly
    (item_id, snapshot_ts, min_price, total_qty, listings, price_p10; prices in copper),
    commodity_sold_est, items, tsm_commodities, tsm_region, tsm_region_hist, um_daily
    (item_id, day, price, quantity), purchases, item_quality (item_id, rank, ranks),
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
