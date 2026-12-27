"""TradeSkillMaster public CSV data (no key; download each file at most once per update)."""
import logging
import tempfile
from pathlib import Path

from . import config, db
from .blizzard import http_client

log = logging.getLogger(__name__)

BASE = "https://public-data.tradeskillmaster.com/retail"


def _download(kind: str, url: str) -> Path | None:
    with db.connect(read_only=True) as con:
        etag = db.kv_get(con, f"tsm_etag_{kind}")
    headers = {"If-None-Match": etag} if etag else {}
    with http_client() as client:
        r = client.get(url, headers=headers)
    if r.status_code == 304:
        return None
    r.raise_for_status()
    with tempfile.NamedTemporaryFile(suffix=".csv", dir=config.DATA_DIR, delete=False) as f:
        f.write(r.content)
    path = Path(f.name)
    path.with_suffix(".etag").write_text(r.headers.get("ETag", ""))
    return path


def collect_commodities() -> str:
    path = _download("commodities", f"{BASE}/{config.REGION}/commodities.csv")
    if path is None:
        return "tsm commodities not modified"
    try:
        with db.connect() as con:
            con.execute("begin")
            con.execute("delete from tsm_commodities")
            con.execute(
                f"""
                insert into tsm_commodities
                select itemId, name, marketValue, minBuyout, recent, historical, updatedAt
                from read_csv('{path}', header = true, auto_detect = true)
                """
            )
            db.kv_set(con, "tsm_etag_commodities", path.with_suffix(".etag").read_text())
            con.execute("commit")
            n = con.execute("select count(*) from tsm_commodities").fetchone()[0]
    finally:
        path.unlink(missing_ok=True)
        path.with_suffix(".etag").unlink(missing_ok=True)
    return f"tsm commodities: {n} rows"


def collect_region() -> str:
    path = _download("region", f"{BASE}/{config.REGION}/region/items.csv")
    if path is None:
        return "tsm region not modified"
    try:
        with db.connect() as con:
            con.execute("begin")
            con.execute("delete from tsm_region")
            con.execute(
                f"""
                insert into tsm_region
                select itemId, name, marketValue, historical, avgSalePrice, saleRate, soldPerDay, updatedAt
                from read_csv('{path}', header = true, auto_detect = true)
                """
            )
            con.execute(
                """
                insert into tsm_region_hist
                select updated_at::date, item_id, market_value, avg_sale_price, sale_rate, sold_per_day
                from tsm_region
                on conflict (item_id, day) do update set market_value = excluded.market_value,
                  avg_sale_price = excluded.avg_sale_price, sale_rate = excluded.sale_rate,
                  sold_per_day = excluded.sold_per_day
                """
            )
            db.kv_set(con, "tsm_etag_region", path.with_suffix(".etag").read_text())
            con.execute("commit")
            n = con.execute("select count(*) from tsm_region").fetchone()[0]
    finally:
        path.unlink(missing_ok=True)
        path.with_suffix(".etag").unlink(missing_ok=True)
    return f"tsm region: {n} rows"
