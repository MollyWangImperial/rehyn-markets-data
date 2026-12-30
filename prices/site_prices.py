"""Keeps the live site's price database, rehyn-prices-licensed, in step with the owner's price database.

The site reads only this copy. It holds the EODHD prices of the assets in site_assets.json (the same list as
ai-service/price_map.json in the Rehyn-Markets repository), DoltHub's analyst estimates and implied volatility for this
year and last, and two public series, and nothing else: no Yahoo or Coinbase data and no news. An asset not on the list is
removed, and a list that is empty or cut short changes nothing. The owner confirmed both sources for the site on 25
November 2026. DoltHub's tables are CC BY-SA 4.0, so the site credits them wherever it uses them.

Each run compares the stored rows with the source and writes only what differs, so a dividend that changed an asset's
whole adjusted history is followed too. Brent spot comes straight from the EIA and the 10 year yield from the US Treasury.

Environment: TURSO_URL and TURSO_TOKEN (the source), SITE_DB_URL and SITE_DB_TOKEN (this copy, read and write). Without
the last two it does nothing. Needs xlrd for the EIA's file.
"""
import csv
import datetime as dt
import io
import json
import os
import pathlib
import sys
import urllib.request

import eodhd_daily as e

SCHEMA = [
    "CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)",
    "CREATE TABLE IF NOT EXISTS eodhd_asset(code TEXT PRIMARY KEY, name TEXT, type TEXT, exchange TEXT, currency TEXT, our_symbol TEXT, first TEXT, last TEXT, licence TEXT)",
    "CREATE TABLE IF NOT EXISTS eodhd_year(code TEXT, year INTEGER, days TEXT, PRIMARY KEY(code, year)) WITHOUT ROWID",
    "CREATE TABLE IF NOT EXISTS eodhd_month(code TEXT, month INTEGER, bars TEXT, PRIMARY KEY(code, month)) WITHOUT ROWID",
    "CREATE TABLE IF NOT EXISTS series_year(series_id TEXT, year INTEGER, obs TEXT, PRIMARY KEY(series_id, year)) WITHOUT ROWID",
    "CREATE TABLE IF NOT EXISTS dolt_vol_year(symbol TEXT, year INTEGER, days TEXT, PRIMARY KEY(symbol, year)) WITHOUT ROWID",
    "CREATE TABLE IF NOT EXISTS dolt_eps_year(symbol TEXT, year INTEGER, rows TEXT, PRIMARY KEY(symbol, year)) WITHOUT ROWID",
    "CREATE TABLE IF NOT EXISTS dolt_sales_year(symbol TEXT, year INTEGER, rows TEXT, PRIMARY KEY(symbol, year)) WITHOUT ROWID",
    "CREATE TABLE IF NOT EXISTS dolt_eps_history(symbol TEXT PRIMARY KEY, rows TEXT) WITHOUT ROWID",
    # Read by the service, and left empty: the site's own sentiment is used instead.
    "CREATE TABLE IF NOT EXISTS eodhd_sentiment(code TEXT, year INTEGER, days TEXT, PRIMARY KEY(code, year)) WITHOUT ROWID",
]
LICENCE = "EODHD, licensed to Rehyn for display on the site"
MIN_CODES = 60
SOURCE = {"TURSO_URL": os.environ.get("TURSO_URL", ""), "TURSO_TOKEN": os.environ.get("TURSO_TOKEN", "")}
SITE = {"TURSO_URL": os.environ.get("SITE_DB_URL", ""), "TURSO_TOKEN": os.environ.get("SITE_DB_TOKEN", "")}


def on(which, stmts):
    os.environ.update(which)
    return e.turso(stmts)


