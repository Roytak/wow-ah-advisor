"""Buy-list scoring for region-wide commodities.

  fair value F = median of the available signals (TSM avg sale price, TSM market value,
                 TSM 60-day historical, 30-day median daily price, our own 7-day median),
                 capped at 1.25 x TSM avg sale price (what really sells) and at
                 1.05 x max(7-day, 3-day median) so a falling market is not valued at
                 its old level.
  buy + sell   = market.best_buy: for each depth of buying (cheapest level only, ...,
                 up to (1 - AH cut) * F / (1 + min_margin)), build the sell ladder of the
                 queue model in market.py and keep the most profitable depth.
Candidates are ranked by expected profit (at the per-item budget cap) times a
confidence factor (volatility, trend, data coverage) and filled greedily.
"""
from __future__ import annotations

import datetime as dt
import math
import statistics
from dataclasses import dataclass, field
from pathlib import Path

from . import config, trades
from . import gamedata as exps
from .market import TICK, Ladder, Market, best_buy, build_ladder, merge_levels, remove_cheapest, subtract_levels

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
    expansion_id: int | None = None
    craft_rank: int | None = None
    craft_ranks: int | None = None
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
        if self.avg_sale_price:
            # what actually sells (TSM accounting) beats what is listed
            f = min(f, 1.25 * self.avg_sale_price)
            self.fair_inputs["cap_1.25x_avg_sale_price"] = gold(1.25 * self.avg_sale_price)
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
select l.item_id, coalesce(i.name, tc.name, tr.name) || coalesce(' R' || q.rank, '') name, i.class_id, i.class_name, i.subclass_name,
       tr.avg_sale_price, tr.sold_per_day, tr.sale_rate, tc.market_value, tc.historical,
       s.m30, s.m7, s.m3, s.m4_14, s.vol30, coalesce(s.n30, 0), o.own_m7, coalesce(o.own_n, 0),
       e.expansion_id, q.rank, q.ranks
from latest l
left join items i using (item_id)
left join item_expansion e using (item_id)
left join item_quality q using (item_id)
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


# --------------------------------------------------------------------------- market inputs

INFLOW_PAIRS = 48  # hourly snapshot pairs of competitor activity to average over


def load_inflow(con, item_ids: list[int], max_pairs: int = INFLOW_PAIRS, exclude_ids: list[int] | None = None,
                ) -> list[tuple[float, dict[int, list[tuple[int, int, int, int]]]]]:
    """Competitor activity per item for each recent snapshot pair:
    [(hours, {item_id: [(price, new qty, new qty still listed now, cancelled qty)]})].

    New = auction IDs absent from the previous snapshot. Cancelled = auctions that vanished
    although a cheaper one stayed listed through the pair: the AH sells cheapest first, so
    they were cancelled or expired, not bought (cf. blizzard.SOLD_SQL). Blizzard re-keys
    the remainder of a partly bought auction under new IDs at the same price, so per price
    level the new units are netted against the vanished ones. exclude_ids: our own
    auctions, which are not competitors' activity."""
    snaps = con.execute(
        "select snapshot_ts, raw_file from snapshots where raw_file <> '' order by snapshot_ts desc limit ?",
        [max_pairs + 1],
    ).fetchall()[::-1]
    if not snaps:
        return []
    latest = snaps[-1][1]
    pairs = []
    for (t0, f0), (t1, f1) in zip(snaps, snaps[1:]):
        gap = (t1 - t0).total_seconds() / 3600
        if gap > 2.5 or not (Path(f0).exists() and Path(f1).exists()):
            continue
        rows = con.execute(
            f"""
            with p as (select id, item_id, unit_price, quantity from read_parquet('{f0}')
                       where item_id in (select unnest($1::integer[]))),
                 c as (select id, item_id, unit_price, quantity from read_parquet('{f1}')
                       where item_id in (select unnest($1::integer[]))),
                 mine as (select unnest($2::bigint[]) id),
                 kept as (select p.item_id, min(p.unit_price) s from p semi join c using (id) group by 1),
                 new as (
                   select c.item_id, c.unit_price, sum(c.quantity) q, sum(coalesce(l.quantity, 0)) still
                   from c anti join p using (id) anti join mine using (id)
                   left join (select id, quantity from read_parquet('{latest}')) l using (id)
                   group by all),
                 gone as (
                   select p.item_id, p.unit_price, sum(p.quantity) q,
                          sum(p.quantity) filter (where p.unit_price > kept.s) cancelled
                   from p anti join c using (id) anti join mine using (id) left join kept using (item_id)
                   group by all)
            select coalesce(n.item_id, g.item_id), coalesce(n.unit_price, g.unit_price),
                   coalesce(n.q, 0), coalesce(n.still, 0), coalesce(g.q, 0), coalesce(g.cancelled, 0)
            from new n full join gone g using (item_id, unit_price)
            """,
            [item_ids, exclude_ids or []],
        ).fetchall()
        per_item: dict[int, list[tuple[int, int, int, int]]] = {}
        for item_id, price, new, still, gone, cancelled in rows:
            cont = min(new, gone)  # re-keyed remainders: neither new supply nor withdrawn
            new, cancelled = new - cont, cancelled - min(cancelled, cont)
            if new or cancelled:
                per_item.setdefault(item_id, []).append((price, int(new), int(min(still, new)), int(cancelled)))
        pairs.append((gap, per_item))
    return pairs


