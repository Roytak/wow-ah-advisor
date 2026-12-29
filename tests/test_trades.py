import datetime as dt

import pytest

from wow_ah import config, db, trades


@pytest.fixture
def con(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "t.duckdb")
    with db.connect() as c:
        c.execute("insert into items (item_id, name, status) values (1, 'Oil', 'ok'), (2, 'Oil', 'ok'), (3, 'Ore', 'ok')")
        c.execute("insert into item_quality values (1, 1, 2), (2, 2, 2)")
        yield c


def inv(kind, name, count, value, t, item_id=None, cut=0, key=None):
    return {"key": key or f"inv:{kind}{name}{t}{count}", "time": t, "character": "Alt", "realm": "Draenor",
            "type": kind, "item_id": item_id, "item_name": name, "count": count, "value": value,
            "deposit": 0, "consignment": cut, "player": "X"}


T0 = 1_800_000_000


def payload():
    return {
        "invoices": [
            inv("buyer", "Oil", 10, 100_000, T0, item_id=2),            # 10 x 1 g, rank 2
            inv("seller", "Oil", 4, 60_000, T0 + 300, cut=3_000),       # 4 x 1.5 g, name only
            inv("seller", "Ore", 2, 20_000, T0 + 400, cut=1_000),       # never bought
            inv("buyer", "Oil", 1, 50_000, T0 - 3600, item_id=1),       # before `since`
        ],
        "postings": [{"key": "post:1", "time": T0 + 100, "character": "Alt", "realm": "Draenor",
                      "item_id": 2, "item_name": "Oil", "count": 10, "unit_price": 15_000, "deposit": 50}],
        "failures": [],
    }


def test_import_is_idempotent_and_resolves_sales(con):
    r = trades.import_journalator(con, payload())
    assert r["new_invoices"] == 4 and r["new_postings"] == 1
    assert r["sales_unresolved"] == 0  # Oil via the posting, Ore via the unique item name
    r = trades.import_journalator(con, payload())
    assert r["new_invoices"] == 0 and r["new_postings"] == 0
    rows = dict(con.execute("select item_name, item_id from journal_invoices where kind = 'seller'").fetchall())
    assert rows == {"Oil": 2, "Ore": 3}


def test_positions_average_cost_and_since(con):
    trades.import_journalator(con, payload())
    trades.set_since(con, dt.datetime.fromtimestamp(T0 - 60, dt.timezone.utc))
    # a hand-logged buy and sale of the same item
    con.execute("insert into purchases (item_id, quantity, unit_price) values (2, 10, 20000)")
    con.execute("insert into sales (item_id, quantity, unit_price) values (2, 6, 30000)")
    pos = {it["item_id"]: it for it in trades.positions(con)["items"]}
    assert 1 not in pos  # the rank-1 buy is before `since`
    oil = pos[2]
    assert oil["bought"] == 20 and oil["sold"] == 10 and oil["open"] == 10
    assert oil["avg_cost_c"] == pytest.approx(15_000)
    # net: 60000 - 3000 + 6 * 30000 * 0.95 = 228000; cost of 10 sold = 150000
    assert oil["realized_c"] == pytest.approx(78_000)
    ore = pos[3]
    assert ore["open"] == 0 and ore["sold_without_buy"] == 2 and ore["sold_without_buy_net_c"] == pytest.approx(19_000)
    s = trades.summary(con)
    assert s["realized_total_g"] == pytest.approx(7.8)
    assert trades.recent_postings(con, 2, None)[0]["unit_price_g"] == 1.5


def snapshot(con, tmp_path, ts, auctions):
    """Write a raw snapshot: auctions = [(id, item_id, quantity, unit_price)]."""
    f = tmp_path / f"{ts:%H%M}.parquet"
    rows = ", ".join(f"({a}, {i}, {q}, {p}, 'LONG')" for a, i, q, p in auctions) or "(0, 0, 0, 0, 'LONG')"
    con.execute(f"""copy (select * from (values {rows}) t(id, item_id, quantity, unit_price, time_left)
                    where id > 0) to '{f}' (format parquet)""")
    con.execute("insert into snapshots values (?, ?, ?, 0, ?)", [ts, ts, len(auctions), str(f)])
    return str(f)


def post(key, t, item_id, count, price):
    return {"key": key, "time": t.timestamp(), "character": "Alt", "realm": "Draenor", "item_id": item_id,
            "item_name": "Oil", "count": count, "unit_price": price, "deposit": 0}


def test_own_auctions_match_postings_to_new_auction_ids(con, tmp_path):
    from wow_ah import scoring
    t = dt.datetime(2026, 12, 29, 12, 22, tzinfo=dt.timezone.utc)
    h = dt.timedelta(hours=1)
    others = [(1, 2, 50, 15_000), (2, 2, 30, 14_000)]
    snapshot(con, tmp_path, t, others)
    # posted 10 @ 1.5 g at 12:40; a stranger posts 3 at the same price in the same hour
    snapshot(con, tmp_path, t + h, others + [(10, 2, 10, 15_000), (11, 2, 3, 15_000)])
    # posted 5 @ 1.6 g at 13:21, after Blizzard cut the 13:22 data: shows up an hour later,
    # already partly sold. Posted 7 @ 1.5 g at 13:30, sold out before any snapshot.
    last = snapshot(con, tmp_path, t + 2 * h,
                    others + [(10, 2, 6, 15_000), (11, 2, 3, 15_000), (12, 2, 4, 16_000)])
    trades.import_journalator(con, {"postings": [
        post("p1", t + dt.timedelta(minutes=18), 2, 10, 15_000),
        post("p2", t + dt.timedelta(minutes=59), 2, 5, 16_000),
        post("p3", t + dt.timedelta(minutes=68), 2, 7, 15_000),
    ]})
    mine = trades.own_auctions(con, t + 2 * h)
    assert mine == {10: (2, 15_000), 12: (2, 16_000)}
    assert trades.own_listings(con, last, mine) == {2: [(15_000, 6), (16_000, 4)]}

    # buying skips our units; the stranger's 3 @ 1.5 g stay in the book
    book = scoring.load_books(con, last)[2]
    own = scoring.Own.load(con, t + 2 * h, last)
    assert scoring.subtract_levels(book, own.listed[2]) == [(14_000, 30), (15_000, 53)]
    assert scoring.order_book_cost(con, 2, 1_000)["available"] == 83


