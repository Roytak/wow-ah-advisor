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