def wanted():
    m = json.loads((pathlib.Path(__file__).resolve().parent / "site_assets.json").read_text(encoding="utf-8"))
    # The funds that carry a late series forward (Brent's BNO) are copied too.
    codes = {c.removeprefix("1/") for c in m["assets"].values() if not c.startswith("series:")} | set(m["hours"].values()) | set(m.get("follow", {}).values())
    # The currencies that share prices abroad are turned into dollars with.
    codes |= {"EURUSD.FOREX", "GBPUSD.FOREX"}
    series = {c[7:] for c in m["assets"].values() if c.startswith("series:")}
    return sorted(codes), sorted(series)


def table(which, name, period, column, codes, key="code"):
    out = {}
    for part in e.chunks(codes, 8):
        for c, p, v in on(which, [(f"SELECT {key}, {period}, {column} FROM {name} WHERE {key} IN ({','.join('?' * len(part))})", part)])[0]:
            out[(c, int(p))] = v
    return out


def follow(name, period, column, codes):
    """Copies the rows that differ. Returns how many were written and removed."""
    src, dst = table(SOURCE, name, period, column, codes), table(SITE, name, period, column, codes)
    new = [(c, p, v) for (c, p), v in src.items() if dst.get((c, p)) != v]
    for part in e.chunks(new, 20):
        on(SITE, [(f"INSERT OR REPLACE INTO {name} VALUES " + ",".join(["(?,?,?)"] * len(part)), [x for r in part for x in r])])
    marks = ",".join("?" * len(codes))
    extra = on(SITE, [(f"SELECT count(*) FROM {name} WHERE code NOT IN ({marks})", codes)])[0][0][0]
    if int(extra):
        on(SITE, [(f"DELETE FROM {name} WHERE code NOT IN ({marks})", codes)])
    return len(new), int(extra), len(src)


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Rehyn Markets data refresh)"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return r.read()


def brent():
    """Brent spot by day, [(date, price)] in date order. From the EIA's data interface when EIA_API_KEY is set: the EIA's
    website refuses some networks, the Render worker's among them (23 December 2026), while the interface answers them.
    Without a key, or when the interface fails, from the EIA's spreadsheet as before."""
    key = os.environ.get("EIA_API_KEY", "").strip()
    if key:
        try:
            return brent_api(key)
        except Exception as x:  # noqa: BLE001 - the spreadsheet is tried next
            # The EIA's own answer (an invalid key, or a refused network) without the key, so the log says which.
            said = ""
            if hasattr(x, "code") and hasattr(x, "read"):
                try:
                    said = f" {x.code}: {x.read()[:200].decode('utf-8', 'replace')}"
                except Exception:  # noqa: BLE001 - only the log loses the detail
                    said = f" {x.code}"
            print(f"eia:RBRTEd: the EIA data interface failed ({type(x).__name__}{said.replace(key, '[key]')}); trying the spreadsheet", flush=True)
    return brent_sheet()


def brent_api(key):
    import urllib.parse
    query = urllib.parse.urlencode({"api_key": key, "frequency": "daily", "data[0]": "value", "facets[series][]": "RBRTE",
                                    "sort[0][column]": "period", "sort[0][direction]": "desc", "length": 5000})
    rows = json.loads(fetch(f"https://api.eia.gov/v2/petroleum/pri/spt/data/?{query}"))["response"]["data"]
    out = {dt.date.fromisoformat(r["period"]): float(r["value"]) for r in rows if r.get("value") not in (None, "")}
    return sorted(out.items())


def brent_sheet():
    import xlrd
    book = xlrd.open_workbook(file_contents=fetch("https://www.eia.gov/dnav/pet/hist_xls/RBRTEd.xls"))
    sheet, out = book.sheet_by_name("Data 1"), []
    for i in range(sheet.nrows):
        a, b = sheet.row(i)[:2]
        if a.ctype in (xlrd.XL_CELL_DATE, xlrd.XL_CELL_NUMBER) and b.ctype == xlrd.XL_CELL_NUMBER and a.value > 30000:
            out.append((xlrd.xldate_as_datetime(a.value, book.datemode).date(), b.value))
    return out


