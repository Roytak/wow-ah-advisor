"""Blizzard Game Data API: commodity snapshots and item metadata."""
import datetime as dt
import email.utils
import logging
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

from . import config, db

log = logging.getLogger(__name__)

_token: tuple[str, float] | None = None


def _api() -> str:
    return f"https://{config.REGION}.api.blizzard.com"


def token(client: httpx.Client) -> str:
    global _token
    if _token and _token[1] > time.time() + 300:
        return _token[0]
    r = client.post(
        "https://oauth.battle.net/token",
        data={"grant_type": "client_credentials"},
        auth=(config.secret("blizzard_client_id"), config.secret("blizzard_client_secret")),
    )
    r.raise_for_status()
    d = r.json()
    _token = (d["access_token"], time.time() + d.get("expires_in", 3600))
    return _token[0]


def http_client() -> httpx.Client:
    return httpx.Client(
        timeout=httpx.Timeout(60.0, connect=15.0),
        headers={"User-Agent": config.USER_AGENT, "Accept-Encoding": "gzip"},
        follow_redirects=True,
    )


# --------------------------------------------------------------------------- commodities

def collect_commodities() -> str:
    """Fetch the region commodity snapshot if Blizzard has a new one and ingest it."""
    with db.connect(read_only=True) as con:
        last_mod = db.kv_get(con, "commodities_last_modified")
    with http_client() as client:
        headers = {"Authorization": f"Bearer {token(client)}"}
        if last_mod:
            headers["If-Modified-Since"] = last_mod
        r = client.get(
            f"{_api()}/data/wow/auctions/commodities",
            params={"namespace": f"dynamic-{config.REGION}"},
            headers=headers,
        )
        if r.status_code == 304:
            return "not modified"
        r.raise_for_status()
        last_modified = r.headers["Last-Modified"]
        snap_ts = email.utils.parsedate_to_datetime(last_modified).astimezone(dt.timezone.utc)
        with tempfile.NamedTemporaryFile(suffix=".json", dir=config.DATA_DIR, delete=False) as f:
            f.write(r.content)
            tmp = Path(f.name)
    try:
        n = ingest_snapshot(tmp, snap_ts, last_modified)
    finally:
        tmp.unlink(missing_ok=True)
    return f"ingested snapshot {snap_ts:%Y-%m-%d %H:%M} ({n} auctions)"


# Units sold between two snapshots. The commodity AH always sells the cheapest units first,
# so while an auction at price s stays listed from one snapshot to the next, nothing priced
# above s can have been bought: such auctions that vanished were cancelled or expired.
# Vanished auctions at or below the cheapest survivor count as sold (a cancel at the very
# bottom of the book still looks like a sale), as do partial fills and nothing that was
# about to expire (time_left SHORT). New units at the same item and price are netted against
# the vanished ones: only the difference was sold.
# The API drops a partly bought auction from its snapshots within ~2 h (of 15k partly
# bought auctions, 0.1 % were still in the snapshot two hours later, vs 94 % of untouched
# ones) while the game still lists it, so an auction partly bought in one of the two
# previous snapshot pairs (commodity_partial) that vanishes is not counted as sold; its
# bought part was counted when it was bought. For our own auctions the game client also
# tells (own_auction_obs, Syndicator): one it still listed later sold only what it lost.
SOLD_SQL = """
with p as (select * from read_parquet('{prev}')),
     c as (select * from read_parquet('{cur}')),
     kept as (select p.item_id, min(p.unit_price) s from p semi join c using (id) group by 1),
     alive as (select auction_id id, arg_min(quantity, observed_at) q from own_auction_obs
               where observed_at > $1::timestamptz group by 1),
     new as (select item_id, unit_price, sum(quantity) q from c anti join p using (id) group by all),
     gone as (
       select p.item_id, p.unit_price, sum(p.quantity - least(p.quantity, coalesce(a.q, 0))) q
       from p anti join c using (id)
       left join alive a using (id)
       left join kept using (item_id)
       where p.time_left <> 'SHORT' and (kept.s is null or p.unit_price <= kept.s)
         and p.id not in (select id from commodity_partial
                          where snapshot_ts < $1::timestamptz
                            and snapshot_ts >= $1::timestamptz - interval 150 minutes)
       group by all),
     gone_net as (
       select g.item_id, g.q - least(g.q, coalesce(n.q, 0)) q
       from gone g left join new n using (item_id, unit_price)),
     partial as (
       select p.item_id, p.quantity - c.quantity q from p join c using (id)
       where c.quantity < p.quantity)
select $1::timestamptz, item_id, sum(q)::bigint
from (select * from gone_net union all select * from partial)
group by item_id
having sum(q) > 0
"""


