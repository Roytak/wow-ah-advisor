"""Queue model of the region-wide commodity auction house.

Buyers always take the cheapest listings first. A listing at price P therefore sells
after every unit priced below P has sold, and the queue in front of it keeps growing
as other sellers post new listings below P. So for a listing at price P:

    drain(P)  = demand_per_hour - new_supply_per_hour_below(P)      (floored at 10%)
    hours(P)  = (units ahead of it + its own quantity) / drain(P)

From that we build a sell ladder: tranches at increasing prices, each sized so it is
expected to sell within its time bucket (6 h, 24 h, the holding window), and a buy
optimizer that compares "buy only the cheapest levels" with "buy deeper to remove the
cheap competition" by the profit of the resulting ladder.
"""
from __future__ import annotations

import bisect
import math
from dataclasses import dataclass, field, replace

FEE = 0.05
TICK = 100  # commodity prices are whole silver; undercut by 1 silver
MIN_DRAIN_FRACTION = 0.1


@dataclass
class Market:
    book: list[tuple[int, int]]          # (unit_price, qty) ascending, aggregated by price
    demand_per_hour: float
    # one entry per consecutive snapshot pair: (hours between them, rows). A row is
    # (price, new qty, new qty still listed in the latest snapshot, cancelled qty), or
    # (price, new qty). Cancelled = vanished without being bought (cancelled or expired).
    inflow_pairs: list[tuple[float, list[tuple]]] = field(default_factory=list)
    ignore_inflow_upto: int = 0          # new listings at/below this price that are still listed: we buy them
    prior_fraction: float = 0.25         # prior: this share of demand gets undercut per hour
    prior_hours: float = 6.0             # weight of the prior while few hours are measured

    def __post_init__(self):
        net: dict[int, int] = {}
        for _, rows in self.inflow_pairs:
            for row in rows:
                price, new, still, cancelled = (*row, 0, 0) if len(row) == 2 else row
                if price <= self.ignore_inflow_upto:
                    new -= still
                net[price] = net.get(price, 0) + new - cancelled
        self._hours = sum(h for h, _ in self.inflow_pairs)
        self._prices, self._cum, acc = [], [], 0
        for p in sorted(net):
            acc += net[p]
            self._prices.append(p)
            self._cum.append(acc)

    @property
    def inflow_known(self) -> bool:
        return self._hours > 0

    @property
    def measured_hours(self) -> float:
        return self._hours

    def inflow_below(self, price: int, floor: int | None = None) -> float:
        """Units per hour that other sellers add below `price`, net of what they withdraw.

        Mean over the whole measured window (default 48 h), so periodic walls count and a
        one-off dump is diluted; cancelled or expired units are subtracted, so cancelling
        and reposting the same wall is not counted again. Blended with a prior (a share of
        demand) weighted as `prior_hours` of measurement."""
        prior = 0.0 if floor is not None and price <= floor else self.prior_fraction * self.demand_per_hour
        i = bisect.bisect_left(self._prices, price)
        net = max(self._cum[i - 1], 0) if i else 0
        return (net + prior * self.prior_hours) / (self._hours + self.prior_hours)

    def drain(self, price: int, floor: int | None = None) -> float:
        d = self.demand_per_hour
        return max(d - self.inflow_below(price, floor), MIN_DRAIN_FRACTION * d)


def remove_cheapest(book: list[tuple[int, int]], units: int) -> list[tuple[int, int]]:
    out, left = [], units
    for price, qty in book:
        if left >= qty:
            left -= qty
            continue
        out.append((price, qty - left))
        left = 0
    return out


def subtract_levels(book: list[tuple[int, int]], own: list[tuple[int, int]] | None) -> list[tuple[int, int]]:
    """The book without our own listings (same (price, qty) aggregation)."""
    if not own:
        return book
    mine = dict(own)
    out = []
    for price, qty in book:
        left = qty - mine.get(price, 0)
        if left > 0:
            out.append((price, left))
    return out


def merge_levels(book: list[tuple[int, int]], other: list[tuple[int, int]] | None) -> list[tuple[int, int]]:
    if not other:
        return book
    acc: dict[int, int] = {}
    for price, qty in (*book, *other):
        acc[price] = acc.get(price, 0) + qty
    return sorted(acc.items())


def ahead_fn(book: list[tuple[int, int]]):
    prices = [p for p, _ in book]
    cum, acc = [], 0
    for _, q in book:
        acc += q
        cum.append(acc)

    def ahead(price: int) -> int:
        i = bisect.bisect_left(prices, price)  # strictly below `price`
        return cum[i - 1] if i else 0

    return ahead