def ten_year():
    out = []
    for year in (e.TODAY.year - 1, e.TODAY.year):
        text = fetch(f"https://home.treasury.gov/resource-center/data-chart-center/interest-rates/daily-treasury-rates.csv/{year}/all?type=daily_treasury_yield_curve&field_tdr_date_value={year}&page&_format=csv").decode("utf-8-sig")
        for r in csv.DictReader(io.StringIO(text)):
            if r.get("10 Yr"):
                out.append((dt.datetime.strptime(r["Date"], "%m/%d/%Y").date(), float(r["10 Yr"])))
    return sorted(out)


def series(ids):
    """The public series: their stored history first, then the newest readings from the official source."""
    src = table(SOURCE, "series_year", "year", "obs", ids, "series_id")
    dst = table(SITE, "series_year", "year", "obs", ids, "series_id")
    lines = {k: {o[0]: o[1] for o in json.loads(v)} for k, v in {**src, **dst}.items()}
    problems = []
    for sid, read in (("eia:RBRTEd", brent), ("ust:10yr", ten_year)):
        if sid not in ids:
            continue
        try:
            got = read()
            if len(got) < 200 or any(not (0 < v < 1000) for _, v in got):
                raise ValueError("the official file is not as expected")
            for d, v in got:
                lines.setdefault((sid, d.year), {})[d.month * 100 + d.day] = e.num(v)
        except Exception as x:  # noqa: BLE001 - one public source failing leaves its last readings in place
            problems.append(f"{sid}: {type(x).__name__} {str(x)[:80]}")
    out = []
    for (sid, year), obs in lines.items():
        text = e.pack([[k, obs[k]] for k in sorted(obs)])
        if dst.get((sid, year)) != text:
            out.append((sid, year, text))
    for part in e.chunks(out, 20):
        on(SITE, [("INSERT OR REPLACE INTO series_year VALUES " + ",".join(["(?,?,?)"] * len(part)), [x for r in part for x in r])])
    return len(out), problems


def pages(which, sql, args, size=250):
    """Every row of a query on one table, a page at a time, in the order of its first column."""
    last = ""
    while True:
        got = on(which, [(f"{sql} AND symbol > ? ORDER BY symbol, 2 LIMIT {size}", [*args, last])])[0]
        if not got:
            return
        # A symbol's rows are kept together: the last symbol of a full page is read again with the next page.
        if len(got) == size and got[0][0] != got[-1][0]:
            end = got[-1][0]
            got = [r for r in got if r[0] != end]
        yield from got
        last = got[-1][0]


def dolt():
    """DoltHub's tables, when they have been refreshed since the last copy. Returns the rows written."""
    src = on(SOURCE, [("SELECT value FROM meta WHERE key = 'dolt_at'", [])])[0]
    dst = on(SITE, [("SELECT value FROM meta WHERE key = 'dolt_at'", [])])[0]
    if not src or (dst and dst[0][0] == src[0][0]):
        return 0
    first, written = e.TODAY.year - 1, 0
    for name, column in (("dolt_vol_year", "days"), ("dolt_eps_year", "rows"), ("dolt_sales_year", "rows")):
        have = {(s, int(y)): v for s, y, v in pages(SITE, f"SELECT symbol, year, {column} FROM {name} WHERE year >= ?", [first])}
        new, n = [], 0
        for s, y, v in pages(SOURCE, f"SELECT symbol, year, {column} FROM {name} WHERE year >= ?", [first]):
            n += 1
            if have.get((s, int(y))) != v:
                new.append((s, int(y), v))
        if n < 2000:
            raise RuntimeError(f"{name} holds only {n} rows in the source")
        for part in e.chunks(new, 60):
            on(SITE, [(f"INSERT OR REPLACE INTO {name} VALUES " + ",".join(["(?,?,?)"] * len(part)), [x for r in part for x in r])])
        on(SITE, [(f"DELETE FROM {name} WHERE year < ?", [first])])
        written += len(new)
    have = dict(pages(SITE, "SELECT symbol, rows FROM dolt_eps_history WHERE 1 = ?", [1]))
    new = [(s, v) for s, v in pages(SOURCE, "SELECT symbol, rows FROM dolt_eps_history WHERE 1 = ?", [1]) if have.get(s) != v]
    for part in e.chunks(new, 100):
        on(SITE, [("INSERT OR REPLACE INTO dolt_eps_history VALUES " + ",".join(["(?,?)"] * len(part)), [x for r in part for x in r])])
    on(SITE, [("INSERT OR REPLACE INTO meta VALUES (?,?)", ["dolt_at", src[0][0]])])
    return written + len(new)