PARTIAL_SQL = """
select $1::timestamptz, c.id, c.item_id, c.unit_price, c.quantity
from read_parquet('{prev}') p join read_parquet('{cur}') c using (id)
where c.quantity < p.quantity
"""


def _snapshot_pair(con, f0: str, t1: dt.datetime, f1: str, replace: bool = False) -> None:
    """Partly bought auctions and the sold estimate between two consecutive snapshots."""
    if replace:
        con.execute("delete from commodity_partial where snapshot_ts = ?", [t1])
        con.execute("delete from commodity_sold_est where snapshot_ts = ?", [t1])
    con.execute("insert into commodity_partial " + PARTIAL_SQL.format(prev=f0, cur=f1), [t1])
    con.execute("insert into commodity_sold_est " + SOLD_SQL.format(prev=f0, cur=f1), [t1])


def rebuild_sold_est(con=None, since: dt.datetime | None = None) -> str:
    """Recompute commodity_sold_est for every snapshot pair (ending after `since`) whose
    raw files are still kept."""
    if con is None:
        with db.connect() as con:
            return rebuild_sold_est(con, since)
    done = 0
    snaps = con.execute("select snapshot_ts, raw_file from snapshots order by snapshot_ts").fetchall()
    for (t0, f0), (t1, f1) in zip(snaps, snaps[1:]):
        if since and t1 <= since:
            continue
        if not (f0 and f1 and Path(f0).exists() and Path(f1).exists()):
            continue
        if t1 - t0 > dt.timedelta(hours=2, minutes=30):
            continue
        con.execute("begin")
        _snapshot_pair(con, f0, t1, f1, replace=True)
        con.execute("commit")
        done += 1
    return f"rebuilt the sold estimate of {done} snapshot pairs"


def ingest_snapshot(json_path: Path, snap_ts: dt.datetime, last_modified: str) -> int:
    config.RAW_DIR.mkdir(parents=True, exist_ok=True)
    raw_file = config.RAW_DIR / f"{snap_ts:%Y%m%dT%H%M%S}.parquet"
    with db.connect() as con:
        if con.execute("select 1 from snapshots where snapshot_ts = ?", [snap_ts]).fetchone():
            db.kv_set(con, "commodities_last_modified", last_modified)
            return 0
        con.execute(
            f"""
            copy (
              select a.id::bigint id, a.item.id::integer item_id,
                     a.quantity::bigint quantity, a.unit_price::bigint unit_price,
                     a.time_left::varchar time_left
              from (
                select unnest(auctions) a
                from read_json('{json_path}', maximum_object_size = 500000000,
                  columns = {{auctions: 'STRUCT(id BIGINT, item STRUCT(id BIGINT), quantity BIGINT,
                                                unit_price BIGINT, time_left VARCHAR)[]'}})
              )
            ) to '{raw_file}' (format parquet, compression zstd)
            """
        )
        cur = f"read_parquet('{raw_file}')"
        n_auctions, n_items = con.execute(f"select count(*), count(distinct item_id) from {cur}").fetchone()
        con.execute("begin")
        con.execute(
            f"""
            insert into commodity_hourly
            with s as (
              select item_id, unit_price, quantity,
                     sum(quantity) over (partition by item_id order by unit_price
                                         rows unbounded preceding) cum,
                     sum(quantity) over (partition by item_id) tot
              from {cur})
            select ?::timestamptz, item_id, min(unit_price), max(tot), count(*),
                   min(unit_price) filter (where cum >= 0.1 * tot)
            from s group by item_id
            """,
            [snap_ts],
        )
        prev = con.execute(
            "select snapshot_ts, raw_file from snapshots where snapshot_ts < ? order by snapshot_ts desc limit 1",
            [snap_ts],
        ).fetchone()
        if prev and Path(prev[1]).exists() and (snap_ts - prev[0]) <= dt.timedelta(hours=2, minutes=30):
            _snapshot_pair(con, prev[1], snap_ts, str(raw_file))
        con.execute(
            "insert into snapshots values (?, now(), ?, ?, ?)",
            [snap_ts, n_auctions, n_items, str(raw_file)],
        )
        db.kv_set(con, "commodities_last_modified", last_modified)
        con.execute("commit")
    return n_auctions


