"""Buy-list scoring for region-wide commodities.

For each commodity:
  fair value F   = median of the available signals (TSM avg sale price, TSM market
                   value, TSM 60-day historical, 30-day median daily price, our own
                   7-day median), capped at 1.05 x max(7-day, 3-day median) so a
                   falling market is not valued at its old level.
  sell price S   = min(F, just under the first "wall": the price where cheaper
                   competing supply left after our purchase exceeds half of the
                   demand over the holding window).
  buy            = cheapest listings up to (1 - AH cut) * S / (1 + min_margin),
                   capped at market_share * sold_per_day * hold_days units.
Candidates are ranked by expected profit (at the per-item budget cap) times a
confidence factor (volatility, trend, data coverage) and filled greedily.
"""
from __future__ import annotations

import datetime as dt
import math
import statistics
from dataclasses import dataclass, field

from . import config

FEE = config.AH_CUT
CPG = config.COPPER_PER_GOLD

# Blizzard item classes that make sense for consumable / crafting flipping.
DEFAULT_CLASSES = {
    0: "Consumable",
    3: "Gem",
    5: "Reagent",
    7: "Tradeskill",
    8: "Item Enhancement",
}


def gold(copper: float | int | None) -> float | None:
    return None if copper is None else round(copper / CPG, 2)


@dataclass
class Signals:
    item_id: int
    name: str | None
    class_id: int | None
    class_name: str | None
    subclass_name: str | None
    avg_sale_price: int | None
    sold_per_day: float | None
    sale_rate: float | None
    market_value: int | None
    historical: int | None
    m30: float | None
    m7: float | None
    m3: float | None
    m4_14: float | None
    vol30: float | None
    n30: int
    own_m7: float | None
    own_n: int
    fair_inputs: dict = field(default_factory=dict)

    def fair_value(self) -> float | None:
        inputs = {
            "tsm_avg_sale_price": self.avg_sale_price,
            "tsm_market_value": self.market_value,
            "tsm_historical_60d": self.historical,
            "median_30d": self.m30 if self.n30 >= 7 else None,
            "own_median_7d": self.own_m7 if self.own_n >= 24 else None,
        }
        self.fair_inputs = {k: gold(v) for k, v in inputs.items() if v}
        vals = [v for v in inputs.values() if v]
        if not vals:
            return None
        f = statistics.median(vals)
        recent = max(x for x in (self.m7, self.m3, 0) if x is not None)
        if recent:
            # the next days' exit price is anchored to the recent market, not the long-term one
            f = min(f, 1.05 * recent)
            self.fair_inputs["cap_1.05x_recent_median"] = gold(1.05 * recent)
        return f


SIGNALS_SQL = """
with latest as (
  select item_id from commodity_hourly
  where snapshot_ts = (select max(snapshot_ts) from snapshots)
),
own_daily as (
  select item_id, (snapshot_ts at time zone 'UTC')::date as day, median(min_price) price
  from commodity_hourly
  where snapshot_ts >= now() - interval 35 day
  group by all
),
daily as (
  select item_id, day, price from own_daily
  union all
  select u.item_id, u.day, u.price from um_daily u
  anti join own_daily o on o.item_id = u.item_id and o.day = u.day
  where u.day >= current_date - 35 and u.price > 0
),
stats as (
  select item_id,
    median(price) filter (where day >= current_date - 30) m30,
    median(price) filter (where day >= current_date - 7) m7,
    median(price) filter (where day >= current_date - 3) m3,
    median(price) filter (where day between current_date - 14 and current_date - 4) m4_14,
    stddev_samp(ln(price)) filter (where day >= current_date - 30) vol30,
    count(*) filter (where day >= current_date - 30) n30
  from daily group by item_id
),
own_recent as (
  select item_id, median(min_price) own_m7, count(*) own_n
  from commodity_hourly where snapshot_ts >= now() - interval 7 day
  group by item_id
)
select l.item_id, coalesce(i.name, tc.name, tr.name) name, i.class_id, i.class_name, i.subclass_name,
       tr.avg_sale_price, tr.sold_per_day, tr.sale_rate, tc.market_value, tc.historical,
       s.m30, s.m7, s.m3, s.m4_14, s.vol30, coalesce(s.n30, 0), o.own_m7, coalesce(o.own_n, 0)
from latest l
left join items i using (item_id)
left join tsm_commodities tc using (item_id)
left join tsm_region tr using (item_id)
left join stats s using (item_id)
left join own_recent o using (item_id)
"""