def load_own_demand(con, item_ids: list[int]) -> tuple[dict[int, int], int]:
    """Our (upper-bound) sold estimate per item over the last 24 h, and the number of snapshot pairs."""
    pairs = con.execute(
        "select count(distinct snapshot_ts) from commodity_sold_est where snapshot_ts >= now() - interval 24 hour"
    ).fetchone()[0]
    rows = con.execute(
        """
        select item_id, sum(sold_qty) from commodity_sold_est
        where snapshot_ts >= now() - interval 24 hour and item_id in (select unnest(?::integer[]))
        group by 1
        """,
        [item_ids],
    ).fetchall()
    return {r[0]: int(r[1]) for r in rows}, pairs


def make_market(sig: Signals, book, inflow: list, own: dict[int, int], own_pairs: int,
                ignore_inflow_upto: int = 0) -> tuple[Market, list[str]]:
    flags = []
    tsm_rate = (sig.sold_per_day or 0) / 24
    demand = tsm_rate
    if own_pairs >= 6 and tsm_rate > 0:
        own_rate = own.get(sig.item_id, 0) / own_pairs
        if own_rate < 0.7 * tsm_rate:
            flags.append("recent sales slower than TSM's daily average")
        demand = max(min(tsm_rate, own_rate), 0.5 * tsm_rate)
    if sum(h for h, _ in inflow) < 12:
        flags.append("competitor posting rate partly assumed (under 12 h of snapshot pairs)")
    market = Market(
        book=book,
        demand_per_hour=demand,
        inflow_pairs=[(hours, per_item.get(sig.item_id, [])) for hours, per_item in inflow],
        ignore_inflow_upto=ignore_inflow_upto,
    )
    return market, flags


@dataclass
class Own:
    """Our own auctions at a snapshot: matched from Journalator postings, plus the ones the
    game client listed (Syndicator) that the snapshot left out."""
    ids: list[int]                                  # all matched auction IDs of the last ~48 h
    listed: dict[int, list[tuple[int, int]]]        # item_id -> [(unit_price, qty)] still listed
    visible: dict[int, list[tuple[int, int]]] | None = None  # the part in the snapshot's book

    def __post_init__(self):
        if self.visible is None:
            self.visible = self.listed

    @classmethod
    def load(cls, con, snap_ts, raw_file: str) -> "Own":
        # auctions the API dropped are still listed, not re-keyed: don't follow them to new IDs
        still = set(trades.alive_later(con, snap_ts)) | trades.recent_partial_ids(con, snap_ts)
        mine = trades.own_auctions(con, snap_ts, still_listed=still)
        hidden = trades.own_hidden(con, snap_ts, raw_file, mine)
        by_price: dict[int, dict[int, int]] = {}
        for item_id, price, qty in hidden.values():
            by_price.setdefault(item_id, {})
            by_price[item_id][price] = by_price[item_id].get(price, 0) + qty
        visible = trades.own_listings(con, raw_file, mine, trades.own_ledger(con, snap_ts), by_price)
        listed = {i: merge_levels(visible.get(i, []), sorted(by_price.get(i, {}).items()))
                  for i in {*visible, *by_price}}
        return cls([*mine, *hidden], listed, visible)

    def qty(self, item_id: int) -> int:
        return sum(q for _, q in self.listed.get(item_id, []))

    def describe(self, item_id: int) -> list[dict]:
        return [{"quantity": q, "unit_price_g": gold(p)} for p, q in self.listed.get(item_id, [])]