def prune_raw() -> str:
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=config.RAW_RETENTION_DAYS)
    removed = 0
    with db.connect() as con:
        rows = con.execute(
            "select snapshot_ts, raw_file from snapshots where snapshot_ts < ? and raw_file <> ''", [cutoff]
        ).fetchall()
        for ts, f in rows:
            Path(f).unlink(missing_ok=True)
            con.execute("update snapshots set raw_file = '' where snapshot_ts = ?", [ts])
            removed += 1
    return f"pruned {removed} raw snapshots"


# --------------------------------------------------------------------------- item metadata

def collect_item_metadata(max_items: int = 4000) -> str:
    """Fetch name/class/subclass for commodity items we have not seen yet."""
    with db.connect(read_only=True) as con:
        todo = [
            r[0]
            for r in con.execute(
                """
                select distinct h.item_id from commodity_hourly h
                left join items i using (item_id)
                where i.item_id is null
                   or (i.status = 'error' and i.fetched_at < now() - interval 1 day)
                limit ?
                """,
                [max_items],
            ).fetchall()
        ]
    if not todo:
        return "items up to date"

    with http_client() as client:
        tok = token(client)

        def fetch(item_id: int):
            for attempt in range(4):
                try:
                    r = client.get(
                        f"{_api()}/data/wow/item/{item_id}",
                        params={"namespace": f"static-{config.REGION}", "locale": config.LOCALE},
                        headers={"Authorization": f"Bearer {tok}"},
                    )
                except httpx.HTTPError:
                    time.sleep(1 + attempt)
                    continue
                if r.status_code == 404:
                    return (item_id, None, None, None, None, None, None, "missing")
                if r.status_code == 429 or r.status_code >= 500:
                    time.sleep(1 + attempt * 2)
                    continue
                r.raise_for_status()
                d = r.json()
                return (
                    item_id,
                    d.get("name"),
                    (d.get("quality") or {}).get("type"),
                    (d.get("item_class") or {}).get("id"),
                    (d.get("item_class") or {}).get("name"),
                    (d.get("item_subclass") or {}).get("id"),
                    (d.get("item_subclass") or {}).get("name"),
                    "ok",
                )
            return (item_id, None, None, None, None, None, None, "error")

        with ThreadPoolExecutor(max_workers=8) as pool:
            rows = list(pool.map(fetch, todo))

    with db.connect() as con:
        db.load_temp(con, "_items", {
            "item_id": "INTEGER", "name": "VARCHAR", "quality": "VARCHAR", "class_id": "INTEGER",
            "class_name": "VARCHAR", "subclass_id": "INTEGER", "subclass_name": "VARCHAR", "status": "VARCHAR",
        }, rows)
        con.execute(
            """
            insert into items select item_id, name, quality, class_id, class_name, subclass_id,
                                     subclass_name, now(), status from _items
            on conflict (item_id) do update set name = excluded.name, quality = excluded.quality,
              class_id = excluded.class_id, class_name = excluded.class_name,
              subclass_id = excluded.subclass_id, subclass_name = excluded.subclass_name,
              fetched_at = excluded.fetched_at, status = excluded.status
            """
        )
    ok = sum(1 for r in rows if r[-1] == "ok")
    return f"items: fetched {ok}/{len(rows)}"
