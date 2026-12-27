from wow_ah.market import Market, best_buy, build_ladder, remove_cheapest
from wow_ah.scoring import Signals, buy_cost, units_for_spend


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


def test_fair_value_capped_by_recent_median():
    s = sig(avg_sale_price=13_000, market_value=9_000, historical=13_000, m30=11_000, m7=9_000, m3=8_000)
    assert s.fair_value() == 1.05 * 9_000


def test_fair_value_capped_by_real_sale_price():
    # listings at ~580 g but things actually sell at ~9.5 g
    s = sig(avg_sale_price=94_900, market_value=5_781_800, historical=9_949_800, m30=9_949_800,
            m7=8_950_000, m3=8_950_000)
    assert s.fair_value() == 1.25 * 94_900


def test_remove_cheapest():
    assert remove_cheapest([(1, 5), (2, 5)], 7) == [(2, 3)]


# Shimmersiren-like order book (copper): a cheap block, a mid block, thin levels above.
SHIMMER = [(67_100, 6_554), (67_300, 1_931), (77_400, 489), (79_800, 1_741), (80_000, 2_084),
           (86_800, 73), (88_300, 855), (89_900, 174), (93_000, 20_000)]


def test_ladder_queues_behind_cheaper_listings():
    # we hold the cheap block; ~4.3k units at 7.74-8.00 g remain in front of anything above 8 g
    m = Market(book=SHIMMER, demand_per_hour=900, inflow_pairs=[(1.0, [(70_000, 200)])] * 3)
    rem = remove_cheapest(SHIMMER, 8_485)
    lad = build_ladder(m, rem, 8_485, 67_300, fair=92_900, hold_days=3)
    first = lad.tranches[0]
    # highest price whose queue (others ahead + itself) drains within the first 6 h bucket
    assert first.hours <= 6.0 + 1e-9
    assert first.ahead == 489 + 1_741       # the 7.74-7.98 g listings still in front of it
    assert first.price == 79_900
    assert all(b.price > a.price for a, b in zip(lad.tranches, lad.tranches[1:]))
    # every tranche above 8 g has the 4.3k cheaper units (plus our own cheaper tranches) ahead
    assert all(t.ahead >= 4_314 for t in lad.tranches if t.price > 80_000)
    assert lad.quick_exit_price == 77_300
    assert sum(t.qty for t in lad.tranches) == 8_485


def test_inflow_is_robust_to_a_one_off_dump():
    # three hourly pairs; one has a 6.5k dump below the price
    pairs = [(1.0, [(70_000, 6_500)]), (1.0, [(70_000, 300)]), (1.0, [(70_000, 200)])]
    m = Market(book=SHIMMER, demand_per_hour=900, inflow_pairs=pairs)
    assert m.inflow_below(90_000) == 300          # median, not the mean (2333)
    assert m.drain(90_000) == 600


def test_inflow_blends_with_prior_when_few_pairs():
    m = Market(book=SHIMMER, demand_per_hour=900, inflow_pairs=[(1.0, [(70_000, 6_500)])])
    # (6500 + 0.25*900*6) / (1 + 6)
    assert abs(m.inflow_below(90_000) - (6_500 + 1_350) / 7) < 1e-9


def test_bought_listings_are_not_competition():
    m = Market(book=SHIMMER, demand_per_hour=900, inflow_pairs=[(1.0, [(67_100, 6_554)])] * 3,
               ignore_inflow_upto=67_400)
    assert m.inflow_below(90_000) == 0


def test_best_buy_compares_depths():
    m = Market(book=SHIMMER, demand_per_hour=900, inflow_pairs=[(1.0, [(70_000, 200)])] * 3)
    plan = best_buy(m, fair=92_900, min_margin=0.05, hold_days=3, max_units=12_000, max_spend=1e12)
    assert plan is not None
    assert plan.roi >= 0.05
    # it never pays more than what can be sold with the margin at fair value
    assert plan.top_price <= 0.95 * 92_900 / 1.05


def test_no_flip_when_market_is_simply_lower():
    book = [(50_000, 1_000_000)]
    m = Market(book=book, demand_per_hour=100, inflow_pairs=[(1.0, [(49_000, 100)])] * 3)
    assert best_buy(m, fair=100_000, min_margin=0.05, hold_days=3, max_units=1_000, max_spend=1e12) is None


def test_expansion_parse():
    import pytest
    from wow_ah import gamedata as exps
    assert exps.parse(["Midnight"]) == {11}
    assert exps.parse(["tww", "DF", 8, "The War Within"]) == {10, 9, 8}
    assert exps.parse(["war within", "Mists of Pandaria"]) == {10, 4}
    assert exps.parse(["current"], current=11) == {11}
    with pytest.raises(ValueError):
        exps.parse(["Narnia"])


def test_crafting_quality():
    from wow_ah import gamedata as gd
    assert gd.quality_label(2, 2) == "R2 of 2 (gold)"
    assert gd.quality_label(1, 3) == "R1 of 3 (bronze)"
    assert gd.quality_label(None, None) is None
    assert gd.quality_matches(2, 2, ["gold"]) and gd.quality_matches(3, 3, ["top"])
    assert gd.quality_matches(1, 2, ["silver"]) and gd.quality_matches(2, 3, ["silver"])
    assert gd.quality_matches(2, 2, ["R2"]) and gd.quality_matches(1, 2, [1])
    assert not gd.quality_matches(1, 2, ["gold"]) and not gd.quality_matches(None, None, ["1"])
    assert gd.split_rank("Arcanoweave R2") == ("Arcanoweave", "2")
    assert gd.split_rank("gold Refulgent Copper Ore") == ("Refulgent Copper Ore", "gold")
    assert gd.split_rank("Null Voidfish") == ("Null Voidfish", None)
