"""Entry point: `wow-ah serve | mcp | run <job> | buy <gold>`."""
import argparse
import json
import logging
import signal
import sys
import threading
import time

from . import blizzard, config, db, gamedata, scoring, tsm, undermine

log = logging.getLogger("wow_ah")

# name -> (function, interval seconds)
JOBS = {
    "commodities": (blizzard.collect_commodities, 5 * 60),
    "tsm_commodities": (tsm.collect_commodities, 30 * 60),
    "tsm_region": (tsm.collect_region, 60 * 60),
    "items": (blizzard.collect_item_metadata, 30 * 60),
    "undermine": (undermine.backfill, 60 * 60),
    "prune": (blizzard.prune_raw, 24 * 60 * 60),
    "gamedata": (gamedata.collect, 6 * 60 * 60),
}
# long-running, network-bound jobs get their own thread so they never delay snapshots
LANES = {
    "main": ["commodities", "tsm_commodities", "tsm_region", "prune"],
    "background": ["items", "gamedata", "undermine"],
}


def run_job(name: str) -> None:
    fn = JOBS[name][0]
    t0 = time.monotonic()
    try:
        result = fn()
        log.info("%s: %s (%.1fs)", name, result, time.monotonic() - t0)
    except Exception:
        log.exception("%s failed", name)


def serve() -> None:
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    with db.connect():
        pass  # create schema
    log.info("collector started (region=%s, data=%s)", config.REGION, config.DATA_DIR)

    def lane(names: list[str]) -> None:
        last: dict[str, float] = {}
        while not stop.is_set():
            for name in names:
                if stop.is_set():
                    return
                if time.monotonic() - last.get(name, -1e9) >= JOBS[name][1]:
                    last[name] = time.monotonic()
                    run_job(name)
            stop.wait(30)

    threads = [threading.Thread(target=lane, args=(names,), name=n, daemon=True) for n, names in LANES.items()]
    for t in threads:
        t.start()
    while not stop.is_set():
        stop.wait(1)
    log.info("collector stopping")
    for t in threads:
        t.join(timeout=20)


def main() -> None:
    p = argparse.ArgumentParser(prog="wow-ah")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve", help="run the collector loop")
    sub.add_parser("mcp", help="MCP server on stdio")
    r = sub.add_parser("run", help="run one collector job now")
    r.add_argument("job", choices=list(JOBS))
    b = sub.add_parser("buy", help="print a buy list")
    b.add_argument("budget_gold", type=float)
    b.add_argument("--min-margin", type=float, default=0.05)
    b.add_argument("--expansion", action="append", help="e.g. midnight, tww (repeatable)")
    b.add_argument("--quality", action="append", help="crafting rank: 1, 2, gold, silver (repeatable)")
    args = p.parse_args()

    config.setup_logging()
    if args.cmd == "serve":
        serve()
    elif args.cmd == "mcp":
        from .mcp_server import main as mcp_main
        logging.getLogger().setLevel(logging.WARNING)
        mcp_main()
    elif args.cmd == "run":
        run_job(args.job)
    elif args.cmd == "buy":
        with db.connect(read_only=True) as con:
            json.dump(scoring.buy_list(con, args.budget_gold, args.min_margin,
                                       expansions=args.expansion, quality=args.quality), sys.stdout, indent=2, default=str)
            print()
