"""Daily refresh of Cboe's volatility indices in rehyn-prices-personal: tables cboe_vol_index (one row an index) and
cboe_vol_year (one row an index and year, days JSON [[MMDD, close], ...]). The research agent reads them
(implied_volatility), above all for markets DoltHub's options data does not reach: gold, silver, oil, emerging markets,
China, Brazil, developed markets outside North America, long Treasuries and high yield. Cleared for use on Rehyn Markets
(owner, 6 December 2026).

Cboe publishes each index's whole daily history as one small file, so each run reads them all and writes only the rows
that changed: the current year, most days. An index that comes back empty, or much shorter than what is stored, stops
the run with an error and changes nothing.
"""
import csv
import datetime as dt
import io
import json
import sys
import time
import urllib.error
import urllib.request

import eodhd_daily as e

URL = "https://cdn.cboe.com/api/global/us_indices/daily_prices/{}_History.csv"
UA = "RehynMarkets/1.0 (+https://rehyn.com)"
LICENCE = "Cboe Global Markets: cleared for use on Rehyn Markets, including display to its readers (owner, 6 December 2026)"
# symbol: (name, what its options are on)
INDICES = {
    "VIX": ("Cboe Volatility Index", "S&P 500 index options, 30 days"),
    "VIX1D": ("Cboe 1-Day Volatility Index", "S&P 500 index options, 1 day"),
    "VIX9D": ("Cboe S&P 500 9-Day Volatility Index", "S&P 500 index options, 9 days"),
    "VIX3M": ("Cboe S&P 500 3-Month Volatility Index", "S&P 500 index options, 3 months"),
    "VIX6M": ("Cboe S&P 500 6-Month Volatility Index", "S&P 500 index options, 6 months"),
    "VIX1Y": ("Cboe S&P 500 1-Year Volatility Index", "S&P 500 index options, 1 year"),
    "VVIX": ("Cboe VIX of VIX Index", "VIX options, 30 days"),
    "SKEW": ("Cboe S&P 500 Skew Index", "S&P 500 index options, tail risk"),
    "VXN": ("Cboe Nasdaq-100 Volatility Index", "Nasdaq-100 index options, 30 days"),
    "RVX": ("Cboe Russell 2000 Volatility Index", "Russell 2000 index options, 30 days"),
    "VXD": ("Cboe DJIA Volatility Index", "Dow Jones Industrial Average options, 30 days"),
    "GVZ": ("Cboe Gold ETF Volatility Index", "GLD options, 30 days"),
    "VXSLV": ("Cboe Silver ETF Volatility Index", "SLV options, 30 days"),
    "OVX": ("Cboe Crude Oil ETF Volatility Index", "USO options, 30 days"),
    "VXGDX": ("Cboe Gold Miners ETF Volatility Index", "GDX options, 30 days"),
    "VXEEM": ("Cboe Emerging Markets ETF Volatility Index", "EEM options, 30 days"),
    "VXFXI": ("Cboe China ETF Volatility Index", "FXI options, 30 days"),
    "VXEWZ": ("Cboe Brazil ETF Volatility Index", "EWZ options, 30 days"),
    "VXEFA": ("Cboe EFA ETF Volatility Index", "EFA options, 30 days"),
    "VXTLT": ("Cboe 20+ Year Treasury Bond ETF Volatility Index", "TLT options, 30 days"),
    "VXHYG": ("Cboe High Yield Corporate Bond ETF Volatility Index", "HYG options, 30 days"),
    "VXSMH": ("Cboe Semiconductor ETF Volatility Index", "SMH options, 30 days"),
    "VXAPL": ("Cboe Equity VIX on Apple", "AAPL options, 30 days"),
    "VXAZN": ("Cboe Equity VIX on Amazon", "AMZN options, 30 days"),
    "VXGOG": ("Cboe Equity VIX on Google", "GOOG options, 30 days"),
    "VXGS": ("Cboe Equity VIX on Goldman Sachs", "GS options, 30 days"),
    "VXIBM": ("Cboe Equity VIX on IBM", "IBM options, 30 days"),
    "COR1M": ("Cboe S&P 500 1-Month Implied Correlation Index", "S&P 500 and its 50 largest members' options, 1 month"),
    "COR3M": ("Cboe S&P 500 3-Month Implied Correlation Index", "S&P 500 and its 50 largest members' options, 3 months"),
    "DSPX": ("Cboe S&P 500 Dispersion Index", "S&P 500 and its members' options, 30 days"),
    "VIXEQ": ("Cboe S&P 500 Constituent Volatility Index", "S&P 500 members' options, 30 days"),
}
TABLES = ["CREATE TABLE IF NOT EXISTS cboe_vol_index (symbol TEXT PRIMARY KEY, name TEXT, options_on TEXT, first TEXT, last TEXT, licence TEXT)",
          "CREATE TABLE IF NOT EXISTS cboe_vol_year (symbol TEXT, year INTEGER, days TEXT, PRIMARY KEY (symbol, year))"]


