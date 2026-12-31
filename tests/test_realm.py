from wow_ah.realm import summarize_listings


def auc(item_id, buyout=None, bid=None, qty=1, bonus=()):
    a = {"item": {"id": item_id}, "quantity": qty}
    if bonus:
        a["item"]["bonus_lists"] = list(bonus)
    if buyout is not None:
        a["buyout"] = buyout
    if bid is not None:
        a["bid"] = bid
    return a


def test_groups_buyouts_per_unit_and_ignores_other_items():
    auctions = [
        auc(7, buyout=4_870_000), auc(7, buyout=2_000_000), auc(7, buyout=2_000_000),
        auc(7, buyout=6_000_000, qty=3),  # 200 g each
        auc(7, bid=1_000_000),
        auc(8, buyout=10_000),
    ]
    s = summarize_listings(auctions, 7)
    assert s["auctions"] == 5
    assert s["units"] == 7
    assert s["lowest_buyout_g"] == 200.0
    assert s["buyout_levels"][0] == {"price_g": 200.0, "auctions": 3, "units": 5}
    assert s["buyout_levels"][1] == {"price_g": 487.0, "auctions": 1, "units": 1}
    assert s["bid_only_auctions"] == 1
    assert "variants_note" not in s


def test_flags_mixed_gear_variants_and_empty_book():
    s = summarize_listings([auc(5, buyout=10_000, bonus=(1, 2)), auc(5, buyout=20_000, bonus=(3,))], 5)
    assert "variants_note" in s
    assert summarize_listings([], 5)["lowest_buyout_g"] is None
