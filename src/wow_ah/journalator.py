"""Read the Journalator addon's trade log from WoW SavedVariables (runs next to the game).

Standard library only, so it runs with the system Python next to the game:

    python3 -I src/wow_ah/journalator.py [Journalator.lua ...] > trades.json

Without arguments it reads every account's
`_retail_/WTF/Account/*/SavedVariables/Journalator.lua` under the World of Warcraft folder:
`$WOW_DIR`, else the default install location on macOS or Windows.
The output is the payload for `wow-ah import-trades` (see tools/sync_trades.sh).

Journalator keeps its logs in `JOURNALATOR_ARCHIVE` as Archivist stores, one per
~month: LibSerialize -> raw DEFLATE -> LibDeflate EncodeForPrint. WoW writes the file
only on /reload or logout. Journalator records an AH purchase or sale when its mail is
collected (`time` = collection time), a posting when the auction is created, and a
cancelled/expired auction when its mail is collected. Sale mails carry no item link,
only the item name (without crafting rank).
"""
from __future__ import annotations

import glob
import hashlib
import json
import os
import re
import struct
import sys
import zlib

# The World of Warcraft install folder: $WOW_DIR, else the default location on macOS / Windows.
WOW_DIR = os.environ.get("WOW_DIR") or (
    r"C:\Program Files (x86)\World of Warcraft" if sys.platform == "win32"
    else "/Applications/World of Warcraft")
DEFAULT_GLOB = os.path.join(WOW_DIR, "_retail_", "WTF", "Account", "*", "SavedVariables", "Journalator.lua")

_ALPHABET = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789()"
_SIX = {c: i for i, c in enumerate(_ALPHABET)}


def decode_for_print(s: str) -> bytes:
    """Inverse of LibDeflate:EncodeForPrint (6 bits per printable char, little-endian)."""
    s = s.strip()
    out = bytearray()
    n = len(s)
    i = 0
    while i <= n - 4:
        x = _SIX[s[i]] | _SIX[s[i + 1]] << 6 | _SIX[s[i + 2]] << 12 | _SIX[s[i + 3]] << 18
        out += bytes((x & 255, x >> 8 & 255, x >> 16 & 255))
        i += 4
    cache = bits = 0
    for c in s[i:]:
        cache |= _SIX[c] << bits
        bits += 6
    while bits >= 8:
        out.append(cache & 255)
        cache >>= 8
        bits -= 8
    return bytes(out)


