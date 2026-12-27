from wow_ah.scoring import Signals, buy_cost, plan_item, units_for_spend


def sig(**kw):
    base = dict(
        item_id=1, name="Test Herb", class_id=7, class_name="Tradeskill", subclass_name="Herb",
        avg_sale_price=10_000, sold_per_day=10_000, sale_rate=0.5, market_value=10_000,
        historical=10_000, m30=10_000, m7=10_000, m3=10_000, m4_14=10_000, vol30=0.1, n30=30,
        own_m7=None, own_n=0,
    )
    base.update(kw)
    return Signals(**base)


def test_buy_cost_walks_ladder():
    book = [(100, 5), (200, 5), (300, 5)]
    assert buy_cost(book, 7) == (7, 5 * 100 + 2 * 200, 200)
    assert buy_cost(book, 100, max_price=200) == (10, 1500, 200)
    assert units_for_spend(book, 900, 300) == (7, 900, 200)


def test_dip_is_bought_and_sold_at_fair():
    # 500 units cheap at 7000, then thin supply up to fair value 10000
    book = [(7_000, 500), (9_800, 100), (12_000, 10_000)]
    p = plan_item(sig(), book, min_margin=0.05, hold_days=3, market_share=0.1)
    assert p is not None
    assert p.units == 500 and p.cost == 3_500_000
    assert p.sell_price == 10_000
    assert p.roi > 0.3


def test_wall_below_fair_caps_sell_price():
    # huge supply at 8500 (far more than half the 3-day demand) -> must undercut it
    book = [(7_000, 500), (8_500, 100_000)]
    p = plan_item(sig(), book, min_margin=0.05, hold_days=3, market_share=0.1)
    assert p is not None
    assert p.sell_price == 8_499
    assert p.roi >= 0.05


def test_no_margin_no_plan():
    book = [(9_600, 1_000)]
    assert plan_item(sig(), book, min_margin=0.05, hold_days=3, market_share=0.1) is None


def test_quantity_capped_by_demand():
    book = [(5_000, 40), (10_500, 1_000_000)]
    p = plan_item(sig(sold_per_day=100), book, min_margin=0.05, hold_days=3, market_share=0.1)
    assert p.units == 30  # 100/day * 3 days * 10%


def test_huge_cheap_supply_is_not_a_flip():
    # everything is cheap: the market price simply is lower than our fair value
    book = [(5_000, 1_000_000)]
    assert plan_item(sig(sold_per_day=100), book, min_margin=0.05, hold_days=3, market_share=0.1) is None
