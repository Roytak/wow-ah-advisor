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
    """Write a raw snapshot: auctions = [(id, item_id, quantity, unit_price[, time_left])]."""
    f = tmp_path / f"{ts:%d%H%M}.parquet"
    rows = ", ".join(f"({a[0]}, {a[1]}, {a[2]}, {a[3]}, '{a[4] if len(a) > 4 else 'LONG'}')"
                     for a in auctions) or "(0, 0, 0, 0, 'LONG')"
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
    sale = lambda key, minutes, count, price: inv("seller", "Oil", count, count * price,  # noqa: E731
                                                  (t + dt.timedelta(minutes=minutes)).timestamp(), item_id=2, key=key)
    trades.import_journalator(con, {"postings": [
        post("p1", t + dt.timedelta(minutes=18), 2, 10, 15_000),
        post("p2", t + dt.timedelta(minutes=59), 2, 5, 16_000),
        post("p3", t + dt.timedelta(minutes=68), 2, 7, 15_000),
    ], "invoices": [sale("s1", 100, 11, 15_000), sale("s2", 110, 1, 16_000)]})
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


def test_own_auction_remainders_are_followed_under_new_ids(con, tmp_path):
    t = dt.datetime(2026, 12, 29, 12, 22, tzinfo=dt.timezone.utc)
    h = dt.timedelta(hours=1)
    snapshot(con, tmp_path, t, [(1, 9, 3, 13_502_200, "VERY_LONG")])
    snapshot(con, tmp_path, t + h, [(1, 9, 3, 13_502_200, "VERY_LONG"), (20, 9, 5, 13_502_200, "VERY_LONG")])
    # 3 of ours sold; Blizzard lists the remaining 2 as two new auctions. A stranger's 11 at
    # the same price and one with more time left than ours had are not ours.
    last = snapshot(con, tmp_path, t + 2 * h, [
        (1, 9, 3, 13_502_200, "VERY_LONG"), (21, 9, 1, 13_502_200, "LONG"), (22, 9, 1, 13_502_200, "VERY_LONG"),
        (23, 9, 11, 13_502_200, "LONG"),
    ])
    trades.import_journalator(con, {"postings": [post("e1", t + dt.timedelta(minutes=30), 9, 5, 13_502_200)]})
    mine = trades.own_auctions(con, t + 2 * h)
    assert set(mine) == {20, 21, 22}
    assert trades.own_listings(con, last, mine) == {9: [(13_502_200, 2)]}


def test_own_ledger_follows_postings_sales_and_returns(con):
    t = dt.datetime(2026, 12, 29, 0, 0, tzinfo=dt.timezone.utc)
    at = lambda hours: (t + dt.timedelta(hours=hours)).timestamp()  # noqa: E731
    fail = lambda key, hours, count: {"key": key, "time": at(hours), "character": "Alt", "realm": "Draenor",  # noqa: E731
                                      "item_id": 9, "item_name": "Oil", "count": count, "type": "expired"}
    trades.import_journalator(con, {
        "postings": [post("a", t, 9, 5, 15_000), post("b", t + dt.timedelta(minutes=1), 9, 5, 18_000),
                     post("c", t + dt.timedelta(hours=10), 9, 5, 13_500),
                     post("d", t + dt.timedelta(hours=14), 9, 5, 13_500)],
        "invoices": [inv("seller", "Oil", 2, 27_000, at(13), item_id=9, key="s1"),
                     inv("seller", "Oil", 3, 40_500, at(18), item_id=9, key="s2")],
        "failures": [fail("f1", 9, 5), fail("f2", 13.5, 5)],
    })
    # a and b came back (oldest first), 5 of c+d sold at 13.5: 5 left at that price
    assert trades.own_ledger(con, t + dt.timedelta(hours=19)) == {9: {13_500: 5}}


def test_rekeyed_remainders_are_neither_sold_nor_new(con, tmp_path):
    from wow_ah import blizzard, scoring
    t = dt.datetime(2026, 12, 29, 12, 22, tzinfo=dt.timezone.utc)
    f0 = snapshot(con, tmp_path, t, [(1, 5, 4, 100), (2, 5, 50, 300)])
    # auction 1: 2 of 4 bought, the other 2 re-keyed as auction 3 at the same price
    f1 = snapshot(con, tmp_path, t + dt.timedelta(hours=1), [(3, 5, 2, 100), (2, 5, 50, 300)])
    sold = con.execute(blizzard.SOLD_SQL.format(prev=f0, cur=f1), [t]).fetchall()
    assert [(i, q) for _, i, q in sold] == [(5, 2)]
    [(_, per_item)] = scoring.load_inflow(con, [5])
    assert per_item == {}