def load_signals(con, item_ids: list[int] | None = None) -> dict[int, Signals]:
    sql = SIGNALS_SQL
    params: list = []
    if item_ids:
        sql += " where l.item_id in (select unnest(?::integer[]))"
        params.append(item_ids)
    return {r[0]: Signals(*r) for r in con.execute(sql, params).fetchall()}


def latest_snapshot(con) -> tuple[dt.datetime, str] | None:
    return con.execute(
        "select snapshot_ts, raw_file from snapshots where raw_file <> '' order by snapshot_ts desc limit 1"
    ).fetchone()


def load_books(con, raw_file: str, item_ids: list[int] | None = None) -> dict[int, list[tuple[int, int]]]:
    """item_id -> [(unit_price, quantity)] ascending, aggregated by price."""
    sql = f"select item_id, unit_price, sum(quantity) from read_parquet('{raw_file}')"
    params: list = []
    if item_ids:
        sql += " where item_id in (select unnest(?::integer[]))"
        params.append(item_ids)
    sql += " group by all order by item_id, unit_price"
    books: dict[int, list[tuple[int, int]]] = {}
    for item_id, price, qty in con.execute(sql, params).fetchall():
        books.setdefault(item_id, []).append((price, int(qty)))
    return books


def buy_cost(book: list[tuple[int, int]], quantity: float, max_price: float = math.inf) -> tuple[int, int, int]:
    """Buy up to `quantity` cheapest units priced <= max_price -> (units, cost, highest price paid)."""
    units = cost = top = 0
    for price, qty in book:
        if price > max_price or units >= quantity:
            break
        take = int(min(qty, quantity - units))
        units += take
        cost += take * price
        top = price
    return units, cost, top


