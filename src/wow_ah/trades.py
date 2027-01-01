"""Own trades: Journalator import, hand-logged purchases/sales, open positions and realized profit.

Sources, combined per item:
- buys: `purchases` (log_purchase) + Journalator buyer invoices
- sales: `sales` (log_sale) + Journalator seller invoices

Journalator rows older than kv `trades_since` are ignored (test buys, trades already
logged by hand before Journalator was installed). Positions use average cost: open =
bought - sold, realized = net proceeds - sold units x average buy price.
"""
from __future__ import annotations

import bisect
import datetime as dt
from pathlib import Path

from . import config, db

CPG = config.COPPER_PER_GOLD
SINCE_KEY = "trades_since"
# commodity auctions run at most 48 h; a little slack for the snapshot lag
OWN_LOOKBACK = dt.timedelta(hours=50)


def _g(copper) -> float | None:
    return None if copper is None else round(copper / CPG, 2)


def set_since(con, since: dt.datetime) -> None:
    db.kv_set(con, SINCE_KEY, since.astimezone(dt.timezone.utc).isoformat())


def get_since(con) -> dt.datetime | None:
    v = db.kv_get(con, SINCE_KEY)
    return dt.datetime.fromisoformat(v) if v else None


def _count(con, table: str) -> int:
    return con.execute(f"select count(*) from {table}").fetchone()[0]


def _insert(con, sql: str, rows: list) -> None:
    if rows:  # executemany rejects an empty parameter list
        con.executemany(sql, rows)


