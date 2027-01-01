"""Undermine Exchange: daily commodity price history (personal-use API key).

Budget: 3,000 points per sliding hour; a gzipped daily commodity call costs 3.
The job stops when the server-reported remaining budget gets low, so it never
exceeds the limit and simply continues in the next run.
"""
import logging
import time

import httpx

from . import config, db
from .blizzard import http_client

log = logging.getLogger(__name__)

API = "https://api.undermine.exchange"
RESERVE_POINTS = 150          # leave headroom for ad-hoc calls
REFRESH_AFTER_DAYS = 14       # re-fetch to cover any gaps in our own collection


def backfill(max_requests: int = 900) -> str:
    with db.connect(read_only=True) as con:
        todo = [
            r[0]
            for r in con.execute(
                f"""
                with ids as (
                  select item_id from tsm_commodities
                  union select item_id from commodity_hourly
                    where snapshot_ts = (select max(snapshot_ts) from snapshots))
                select ids.item_id
                from ids
                left join um_backfill b using (item_id)
                left join tsm_region r using (item_id)
                where b.item_id is null
                   or (b.status = 'error')
                   or (b.status = 'ok' and b.fetched_at < now() - interval {REFRESH_AFTER_DAYS} day)
                order by (b.item_id is not null), coalesce(r.sold_per_day, 0) desc
                limit ?
                """,
                [max_requests],
            ).fetchall()
        ]
    if not todo:
        return "undermine backfill complete"

    try:
        key = config.secret("undermine_api_key")
    except OSError:
        return "skipped: no undermine_api_key (optional)"
    rows: list[tuple] = []
    status: list[tuple] = []
    done = 0
    with http_client() as client:
        client.headers["Authorization"] = f"ApiKey {key}"
        for item_id in todo:
            try:
                r = client.get(f"{API}/v1/region/{config.REGION}/commodities/{item_id}/daily.json")
            except httpx.HTTPError as e:
                log.warning("undermine %s: %s", item_id, e)
                status.append((item_id, "error"))
                continue
            remaining = int(r.headers.get("ratelimit-remaining", "1000"))
            if r.status_code == 429:
                log.info("undermine rate limited; stopping this run")
                break
            if r.status_code == 404:
                status.append((item_id, "missing"))
            elif r.status_code != 200:
                status.append((item_id, "error"))
            else:
                for d in r.json()["result"].get("daily", []):
                    rows.append((item_id, d["day"], d.get("price"), d.get("quantity")))
                status.append((item_id, "ok"))
            done += 1
            if len(status) >= 100:
                _flush(rows, status)
                rows, status = [], []
            if remaining < RESERVE_POINTS:
                log.info("undermine budget low (%s left); stopping this run", remaining)
                break
            time.sleep(0.3)
    _flush(rows, status)
    return f"undermine: fetched {done} items, {len(todo) - done} deferred"


def _flush(rows, status):
    if not status:
        return
    with db.connect() as con:
        con.execute("begin")
        if rows:
            db.load_temp(con, "_um", {"item_id": "INTEGER", "day": "DATE", "price": "BIGINT", "quantity": "BIGINT"}, rows)
            con.execute(
                """insert into um_daily select * from _um
                   on conflict (item_id, day) do update set price = excluded.price, quantity = excluded.quantity"""
            )
        db.load_temp(con, "_umb", {"item_id": "INTEGER", "status": "VARCHAR"}, status)
        con.execute(
            """insert into um_backfill select item_id, now(), status from _umb
               on conflict (item_id) do update set fetched_at = excluded.fetched_at, status = excluded.status"""
        )
        con.execute("commit")
