"""Game client data the Blizzard API lacks, from wago.tools DB2 CSV exports.

- expansion per item: ItemSparse.ExpansionID (~50 MB CSV)
- crafting quality rank per item: ModifiedCraftingItem.CraftingQualityID -> CraftingQuality.
  Each quality is a separate item ID with the same name (e.g. Arcanoweave R1 / R2).
Re-downloaded only when the game build changes.
"""
import logging
import re
import tempfile
from pathlib import Path

from . import config, db
from .blizzard import http_client

log = logging.getLogger(__name__)

BASE = "https://wago.tools/db2"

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


def quality_label(rank: int | None, ranks: int | None) -> str | None:
    """2-tier (Midnight): R1 silver, R2 gold. 3-tier (DF/TWW): R1 bronze, R2 silver, R3 gold."""
    if not rank:
        return None
    colours = {2: {1: "silver", 2: "gold"}, 3: {1: "bronze", 2: "silver", 3: "gold"}}.get(ranks, {})
    colour = colours.get(rank)
    return f"R{rank} of {ranks}" + (f" ({colour})" if colour else "")


QUALITY_WORDS = {"top": 0, "gold": 0, "highest": 0, "best": 0, "silver": -1, "bronze": -2}


def quality_matches(rank: int | None, ranks: int | None, wanted: list[str | int]) -> bool:
    """wanted: ranks (1, 2, "r2") or words: "gold"/"top" = highest rank, "silver", "bronze"."""
    if not rank or not ranks:
        return False
    for w in wanted:
        s = _norm(str(w)).replace("rank", "").replace(" ", "").lstrip("rq")
        if s.isdigit() and int(s) == rank:
            return True
        word = _norm(str(w))
        if word in QUALITY_WORDS and rank == ranks + QUALITY_WORDS[word]:
            return True
    return False


_RANK_TOKEN = re.compile(r"\b(?:r|q|rank\s*|tier\s*)([1-5])\b|\b(gold|silver|bronze)\b", re.I)


def split_rank(query: str) -> tuple[str, str | None]:
    """'Arcanoweave R2' -> ('Arcanoweave', '2'); 'gold arcanoweave' -> ('arcanoweave', 'gold')."""
    m = _RANK_TOKEN.search(query)
    if not m:
        return query.strip(), None
    rest = (query[:m.start()] + query[m.end():]).strip(" -,()")
    return re.sub(r"\s+", " ", rest), (m.group(1) or m.group(2).lower())


def _fetch(client, table: str, path: Path) -> str:
    with client.stream("GET", f"{BASE}/{table}/csv?product=wow") as r:
        r.raise_for_status()
        fname = re.search(r'filename="?([^";]+)', r.headers.get("content-disposition", ""))
        with open(path, "wb") as f:
            for chunk in r.iter_bytes():
                f.write(chunk)
    return fname.group(1) if fname else table


def collect() -> str:
    """Expansion + crafting quality per item; re-downloaded only when the game build changes."""
    with db.connect(read_only=True) as con:
        have = db.kv_get(con, "gamedata_build")
    tmp = Path(tempfile.mkdtemp(dir=config.DATA_DIR))
    try:
        with http_client() as client:
            head = client.head(f"{BASE}/ItemSparse/csv?product=wow")
            head.raise_for_status()
            build = re.search(r"ItemSparse\.([\d.]+)\.csv", head.headers.get("content-disposition", ""))
            build = build.group(1) if build else ""
            if build and build == have:
                return f"game data up to date ({build})"
            files = {t: tmp / f"{t}.csv" for t in ("ItemSparse", "ModifiedCraftingItem", "CraftingQuality")}
            for t, p in files.items():
                _fetch(client, t, p)
        with db.connect() as con:
            con.execute("begin")
            con.execute("delete from item_expansion")
            con.execute(
                """insert into item_expansion
                   select ID::integer, ExpansionID::integer
                   from read_csv(?, header = true, all_varchar = true)
                   where ExpansionID is not null""",
                [str(files["ItemSparse"])],
            )
            con.execute("delete from item_quality")
            # CraftingQuality: QualityTier = rank; atlas sets 6/7 are the 2-tier (Midnight) icons,
            # 4/5 belong to 5-tier gear, the rest to the 3-tier system (Dragonflight, The War Within)
            con.execute(
                """insert into item_quality
                   select m.ItemID::integer, q.QualityTier::integer,
                          case when q.CraftingQualityAtlasSetID::integer in (6, 7) then 2
                               when q.CraftingQualityAtlasSetID::integer in (4, 5) then 5 else 3 end
                   from read_csv(?, header = true, all_varchar = true) m
                   join read_csv(?, header = true, all_varchar = true) q on q.ID = m.CraftingQualityID
                   where q.QualityTier::integer > 0
                   qualify row_number() over (partition by m.ItemID) = 1""",
                [str(files["ModifiedCraftingItem"]), str(files["CraftingQuality"])],
            )
            n_exp = con.execute("select count(*) from item_expansion").fetchone()[0]
            n_q = con.execute("select count(*) from item_quality").fetchone()[0]
            db.kv_set(con, "gamedata_build", build)
            con.execute("commit")
    finally:
        for p in tmp.iterdir():
            p.unlink()
        tmp.rmdir()
    return f"game data {build}: {n_exp} item expansions, {n_q} crafting qualities"
