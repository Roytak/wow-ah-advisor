"""DuckDB access.

DuckDB allows one read-write process OR many read-only processes per file. The
collector and the MCP server are separate processes, so every user opens the
database briefly, does its work and closes it; a locked database is retried.
Within one process (the collector's job threads) connections are serialized: DuckDB
refuses a read-only and a read-write connection to the same file at the same time.
"""
import contextlib
import csv
import logging
import os
import tempfile
import threading
import time

import duckdb

from . import config

log = logging.getLogger(__name__)

_in_process = threading.RLock()

SCHEMA = """
create table if not exists snapshots (
    snapshot_ts timestamptz primary key,  -- Blizzard Last-Modified
    fetched_at timestamptz not null,
    auctions integer not null,
    items integer not null,
    raw_file varchar not null
);
create table if not exists commodity_hourly (
    snapshot_ts timestamptz not null,
    item_id integer not null,
    min_price bigint not null,      -- copper
    total_qty bigint not null,
    listings integer not null,
    price_p10 bigint,               -- price reached after 10% of listed quantity
    primary key (item_id, snapshot_ts)
);
-- Auctions partly bought between two snapshots (remaining quantity). The API drops such an
-- auction from its snapshots within ~2 h although it stays on the AH, so its vanishing is
-- not a sale (see blizzard.SOLD_SQL).
create table if not exists commodity_partial (
    snapshot_ts timestamptz not null,  -- the later snapshot of the pair
    id bigint not null,
    item_id integer not null,
    unit_price bigint not null,
    quantity bigint not null,          -- left after the partial buy
    primary key (snapshot_ts, id)
);
create table if not exists commodity_sold_est (
    snapshot_ts timestamptz not null,  -- the later snapshot of the pair
    item_id integer not null,
    sold_qty bigint not null,          -- upper bound: a cancel at the bottom of the book looks like a sale
    primary key (item_id, snapshot_ts)
);
create table if not exists items (
    item_id integer primary key,
    name varchar,
    quality varchar,
    class_id integer,
    class_name varchar,
    subclass_id integer,
    subclass_name varchar,
    fetched_at timestamptz,
    status varchar                     -- ok | missing
);
create table if not exists tsm_commodities (
    item_id integer primary key,
    name varchar,
    market_value bigint,
    min_buyout bigint,
    recent bigint,
    historical bigint,
    updated_at timestamptz
);
create table if not exists tsm_region (
    item_id integer primary key,
    name varchar,
    market_value bigint,
    historical bigint,
    avg_sale_price bigint,
    sale_rate double,
    sold_per_day double,
    updated_at timestamptz
);
create table if not exists tsm_region_hist (
    day date not null,
    item_id integer not null,
    market_value bigint,
    avg_sale_price bigint,
    sale_rate double,
    sold_per_day double,
    primary key (item_id, day)
);
create table if not exists um_daily (
    item_id integer not null,
    day date not null,
    price bigint,
    quantity bigint,
    primary key (item_id, day)
);
create table if not exists um_backfill (
    item_id integer primary key,
    fetched_at timestamptz,
    status varchar                     -- ok | missing | error
);
create table if not exists kv (
    k varchar primary key,
    v varchar
);
create table if not exists item_expansion (
    item_id integer primary key,
    expansion_id integer not null      -- ItemSparse.ExpansionID: 11 = Midnight, <0 = unset
);
create table if not exists item_quality (
    item_id integer primary key,
    rank integer not null,             -- crafting quality: 1 = lowest
    ranks integer not null             -- 2 (Midnight: silver/gold) or 3 (DF/TWW)
);
create sequence if not exists purchase_seq;
create table if not exists purchases (
    id integer primary key default nextval('purchase_seq'),
    ts timestamptz not null default now(),
    item_id integer not null,
    quantity bigint not null,
    unit_price bigint not null,        -- copper
    note varchar
);
create sequence if not exists sale_seq;
create table if not exists sales (         -- sales logged by hand (log_sale)
    id integer primary key default nextval('sale_seq'),
    ts timestamptz not null default now(),
    item_id integer not null,
    quantity bigint not null,
    unit_price bigint not null,        -- copper, before the AH cut
    note varchar
);
-- Journalator addon log (trades.py), imported from the Mac with tools/sync_trades.sh.
-- ext_key is a hash of the record: re-importing the whole log is idempotent.
create table if not exists journal_invoices (
    ext_key varchar primary key,
    ts timestamptz not null,           -- when the AH mail was collected
    character varchar,
    realm varchar,
    kind varchar not null,             -- buyer | seller
    item_id integer,                   -- sale mails only name the item: resolved on import, null if unknown
    item_name varchar,
    quantity bigint not null,
    value bigint not null,             -- copper, total for `quantity`, before the AH cut
    deposit bigint,                    -- seller: deposit refunded
    consignment bigint,                -- seller: AH cut
    player varchar                     -- the other party
);
create table if not exists journal_postings (
    ext_key varchar primary key,
    ts timestamptz not null,
    character varchar,
    realm varchar,
    item_id integer,
    item_name varchar,
    quantity bigint not null,
    unit_price bigint,                 -- copper
    deposit bigint
);
create table if not exists journal_failures (
    ext_key varchar primary key,
    ts timestamptz not null,           -- when the returned items were collected
    character varchar,
    realm varchar,
    item_id integer,
    item_name varchar,
    quantity bigint not null,
    kind varchar                       -- cancelled | expired
);
-- Our auctions as the game client listed them (Syndicator addon, written on /reload or
-- logout). Positive evidence only: an auction listed here was on the AH at observed_at,
-- even when the API snapshot left it out; one missing here may still be listed.
create table if not exists own_auction_obs (
    observed_at timestamptz not null,  -- SavedVariables file time
    character varchar not null,
    auction_id bigint not null,
    item_id integer not null,
    quantity bigint not null,
    expires_at timestamptz,
    primary key (observed_at, auction_id)
);
create sequence if not exists rec_seq;
create table if not exists recommendations (  -- buy / skip calls, checked later (recs.py)
    rec_id integer primary key default nextval('rec_seq'),
    created_at timestamptz not null default now(),
    snapshot_ts timestamptz not null,  -- order book the plan was made from
    source varchar not null,           -- model | claude | user
    verdict varchar not null,          -- buy | skip
    item_id integer not null,
    reason varchar,
    horizon_hours double not null,
    buy_qty bigint not null,
    buy_up_to bigint,                  -- copper
    cost bigint not null,              -- copper, total
    plan varchar not null,             -- JSON [{price, qty, ahead, hours}], copper
    predicted_profit bigint,           -- copper
    confidence double,
    flags varchar,                     -- JSON list
    context varchar                    -- JSON: floor, fair, demand/h, params
);
create table if not exists rec_outcomes (     -- final evaluation once the horizon has passed
    rec_id integer primary key,
    evaluated_at timestamptz not null,
    outcome varchar not null           -- JSON, see recs.evaluate
);
"""