def test_vanished_auctions_above_a_survivor_were_not_sold(con, tmp_path):
    from wow_ah import blizzard, scoring
    t = dt.datetime(2026, 12, 29, 12, 22, tzinfo=dt.timezone.utc)
    f0 = snapshot(con, tmp_path, t, [(4, 5, 5, 50), (1, 5, 10, 100), (2, 5, 20, 200), (3, 5, 30, 300)])
    # 4 and 1 bought, 2 partly bought (5), 3 cancelled: it vanished while 2 (cheaper) stayed
    f1 = snapshot(con, tmp_path, t + dt.timedelta(hours=1), [(2, 5, 15, 200), (6, 5, 40, 250)])
    sold = con.execute(blizzard.SOLD_SQL.format(prev=f0, cur=f1), [t]).fetchall()
    assert [(i, q) for _, i, q in sold] == [(5, 20)]
    [(hours, per_item)] = scoring.load_inflow(con, [5])
    assert hours == 1.0
    assert sorted(per_item[5]) == [(250, 40, 40, 0), (300, 0, 0, 30)]
    # our own auctions are neither competitors' postings nor their cancellations
    [(_, per_item)] = scoring.load_inflow(con, [5], exclude_ids=[3, 6])
    assert per_item == {}


def test_recommendation_is_replayed_on_the_market(con, tmp_path):
    import json
    from wow_ah import recs
    t = dt.datetime(2026, 12, 20, 12, 22, tzinfo=dt.timezone.utc)
    h = dt.timedelta(hours=1)
    # the plan buys auction 1 (100 @ 5 g) and lists 100 @ 9.99 g
    snapshot(con, tmp_path, t, [(1, 7, 100, 50_000), (2, 7, 200, 60_000), (3, 7, 500, 120_000)])
    # hour 1: we were not the cheapest (6 g still listed): no fill
    snapshot(con, tmp_path, t + h, [(1, 7, 100, 50_000), (2, 7, 50, 60_000), (3, 7, 500, 120_000)])
    # hour 2: buyers cleared up to 12 g: we get half the hour's 300 units, enough for our 100
    snapshot(con, tmp_path, t + 2 * h, [(3, 7, 500, 120_000)])
    con.execute("insert into commodity_sold_est values (?, 7, 150), (?, 7, 300)", [t + h, t + 2 * h])
    rec_id = recs._insert(con, {
        "snapshot_ts": t, "source": "claude", "verdict": "skip", "item_id": 7, "reason": "test",
        "horizon_hours": 2.0, "buy_qty": 100, "buy_up_to": 50_000, "cost": 5_000_000,
        "plan": json.dumps([{"price": 99_900, "qty": 100, "ahead": 200, "hours": 1.5}]),
        "predicted_profit": 4_490_500, "confidence": 0.8, "flags": "[]", "context": "{}",
    })
    rec = recs._row(con, rec_id)
    out = recs.evaluate(con, rec, now=t + 3 * h)
    assert out["status"] == "closed"
    assert out["floor_start"] == 60_000                       # auction 1 is ours in the plan
    assert out["tranches"][0]["filled_after_hours"] == 2.0
    assert out["sold_units"] == 100 and out["unsold_units"] == 0
    assert out["profit"] == int(100 * 99_900 * 0.95 - 5_000_000)
    # still open after one hour: nothing sold, valued at the quick exit under the 6 g floor
    early = recs.evaluate(con, rec, now=t + h)
    assert early["status"] == "open" and early["sold_units"] == 0 and early["exit_price"] == 59_900

    # stored outcomes are used by review; a skip that would have earned money was the wrong call
    con.execute("insert into rec_outcomes values (?, now(), ?)", [rec_id, json.dumps(out)])
    r = recs.review(con, days=1)
    [e] = r["entries"]
    assert e["call_was_right"] is False and e["buying_was_good"] is True
    assert e["decision"] == {"bought": False}
    assert r["summary"]["by_source_and_verdict"]["claude/skip"]["n"] == 1
    assert r["summary"]["calibration"]["median_fill_hours_real_vs_predicted"] == pytest.approx(2.0 / 1.5, abs=0.01)


def test_buy_list_picks_are_logged_once_per_item(con):
    from wow_ah import recs
    pick = {"item_id": 7, "roi_pct": 6.1, "buy": {"quantity": 10, "buy_up_to_each_g": 1.0, "total_cost_g": 9.5},
            "sell_ladder": [{"quantity": 10, "list_at_each_g": 1.2, "units_ahead_of_it": 0, "est_hours_until_sold": 3}],
            "expected_profit_g": 1.9, "confidence": 0.8, "flags": [], "fair_value_g": 1.2, "demand_units_per_hour": 50}
    result = {"snapshot_utc": "2026-12-29T16:22:38+00:00", "picks": [pick]}
    assert len(recs.log_picks(con, result, {"hold_days": 3})) == 1
    assert recs.log_picks(con, result, {"hold_days": 3}) == []
    rec = recs._row(con, 1)
    assert rec["horizon_hours"] == 72 and rec["cost"] == 95_000 and rec["verdict"] == "buy"