def import_journalator(con, payload: dict) -> dict:
    """Store a `journalator.py` payload; already known records are skipped."""
    before = {t: _count(con, t) for t in ("journal_invoices", "journal_postings", "journal_failures")}
    _insert(con,
        """insert or ignore into journal_invoices
           values (?, to_timestamp(?), ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        [[r["key"], r["time"], r["character"], r["realm"], r["type"], r["item_id"], r["item_name"],
          r["count"], r["value"], r["deposit"], r["consignment"], r["player"]]
         for r in payload.get("invoices", [])],
    )
    _insert(con,
        "insert or ignore into journal_postings values (?, to_timestamp(?), ?, ?, ?, ?, ?, ?, ?)",
        [[r["key"], r["time"], r["character"], r["realm"], r["item_id"], r["item_name"],
          r["count"], r["unit_price"], r["deposit"]]
         for r in payload.get("postings", [])],
    )
    _insert(con,
        "insert or ignore into journal_failures values (?, to_timestamp(?), ?, ?, ?, ?, ?, ?)",
        [[r["key"], r["time"], r["character"], r["realm"], r["item_id"], r["item_name"],
          r["count"], r["type"]]
         for r in payload.get("failures", [])],
    )
    resolved = resolve_sales(con)
    out = {f"new_{t.removeprefix('journal_')}": _count(con, t) - n for t, n in before.items()}
    if payload.get("own_auctions"):
        out["new_own_auction_obs"] = import_own_auctions(con, payload["own_auctions"])
    unresolved = con.execute(
        "select count(*) from journal_invoices where kind = 'seller' and item_id is null"
    ).fetchone()[0]
    return out | {"sales_resolved_now": resolved, "sales_unresolved": unresolved}


def resolve_sales(con) -> int:
    """Give sale invoices an item ID. Sale mails only carry the item name, and crafting
    ranks share a name, so try in order: the latest own posting or returned auction of that
    name by the same character, the one item of that name we bought, the one item of that
    name in `items`."""
    rows = con.execute(
        "select ext_key, ts, character, item_name from journal_invoices "
        "where kind = 'seller' and item_id is null"
    ).fetchall()
    done = 0
    for key, ts, character, name in rows:
        hit = con.execute(
            """
            select item_id from (
              select item_id, ts from journal_postings
              where item_name = $1 and character is not distinct from $2 and item_id is not null and ts <= $3
              union all
              select item_id, ts from journal_failures
              where item_name = $1 and character is not distinct from $2 and item_id is not null and ts <= $3
            ) order by ts desc limit 1
            """,
            [name, character, ts],
        ).fetchone()
        if not hit:
            ids = con.execute(
                """
                select distinct item_id from (
                  select item_id from journal_invoices where kind = 'buyer' and item_name = $1 and item_id is not null
                  union all
                  select p.item_id from purchases p join items i using (item_id) where i.name = $1
                )
                """,
                [name],
            ).fetchall()
            if len(ids) != 1:
                ids = con.execute("select item_id from items where name = ?", [name]).fetchall()
            hit = ids[0] if len(ids) == 1 else None
        if hit:
            con.execute("update journal_invoices set item_id = ? where ext_key = ?", [hit[0], key])
            done += 1
    return done


def _trades_sql(since: dt.datetime | None) -> tuple[str, list]:
    since = since or dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)
    sql = """
    with buys as (
      select item_id, ts, quantity, quantity * unit_price as cost from purchases
      union all
      select item_id, ts, quantity, value from journal_invoices
      where kind = 'buyer' and item_id is not null and ts >= $1
    ), sells as (
      select item_id, ts, quantity, quantity * unit_price as gross,
             round(quantity * unit_price * $2) as cut from sales
      union all
      select item_id, ts, quantity, value, coalesce(consignment, 0) from journal_invoices
      where kind = 'seller' and item_id is not null and ts >= $1
    ), b as (
      select item_id, sum(quantity) bq, sum(cost) bc, min(ts) first_buy, max(ts) last_buy
      from buys group by 1
    ), s as (
      select item_id, sum(quantity) sq, sum(gross) sg, sum(cut) sc, max(ts) last_sale
      from sells group by 1
    )
    select item_id, coalesce(b.bq, 0), b.bc, b.first_buy, b.last_buy,
           coalesce(s.sq, 0), coalesce(s.sg, 0), coalesce(s.sc, 0), s.last_sale,
           coalesce(nullif(i.name, ''), '?') || coalesce(' R' || q.rank, '')
    from b full join s using (item_id)
    left join items i using (item_id)
    left join item_quality q using (item_id)
    order by item_id
    """
    return sql, [since, config.AH_CUT]


def positions(con) -> dict:
    """Per item: bought, sold, open quantity at average cost, realized profit."""
    since = get_since(con)
    sql, params = _trades_sql(since)
    items = []
    for (item_id, bq, bc, first_buy, last_buy, sq, sg, sc, last_sale, name) in con.execute(sql, params).fetchall():
        avg = bc / bq if bq else None
        matched = min(sq, bq)
        net = sg - sc
        realized = (net * matched / sq - matched * avg) if matched else 0.0
        items.append({
            "item_id": item_id,
            "name": name,
            "bought": int(bq),
            "avg_cost_c": avg,
            "sold": int(sq),
            "sold_net_c": net,
            "open": int(max(bq - sq, 0)),
            "realized_c": realized,
            # sold more than we logged buying (crafted, farmed, bought before logging)
            "sold_without_buy": int(max(sq - bq, 0)),
            "sold_without_buy_net_c": net * (sq - bq) / sq if sq > bq else 0.0,
            "first_buy": first_buy,
            "last_buy": last_buy,
            "last_sale": last_sale,
        })
    unresolved = con.execute(
        """select ts, character, item_name, quantity, value, consignment from journal_invoices
           where kind = 'seller' and item_id is null and ts >= ? order by ts""",
        [since or dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)],
    ).fetchall()
    return {"since": since, "items": items, "unresolved_sales": unresolved}


TIME_LEFT_RANK = {"SHORT": 0, "MEDIUM": 1, "LONG": 2, "VERY_LONG": 3}


def own_auctions(con, upto: dt.datetime,
                 still_listed: set[int] | frozenset = frozenset()) -> dict[int, tuple[int, int]]:
    """Auction IDs of our own postings: {auction_id: (item_id, unit_price)}.

    Snapshots carry no seller, so each Journalator posting of the last ~48 h is matched
    to an auction that first appears in one of the next two snapshots with the same item
    and unit price and at most the posted quantity (some may already have sold): the
    exact quantity first, else the largest. Each auction is matched once.

    Blizzard re-keys the remainder of a partly bought commodity auction: it vanishes and
    reappears under one or more new IDs at the same price. So when one of ours vanishes,
    new auctions of the same item and price, with no more time left and together no more
    units than it had, are taken as its continuation. Not for auctions in `still_listed`:
    the game client listed those later, so the snapshot only left them out (own_hidden)."""
    snaps = [(t, f) for t, f in con.execute(
        "select snapshot_ts, raw_file from snapshots where raw_file <> '' and snapshot_ts between ? and ? "
        "order by snapshot_ts",
        [upto - OWN_LOOKBACK - dt.timedelta(hours=3), upto],
    ).fetchall() if Path(f).exists()]
    posts = con.execute(
        """select ts, item_id, quantity, unit_price from journal_postings
           where item_id is not null and unit_price is not null and ts between ? and ?
           order by ts""",
        [upto - OWN_LOOKBACK, upto],
    ).fetchall()
    if not posts or len(snaps) < 2:
        return {}
    item_ids = sorted({p[1] for p in posts})
    times = [t for t, _ in snaps]
    new: dict[int, list] = {}

    def new_ids(i: int) -> list:
        """Auctions of our items in snapshot i that were not in snapshot i - 1."""
        if i not in new:
            new[i] = con.execute(
                f"""select c.id, c.item_id, c.unit_price, c.quantity, c.time_left
                    from read_parquet('{snaps[i][1]}') c anti join read_parquet('{snaps[i - 1][1]}') p using (id)
                    where c.item_id in (select unnest(?::integer[]))""",
                [item_ids],
            ).fetchall()
        return new[i]

    mine: dict[int, tuple[int, int]] = {}
    starts: dict[int, list] = {}  # snapshot index -> auctions first seen there
    for ts, item_id, qty, price in posts:
        first = bisect.bisect_right(times, ts)  # first snapshot taken after the posting
        for i in (first, first + 1):
            if not 1 <= i < len(snaps):
                continue
            cands = [(aid, q, tl) for aid, iid, p, q, tl in new_ids(i)
                     if iid == item_id and p == price and q <= qty and aid not in mine]
            if cands:
                aid, q, tl = max(cands, key=lambda c: (c[1] == qty, c[1]))
                mine[aid] = (item_id, price)
                starts.setdefault(i, []).append((aid, item_id, price, q, tl))
                break
    if not starts:
        return mine

    alive: dict[int, tuple] = {}  # aid -> (item, price, qty, time_left) in the previous snapshot
    for i in range(min(starts), len(snaps)):
        if alive:
            present = {aid: (q, tl) for aid, q, tl in con.execute(
                f"select id, quantity, time_left from read_parquet('{snaps[i][1]}') "
                "where id in (select unnest(?::bigint[]))",
                [list(alive)],
            ).fetchall()}
            nxt = {aid: (it, pr, *present[aid]) for aid, (it, pr, _, _) in alive.items() if aid in present}
            for aid, (item_id, price, qty, tl) in alive.items():
                if aid in present or aid in still_listed:
                    continue
                cands = sorted(((q, nid, ntl) for nid, iid, p, q, ntl in new_ids(i)
                                if iid == item_id and p == price and nid not in mine
                                and TIME_LEFT_RANK.get(ntl, 3) <= TIME_LEFT_RANK.get(tl, 3)), reverse=True)
                left = qty
                for q, nid, ntl in cands:
                    if q <= left:
                        mine[nid] = (item_id, price)
                        nxt[nid] = (item_id, price, q, ntl)
                        left -= q
            alive = nxt
        for aid, item_id, price, q, tl in starts.get(i, []):
            alive[aid] = (item_id, price, q, tl)
    return mine


def import_own_auctions(con, data: dict) -> int:
    """Store a `syndicator.py` observation: {"observed_at": epoch, "characters": {name: [...]}}."""
    n = _count(con, "own_auction_obs")
    _insert(con,
        "insert or ignore into own_auction_obs values (to_timestamp(?), ?, ?, ?, ?, to_timestamp(?))",
        [[data["observed_at"], ch, a["auction_id"], a["item_id"], a.get("quantity", 1), a.get("expires_at")]
         for ch, aucs in data.get("characters", {}).items() for a in aucs],
    )
    return _count(con, "own_auction_obs") - n


def recent_partial_ids(con, snap_ts: dt.datetime) -> set[int]:
    """Auctions partly bought within the lookback: the API drops them soon after."""
    return {r[0] for r in con.execute(
        "select distinct id from commodity_partial where snapshot_ts between ? and ?",
        [snap_ts - OWN_LOOKBACK, snap_ts],
    ).fetchall()}


def own_hidden(con, snap_ts: dt.datetime, raw_file: str,
               mine: dict[int, tuple[int, int]] | None = None) -> dict[int, tuple[int, int, int]]:
    """Our auctions still on the AH that the snapshot `raw_file` leaves out:
    {auction_id: (item_id, unit_price, quantity)}.

    The Blizzard API drops a partly bought auction from its snapshots within ~2 h while
    the game still lists it. Two sources:
    - Syndicator (own_auction_obs): listed at snap_ts if seen before it (and not expired)
      or after it while already in an earlier snapshot;
    - our matched auctions (`mine`) that were partly bought and then vanished.
    Units sold or returned (Journalator) after the last sighting before snap_ts are taken
    out. The price is the one it last had in a snapshot, else the Journalator posting."""
    rows = con.execute(
        """
        with obs as (
          select auction_id, item_id, quantity, expires_at, observed_at,
                 row_number() over (partition by auction_id
                                    order by observed_at > $1 desc, abs(epoch(observed_at) - epoch($1::timestamptz))) rn
          from own_auction_obs
          where observed_at between $1::timestamptz - $2::interval and $1::timestamptz + $2::interval
            and (expires_at is null or expires_at > $1))
        select auction_id, item_id, quantity, observed_at from obs where rn = 1
        """,
        [snap_ts, OWN_LOOKBACK],
    ).fetchall()
    known = {r[0] for r in rows}
    if mine:
        rows += [r for r in con.execute(
            """select id, any_value(item_id), arg_max(quantity, snapshot_ts), max(snapshot_ts)
               from commodity_partial where snapshot_ts between ? and ? and id in (select unnest(?::bigint[]))
               group by 1""",
            [snap_ts - OWN_LOOKBACK, snap_ts, list(mine)],
        ).fetchall() if r[0] not in known]
    if not rows:
        return {}
    ids = [r[0] for r in rows]
    visible_now = {r[0] for r in con.execute(
        f"select id from read_parquet('{raw_file}') where id in (select unnest(?::bigint[]))", [ids]
    ).fetchall()}
    rows = [r for r in rows if r[0] not in visible_now]
    if not rows:
        return {}
    files = [f for (f,) in con.execute(
        "select raw_file from snapshots where raw_file <> '' and snapshot_ts between ? and ?",
        [snap_ts - OWN_LOOKBACK, snap_ts],
    ).fetchall() if Path(f).exists()]
    last_price: dict[int, int] = {}
    if files:
        last_price = dict(con.execute(
            f"""select id, arg_max(unit_price, filename) from read_parquet([{', '.join(f"'{f}'" for f in files)}],
                filename = true) where id in (select unnest(?::bigint[])) group by 1""",
            [[r[0] for r in rows]],
        ).fetchall())
    out: dict[int, tuple[int, int, int]] = {}
    for aid, item_id, qty, observed in rows:
        price = last_price.get(aid)
        if observed > snap_ts and price is None:
            continue  # posted after the snapshot (never seen in one before it)
        if price is None:
            post = con.execute(
                """select unit_price from journal_postings where item_id = ? and quantity >= ?
                   and ts between ? and ? order by ts desc limit 1""",
                [item_id, qty, observed - OWN_LOOKBACK, observed],
            ).fetchone()
            if not post:
                continue
            price = post[0]
        if observed < snap_ts:
            # seen before the snapshot: take out what came back or sold since
            back = con.execute(
                """select coalesce(sum(quantity), 0) from (
                     select quantity from journal_invoices where kind = 'seller' and item_id = $1 and ts between $2 and $3
                     union all select quantity from journal_failures where item_id = $1 and ts between $2 and $3)""",
                [item_id, observed, snap_ts],
            ).fetchone()[0]
            qty -= min(qty, back)
        if qty > 0:
            out[aid] = (item_id, price, qty)
    return out


def alive_later(con, after: dt.datetime) -> dict[int, int]:
    """{auction_id: quantity} of our auctions the game client still listed after `after`
    (first observation after it): a vanished auction among them was not sold."""
    return dict(con.execute(
        """select auction_id, arg_min(quantity, observed_at) from own_auction_obs
           where observed_at > ? group by 1""",
        [after],
    ).fetchall())


def own_hidden_intervals(con, item_id: int, start: dt.datetime, end: dt.datetime) -> list[tuple[int, dt.datetime, dt.datetime]]:
    """[(unit_price, from, until)]: our auctions of `item_id` missing from the snapshots
    between the last one that showed them and the last time the game client listed them
    (its expiry if that was the character's latest observation)."""
    obs = con.execute(
        """with latest as (select character, max(observed_at) t from own_auction_obs group by 1)
           select o.auction_id,
                  max(case when o.observed_at = l.t then coalesce(o.expires_at, o.observed_at)
                           else o.observed_at end)
           from own_auction_obs o join latest l using (character)
           where o.item_id = ? and o.observed_at between ? and ? group by 1""",
        [item_id, start, end + OWN_LOOKBACK],
    ).fetchall()
    if not obs:
        return []
    snaps = [(t, f) for t, f in con.execute(
        "select snapshot_ts, raw_file from snapshots where raw_file <> '' and snapshot_ts between ? and ? order by 1",
        [start - OWN_LOOKBACK, end],
    ).fetchall() if Path(f).exists()]
    if not snaps:
        return []
    by_file = {f: t for t, f in snaps}
    seen = con.execute(
        f"""select id, filename, unit_price from read_parquet([{', '.join(f"'{f}'" for _, f in snaps)}],
            filename = true) where id in (select unnest(?::bigint[]))""",
        [[a for a, _ in obs]],
    ).fetchall()
    last: dict[int, tuple[dt.datetime, int]] = {}
    for aid, f, price in seen:
        t = by_file[f]
        if aid not in last or t > last[aid][0]:
            last[aid] = (t, price)
    return [(last[aid][1], last[aid][0], until) for aid, until in obs
            if aid in last and until > last[aid][0]]


def own_ledger(con, upto: dt.datetime) -> dict[int, dict[int, int]]:
    """Units we should still have listed per item and price, from the trade log alone:
    postings of the last ~48 h minus what came back by mail since. Sales take units from
    lots at their price, returned (cancelled / expired) units from the oldest lots.
    An upper bound until the mail is collected: it does not know about sales or expiries
    whose mail is still in the mailbox."""
    events = con.execute(
        """select ts, 0 k, item_id, quantity, unit_price from journal_postings
           where item_id is not null and unit_price is not null and ts between $1 and $2
           union all
           select ts, 1, item_id, quantity, value // quantity from journal_invoices
           where kind = 'seller' and item_id is not null and ts between $1 and $2
           union all
           select ts, 2, item_id, quantity, null from journal_failures
           where item_id is not null and ts between $1 and $2
           order by 1, 2""",
        [upto - dt.timedelta(days=7), upto],
    ).fetchall()
    lots: dict[int, list[list]] = {}  # item -> [[ts, price, qty]] oldest first
    for ts, kind, item_id, qty, price in events:
        q = lots.setdefault(item_id, [])
        if kind == 0:
            q.append([ts, price, qty])
            continue
        left = qty
        for lot in sorted(q, key=lambda lot: (lot[1] != price, lot[0])) if kind == 1 else q:
            take = min(left, lot[2])
            lot[2] -= take
            left -= take
            if not left:
                break
        lots[item_id] = [lot for lot in q if lot[2] > 0]
    out: dict[int, dict[int, int]] = {}
    for item_id, q in lots.items():
        for ts, price, qty in q:
            if ts >= upto - OWN_LOOKBACK:
                out.setdefault(item_id, {})
                out[item_id][price] = out[item_id].get(price, 0) + qty
    return out


def own_listings(con, raw_file: str, mine: dict[int, tuple[int, int]],
                 ledger: dict[int, dict[int, int]] | None = None,
                 hidden: dict[int, dict[int, int]] | None = None) -> dict[int, list[tuple[int, int]]]:
    """Our units in the snapshot `raw_file`: item_id -> [(unit_price, quantity)] ascending.
    Per price, the larger of the matched auctions and the trade-log ledger, at most what
    the snapshot lists at that price. Ledger units explained by `hidden` auctions (ours,
    left out of the snapshot) are not looked for in it."""
    tracked: dict[tuple[int, int], int] = {}
    if mine:
        for item_id, price, qty in con.execute(
            f"""select item_id, unit_price, sum(quantity) from read_parquet('{raw_file}')
                where id in (select unnest(?::bigint[])) group by all""",
            [list(mine)],
        ).fetchall():
            tracked[(item_id, price)] = int(qty)
    want = dict(tracked)
    for item_id, levels in (ledger or {}).items():
        for price, qty in levels.items():
            qty -= (hidden or {}).get(item_id, {}).get(price, 0)
            want[(item_id, price)] = max(want.get((item_id, price), 0), qty)
    if not want:
        return {}
    listed = {(i, p): int(q) for i, p, q in con.execute(
        f"""select item_id, unit_price, sum(quantity) from read_parquet('{raw_file}')
            where item_id in (select unnest(?::integer[])) group by all""",
        [sorted({i for i, _ in want})],
    ).fetchall()}
    out: dict[int, list[tuple[int, int]]] = {}
    for (item_id, price), qty in sorted(want.items()):
        q = min(qty, listed.get((item_id, price), 0))
        if q > 0:
            out.setdefault(item_id, []).append((price, q))
    return out


def recent_postings(con, item_id: int, after: dt.datetime | None, limit: int = 10) -> list[dict]:
    rows = con.execute(
        """select ts, character, quantity, unit_price from journal_postings
           where item_id = ? and ts >= coalesce(?, '1970-01-01'::timestamptz)
           order by ts desc limit ?""",
        [item_id, after, limit],
    ).fetchall()
    return [{"utc": ts.isoformat(), "character": c, "quantity": int(q), "unit_price_g": _g(p)}
            for ts, c, q, p in rows]


def summary(con) -> dict:
    """positions() in gold, for the MCP tools."""
    pos = positions(con)
    realized = []
    for it in pos["items"]:
        if it["sold"]:
            realized.append({
                "item_id": it["item_id"], "name": it["name"], "sold": it["sold"],
                "sold_net_g": _g(it["sold_net_c"]), "realized_profit_g": _g(it["realized_c"]),
                **({"sold_without_logged_buy": it["sold_without_buy"],
                    "its_net_g": _g(it["sold_without_buy_net_c"])} if it["sold_without_buy"] else {}),
                "last_sale_utc": it["last_sale"].isoformat() if it["last_sale"] else None,
            })
    return {
        "journalator_since_utc": pos["since"].isoformat() if pos["since"] else None,
        "realized": realized,
        "realized_total_g": _g(sum(it["realized_c"] for it in pos["items"])),
        "unresolved_sales": [
            {"utc": ts.isoformat(), "character": c, "item_name": n, "quantity": int(q),
             "net_g": _g(v - (cut or 0))}
            for ts, c, n, q, v, cut in pos["unresolved_sales"]
        ],
    }
