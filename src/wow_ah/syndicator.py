#!/usr/bin/env python3
"""Own auctions as the game client last saw them, from the Syndicator addon (Baganator).

Syndicator keeps each character's auctions (auction ID, item, count, expiry) and writes
them on /reload or logout. That is the ground truth for what we still have listed: the
Blizzard commodity API sometimes leaves an auction out of its hourly snapshot for hours
while it is still on the auction house.

Standard library only; runs next to the game (WoW folder: $WOW_DIR or the default path):
    python3 -I src/wow_ah/syndicator.py [--merge] [Syndicator.lua ...]
Prints {"observed_at": <file mtime, epoch>, "characters": {name: [auction, ...]}}.
With --merge it reads a journalator.py payload on stdin and adds it as "own_auctions".
"""
import datetime
import glob
import json
import os
import re
import sys

# The World of Warcraft install folder: $WOW_DIR, else the default location on macOS / Windows.
WOW_DIR = os.environ.get("WOW_DIR") or (
    r"C:\Program Files (x86)\World of Warcraft" if sys.platform == "win32"
    else "/Applications/World of Warcraft")
DEFAULT_GLOB = os.path.join(WOW_DIR, "_retail_", "WTF", "Account", "*", "SavedVariables", "Syndicator.lua")
STRING = re.compile(r'"(?:[^"\\]|\\.)*"')
KEY = re.compile(r'^\s*\[(?:"((?:[^"\\]|\\.)*)"|(\d+))\]\s*=\s*(.*?),?\s*$')
FIELDS = {"auctionID": "auction_id", "itemID": "item_id", "itemCount": "quantity",
          "expirationTime": "expires_at"}


def parse(path: str) -> dict[str, list[dict]]:
    """{character: [{auction_id, item_id, quantity, expires_at}]} for every character."""
    out: dict[str, list[dict]] = {}
    stack: list = []
    in_data = False
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if not in_data:
                in_data = line.startswith("SYNDICATOR_DATA = {")
                continue
            bare = STRING.sub('""', line)
            m = KEY.match(line)
            key = (m.group(1) if m.group(1) is not None else m.group(2)) if m else None
            opens, closes = bare.count("{"), bare.count("}")
            # ["Characters"][name]["auctions"][i] = { ["auctionID"] = 123, ... }
            if (len(stack) == 4 and stack[0] == "Characters" and stack[2] == "auctions"
                    and key in FIELDS and m.group(3).lstrip("-").isdigit()):
                out[stack[1]][-1][FIELDS[key]] = int(m.group(3))
            if len(stack) == 2 and stack[0] == "Characters" and key == "auctions":
                out.setdefault(stack[1], [])
            if opens > closes:
                if len(stack) == 3 and stack[0] == "Characters" and stack[2] == "auctions":
                    out[stack[1]].append({})
                    key = key or "?"
                stack.append(key)
            for _ in range(closes - opens):
                if not stack:
                    break
                stack.pop()
            if in_data and not stack and closes > opens:
                break
    return {name: [a for a in aucs if "auction_id" in a and "item_id" in a]
            for name, aucs in out.items()}


def read(paths: list[str]) -> dict | None:
    """The newest Syndicator file: {"observed_at", "characters"}."""
    paths = [p for p in paths if os.path.exists(p)]
    if not paths:
        return None
    path = max(paths, key=os.path.getmtime)
    return {"observed_at": int(os.path.getmtime(path)), "characters": parse(path)}


def main(argv: list[str]) -> int:
    merge = "--merge" in argv
    paths = [a for a in argv if a != "--merge"] or sorted(glob.glob(DEFAULT_GLOB))
    data = read(paths)
    if merge:
        payload = json.load(sys.stdin)
        if data:
            payload["own_auctions"] = data
        json.dump(payload, sys.stdout, ensure_ascii=False)
        print()
        return 0
    if not data:
        print(f"no Syndicator.lua found ({DEFAULT_GLOB})", file=sys.stderr)
        return 1
    data["observed_at_utc"] = datetime.datetime.fromtimestamp(
        data["observed_at"], datetime.timezone.utc).isoformat(timespec="seconds")
    json.dump(data, sys.stdout, ensure_ascii=False, indent=1)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
