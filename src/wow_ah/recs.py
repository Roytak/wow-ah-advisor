"""Recommendation journal: buy / skip calls, checked later against what the market did.

Every `buy_list` pick is logged with its full prediction (source "model"); Claude or the
user log their own calls with `watch` (verdict "buy" or "skip", with a reason). After the
horizon, `evaluate` replays the market hour by hour as if the plan had been carried out,
so a skipped deal is judged on the plan we turned down. `review` puts prediction next to
outcome and aggregates by source, verdict, confidence and flag. See DESIGN.md.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import re
import statistics
from pathlib import Path

from . import config, scoring, trades
from .market import TICK, ahead_fn, build_ladder, remove_cheapest, subtract_levels
from .scoring import gold

FEE = config.AH_CUT
CPG = config.COPPER_PER_GOLD
MODEL_DEDUP = dt.timedelta(hours=12)       # one open model entry per item in this window
DECISION_WINDOW = dt.timedelta(hours=48)   # a buy within this time counts as following the entry
DEFAULT_HORIZON_DAYS = 7.0

COLUMNS = ("rec_id", "created_at", "snapshot_ts", "source", "verdict", "item_id", "reason",
           "horizon_hours", "buy_qty", "buy_up_to", "cost", "plan", "predicted_profit",
           "confidence", "flags", "context")


def _c(g: float | None) -> int | None:
    return None if g is None else int(round(g * CPG))


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _insert(con, row: dict) -> int:
    cols = [c for c in COLUMNS if c in row]
    return con.execute(
        f"insert into recommendations ({', '.join(cols)}) values ({', '.join('?' * len(cols))}) returning rec_id",
        [row[c] for c in cols],
    ).fetchone()[0]


# --------------------------------------------------------------------------- logging

def log_picks(con, result: dict, params: dict) -> list[int]:
    """Log `buy_list` picks; skip items with a model entry in the last 12 h."""
    if not result.get("picks"):
        return []
    snap_ts = dt.datetime.fromisoformat(result["snapshot_utc"])
    hold_days = params.get("hold_days", 3.0)
    ids = []
    for p in result["picks"]:
        if con.execute(
            "select 1 from recommendations where item_id = ? and source = 'model' and created_at > ?",
            [p["item_id"], _now() - MODEL_DEDUP],
        ).fetchone():
            continue
        plan = [{"price": _c(t["list_at_each_g"]), "qty": t["quantity"], "ahead": t["units_ahead_of_it"],
                 "hours": t["est_hours_until_sold"]} for t in p["sell_ladder"]]
        ids.append(_insert(con, {
            "snapshot_ts": snap_ts, "source": "model", "verdict": "buy", "item_id": p["item_id"],
            "reason": f"buy_list pick, ROI {p['roi_pct']}%",
            "horizon_hours": 24.0 * hold_days,
            "buy_qty": p["buy"]["quantity"], "buy_up_to": _c(p["buy"]["buy_up_to_each_g"]),
            "cost": _c(p["buy"]["total_cost_g"]), "plan": json.dumps(plan),
            "predicted_profit": _c(p["expected_profit_g"]), "confidence": p["confidence"],
            "flags": json.dumps(p["flags"]),
            "context": json.dumps({"fair": _c(p["fair_value_g"]), "demand_per_hour": p["demand_units_per_hour"],
                                   "params": params}),
        }))
    return ids


def watch(con, item_id: int, verdict: str, source: str, reason: str | None,
          quantity: int | None = None, target_price_gold: float | None = None,
          horizon_days: float = DEFAULT_HORIZON_DAYS) -> dict:
    """Log a buy / skip call on the current order book. Without `quantity` the plan is what
    the model would buy (its cap: 15% of daily sales x 3 days); without a target price it
    sells on the model's ladder at fair value, even when that is unprofitable."""
    if verdict not in ("buy", "skip"):
        return {"error": "verdict must be 'buy' or 'skip'"}
    snap = scoring.latest_snapshot(con)
    if not snap:
        return {"error": "no auction snapshot collected yet"}
    snap_ts, raw_file = snap
    sig = scoring.load_signals(con, [item_id]).get(item_id)
    own = scoring.Own.load(con, snap_ts, raw_file)
    book = subtract_levels(scoring.load_books(con, raw_file, [item_id]).get(item_id, []), own.visible.get(item_id))
    if not sig or not book:
        return {"error": "item not listed in the latest snapshot"}
    fair = sig.fair_value() or book[0][0]
    qty = quantity or int((sig.sold_per_day or 0) * 3 * 0.15)
    if qty <= 0:
        return {"error": "no sales data for a default quantity: pass quantity"}
    units, cost, top = scoring.buy_cost(book, qty)
    remaining = remove_cheapest(book, units)
    ahead = ahead_fn(remaining)
    if target_price_gold:
        price = _c(target_price_gold)
        plan = [{"price": price, "qty": units, "ahead": ahead(price), "hours": None}]
    else:
        inflow = scoring.load_inflow(con, [item_id], exclude_ids=own.ids)
        sold, pairs = scoring.load_own_demand(con, [item_id])
        market, _ = scoring.make_market(sig, book, inflow, sold, pairs)
        ladder = build_ladder(market, remaining, units, cost / units, fair, horizon_days)
        if ladder and ladder.tranches:
            plan = [{"price": t.price, "qty": t.qty, "ahead": t.ahead, "hours": round(t.hours, 1)}
                    for t in ladder.tranches]
        else:  # nothing sells above break-even: the plan is listing at fair value anyway
            price = int(fair // TICK * TICK)
            plan = [{"price": price, "qty": units, "ahead": ahead(price), "hours": None}]
    predicted = sum(t["qty"] * t["price"] * (1 - FEE) for t in plan) - cost
    conf, flags = scoring.confidence(sig)
    rec_id = _insert(con, {
        "snapshot_ts": snap_ts, "source": source, "verdict": verdict, "item_id": item_id, "reason": reason,
        "horizon_hours": 24.0 * horizon_days, "buy_qty": units, "buy_up_to": top, "cost": cost,
        "plan": json.dumps(plan), "predicted_profit": int(predicted), "confidence": round(conf, 2),
        "flags": json.dumps(flags),
        "context": json.dumps({"fair": int(fair), "floor": book[0][0],
                               "sold_per_day": sig.sold_per_day, "quantity_asked": quantity,
                               "target_price": _c(target_price_gold)}),
    })
    return {"rec_id": rec_id, **_entry(con, _row(con, rec_id), evaluate(con, _row(con, rec_id)))}


# --------------------------------------------------------------------------- evaluation

def _row(con, rec_id: int) -> dict:
    r = con.execute(f"select {', '.join(COLUMNS)} from recommendations where rec_id = ?", [rec_id]).fetchone()
    return dict(zip(COLUMNS, r))


def _floors(con, item_id: int, t0: dt.datetime, end: dt.datetime, buy_qty: int):
    """[(snapshot_ts, floor)] from t0 to end: the cheapest unit price left once the auctions
    the plan bought at t0 are taken out (None = nothing listed). Raw snapshots where kept,
    else commodity_hourly.min_price (without that correction). Also returns the count of
    fallback snapshots."""
    snaps = con.execute(
        "select snapshot_ts, raw_file from snapshots where snapshot_ts between ? and ? order by 1", [t0, end]
    ).fetchall()
    if not snaps:
        return [], 0
    raw = {t: f for t, f in snaps if f and Path(f).exists()}
    bought: list[int] = []
    if t0 in raw:
        acc = 0
        for aid, q in con.execute(
            f"select id, quantity from read_parquet('{raw[t0]}') where item_id = ? order by unit_price, id",
            [item_id],
        ).fetchall():
            if acc >= buy_qty:
                break
            bought.append(aid)
            acc += q
    floors: dict = {}
    if raw:
        files = ", ".join(f"'{f}'" for f in raw.values())
        by_file = dict(con.execute(
            f"""select filename, min(unit_price) from read_parquet([{files}], filename = true)
                where item_id = ? and id not in (select unnest(?::bigint[])) group by 1""",
            [item_id, bought],
        ).fetchall())
        floors = {t: by_file.get(f) for t, f in raw.items()}
    hourly = dict(con.execute(
        "select snapshot_ts, min_price from commodity_hourly where item_id = ? and snapshot_ts between ? and ?",
        [item_id, t0, end],
    ).fetchall())
    # our own auctions the snapshots left out while the game still listed them
    hidden = trades.own_hidden_intervals(con, item_id, t0, end)
    out, fallback = [], 0
    for t, _ in snaps:
        if t in floors:
            floor = floors[t]
        else:
            fallback += 1
            floor = hourly.get(t)
        for price, since, until in hidden:
            if since < t <= until and (floor is None or price < floor):
                floor = price
        out.append((t, floor))
    return out, fallback


def evaluate(con, rec: dict, now: dt.datetime | None = None) -> dict:
    """Replay the plan on what the market did after the entry (copper amounts).

    Hour k: the tranches priced at or below the floor at its start are the cheapest units
    on offer and take the hour's sold volume, cheapest first; tranches below the floor at
    its end (buyers cleared through them during the hour) get half of it. What is unsold
    at the horizon is valued at the quick exit (floor - 1 s) after the AH cut."""
    now = now or _now()
    t0 = rec["snapshot_ts"]
    end = t0 + dt.timedelta(hours=rec["horizon_hours"])
    upto = min(end, now)
    floors, fallback = _floors(con, rec["item_id"], t0, upto, rec["buy_qty"])
    sold = dict(con.execute(
        "select snapshot_ts, sold_qty from commodity_sold_est where item_id = ? and snapshot_ts > ? and snapshot_ts <= ?",
        [rec["item_id"], t0, upto],
    ).fetchall())
    tranches = sorted(({**t, "left": t["qty"], "filled_after_hours": None} for t in json.loads(rec["plan"])),
                      key=lambda t: t["price"])
    net = 0.0
    prev = floors[0][1] if floors and floors[0][0] == t0 else None
    for ts, floor in floors:
        if ts == t0:
            continue
        vol = float(sold.get(ts, 0))
        start = math.inf if prev is None else prev
        stop = math.inf if floor is None else floor
        half = vol / 2
        for t in tranches:
            if not t["left"]:
                continue
            if t["price"] <= start:
                avail = vol
            elif t["price"] < stop:
                avail = min(vol, half)
            else:
                break
            take = min(avail, t["left"])
            if take <= 0:
                break
            t["left"] -= take
            vol -= take
            half = max(half - take, 0)
            net += take * t["price"] * (1 - FEE)
            if not t["left"]:
                t["filled_after_hours"] = round((ts - t0).total_seconds() / 3600, 1)
        prev = floor
    unsold = sum(t["left"] for t in tranches)
    seen = [f for _, f in floors if f is not None]
    last = floors[-1][1] if floors else None
    exit_price = (last - TICK) if last else max(t["price"] for t in tranches)
    value = net + unsold * exit_price * (1 - FEE)
    profit = value - rec["cost"]
    return {
        "status": "closed" if now >= end else "open",
        "hours_observed": round((upto - t0).total_seconds() / 3600, 1),
        "sold_units": int(sum(t["qty"] for t in tranches) - unsold),
        "unsold_units": int(math.ceil(unsold)),
        "net_from_sales": int(net),
        "exit_price": int(exit_price),
        "profit": int(profit),
        "roi": round(profit / rec["cost"], 4) if rec["cost"] else None,
        "tranches": [{"price": t["price"], "qty": t["qty"], "predicted_hours": t.get("hours"),
                      "filled_after_hours": t["filled_after_hours"]} for t in tranches],
        "floor_start": floors[0][1] if floors else None,
        "floor_last": last,
        "floor_min": min(seen) if seen else None,
        "floor_max": max(seen) if seen else None,
        "snapshots": len(floors),
        "snapshots_without_raw": fallback,
    }


def _decision(con, rec: dict) -> dict:
    """What the user actually did with the item after the entry (trade log)."""
    t = rec["created_at"]
    buys = con.execute(
        """select sum(q), sum(v) from (
             select quantity q, quantity * unit_price v, ts from purchases where item_id = $1
             union all
             select quantity, value, ts from journal_invoices where kind = 'buyer' and item_id = $1
           ) where ts between $2 and $3""",
        [rec["item_id"], t - dt.timedelta(hours=1), t + DECISION_WINDOW],
    ).fetchone()
    sales = con.execute(
        """select sum(q), sum(n) from (
             select quantity q, quantity * unit_price * (1 - $4) n, ts from sales where item_id = $1
             union all
             select quantity, value - coalesce(consignment, 0), ts from journal_invoices
             where kind = 'seller' and item_id = $1
           ) where ts between $2 and $3""",
        [rec["item_id"], t, t + dt.timedelta(hours=rec["horizon_hours"] + 24), FEE],
    ).fetchone()
    out = {"bought": bool(buys[0])}
    if buys[0]:
        out |= {"bought_qty": int(buys[0]), "bought_avg_g": gold(buys[1] / buys[0])}
    if sales[0]:
        out |= {"sold_since_qty": int(sales[0]), "sold_since_net_g": gold(sales[1])}
    return out


def _names(con, ids: list[int]) -> dict[int, str]:
    return dict(con.execute(
        """select i.item_id, coalesce(i.name, t.name, '?') || coalesce(' R' || q.rank, '')
           from (select unnest(?::integer[]) item_id) i0
           left join items i using (item_id) left join tsm_commodities t using (item_id)
           left join item_quality q using (item_id)""",
        [ids],
    ).fetchall()) if ids else {}


def _entry(con, rec: dict, out: dict, name: str | None = None) -> dict:
    closed = out["status"] == "closed"
    e = {
        "rec_id": rec["rec_id"],
        "created_utc": rec["created_at"].isoformat(),
        "item_id": rec["item_id"],
        "name": name or _names(con, [rec["item_id"]]).get(rec["item_id"]),
        "source": rec["source"],
        "verdict": rec["verdict"],
        "reason": rec["reason"],
        "horizon_days": round(rec["horizon_hours"] / 24, 1),
        "status": out["status"],
        "plan": {
            "buy_qty": rec["buy_qty"], "buy_up_to_g": gold(rec["buy_up_to"]),
            "avg_cost_g": gold(rec["cost"] / rec["buy_qty"]) if rec["buy_qty"] else None,
            "cost_g": gold(rec["cost"]), "predicted_profit_g": gold(rec["predicted_profit"]),
            "predicted_roi_pct": round(100 * rec["predicted_profit"] / rec["cost"], 1) if rec["cost"] else None,
            "confidence": rec["confidence"], "flags": json.loads(rec["flags"] or "[]"),
        },
        "outcome": {
            "hours_observed": out["hours_observed"],
            "simulated_profit_g": gold(out["profit"]),
            "simulated_roi_pct": round(100 * out["roi"], 1) if out["roi"] is not None else None,
            "sold_units": out["sold_units"], "unsold_units": out["unsold_units"],
            "unsold_valued_at_g": gold(out["exit_price"]),
            "floor_g": {"start": gold(out["floor_start"]), "min": gold(out["floor_min"]),
                        "max": gold(out["floor_max"]), "last": gold(out["floor_last"])},
            "tranches": [{"qty": t["qty"], "price_g": gold(t["price"]), "predicted_hours": t["predicted_hours"],
                          "filled_after_hours": t["filled_after_hours"]} for t in out["tranches"]],
        },
        "decision": _decision(con, rec),
    }
    if not closed:
        e["outcome"]["note_open"] = ("not final: unsold units are valued at today's quick exit; "
                                     "the call is judged at the horizon")
    if closed:
        good = out["profit"] > 0
        e["buying_was_good"] = good
        e["call_was_right"] = good == (rec["verdict"] == "buy")
    if out.get("snapshots_without_raw"):
        e["outcome"]["note"] = f"{out['snapshots_without_raw']} snapshots without raw data (floor not corrected)"
    return e


# --------------------------------------------------------------------------- review

def _flag_key(flag: str) -> str:
    return re.sub(r"\d+(\.\d+)?", "N", flag.split(":")[0])


def _summary(entries: list[dict], outcomes: dict[int, dict], recs: dict[int, dict]) -> dict:
    closed = [e for e in entries if e["status"] == "closed"]
    if not closed:
        return {"closed_entries": 0, "note": "nothing has reached its horizon yet"}

    def stats(group: list[dict]) -> dict:
        sim = [outcomes[e["rec_id"]]["roi"] for e in group if outcomes[e["rec_id"]]["roi"] is not None]
        pred = [e["plan"]["predicted_roi_pct"] / 100 for e in group if e["plan"]["predicted_roi_pct"] is not None]
        return {
            "n": len(group),
            "call_right": sum(e["call_was_right"] for e in group),
            "buying_was_good": sum(e["buying_was_good"] for e in group),
            "mean_predicted_roi_pct": round(100 * statistics.mean(pred), 1) if pred else None,
            "mean_simulated_roi_pct": round(100 * statistics.mean(sim), 1) if sim else None,
            "simulated_profit_g": round(sum(e["outcome"]["simulated_profit_g"] or 0 for e in group)),
        }

    def grouped(key) -> dict:
        groups: dict[str, list[dict]] = {}
        for e in closed:
            for k in key(e):
                groups.setdefault(k, []).append(e)
        return {k: stats(v) for k, v in sorted(groups.items())}

    errors, hour_ratios, unsold, units = [], [], 0, 0
    for e in closed:
        out, rec = outcomes[e["rec_id"]], recs[e["rec_id"]]
        if rec["cost"]:
            errors.append((out["profit"] - rec["predicted_profit"]) / rec["cost"])
        for t in out["tranches"]:
            if t["predicted_hours"] and t["filled_after_hours"]:
                hour_ratios.append(t["filled_after_hours"] / t["predicted_hours"])
        unsold += out["unsold_units"]
        units += rec["buy_qty"]

    def bucket(c):
        return "conf < 0.5" if c is None or c < 0.5 else "conf 0.5-0.7" if c < 0.7 else "conf >= 0.7"

    return {
        "closed_entries": len(closed),
        "by_source_and_verdict": grouped(lambda e: [f"{e['source']}/{e['verdict']}"]),
        "by_confidence": grouped(lambda e: [bucket(e["plan"]["confidence"])]),
        "by_flag": grouped(lambda e: [_flag_key(f) for f in e["plan"]["flags"]] or ["(no flags)"]),
        "by_decision": grouped(lambda e: ["bought" if e["decision"]["bought"] else "not bought"]),
        "calibration": {
            "median_profit_error_pct_of_cost": round(100 * statistics.median(errors), 1) if errors else None,
            "median_fill_hours_real_vs_predicted": round(statistics.median(hour_ratios), 2) if hour_ratios else None,
            "tranches_compared": len(hour_ratios),
            "unsold_share_at_horizon": round(unsold / units, 3) if units else None,
        },
        "how_to_read": [
            "simulated = the plan replayed on the real market after the entry (DESIGN.md, Recommendation journal)",
            "profit error < 0: the model was too optimistic; fill hours ratio > 1: sales slower than predicted",
            "a flag or confidence bucket that keeps losing deserves a bigger confidence penalty",
        ],
    }


def review(con, days: float = 30, item_id: int | None = None, open_only: bool = False) -> dict:
    sql = f"""select {', '.join('r.' + c for c in COLUMNS)}, o.outcome from recommendations r
              left join rec_outcomes o using (rec_id) where r.created_at >= ?"""
    params: list = [_now() - dt.timedelta(days=days)]
    if item_id:
        sql += " and r.item_id = ?"
        params.append(item_id)
    rows = con.execute(sql + " order by r.created_at desc", params).fetchall()
    recs = {r[0]: dict(zip(COLUMNS, r[:-1])) for r in rows}
    names = _names(con, sorted({r["item_id"] for r in recs.values()}))
    outcomes, entries = {}, []
    for r in rows:
        rec = recs[r[0]]
        out = json.loads(r[-1]) if r[-1] else evaluate(con, rec)
        if open_only and out["status"] != "open":
            continue
        outcomes[rec["rec_id"]] = out
        entries.append(_entry(con, rec, out, names.get(rec["item_id"])))
    return {"entries": entries, "summary": _summary(entries, outcomes, recs)}


def finalize() -> str:
    """Collector job: store the outcome of entries whose horizon has passed (raw snapshots
    are pruned after 30 days, so they are evaluated once and kept)."""
    from . import db
    done = 0
    with db.connect() as con:
        latest = con.execute("select max(snapshot_ts) from snapshots").fetchone()[0]
        if not latest:
            return "no snapshots"
        rows = con.execute(
            f"""select {', '.join('r.' + c for c in COLUMNS)} from recommendations r
                anti join rec_outcomes o using (rec_id)
                where r.snapshot_ts + to_seconds(r.horizon_hours::bigint * 3600) <= ?""",
            [latest],
        ).fetchall()
        for r in rows:
            rec = dict(zip(COLUMNS, r))
            out = evaluate(con, rec)
            if out["status"] == "closed":
                con.execute("insert or ignore into rec_outcomes values (?, now(), ?)", [rec["rec_id"], json.dumps(out)])
                done += 1
    return f"stored {done} recommendation outcomes"


def forget(con, rec_id: int) -> dict:
    n = con.execute("delete from recommendations where rec_id = ? returning rec_id", [rec_id]).fetchall()
    con.execute("delete from rec_outcomes where rec_id = ?", [rec_id])
    return {"deleted": bool(n), "rec_id": rec_id}
