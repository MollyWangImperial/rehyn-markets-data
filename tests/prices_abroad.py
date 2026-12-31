"""The daily top-up's shares abroad (prices/listings_abroad.json), against a stand-in for EODHD and for Turso. Needs no
network, no key and no database. Run: python -I tests/prices_abroad.py (or with pytest)."""
import json
import pathlib
import sqlite3
import sys
import tempfile
import threading

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "prices"))
import eodhd_daily as e  # noqa: E402

LISTED = e.ABROAD
SCHEMA = ["CREATE TABLE eodhd_asset(code TEXT PRIMARY KEY, name TEXT, type TEXT, exchange TEXT, currency TEXT, our_symbol TEXT, first TEXT, last TEXT, licence TEXT)",
          "CREATE TABLE eodhd_year(code TEXT, year INTEGER, days TEXT, PRIMARY KEY(code, year)) WITHOUT ROWID"]
MOUTAI = [{"date": "2001-08-27", "open": 34.51, "high": 37.78, "low": 32.85, "close": 35.55, "adjusted_close": 11.2, "volume": 40631800},
          {"date": "2026-12-30", "open": 1500.0, "high": 1510.0, "low": 1490.0, "close": 1505.5, "adjusted_close": 1505.5, "volume": 3000000}]
SHG = [{"Code": "600519", "Name": "Kweichow Moutai Co Ltd", "Type": "Common Stock", "Currency": "CNY"},
       {"Code": "510300", "Name": "Huatai-PB CSI 300 ETF", "Type": "ETF", "Currency": "CNY"},
       {"Code": "601318", "Name": "Ping An Insurance", "Type": "Common Stock", "Currency": "CNY"},
       {"Code": "900901", "Name": "INESA Intelligent Tech B", "Type": "Common Stock", "Currency": "USD"},
       {"Code": "508000", "Name": "HuaAn Zhangjiang Everbright Park REIT", "Type": "Common Stock", "Currency": "CNY"}]


# The listed codes alone, without the whole exchanges.
CODES = {"codes": json.loads(LISTED.read_text(encoding="utf-8"))["codes"], "exchanges": {}}


def stand_in(listings=None, stored=()):
    """A local Turso and EODHD, and the listings file to read: returns the database and the EODHD paths asked for."""
    db, asked, lock = sqlite3.connect(":memory:", check_same_thread=False), [], threading.Lock()
    for s in SCHEMA:
        db.execute(s)
    for code in stored:
        db.execute("INSERT INTO eodhd_asset(code) VALUES (?)", (code,))

    def turso(stmts):
        with lock:     # the top-up writes from several threads
            return [[list(r) for r in db.execute(sql, args).fetchall()] for sql, args in stmts]

    def get(path, cost=1, **params):
        asked.append(path)
        if path == "eod/600519.SHG":
            return MOUTAI
        if path == "eod/USDCNY.FOREX":
            return [{"date": "2026-12-30", "close": 7.1, "adjusted_close": 7.1, "volume": 0}]
        if path == "exchange-symbol-list/SHG":
            return SHG
        return None
    e.turso, e.get = turso, get
    e.ABROAD = LISTED
    if listings is not None:
        path = pathlib.Path(tempfile.mkdtemp()) / "listings_abroad.json"
        path.write_text(json.dumps(listings), encoding="utf-8")
        e.ABROAD = path
    return db, asked


def codes(db):
    return {c for (c,) in db.execute("SELECT code FROM eodhd_asset")}


def test_moutai_stays_listed_by_its_code():
    m = json.loads(LISTED.read_text(encoding="utf-8"))
    assert [c for c in m["codes"] if c.endswith((".SHG", ".SHE"))] == ["600519.SHG"]


def test_a_listed_share_abroad_is_added_once_with_its_whole_history():
    db, asked = stand_in(CODES, stored=("USDCNY.FOREX",))
    failed = {}
    added, rows = e.add_abroad(codes(db), failed)
    # The yuan rate is already stored, so only the share is fetched: one API call, two years and its asset row.
    assert (added, rows, failed, asked) == (1, 3, {}, ["eod/600519.SHG"])
    a = db.execute("SELECT name, type, exchange, currency, our_symbol, first, last FROM eodhd_asset WHERE code = '600519.SHG'").fetchone()
    assert a == ("Kweichow Moutai Co Ltd", "Common Stock", "SHG", "CNY", None, "2001-08-27", "2026-12-30")
    days = dict(db.execute("SELECT year, days FROM eodhd_year WHERE code = '600519.SHG'").fetchall())
    assert json.loads(days[2026]) == [[1230, 1500.0, 1510.0, 1490.0, 1505.5, 1505.5, 3000000]] and json.loads(days[2001])[0][5] == 11.2
    # Once stored it is not fetched again: the top-up refreshes it with the other non-US assets.
    asked.clear()
    assert e.add_abroad(codes(db), failed) == (0, 0) and asked == []


def test_the_yuan_rate_is_added_when_it_is_missing():
    db, asked = stand_in(CODES)
    assert e.add_abroad(set(), {}) == (2, 5) and sorted(asked) == ["eod/600519.SHG", "eod/USDCNY.FOREX"]
    assert db.execute("SELECT type, last FROM eodhd_asset WHERE code = 'USDCNY.FOREX'").fetchone() == ("Currency", "2026-12-30")


def test_a_code_without_prices_is_not_stored():
    db, _ = stand_in({"codes": {"999999.SHG": {"name": "Nothing", "type": "Common Stock", "exchange": "SHG", "currency": "CNY"}}})
    failed = {}
    assert e.add_abroad(set(), failed) == (0, 0) and list(failed) == ["999999.SHG"] and not codes(db)


def test_a_whole_exchange_adds_its_yuan_common_stocks_only():
    # The ETF, the dollar B-share and the REIT fund are left out; Ping An is stored already.
    db, asked = stand_in({"codes": {}, "exchanges": {"SHG": {"types": ["Common Stock"], "currency": "CNY", "skip": ["508", "9"]}}}, stored=("601318.SHG",))
    assert e.add_abroad(codes(db), {}) == (1, 3)
    assert asked == ["exchange-symbol-list/SHG", "eod/600519.SHG"] and codes(db) == {"600519.SHG", "601318.SHG"}


def test_the_whole_a_share_market_is_shanghai_and_shenzhen_in_yuan():
    m = json.loads(LISTED.read_text(encoding="utf-8"))
    assert m["exchanges"] == {"SHG": {"types": ["Common Stock"], "currency": "CNY", "skip": ["508", "9"]}, "SHE": {"types": ["Common Stock"], "currency": "CNY", "skip": ["18", "2"]}}


if __name__ == "__main__":
    tests = [v for k, v in globals().items() if k.startswith("test_")]
    for t in tests:
        t()
        print("ok  ", t.__name__)
    print(f"{len(tests)} passed")