@contextlib.contextmanager
def connect(read_only: bool = False, timeout: float = 90.0):
    """Open the database, retrying while another process holds the lock."""
    with _in_process:
        config.DATA_DIR.mkdir(parents=True, exist_ok=True)
        if read_only and not config.DB_PATH.exists():
            with connect(read_only=False):
                pass
        deadline = time.monotonic() + timeout
        delay = 0.2
        while True:
            try:
                con = duckdb.connect(str(config.DB_PATH), read_only=read_only)
                break
            except duckdb.IOException as e:
                if "lock" not in str(e).lower() or time.monotonic() > deadline:
                    raise
                time.sleep(delay)
                delay = min(delay * 1.5, 2.0)
        try:
            con.execute("set TimeZone = 'UTC'")
            con.execute("set memory_limit = '2GB'")
            if not read_only:
                con.execute(SCHEMA)
            yield con
        finally:
            con.close()


def kv_get(con, key: str, default: str | None = None) -> str | None:
    row = con.execute("select v from kv where k = ?", [key]).fetchone()
    return row[0] if row else default


def kv_set(con, key: str, value: str) -> None:
    con.execute(
        "insert into kv values (?, ?) on conflict (k) do update set v = excluded.v",
        [key, value],
    )


def load_temp(con, name: str, columns: dict[str, str], rows: list[tuple]) -> None:
    """Load rows into temp table `name` in one statement (executemany is row-by-row slow)."""
    fd, path = tempfile.mkstemp(suffix=".csv", dir=config.DATA_DIR)
    try:
        with os.fdopen(fd, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(columns)
            w.writerows(rows)
        cols = ", ".join(f"'{k}': '{v}'" for k, v in columns.items())
        con.execute(
            f"create or replace temp table {name} as "
            f"select * from read_csv('{path}', header = true, columns = {{{cols}}}, nullstr = '')"
        )
    finally:
        os.unlink(path)