@dataclass
class Tranche:
    price: int
    qty: int
    ahead: int          # units (others' + our cheaper tranches) that sell before this one
    hours: float        # expected time until the last unit of this tranche sells

    @property
    def net(self) -> float:
        return self.qty * self.price * (1 - FEE)


@dataclass
class Ladder:
    tranches: list[Tranche]
    slow_units: int          # units not expected to sell within the holding window
    quick_exit_price: int    # just under the cheapest remaining listing

    @property
    def net(self) -> float:
        return sum(t.net for t in self.tranches)

    @property
    def hours(self) -> float:
        return max((t.hours for t in self.tranches), default=0.0)


def build_ladder(market: Market, remaining_book: list[tuple[int, int]], units: int, avg_cost: float,
                 fair: float, hold_days: float, min_net_margin: float = 0.0) -> Ladder | None:
    """Sell ladder for `units` held at `avg_cost`, given the book without our units."""
    if units <= 0:
        return None
    ahead = ahead_fn(remaining_book)
    floor = remaining_book[0][0] if remaining_book else None
    quick = (floor - TICK) if floor else int(fair // TICK * TICK)
    min_price = math.ceil(avg_cost * (1 + min_net_margin) / (1 - FEE) / TICK) * TICK
    cap = int(fair // TICK * TICK)
    cands = sorted({p - TICK for p, _ in remaining_book if min_price <= p - TICK <= cap} |
                   ({cap} if cap >= min_price else set()), reverse=True)
    if not cands:
        return Ladder([], units, quick)

    buckets = sorted({6.0, 24.0, max(24.0, 24.0 * hold_days)})
    min_tranche = max(1, math.ceil(0.05 * units))
    tranches: list[Tranche] = []
    ours, left, prev = 0, units, 0

    def place(price: int, q: int):
        nonlocal ours, left, prev
        if tranches and tranches[-1].price == price:
            t = tranches[-1]
            t.qty += q
        else:
            t = Tranche(price, q, ahead(price) + ours, 0.0)
            tranches.append(t)
        ours += q
        left -= q
        prev = price
        t.hours = (ahead(price) + ours) / market.drain(price, floor)

    for hours in buckets:
        if left <= 0:
            break
        for price in cands:
            if price < prev:
                break
            capacity = market.drain(price, floor) * hours - ahead(price) - ours
            if capacity >= min(min_tranche, left):
                place(price, int(min(left, capacity)))
                break
    slow = 0
    if left > 0:  # cannot clear within the window at any acceptable price: park at the lowest one
        slow = left
        place(max(prev, cands[-1]), left)
    return Ladder(tranches, slow, quick)


@dataclass
class BuyPlan:
    units: int
    cost: int
    top_price: int
    ladder: Ladder

    @property
    def avg_cost(self) -> float:
        return self.cost / self.units

    @property
    def profit(self) -> float:
        return self.ladder.net - self.cost

    @property
    def roi(self) -> float:
        return self.profit / self.cost if self.cost else 0.0


def best_buy(market: Market, fair: float, min_margin: float, hold_days: float,
             max_units: float, max_spend: float, max_options: int = 30,
             own: list[tuple[int, int]] | None = None) -> BuyPlan | None:
    """Try buying up to each cheap price level; keep the plan with the highest profit.

    `market.book` holds only what we can buy (others' listings). `own`: our listings of
    the item, which cannot be bought but still sell ahead of pricier new tranches."""
    book = market.book
    if not book or fair <= 0:
        return None
    max_buy = (1 - FEE) * fair / (1 + min_margin)
    options: list[tuple[int, int, int, int]] = []  # (units, cost, top price, highest level bought out)
    units = cost = cleared = 0
    for price, qty in book:
        if price > max_buy or len(options) >= max_options:
            break
        take = qty
        partial = False
        if units + take > max_units:
            take, partial = int(max_units - units), True
        if cost + take * price > max_spend:
            take, partial = int((max_spend - cost) // price), True
        if take <= 0:
            break
        units += take
        cost += take * price
        if not partial:
            cleared = price
        options.append((units, cost, price, cleared))
        if partial:
            break
    best: BuyPlan | None = None
    for units, cost, top, cleared in options:
        # recently posted listings we buy out were part of the measured posting rate: they are
        # not competition. A level we only partly buy (e.g. a fresh wall) still is.
        m = replace(market, ignore_inflow_upto=max(market.ignore_inflow_upto, cleared))
        ladder = build_ladder(m, merge_levels(remove_cheapest(book, units), own), units, cost / units,
                              fair, hold_days)
        if not ladder or not ladder.tranches:
            continue
        plan = BuyPlan(units, cost, top, ladder)
        if plan.roi < min_margin or ladder.slow_units > 0.25 * units:
            continue
        if best is None or plan.profit > best.profit:
            best = plan
    return best
