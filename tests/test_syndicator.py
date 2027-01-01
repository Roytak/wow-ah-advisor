import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from wow_ah import syndicator  # noqa: E402

SAMPLE = '''SYNDICATOR_DATA = {
["Characters"] = {
["Trader-Draenor"] = {
["money"] = 12345,
["auctions"] = {
{
["auctionID"] = 1308219873,
["itemCount"] = 416,
["itemID"] = 275266,
["isBound"] = false,
["expirationTime"] = 1798839264,
["itemLink"] = "|cnIQ3:|Hitem:275266::::::::90:577:::::::::|h[Feast of Knowledge {x}]|h|r",
},
{
["auctionID"] = 1308220604,
["itemCount"] = 55,
["itemID"] = 194755,
["expirationTime"] = 1798839279,
},
},
["mail"] = {
{
["itemID"] = 1,
["itemCount"] = 2,
},
},
},
["Alt-Draenor"] = {
["auctions"] = {
},
},
},
["Warband"] = {
},
}
SYNDICATOR_CONFIG = {
}
'''


def test_parses_auctions_per_character(tmp_path):
    f = tmp_path / "Syndicator.lua"
    f.write_text(SAMPLE)
    chars = syndicator.parse(str(f))
    assert chars["Alt-Draenor"] == []
    assert chars["Trader-Draenor"] == [
        {"auction_id": 1308219873, "quantity": 416, "item_id": 275266, "expires_at": 1798839264},
        {"auction_id": 1308220604, "quantity": 55, "item_id": 194755, "expires_at": 1798839279},
    ]
    data = syndicator.read([str(f)])
    assert data["observed_at"] > 0 and json.dumps(data)