def units_for_spend(book, spend: float, max_price: float) -> tuple[int, int, int]:
    units = cost = top = 0
    for price, qty in book:
        if price > max_price:
            break
        take = int(min(qty, (spend - cost) // price))
        if take <= 0:
            break
        units += take
        cost += take * price
        top = price
    return units, cost, top


@dataclass
class Plan:
    sig: Signals
    fair: float
    sell_price: int
    max_buy: int
    units: int
    cost: int
    top_price: int
    ahead_qty: int
    wall_price: int | None

    @property
    def profit(self) -> float:
        return self.units * (1 - FEE) * self.sell_price - self.cost

    @property
    def roi(self) -> float:
        return self.profit / self.cost if self.cost else 0.0


def plan_item(sig: Signals, book: list[tuple[int, int]], min_margin: float, hold_days: float,
              market_share: float) -> Plan | None:
    fair = sig.fair_value()
    spd = sig.sold_per_day or 0
    if not fair or spd <= 0 or not book:
        return None
    q_market = spd * hold_days * market_share
    demand_window = spd * hold_days * 0.5
    sell = fair
    plan = None
    for _ in range(4):
        max_buy = math.floor((1 - FEE) * sell / (1 + min_margin))
        units, cost, top = buy_cost(book, q_market, max_buy)
        if units == 0:
            return None
        # competing supply left after we take the cheapest `units`
        skip, ahead, wall = units, 0, None
        for price, qty in book:
            left = qty
            if skip:
                used = min(skip, qty)
                skip -= used
                left -= used
            if left <= 0:
                continue
            if price >= sell:
                break
            if ahead + left > demand_window:
                wall = price
                break
            ahead += left
        new_sell = min(sell, wall - 1) if wall else sell
        plan = Plan(sig, fair, int(new_sell), max_buy, units, cost, top, ahead, wall)
        if new_sell >= sell:
            break
        sell = new_sell
    if plan and plan.roi >= min_margin:
        return plan
    return None


def confidence(sig: Signals) -> tuple[float, list[str]]:
    c, flags = 1.0, []
    if sig.vol30 is not None and sig.n30 >= 7:
        c *= 1 / (1 + 2 * sig.vol30)
        if sig.vol30 > 0.35:
            flags.append("volatile price (30d)")
    else:
        c *= 0.6
        flags.append("little price history")
    if sig.m3 and sig.m4_14 and sig.m3 < 0.9 * sig.m4_14:
        c *= 0.7
        flags.append("price falling over the last days")
    if sig.sale_rate is not None and sig.sale_rate < 0.1:
        c *= 0.8
        flags.append("low sale rate")
    if len(sig.fair_inputs) < 2:
        c *= 0.7
        flags.append("fair value from a single source")
    if sig.class_id is None:
        flags.append("category unknown (metadata pending)")
    return c, flags


def buy_list(con, budget_gold: float, min_margin: float = 0.05, hold_days: float = 3.0,
             max_items: int = 6, max_share_per_item: float = 0.4, market_share: float = 0.1,
             categories: list[str] | None = None, exclude_item_ids: list[int] | None = None,
             min_profit_gold: float | None = None) -> dict:
    snap = latest_snapshot(con)
    if not snap:
        return {"error": "no auction snapshot collected yet"}
    snap_ts, raw_file = snap
    budget = budget_gold * CPG
    cap = budget * max_share_per_item
    min_profit = (min_profit_gold if min_profit_gold is not None else max(100, 0.005 * budget_gold)) * CPG
    exclude = set(exclude_item_ids or [])
    want = {c.lower() for c in categories} if categories else None

    signals = load_signals(con)
    books = load_books(con, raw_file)

    cands = []
    for item_id, sig in signals.items():
        if item_id in exclude:
            continue
        if want is None:
            if sig.class_id is not None and sig.class_id not in DEFAULT_CLASSES:
                continue
        else:
            names = {(sig.class_name or "").lower(), (sig.subclass_name or "").lower()}
            if not names & want:
                continue
        plan = plan_item(sig, books.get(item_id, []), min_margin, hold_days, market_share)
        if not plan:
            continue
        conf, flags = confidence(sig)
        capped_profit = plan.roi * min(plan.cost, cap)
        cands.append((capped_profit * conf, plan, conf, flags))
    cands.sort(key=lambda c: c[0], reverse=True)

    picks, remaining = [], budget
    for _, plan, conf, flags in cands:
        if len(picks) >= max_items or remaining < min_profit:
            break
        spend = min(plan.cost, cap, remaining)
        book = books[plan.sig.item_id]
        units, cost, top = (plan.units, plan.cost, plan.top_price) if spend >= plan.cost else \
            units_for_spend(book, spend, plan.max_buy)
        if units == 0:
            continue
        profit = units * (1 - FEE) * plan.sell_price - cost
        if profit < min_profit:
            continue
        remaining -= cost
        spd = plan.sig.sold_per_day or 0
        picks.append({
            "item_id": plan.sig.item_id,
            "name": plan.sig.name,
            "category": " / ".join(x for x in (plan.sig.class_name, plan.sig.subclass_name) if x),
            "quantity": units,
            "buy_up_to_each_g": gold(top),
            "avg_buy_each_g": gold(cost / units),
            "total_cost_g": gold(cost),
            "sell_at_each_g": gold(plan.sell_price),
            "expected_profit_g": gold(profit),
            "roi_pct": round(100 * profit / cost, 1),
            "est_days_to_sell": round((plan.ahead_qty + units) / spd, 1) if spd else None,
            "competing_supply_below_sell_price": plan.ahead_qty,
            "region_sold_per_day": round(spd),
            "fair_value_g": gold(plan.fair),
            "fair_value_inputs_g": plan.sig.fair_inputs,
            "confidence": round(conf, 2),
            "flags": flags,
        })

    spent = budget - remaining
    age_min = (dt.datetime.now(dt.timezone.utc) - snap_ts).total_seconds() / 60
    return {
        "snapshot_utc": snap_ts.isoformat(),
        "snapshot_age_minutes": round(age_min),
        "budget_g": budget_gold,
        "total_cost_g": gold(spent),
        "unspent_g": gold(remaining),
        "total_expected_profit_g": gold(sum(p["expected_profit_g"] * CPG for p in picks)),
        "picks": picks,
        "candidates_considered": len(cands),
        "assumptions": {
            "min_net_margin_after_ah_cut": min_margin,
            "hold_days": hold_days,
            "max_share_of_budget_per_item": max_share_per_item,
            "max_units_vs_region_daily_sales": f"{market_share:.0%} of sold/day x hold_days",
            "ah_cut": FEE,
            "notes": [
                "Prices are region-wide (EU commodities). Order book is from the snapshot time; "
                "listings may already be gone.",
                "est_days_to_sell assumes your listing is the cheapest after the competing supply "
                "below it sells; new undercuts make it longer.",
                "Deposit is ignored (refunded on sale for commodities).",
            ],
        },
    }


def resolve_item(con, item: str | int) -> list[tuple[int, str]]:
    if isinstance(item, int) or str(item).isdigit():
        iid = int(item)
        row = con.execute(
            """select ?::integer, coalesce((select name from items where item_id = $1),
                      (select name from tsm_commodities where item_id = $1))""",
            [iid],
        ).fetchone()
        return [row]
    q = str(item).strip()
    rows = con.execute(
        """
        with names as (
          select item_id, name from items where name is not null
          union select item_id, name from tsm_commodities
        )
        select n.item_id, n.name from names n
        left join tsm_region r using (item_id)
        where n.name ilike ?
        order by (lower(n.name) = lower(?)) desc, coalesce(r.sold_per_day, 0) desc
        limit 10
        """,
        [f"%{q}%", q],
    ).fetchall()
    exact = [r for r in rows if r[1] and r[1].lower() == q.lower()]
    return exact[:1] if len(exact) == 1 else rows


def order_book_cost(con, item_id: int, quantity: int) -> dict:
    snap = latest_snapshot(con)
    if not snap:
        return {"error": "no auction snapshot collected yet"}
    book = load_books(con, snap[1], [item_id]).get(item_id, [])
    units, cost, top = buy_cost(book, quantity)
    return {
        "item_id": item_id,
        "snapshot_utc": snap[0].isoformat(),
        "requested": quantity,
        "available": sum(q for _, q in book),
        "units": units,
        "total_cost_g": gold(cost),
        "avg_price_g": gold(cost / units) if units else None,
        "highest_price_paid_g": gold(top),
    }


def item_report(con, item_id: int) -> dict:
    snap = latest_snapshot(con)
    sig = load_signals(con, [item_id]).get(item_id)
    book = load_books(con, snap[1], [item_id]).get(item_id, []) if snap else []
    fair = sig.fair_value() if sig else None
    daily = con.execute(
        """
        select day, price, quantity from um_daily where item_id = ? and day >= current_date - 30
        order by day
        """,
        [item_id],
    ).fetchall()
    hourly = con.execute(
        """
        select snapshot_ts, min_price, total_qty from commodity_hourly
        where item_id = ? and snapshot_ts >= now() - interval 48 hour order by snapshot_ts
        """,
        [item_id],
    ).fetchall()
    sold = con.execute(
        """
        select sum(sold_qty), count(*) from commodity_sold_est
        where item_id = ? and snapshot_ts >= now() - interval 24 hour
        """,
        [item_id],
    ).fetchone()
    cum = 0
    levels = []
    for price, qty in book[:15]:
        cum += qty
        levels.append({"price_g": gold(price), "qty": qty, "cumulative_qty": cum})
    return {
        "item_id": item_id,
        "name": sig.name if sig else None,
        "category": " / ".join(x for x in ((sig.class_name, sig.subclass_name) if sig else ()) if x),
        "snapshot_utc": snap[0].isoformat() if snap else None,
        "listed_total_qty": sum(q for _, q in book),
        "order_book_lowest_levels": levels,
        "fair_value_g": gold(fair),
        "fair_value_inputs_g": sig.fair_inputs if sig else {},
        "tsm": {
            "avg_sale_price_g": gold(sig.avg_sale_price) if sig else None,
            "sold_per_day": sig.sold_per_day if sig else None,
            "sale_rate": sig.sale_rate if sig else None,
            "market_value_g": gold(sig.market_value) if sig else None,
            "historical_60d_g": gold(sig.historical) if sig else None,
        },
        "median_price_g": {"30d": gold(sig.m30), "7d": gold(sig.m7), "3d": gold(sig.m3)} if sig else {},
        "volatility_30d_log_sd": round(sig.vol30, 3) if sig and sig.vol30 is not None else None,
        "daily_last_30d": [{"day": str(d), "price_g": gold(p), "qty": q} for d, p, q in daily],
        "hourly_last_48h": [{"ts": t.isoformat(), "min_price_g": gold(p), "qty": q} for t, p, q in hourly],
        "est_sold_last_24h_upper_bound": {"qty": sold[0], "snapshot_pairs": sold[1]} if sold else None,
    }
