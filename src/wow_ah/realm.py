"""Realm (non-commodity) auction house: recipes, gear, pets and other items sold per auction.

Commodities are region-wide and collected hourly; everything else is listed per connected
realm. This module fetches a realm's auctions on demand from the Blizzard API (no storage)
and summarizes one item, next to TSM's region-wide sale stats from the database.
"""
from __future__ import annotations

import statistics
import time
from collections import defaultdict

import httpx

from . import blizzard, config
from .scoring import gold

_CACHE_SECONDS = 15 * 60
_realm_ids: dict[str, int] = {}
_auctions: dict[int, tuple[float, str | None, list[dict]]] = {}


def _get(client: httpx.Client, path: str, **params) -> httpx.Response:
    r = client.get(
        f"{blizzard._api()}{path}",
        params=params,
        headers={"Authorization": f"Bearer {blizzard.token(client)}"},
        timeout=httpx.Timeout(180.0, connect=15.0),
    )
    r.raise_for_status()
    return r


def connected_realm_id(client: httpx.Client, slug: str) -> int:
    slug = slug.strip().lower().replace(" ", "-").replace("'", "")
    if slug not in _realm_ids:
        d = _get(client, "/data/wow/search/connected-realm",
                 namespace=f"dynamic-{config.REGION}", **{"realms.slug": slug}).json()
        if not d.get("results"):
            raise LookupError(f"no {config.REGION.upper()} realm with slug {slug!r}")
        _realm_ids[slug] = d["results"][0]["data"]["id"]
    return _realm_ids[slug]


def realm_auctions(client: httpx.Client, realm_id: int) -> tuple[str | None, list[dict]]:
    """All non-commodity auctions of a connected realm (cached for 15 minutes)."""
    hit = _auctions.get(realm_id)
    if hit and hit[0] > time.time() - _CACHE_SECONDS:
        return hit[1], hit[2]
    r = _get(client, f"/data/wow/connected-realm/{realm_id}/auctions",
             namespace=f"dynamic-{config.REGION}")
    data = (r.headers.get("last-modified"), r.json().get("auctions", []))
    _auctions[realm_id] = (time.time(), *data)
    return data


def search_item_ids(client: httpx.Client, name: str) -> dict[int, str]:
    """Item IDs whose name contains `name`, from the Blizzard item search."""
    d = _get(client, "/data/wow/search/item", namespace=f"static-{config.REGION}",
             _pageSize=50, **{"name.en_US": name}).json()
    out = {}
    for x in d.get("results", []):
        names = x["data"].get("name") or {}
        out[x["data"]["id"]] = names.get(config.LOCALE) or names.get("en_US") or ""
    return out


def resolve(con, client: httpx.Client, item: str | int) -> list[tuple[int, str]]:
    """Name or ID -> [(item_id, name)], exact name first. Uses the TSM region table (every
    item traded in the region) and falls back to the Blizzard item search."""
    if isinstance(item, int) or str(item).strip().isdigit():
        iid = int(item)
        row = con.execute("select name from tsm_region where item_id = ?", [iid]).fetchone()
        return [(iid, row[0] if row else None)]
    q = str(item).strip()
    rows = con.execute(
        """select item_id, name from tsm_region where name ilike ?
           order by (lower(name) = lower(?)) desc, sold_per_day desc nulls last limit 20""",
        [f"%{q}%", q],
    ).fetchall()
    if not rows:
        rows = sorted(search_item_ids(client, q).items(), key=lambda r: r[1].lower() != q.lower())
    exact = [r for r in rows if r[1] and r[1].lower() == q.lower()]
    return exact[:1] if exact else rows


def summarize_listings(auctions: list[dict], item_id: int, max_levels: int = 12) -> dict:
    """Group one item's auctions by buyout price (copper in, gold out)."""
    mine = [a for a in auctions if a.get("item", {}).get("id") == item_id]
    levels: dict[int, list[int]] = defaultdict(lambda: [0, 0])
    bids = []
    for a in mine:
        if a.get("buyout"):
            lv = levels[a["buyout"] // max(a.get("quantity", 1), 1)]
            lv[0] += 1
            lv[1] += a.get("quantity", 1)
        elif a.get("bid"):
            bids.append(a["bid"])
    ladder = sorted(levels.items())
    variants = {tuple(sorted(a["item"].get("bonus_lists", []))) for a in mine}
    out = {
        "auctions": len(mine),
        "units": sum(a.get("quantity", 1) for a in mine),
        "lowest_buyout_g": gold(ladder[0][0]) if ladder else None,
        "buyout_levels": [
            {"price_g": gold(p), "auctions": n, "units": u} for p, (n, u) in ladder[:max_levels]
        ],
        "bid_only_auctions": len(bids),
    }
    if len(variants) > 1:
        out["variants_note"] = (f"{len(variants)} bonus-list variants (item level, sockets...); "
                                "prices mix them")
    return out


def realm_item(con, item: str | int, realm: str | None = None) -> dict:
    realm = realm or config.HOME_REALM
    with blizzard.http_client() as client:
        matches = resolve(con, client, item)
        if not matches:
            return {"error": f"no item matching {item!r}"}
        if len(matches) > 1:
            return {"ambiguous": [{"item_id": i, "name": n} for i, n in matches]}
        item_id, name = matches[0]
        try:
            rid = connected_realm_id(client, realm)
        except LookupError as e:
            return {"error": str(e)}
        last_modified, auctions = realm_auctions(client, rid)

    out = {
        "item_id": item_id,
        "name": name,
        "realm": realm,
        "connected_realm_id": rid,
        "snapshot": last_modified,
        "listings": summarize_listings(auctions, item_id),
    }
    tsm = con.execute(
        """select market_value, historical, avg_sale_price, sale_rate, sold_per_day, updated_at
           from tsm_region where item_id = ?""",
        [item_id],
    ).fetchone()
    if tsm:
        hist = [r[0] for r in con.execute(
            """select avg_sale_price from tsm_region_hist
               where item_id = ? and day >= current_date - 30 and avg_sale_price > 0""",
            [item_id],
        ).fetchall()]
        out["tsm_region"] = {
            "avg_sale_price_g": gold(tsm[2]),
            "avg_sale_price_30d_median_g": gold(int(statistics.median(hist))) if hist else None,
            "market_value_g": gold(tsm[0]),
            "historical_g": gold(tsm[1]),
            "sale_rate": tsm[3],
            "sold_per_day_per_realm": tsm[4],
            "updated": str(tsm[5]),
            "how_to_read": ("avg_sale_price is what buyers actually paid (region average); "
                            "market_value is what it is usually listed at. sale_rate = share "
                            "of listings that sell; sold_per_day is per realm."),
        }
    return out