class _Reader:
    """LibSerialize deserializer (format versions 1 and 2). Lua tables become dicts."""

    def __init__(self, data: bytes):
        self.data, self.pos = data, 0
        self.strings: list = [None]  # references are 1-based
        self.tables: list = [None]

    def take(self, n: int) -> bytes:
        if self.pos + n > len(self.data):
            raise ValueError("LibSerialize: read past end of input")
        v = self.data[self.pos:self.pos + n]
        self.pos += n
        return v

    def int_(self, n: int) -> int:
        return int.from_bytes(self.take(n), "big")

    def string(self, n: int) -> str:
        v = self.take(n).decode("utf-8", "replace")
        if n > 2:
            self.strings.append(v)
        return v

    def table(self, count: int, value: dict | None = None) -> dict:
        if value is None:
            value = {}
            self.tables.append(value)
        for _ in range(count):
            k = self.obj()
            value[k] = self.obj()
        return value

    def array(self, count: int, value: dict | None = None) -> dict:
        if value is None:
            value = {}
            self.tables.append(value)
        for i in range(1, count + 1):
            value[i] = self.obj()
        return value

    def mixed(self, array_count: int, map_count: int) -> dict:
        value: dict = {}
        self.tables.append(value)
        self.array(array_count, value)
        self.table(map_count, value)
        return value

    def obj(self):
        v = self.int_(1)
        if v % 2 == 1:  # 7-bit number
            return (v - 1) // 2
        if v % 4 == 2:  # type with a 4-bit embedded count
            typ = (v - 2) // 4
            count, typ = typ // 4, typ % 4
            if typ == 0:
                return self.string(count)
            if typ == 1:
                return self.table(count)
            if typ == 2:
                return self.array(count)
            return self.mixed(count % 4 + 1, count // 4 + 1)
        if v % 8 == 4:  # 12-bit number
            packed = self.int_(1) * 256 + v
            return -((packed - 12) // 16) if v % 16 == 12 else (packed - 4) // 16
        t = v // 8
        if t == 0:
            return None
        if 1 <= t <= 8:
            n = {1: 2, 2: 2, 3: 3, 4: 3, 5: 4, 6: 4, 7: 7, 8: 7}[t]
            num = self.int_(n)
            return -num if t % 2 == 0 else num
        if t == 9:
            return struct.unpack(">d", self.take(8))[0]
        if t in (10, 11):
            num = float(self.take(self.int_(1)))
            return -num if t == 11 else num
        if t in (12, 13):
            return t == 12
        width = {0: 1, 1: 2, 2: 3}
        if 14 <= t <= 16:
            return self.string(self.int_(width[t - 14]))
        if 17 <= t <= 19:
            return self.table(self.int_(width[t - 17]))
        if 20 <= t <= 22:
            return self.array(self.int_(width[t - 20]))
        if 23 <= t <= 25:
            w = width[t - 23]
            return self.mixed(self.int_(w), self.int_(w))
        if 26 <= t <= 28:
            return self.strings[self.int_(width[t - 26])]
        if 29 <= t <= 31:
            return self.tables[self.int_(width[t - 29])]
        raise ValueError(f"LibSerialize: unknown type {t}")


def deserialize(data: bytes) -> list:
    r = _Reader(data)
    if r.int_(1) > 2:
        raise ValueError("LibSerialize: unknown serialization version")
    out = []
    while r.pos < len(data):
        out.append(r.obj())
    return out


def decode_store(encoded: str):
    """One Archivist store string -> its Lua value."""
    values = deserialize(zlib.decompress(decode_for_print(encoded), -15))
    return values[0] if len(values) == 1 else values


_STORE = re.compile(r'\["(Logs-\d+)"\]\s*=\s*\{[^{}]*?\["data"\]\s*=\s*"([^"]*)"', re.S)


def read_stores(path: str) -> dict[str, dict]:
    """{store name: decoded store} for one Journalator.lua, oldest first."""
    with open(path, encoding="utf-8", errors="replace") as f:
        text = f.read()
    stores = {name: decode_store(data) for name, data in _STORE.findall(text)}
    return dict(sorted(stores.items(), key=lambda kv: int(kv[0].split("-")[1])))


def _rows(table) -> list[dict]:
    """A Lua array (dict with keys 1..n) -> list, in order."""
    if not isinstance(table, dict):
        return []
    return [table[k] for k in sorted(k for k in table if isinstance(k, int))]


_ITEM_ID = re.compile(r"\|Hitem:(\d+)")


def _item_id(link) -> int | None:
    m = _ITEM_ID.search(link or "")
    return int(m.group(1)) if m else None


def _base(entry: dict) -> dict:
    src = entry.get("source") or {}
    return {
        "time": int(entry.get("time") or 0),
        "character": src.get("character"),
        "realm": src.get("realm"),
        "item_id": _item_id(entry.get("itemLink")),
        "item_name": entry.get("itemName"),
        "count": int(entry.get("count") or 0),
    }


def _keyed(records: list[dict], kind: str) -> list[dict]:
    """Add a stable dedupe key. Journalator has no IDs: hash the record and number
    identical records (two equal sale mails collected in the same second)."""
    seen: dict[str, int] = {}
    for r in records:
        h = hashlib.sha1(json.dumps([kind, r], sort_keys=True).encode()).hexdigest()[:20]
        seen[h] = seen.get(h, 0) + 1
        r["key"] = f"{kind}:{h}:{seen[h]}"
    return records


def extract(paths: list[str]) -> dict:
    """Invoices (AH buys/sales), postings and failures from Journalator files."""
    invoices, postings, failures = [], [], []
    for path in paths:
        for store in read_stores(path).values():
            for e in _rows(store.get("Invoices")):
                invoices.append(_base(e) | {
                    "type": e.get("invoiceType"),          # buyer | seller
                    "value": int(e.get("value") or 0),     # copper, total for `count` units
                    "deposit": int(e.get("deposit") or 0),          # seller: deposit refunded
                    "consignment": int(e.get("consignment") or 0),  # seller: AH cut
                    "player": e.get("playerName"),
                })
            for e in _rows(store.get("Posting")):
                postings.append(_base(e) | {
                    "unit_price": int(e.get("buyout") or 0),  # copper per unit
                    "deposit": int(e.get("deposit") or 0),
                })
            for e in _rows(store.get("Failures")):
                failures.append(_base(e) | {"type": e.get("failedType")})  # cancelled | expired
    return {
        "source": "journalator",
        "invoices": _keyed(invoices, "inv"),
        "postings": _keyed(postings, "post"),
        "failures": _keyed(failures, "fail"),
    }


def main(argv: list[str]) -> int:
    paths = argv or sorted(glob.glob(DEFAULT_GLOB))
    if not paths:
        print(f"no Journalator.lua found ({DEFAULT_GLOB})", file=sys.stderr)
        return 1
    json.dump(extract(paths), sys.stdout, ensure_ascii=False)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