def main():
    if not (SITE["TURSO_URL"] and SITE["TURSO_TOKEN"]):
        print("no site database set up: nothing to do")
        return
    if SITE["TURSO_URL"].replace("libsql://", "https://").rstrip("/") == SOURCE["TURSO_URL"].replace("libsql://", "https://").rstrip("/"):
        sys.exit("the site database is the same as the source: refused")
    codes, ids = wanted()
    if len(codes) < MIN_CODES:
        sys.exit(f"only {len(codes)} assets listed: refused")
    on(SITE, [(s, []) for s in SCHEMA])
    if os.environ.get("ONCE_A_DAY") == "1":
        src = on(SOURCE, [("SELECT value FROM meta WHERE key = 'eodhd_updated_at'", [])])[0]
        dst = on(SITE, [("SELECT value FROM meta WHERE key = 'updated_at'", [])])[0]
        # An update mark is the time its run began, so a copy made after the source's latest run is up to date.
        both = [on(w, [("SELECT value FROM meta WHERE key = 'dolt_at'", [])])[0] for w in (SOURCE, SITE)]
        if src and dst and both[0] == both[1] and dst[0][0] > src[0][0] and dst[0][0][:10] == e.TODAY.isoformat():
            print("site prices already up to date")
            return
    marks = ",".join("?" * len(codes))
    assets = on(SOURCE, [(f"SELECT code, name, type, exchange, currency, our_symbol, first, last FROM eodhd_asset WHERE code IN ({marks})", codes)])[0]
    if len(assets) < MIN_CODES:
        sys.exit("the source holds too few of these assets: refused")
    held = {r[0]: r for r in on(SITE, [("SELECT code, name, type, exchange, currency, our_symbol, first, last FROM eodhd_asset", [])])[0]}
    for r in assets:
        if held.get(r[0]) != r:
            on(SITE, [("INSERT OR REPLACE INTO eodhd_asset VALUES (?,?,?,?,?,?,?,?,?)", [*r, LICENCE])])
    gone = [c for c in held if c not in codes]
    if gone:
        on(SITE, [(f"DELETE FROM eodhd_asset WHERE code IN ({','.join('?' * len(gone))})", gone)])
    y, yx, yn = follow("eodhd_year", "year", "days", codes)
    m, mx, mn = follow("eodhd_month", "month", "bars", codes)
    s, problems = series(ids)
    d = dolt()
    on(SITE, [("INSERT OR REPLACE INTO meta VALUES (?,?),(?,?)", ["updated_at", dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "holds", "Only EODHD prices and DoltHub tables cleared for the site, and EIA and US Treasury series."])])
    print(f"site prices: {len(assets)} of {len(codes)} assets; years {y} of {yn} written, {yx} removed; months {m} of {mn} written, {mx} removed; public series rows {s}; DoltHub rows {d}")
    missing = sorted(set(codes) - {r[0] for r in assets})
    if missing:
        print("not in the source:", missing)
    if problems:
        sys.exit("a public series was not refreshed: " + "; ".join(problems))


if __name__ == "__main__":
    main()