def ladder_dict(ladder: Ladder, avg_cost: float, units: int) -> dict:
    return {
        "sell_ladder": [
            {
                "quantity": t.qty,
                "list_at_each_g": gold(t.price),
                "units_ahead_of_it": t.ahead,
                "est_hours_until_sold": round(t.hours, 1),
                "net_after_cut_g": gold(t.net),
            }
            for t in ladder.tranches
        ],
        "break_even_each_g": gold(avg_cost / (1 - FEE)),
        "quick_exit": {
            "list_at_each_g": gold(ladder.quick_exit_price),
            "note": "just under the cheapest remaining listing; sells first",
            "profit_if_all_sold_there_g": gold(units * ((1 - FEE) * ladder.quick_exit_price - avg_cost)),
        },
        "est_hours_to_sell_all": round(ladder.hours, 1),
    }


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


def _wanted(sig: Signals, want: set[str] | None) -> bool:
    if want is None:
        return sig.class_id is None or sig.class_id in DEFAULT_CLASSES
    return bool({(sig.class_name or "").lower(), (sig.subclass_name or "").lower()} & want)


def buy_list(con, budget_gold: float, min_margin: float = 0.05, hold_days: float = 3.0,
             max_items: int = 6, max_share_per_item: float = 0.4, market_share: float = 0.15,
             categories: list[str] | None = None, exclude_item_ids: list[int] | None = None,
             min_profit_gold: float | None = None, expansions: list[str | int] | None = None,
             quality: list[str | int] | None = None) -> dict:
    snap = latest_snapshot(con)
    if not snap:
        return {"error": "no auction snapshot collected yet"}
    exp_ids = None
    if expansions:
        try:
            exp_ids = exps.parse(expansions, exps.current_expansion(con))
        except ValueError as e:
            return {"error": str(e)}
        if not con.execute("select count(*) from item_expansion").fetchone()[0]:
            return {"error": "expansion data not collected yet (job 'gamedata')"}
    snap_ts, raw_file = snap
    budget = budget_gold * CPG
    cap = budget * max_share_per_item
    min_profit = (min_profit_gold if min_profit_gold is not None else max(100, 0.005 * budget_gold)) * CPG
    exclude = set(exclude_item_ids or [])
    want = {c.lower() for c in categories} if categories else None

    signals = load_signals(con)
    own = Own.load(con, snap_ts, raw_file)
    # our own listings cannot be bought: take them out of the book
    books = {i: b for i, b in ((i, subtract_levels(b, own.visible.get(i)))
                               for i, b in load_books(con, raw_file).items()) if b}
    pre = []
    for item_id, sig in signals.items():
        if item_id in exclude or not _wanted(sig, want):
            continue
        if exp_ids is not None and sig.expansion_id not in exp_ids:
            continue
        if quality and not exps.quality_matches(sig.craft_rank, sig.craft_ranks, quality):
            continue
        fair, book = sig.fair_value(), books.get(item_id)
        if not fair or not book or not sig.sold_per_day:
            continue
        if book[0][0] > (1 - FEE) * fair / (1 + min_margin):
            continue  # nothing listed cheaply enough
        pre.append(item_id)
    inflow = load_inflow(con, pre, exclude_ids=own.ids)
    sold, sold_pairs = load_own_demand(con, pre)

    cands = []
    for item_id in pre:
        sig = signals[item_id]
        fair = sig.fair_value()
        market, mflags = make_market(sig, books[item_id], inflow, sold, sold_pairs)
        max_units = sig.sold_per_day * hold_days * market_share
        plan = best_buy(market, fair, min_margin, hold_days, max_units, cap, own=own.listed.get(item_id))
        if not plan:
            continue
        conf, flags = confidence(sig)
        if plan.roi > 0.6:
            conf *= 0.5
            flags = flags + ["unusually high ROI: thin or manipulated market? check manually"]
        cands.append((plan.profit * conf, sig, fair, market, plan, conf, flags + mflags, max_units))
    cands.sort(key=lambda c: c[0], reverse=True)

    picks, remaining = [], budget
    for _, sig, fair, market, plan, conf, flags, max_units in cands:
        if len(picks) >= max_items or remaining < min_profit:
            break
        if plan.cost > remaining:
            plan = best_buy(market, fair, min_margin, hold_days, max_units, remaining,
                            own=own.listed.get(sig.item_id))
            if not plan:
                continue
        if plan.profit < min_profit:
            continue
        remaining -= plan.cost
        flags = list(flags)
        if plan.ladder.slow_units:
            flags.append(f"{plan.ladder.slow_units} units may take longer than {hold_days:g} days")
        if own.qty(sig.item_id):
            flags.append(f"you already list {own.qty(sig.item_id)} units: not buyable, and they sell "
                         "before any pricier tranche (see own_listings)")
        picks.append({
            "item_id": sig.item_id,
            "name": sig.name,
            "category": " / ".join(x for x in (sig.class_name, sig.subclass_name) if x),
            "expansion": exps.name(sig.expansion_id),
            "quality": exps.quality_label(sig.craft_rank, sig.craft_ranks),
            "buy": {
                "quantity": plan.units,
                "buy_up_to_each_g": gold(plan.top_price),
                "avg_cost_each_g": gold(plan.avg_cost),
                "total_cost_g": gold(plan.cost),
            },
            **ladder_dict(plan.ladder, plan.avg_cost, plan.units),
            "expected_profit_g": gold(plan.profit),
            "roi_pct": round(100 * plan.roi, 1),
            "demand_units_per_hour": round(market.demand_per_hour),
            "fair_value_g": gold(fair),
            "fair_value_inputs_g": sig.fair_inputs,
            "confidence": round(conf, 2),
            "flags": flags,
            **({"own_listings": own.describe(sig.item_id)} if own.qty(sig.item_id) else {}),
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
        "own_listings_excluded": {"items": len(own.listed),
                                  "units": sum(own.qty(i) for i in own.listed)},
        "competition_data_hours": round(sum(h for h, _ in inflow), 1),
        "assumptions": {
            "min_net_margin_after_ah_cut": min_margin,
            "hold_days": hold_days,
            "expansions": sorted(exps.name(e) or str(e) for e in exp_ids) if exp_ids else "all",
            "quality": quality or "all",
            "max_share_of_budget_per_item": max_share_per_item,
            "max_units_vs_region_daily_sales": f"{market_share:.0%} of sold/day x hold_days",
            "ah_cut": FEE,
            "how_to_read": [
                "Buy only up to buy_up_to_each_g. The buy depth is chosen by comparing the sell "
                "ladders of buying shallow (cheap levels only) vs deeper (removing cheap competition).",
                "Post each sell_ladder tranche at its price. Tranches are sized so each is expected "
                "to sell within ~6 h, ~24 h and the holding window, given demand and the rate at "
                "which other sellers post below that price (measured between hourly snapshots).",
                "quick_exit is the fallback: just under the cheapest remaining listing.",
                "Your own listings (Journalator postings matched to snapshot auctions) are not "
                "offered for buying and not counted as competitors' posting rate; they still "
                "sell ahead of pricier tranches.",
                "The order book is from the snapshot time; check the live auction house before buying.",
            ],
        },
    }


def sell_plan(con, item_id: int, quantity: int, avg_cost_gold: float, hold_days: float = 3.0,
              max_price_paid_gold: float | None = None, includes_own_listings: bool = True,
              own: Own | None = None) -> dict:
    """includes_own_listings: `quantity` counts the units we already list, so our listings
    are taken out of the book; False keeps them as competition for `quantity` extra units."""
    snap = latest_snapshot(con)
    if not snap:
        return {"error": "no auction snapshot collected yet"}
    sig = load_signals(con, [item_id]).get(item_id)
    own = own or Own.load(con, snap[0], snap[1])
    book = load_books(con, snap[1], [item_id]).get(item_id, [])
    if includes_own_listings:
        book = subtract_levels(book, own.visible.get(item_id))
    else:  # our listings the snapshot left out still sell ahead of the extra units
        book = merge_levels(book, subtract_levels(own.listed.get(item_id, []), own.visible.get(item_id)))
    if not sig:
        return {"error": "item not in the latest snapshot"}
    # listings at or below what the user paid are gone if they bought after the snapshot
    remaining = ([(p, q) for p, q in book if p > max_price_paid_gold * CPG]
                 if max_price_paid_gold is not None else book)
    inflow = load_inflow(con, [item_id], exclude_ids=own.ids)
    sold, pairs = load_own_demand(con, [item_id])
    paid = int(max_price_paid_gold * CPG) if max_price_paid_gold is not None else 0
    market, flags = make_market(sig, remaining, inflow, sold, pairs, ignore_inflow_upto=paid)
    avg_cost = avg_cost_gold * CPG
    fair = sig.fair_value() or 0
    quick = (remaining[0][0] - TICK) if remaining else fair
    ladder = build_ladder(market, remaining, quantity, avg_cost, max(fair, quick), hold_days)
    out = {
        "item_id": item_id,
        "name": sig.name,
        "snapshot_utc": snap[0].isoformat(),
        "quantity": quantity,
        "avg_cost_each_g": avg_cost_gold,
        "snapshot_listings_removed_up_to_g": max_price_paid_gold,
        "own_listings": own.describe(item_id),
        "own_listings_removed_from_book": includes_own_listings,
        "fair_value_g": gold(fair),
        "demand_units_per_hour": round(market.demand_per_hour),
        "flags": flags,
    }
    if not ladder or not ladder.tranches:
        out["advice"] = ("No price at or above break-even is expected to sell; hold and re-check, "
                         "or exit at the quick_exit price.")
        out["break_even_each_g"] = gold(avg_cost / (1 - FEE))
        out["quick_exit"] = {"list_at_each_g": gold(quick),
                             "profit_if_all_sold_there_g": gold(quantity * ((1 - FEE) * quick - avg_cost))}
        return out
    out.update(ladder_dict(ladder, avg_cost, quantity))
    out["expected_profit_g"] = gold(ladder.net - quantity * avg_cost)
    if ladder.slow_units:
        out["flags"].append(f"{ladder.slow_units} units may take longer than {hold_days:g} days")
    return out


def resolve_item(con, item: str | int) -> list[tuple[int, str]]:
    """Name or ID -> [(item_id, label)]; one entry if unambiguous. Labels carry the crafting
    rank ("Arcanoweave R2"); the query may name it too: "Arcanoweave R2", "gold Arcanoweave"."""
    if isinstance(item, int) or str(item).isdigit():
        iid = int(item)
        row = con.execute(
            """select ?::integer, coalesce((select name from items where item_id = $1),
                      (select name from tsm_commodities where item_id = $1))
                      || coalesce((select ' R' || rank from item_quality where item_id = $1), '')""",
            [iid],
        ).fetchone()
        return [row]
    q, rank = exps.split_rank(str(item))
    if rank and con.execute(
        """select 1 from items where lower(name) = lower($1)
           union all select 1 from tsm_commodities where lower(name) = lower($1) limit 1""",
        [str(item).strip()],
    ).fetchone():
        q, rank = str(item).strip(), None  # a real name such as "Gold Ore"
    rows = con.execute(
        """
        with names as (
          select item_id, name from items where name is not null
          union select item_id, name from tsm_commodities
        )
        select n.item_id, n.name, q.rank, q.ranks from names n
        left join item_quality q using (item_id)
        left join tsm_region r using (item_id)
        where n.name ilike ?
        order by (lower(n.name) = lower(?)) desc, coalesce(r.sold_per_day, 0) desc
        limit 30
        """,
        [f"%{q}%", q],
    ).fetchall()
    seen, out = set(), []
    for iid, name, r, rs in rows:
        if iid in seen or (rank and not exps.quality_matches(r, rs, [rank])):
            continue
        seen.add(iid)
        out.append((iid, name, f"{name} R{r}" if r else name))
    exact = [o for o in out if o[1] and o[1].lower() == q.lower()]
    if len(exact) == 1:
        return [(exact[0][0], exact[0][2])]
    return [(i, label) for i, _, label in (exact or out)[:10]]


def order_book_cost(con, item_id: int, quantity: int) -> dict:
    snap = latest_snapshot(con)
    if not snap:
        return {"error": "no auction snapshot collected yet"}
    own = Own.load(con, snap[0], snap[1])
    book = subtract_levels(load_books(con, snap[1], [item_id]).get(item_id, []), own.visible.get(item_id))
    units, cost, top = buy_cost(book, quantity)
    return {
        "item_id": item_id,
        "snapshot_utc": snap[0].isoformat(),
        "requested": quantity,
        "available": sum(q for _, q in book),
        "own_listed_qty_excluded": own.qty(item_id),
        "units": units,
        "total_cost_g": gold(cost),
        "avg_price_g": gold(cost / units) if units else None,
        "highest_price_paid_g": gold(top),
    }


def item_report(con, item_id: int) -> dict:
    snap = latest_snapshot(con)
    sig = load_signals(con, [item_id]).get(item_id)
    book = load_books(con, snap[1], [item_id]).get(item_id, []) if snap else []
    own = Own.load(con, snap[0], snap[1]) if snap else Own([], {})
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
        "expansion": exps.name(sig.expansion_id) if sig else None,
        "quality": exps.quality_label(sig.craft_rank, sig.craft_ranks) if sig else None,
        "snapshot_utc": snap[0].isoformat() if snap else None,
        "listed_total_qty": sum(q for _, q in book),
        "order_book_lowest_levels": levels,
        "own_listings_in_book": own.describe(item_id),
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