# ---------------------------------------------------------------- auctions the API leaves out

def _snap(con, tmp_path, ts, rows):
    f = tmp_path / f"{ts:%H%M}.parquet"
    values = ", ".join(f"({a}, {i}, {q}, {p}, '{tl}')" for a, i, q, p, tl in rows)
    con.execute(f"""copy (select * from (values {values}) t(id, item_id, quantity, unit_price, time_left))
                    to '{f}' (format parquet)""")
    con.execute("insert into snapshots values (?, now(), ?, 1, ?)", [ts, len(rows), str(f)])
    return str(f)


def test_hidden_own_auction_is_listed_not_sold(con, tmp_path):
    from wow_ah import blizzard, scoring
    t1 = dt.datetime(2026, 12, 31, 0, 20, tzinfo=dt.timezone.utc)
    t2, t3 = t1 + dt.timedelta(hours=1), t1 + dt.timedelta(hours=2)
    feast, price = 5, 2_759_700
    con.execute("insert into journal_postings values ('p', ?, 'Me', 'Draenor', ?, 'Feast', 472, ?, 0)",
                [t1 - dt.timedelta(hours=3), feast, price])
    other = (200, feast, 50, 2_900_000, "LONG")
    f1 = _snap(con, tmp_path, t1, [(100, feast, 472, price, "VERY_LONG"), other])
    f2 = _snap(con, tmp_path, t2, [other])
    f3 = _snap(con, tmp_path, t3, [other])

    sold = blizzard.SOLD_SQL.format(prev=f1, cur=f2)
    assert con.execute(sold, [t2]).fetchall()[0][2] == 472   # no word from the game: looks sold

    trades.import_own_auctions(con, {"observed_at": int((t3 + dt.timedelta(hours=1)).timestamp()),
                                     "characters": {"Me": [{"auction_id": 100, "item_id": feast,
                                                            "quantity": 416, "expires_at": 1_900_000_000}]}})
    assert con.execute(sold, [t2]).fetchall()[0][2] == 56    # it was still listed with 416

    assert trades.own_hidden(con, t3, f3) == {100: (feast, price, 416)}
    own = scoring.Own.load(con, t3, f3)
    assert own.listed[feast] == [(price, 416)]
    assert not own.visible.get(feast)                             # not taken out of the book
    assert trades.own_hidden_intervals(con, feast, t1, t3) == [(price, t1, dt.datetime.fromtimestamp(1_900_000_000, dt.timezone.utc))]


def test_partly_bought_auction_that_vanishes_is_a_ghost_not_a_sale(con, tmp_path):
    from wow_ah import blizzard, scoring
    t0 = dt.datetime(2026, 12, 30, 22, 20, tzinfo=dt.timezone.utc)
    ts = [t0 + dt.timedelta(hours=h) for h in range(4)]
    feast, price = 5, 2_759_700
    other = (200, feast, 50, 2_900_000, "LONG")
    con.execute("insert into journal_postings values ('p', ?, 'Me', 'Draenor', ?, 'Feast', 472, ?, 0)",
                [ts[0] + dt.timedelta(minutes=10), feast, price])
    files = [
        _snap(con, tmp_path, ts[0], [other]),
        _snap(con, tmp_path, ts[1], [(100, feast, 472, price, "VERY_LONG"), other]),
        _snap(con, tmp_path, ts[2], [(100, feast, 446, price, "VERY_LONG"), other]),  # 26 bought
        _snap(con, tmp_path, ts[3], [other]),                                          # dropped by the API
    ]
    for (f0, f1), t1 in zip(zip(files, files[1:]), ts[1:]):
        blizzard._snapshot_pair(con, f0, t1, f1)
    sold = dict(con.execute("select snapshot_ts, sold_qty from commodity_sold_est").fetchall())
    assert sold == {ts[2]: 26}                      # the vanished 446 are not a sale

    own = scoring.Own.load(con, ts[3], files[3])
    assert own.listed[feast] == [(price, 446)]
    assert not own.visible.get(feast)
