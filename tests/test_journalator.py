import struct
import zlib

from wow_ah import journalator as j

_ALPHA = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789()"


def encode_for_print(b: bytes) -> str:
    """LibDeflate:EncodeForPrint."""
    out = []
    i = 0
    while i + 3 <= len(b):
        x = b[i] | b[i + 1] << 8 | b[i + 2] << 16
        out += [_ALPHA[x >> s & 63] for s in (0, 6, 12, 18)]
        i += 3
    cache = bits = 0
    for byte in b[i:]:
        cache |= byte << bits
        bits += 8
    while bits > 0:
        out.append(_ALPHA[cache & 63])
        cache >>= 6
        bits -= 6
    return "".join(out)


def ser(v) -> bytes:
    """Minimal LibSerialize writer (non-embedded forms where possible)."""
    if v is None:
        return bytes([0])
    if isinstance(v, bool):
        return bytes([(12 if v else 13) * 8])
    if isinstance(v, int):
        if 0 <= v < 128:
            return bytes([v * 2 + 1])
        t = 5 if v >= 0 else 6
        return bytes([t * 8]) + abs(v).to_bytes(4, "big")
    if isinstance(v, float):
        return bytes([9 * 8]) + struct.pack(">d", v)
    if isinstance(v, str):
        b = v.encode()
        return bytes([14 * 8, len(b)]) + b
    if isinstance(v, list):
        return bytes([20 * 8, len(v)]) + b"".join(ser(x) for x in v)
    if isinstance(v, dict):
        return bytes([17 * 8, len(v)]) + b"".join(ser(k) + ser(x) for k, x in v.items())
    raise TypeError(v)


def archive(value) -> str:
    c = zlib.compressobj(9, zlib.DEFLATED, -15)
    return encode_for_print(c.compress(bytes([1]) + ser(value)) + c.flush())


def test_decode_for_print_roundtrip():
    for n in range(10):
        data = bytes(range(200, 200 + n))
        assert j.decode_for_print(encode_for_print(data)) == data


def test_embedded_forms():
    # version 1, table with 1 entry {"abc": 5} using the embedded-count forms,
    # then a string reference back to "abc" and a 12-bit number (300)
    data = bytes([1, 2 + 4 * (1 * 4 + 1), 2 + 4 * (3 * 4 + 0)]) + b"abc" + bytes([11, 26 * 8, 1])
    packed = 300 * 16 + 4
    data += bytes([packed & 255, packed >> 8])
    assert j.deserialize(data) == [{"abc": 5}, "abc", 300]


def test_extract(tmp_path):
    src = {"character": "Alt", "realm": "Draenor", "faction": "Horde"}
    store = {
        "Invoices": [
            {"invoiceType": "buyer", "itemName": "Phoenix Oil", "playerName": "X-Realm", "value": 679200,
             "count": 4, "deposit": 0, "consignment": 0, "time": 1798461873, "source": src,
             "itemLink": "|cnIQ2:|Hitem:243734::::::::90:577:::::::::|h[Phoenix Oil]|h|r"},
            {"invoiceType": "seller", "itemName": "Phoenix Oil", "playerName": "Y", "value": 200000,
             "count": 1, "deposit": 50, "consignment": 10000, "time": 1798465000, "source": src},
            {"invoiceType": "seller", "itemName": "Phoenix Oil", "playerName": "Y", "value": 200000,
             "count": 1, "deposit": 50, "consignment": 10000, "time": 1798465000, "source": src},
        ],
        "Posting": [{"itemName": "Phoenix Oil", "buyout": 200000, "count": 2, "deposit": 100,
                     "time": 1798464000, "source": src, "itemLink": "|Hitem:243734::|h"}],
        "Failures": {},
        "Version": 15,
    }
    lua = (
        'JOURNALATOR_ARCHIVE = {\n["stores"] = {\n["SometimesLocked"] = {\n["Logs-1798461835"] = {\n'
        f'["timestamp"] = 1798461904,\n["version"] = 1,\n["data"] = "{archive(store)}",\n}},\n}},\n}},\n}}\n'
    )
    path = tmp_path / "Journalator.lua"
    path.write_text(lua)
    out = j.extract([str(path)])
    buy, sale1, sale2 = out["invoices"]
    assert buy["item_id"] == 243734 and buy["type"] == "buyer" and buy["value"] == 679200
    assert buy["character"] == "Alt" and buy["count"] == 4
    assert sale1["item_id"] is None and sale1["consignment"] == 10000
    # identical sale mails get distinct keys
    assert sale1["key"] != sale2["key"] and sale1["key"].rsplit(":", 1)[0] == sale2["key"].rsplit(":", 1)[0]
    assert out["postings"][0]["unit_price"] == 200000 and out["postings"][0]["item_id"] == 243734
    assert out["failures"] == []
    # stable keys across runs
    assert j.extract([str(path)])["invoices"][0]["key"] == buy["key"]
