#!/usr/bin/env python3
"""Print gold per character, guild bank and warband bank from the Syndicator addon.

Syndicator (part of Baganator) saves each character's money when the game writes
SavedVariables, which happens on /reload or logout. Standard library only; run next to the game (WoW folder: $WOW_DIR or the default path):
    python3 -I tools/gold.py [path/to/Syndicator.lua]
Prints JSON: {"file_mtime_utc", "characters": {name: gold}, "guilds": {...}, "warband": gold}.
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


def parse(path):
    out = {"characters": {}, "guilds": {}, "warband": None}
    stack, in_data = [], False
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if not in_data:
                in_data = line.startswith("SYNDICATOR_DATA = {")
                continue
            bare = STRING.sub('""', line)
            m = KEY.match(line)
            key = (m.group(1) if m.group(1) is not None else m.group(2)) if m else None
            if m and key == "money" and m.group(3).isdigit() and len(stack) == 2:
                gold = int(m.group(3)) / 10000
                section, owner = stack
                if section == "Characters":
                    out["characters"][owner] = gold
                elif section == "Guilds":
                    out["guilds"][owner] = gold
                elif section == "Warband":
                    out["warband"] = gold
            opens, closes = bare.count("{"), bare.count("}")
            if opens > closes:
                stack.append(key)
            for _ in range(closes - opens):
                if not stack:
                    return out
                stack.pop()
    return out


def main():
    paths = sys.argv[1:] or sorted(glob.glob(DEFAULT_GLOB))
    if not paths:
        sys.exit("Syndicator.lua not found")
    for path in paths:
        res = parse(path)
        mtime = datetime.datetime.fromtimestamp(
            os.path.getmtime(path), datetime.timezone.utc)
        res = {"file": path, "file_mtime_utc": mtime.isoformat(timespec="seconds"), **res}
        print(json.dumps(res, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
