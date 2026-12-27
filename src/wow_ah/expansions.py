"""Item -> expansion mapping from the game's ItemSparse table (ExpansionID column).

Blizzard's Game Data API has no expansion field, so we take the client DB2 export from
wago.tools (one ~50 MB CSV, re-downloaded only when the game build changes).
"""
import logging
import re
import tempfile
from pathlib import Path

from . import config, db
from .blizzard import http_client

log = logging.getLogger(__name__)

URL = "https://wago.tools/db2/ItemSparse/csv?product=wow"

EXPANSIONS = {
    0: "Classic",
    1: "The Burning Crusade",
    2: "Wrath of the Lich King",
    3: "Cataclysm",
    4: "Mists of Pandaria",
    5: "Warlords of Draenor",
    6: "Legion",
    7: "Battle for Azeroth",
    8: "Shadowlands",
    9: "Dragonflight",
    10: "The War Within",
    11: "Midnight",
    12: "The Last Titan",
}
ALIASES = {
    "vanilla": 0, "classic": 0, "tbc": 1, "bc": 1, "burning crusade": 1, "wotlk": 2, "wrath": 2,
    "cata": 3, "mop": 4, "pandaria": 4, "wod": 5, "draenor": 5, "bfa": 7, "sl": 8, "df": 9,
    "tww": 10, "war within": 10, "mn": 11, "tlt": 12, "last titan": 12,
}


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", s.lower()).strip()


def parse(names: list[str | int], current: int | None = None) -> set[int]:
    """["midnight", "tww", 9, "current"] -> {11, 10, 9, current}. Raises ValueError on unknown names."""
    lookup = {_norm(v): k for k, v in EXPANSIONS.items()} | ALIASES
    out = set()
    for n in names:
        s = _norm(str(n))
        if s.isdigit():
            out.add(int(s))
        elif s in ("current", "latest", "current expansion") and current is not None:
            out.add(current)
        elif s in lookup:
            out.add(lookup[s])
        elif s.startswith("the ") and s[4:] in lookup:
            out.add(lookup[s[4:]])
        else:
            raise ValueError(f"unknown expansion {n!r}; known: {', '.join(EXPANSIONS.values())}")
    return out


def name(expansion_id: int | None) -> str | None:
    return EXPANSIONS.get(expansion_id) if expansion_id is not None else None


def current_expansion(con) -> int | None:
    """Newest expansion with real commodity trade."""
    row = con.execute(
        """select max(e.expansion_id) from item_expansion e join tsm_region r using (item_id)
           where r.sold_per_day >= 1000"""
    ).fetchone()
    return row[0] if row else None


def collect() -> str:
    with db.connect(read_only=True) as con:
        have = db.kv_get(con, "itemsparse_file")
    with http_client() as client:
        head = client.head(URL)
        head.raise_for_status()
        fname = re.search(r'filename="?([^";]+)', head.headers.get("content-disposition", ""))
        fname = fname.group(1) if fname else ""
        if fname and fname == have:
            return f"expansions up to date ({fname})"
        with tempfile.NamedTemporaryFile(suffix=".csv", dir=config.DATA_DIR, delete=False) as f:
            with client.stream("GET", URL) as r:
                r.raise_for_status()
                for chunk in r.iter_bytes():
                    f.write(chunk)
        path = Path(f.name)
    try:
        with db.connect() as con:
            con.execute("begin")
            con.execute("delete from item_expansion")
            con.execute(
                """insert into item_expansion
                   select ID::integer, ExpansionID::integer
                   from read_csv(?, header = true, all_varchar = true)
                   where ExpansionID is not null""",
                [str(path)],
            )
            n = con.execute("select count(*) from item_expansion").fetchone()[0]
            db.kv_set(con, "itemsparse_file", fname)
            con.execute("commit")
    finally:
        path.unlink(missing_ok=True)
    return f"expansions: {n} items from {fname or 'ItemSparse'}"