def fetch(symbol):
    """One index's whole history as [(date, close)], oldest first. Retried on server errors."""
    last = None
    for attempt in range(4):
        try:
            with urllib.request.urlopen(urllib.request.Request(URL.format(symbol), headers={"User-Agent": UA}), timeout=120) as r:
                text = r.read().decode("utf-8-sig")
            break
        except urllib.error.HTTPError as err:
            if err.code not in (429, 500, 502, 503, 504):
                raise RuntimeError(f"Cboe: HTTP {err.code} for {symbol}") from None
            last = err
        except (urllib.error.URLError, TimeoutError, ConnectionError) as err:
            last = err
        time.sleep(5 * (attempt + 1))
    else:
        raise RuntimeError(f"Cboe did not answer for {symbol}: {last}")
    return parse(text)


def parse(text):
    """Cboe's files: DATE plus either OPEN, HIGH, LOW, CLOSE or one column named after the index. Takes the close, or that
    one value, and leaves out empty and zero readings."""
    out = {}
    for row in csv.DictReader(io.StringIO(text)):
        row = {(k or "").strip().upper(): (v or "").strip() for k, v in row.items()}
        value = row.get("CLOSE") or next((v for k, v in row.items() if k not in ("DATE", "OPEN", "HIGH", "LOW")), "")
        try:
            day, close = dt.datetime.strptime(row["DATE"], "%m/%d/%Y").date(), float(value)
        except (KeyError, ValueError):
            continue
        if close > 0:
            out[day] = e.num(close)
    return sorted(out.items())


def years_of(rows):
    years = {}
    for d, v in rows:
        years.setdefault(d.year, []).append([d.month * 100 + d.day, v])
    return {y: json.dumps(days, separators=(",", ":")) for y, days in years.items()}


def main():
    e.turso([(s, []) for s in TABLES])
    marks = e.turso([("SELECT value FROM meta WHERE key = 'cboe_at'", [])])[0]
    if marks and e.done_today({"at": marks[0][0]}, "at"):
        print("already read today", flush=True)
        return
    had_i, had_y = e.turso([("SELECT * FROM cboe_vol_index", []), ("SELECT symbol, year, days FROM cboe_vol_year", [])])
    had_i = {r[0]: tuple(r[1:]) for r in had_i}
    had_y = {(r[0], int(r[1])): r[2] for r in had_y}
    index, years = {}, {}
    for symbol, (name, on) in INDICES.items():
        rows = fetch(symbol)
        stored = sum(len(json.loads(v)) for (s, _), v in had_y.items() if s == symbol)
        if not rows or len(rows) < stored * .9:
            sys.exit(f"{symbol}: only {len(rows)} days came back, against {stored} stored")
        index[symbol] = (name, on, rows[0][0].isoformat(), rows[-1][0].isoformat(), LICENCE)
        years.update({(symbol, y): v for y, v in years_of(rows).items()})
    new_i = [(k, *v) for k, v in index.items() if had_i.get(k) != v]
    new_y = [(*k, v) for k, v in years.items() if had_y.get(k) != v]
    for c in e.chunks(new_y, 20):
        e.turso([("INSERT OR REPLACE INTO cboe_vol_year VALUES " + ",".join(["(?,?,?)"] * len(c)), [v for r in c for v in r])])
    for c in e.chunks(new_i, 40):
        e.turso([("INSERT OR REPLACE INTO cboe_vol_index VALUES " + ",".join(["(?,?,?,?,?,?)"] * len(c)), [v for r in c for v in r])])
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    e.turso([("INSERT OR REPLACE INTO meta VALUES (?,?)", ["cboe_at", stamp])])
    print(f"{stamp} wrote {len(new_i)} indices and {len(new_y)} year rows of {len(index)} indices, to {max(v[3] for v in index.values())}", flush=True)


if __name__ == "__main__":
    main()
