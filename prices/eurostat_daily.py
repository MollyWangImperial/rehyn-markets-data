"""Daily refresh of Eurostat's economic sentiment indicator and the EU convergence 10 year government bond yields, for the
EU, the euro area, EFTA and candidate countries, in the tables named sentiment_analysis_* of rehyn-prices-personal. The
research agent reads them (europe_confidence). Cleared for use on Rehyn Markets (owner, 26 November 2026).

Eurostat publishes them monthly, so most runs find nothing new and write nothing: only rows that changed are written. A
source that comes back empty, or much shorter than what is stored, stops the run with an error and changes nothing.
Moved here from the owner's PC on 26 November 2026.
"""
import datetime as dt
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import eodhd_daily as e

SECTION = "sentiment_analysis"
LICENCE = "Eurostat: cleared for use on Rehyn Markets, including display to its readers (owner, 26 November 2026)"
SETS = [("ei_bssi_m_r2", {"indic": "BS-ESI-I", "s_adj": "SA"}, "sentiment", "economic sentiment indicator", "Index, long run average = 100"),
        ("irt_lt_mcby_m", {"int_rt": "MCBY"}, "bond_10y", "10 year government bond yield (EU convergence criterion)", "Percent")]
EU_GEO = {
    "AT": "Austria", "BE": "Belgium", "BG": "Bulgaria", "HR": "Croatia", "CY": "Cyprus", "CZ": "Czechia", "DK": "Denmark", "EE": "Estonia",
    "FI": "Finland", "FR": "France", "DE": "Germany", "EL": "Greece", "HU": "Hungary", "IE": "Ireland", "IT": "Italy", "LV": "Latvia",
    "LT": "Lithuania", "LU": "Luxembourg", "MT": "Malta", "NL": "Netherlands", "PL": "Poland", "PT": "Portugal", "RO": "Romania",
    "SK": "Slovakia", "SI": "Slovenia", "ES": "Spain", "SE": "Sweden",
    "IS": "Iceland", "LI": "Liechtenstein", "NO": "Norway", "CH": "Switzerland",
    "AL": "Albania", "BA": "Bosnia and Herzegovina", "GE": "Georgia", "MD": "Moldova", "ME": "Montenegro", "MK": "North Macedonia",
    "RS": "Serbia", "TR": "Turkey", "UA": "Ukraine",
}
EURO_AREA = ("EA", "EA21", "EA20", "EA19")   # the changing composition first, then the latest fixed one
API = "https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/"
UA = "RehynMarkets/1.0 (+https://markets.rehyn.com)"


def fetch(dataset, filters, since):
    """One Eurostat query, retried on rate limits and server errors."""
    url = API + dataset + "?" + urllib.parse.urlencode({"format": "JSON", "lang": "EN", "sinceTimePeriod": since, **filters})
    last = None
    for attempt in range(4):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=300) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as err:
            if err.code not in (429, 500, 502, 503, 504):
                raise
            last = err
        except (urllib.error.URLError, TimeoutError) as err:
            last = err
        time.sleep(6 * (attempt + 1))
    raise RuntimeError(f"Eurostat did not answer for {dataset}: {last}")


def jsonstat(body):
    """A JSON-stat answer as {(geo, time): value}, for a query that fixes every other dimension."""
    ids, sizes, dims = body["id"], body["size"], body["dimension"]
    keys = []
    for d in ids:
        idx = dims[d]["category"]["index"]
        keys.append(sorted(idx, key=idx.get) if isinstance(idx, dict) else list(idx))
    strides = [1] * len(ids)
    for i in range(len(ids) - 2, -1, -1):
        strides[i] = strides[i + 1] * sizes[i + 1]
    gi, ti = ids.index("geo"), ids.index("time")
    out = {}
    values = body.get("value") or {}
    for flat, v in (values.items() if isinstance(values, dict) else enumerate(values)):
        if v is None:
            continue
        n = int(flat)
        pos = [(n // strides[i]) % sizes[i] for i in range(len(ids))]
        out[(keys[gi][pos[gi]], keys[ti][pos[ti]])] = v
    return out


def day_of(period):
    """2026-03 becomes the first day of the month."""
    p = str(period)
    return f"{p}-01" if len(p) == 7 else p[:10]


def collect():
    series, years = {}, {}
    for dataset, filters, suffix, measure, units in SETS:
        got = jsonstat(fetch(dataset, filters, "2000-01"))
        euro = next((g for g in EURO_AREA if any(k[0] == g for k in got)), None)
        places = {**({euro: "Euro area"} if euro else {}), "EU27_2020": "European Union", **EU_GEO}
        for geo, name in places.items():
            obs = sorted((day_of(t), v) for (g, t), v in got.items() if g == geo)
            if not obs:
                continue
            sid = f"estat:{'EA' if geo == euro else geo}:{suffix}"
            series[sid] = (f"{name}: {measure}", units, "Monthly", f"Eurostat {dataset}", obs[0][0], obs[-1][0], LICENCE)
            for d, v in obs:
                years.setdefault((sid, int(d[:4])), []).append([int(d[5:7] + d[8:10]), e.num(float(v))])
        if not any(s.endswith(suffix) for s in series):
            sys.exit(f"no data for {suffix}")
    return series, {k: json.dumps(o, separators=(",", ":")) for k, o in years.items()}


def chunks(rows, n):
    for i in range(0, len(rows), n):
        yield rows[i:i + n]


def main():
    marks = e.turso([("SELECT value FROM meta WHERE key = 'eurostat_at'", [])])[0]
    if marks and e.done_today({"at": marks[0][0]}, "at"):
        print("already read today", flush=True)
        return
    series, years = collect()
    had_s, had_y = e.turso([(f"SELECT * FROM {SECTION}_series", []), (f"SELECT series_id, year, obs FROM {SECTION}_year", [])])
    had_s = {r[0]: tuple(r[1:]) for r in had_s}
    had_y = {(r[0], int(r[1])): r[2] for r in had_y}
    if len(years) < len(had_y) / 2:
        sys.exit(f"only {len(years)} year rows came back, against {len(had_y)} stored")
    new_s = [(k, *v) for k, v in series.items() if had_s.get(k) != v]
    new_y = [(*k, v) for k, v in years.items() if had_y.get(k) != v]
    for c in chunks(new_s, 100):
        e.turso([(f"INSERT OR REPLACE INTO {SECTION}_series VALUES " + ",".join(["(?,?,?,?,?,?,?,?)"] * len(c)), [v for r in c for v in r])])
    for c in chunks(new_y, 40):
        e.turso([(f"INSERT OR REPLACE INTO {SECTION}_year VALUES " + ",".join(["(?,?,?)"] * len(c)), [v for r in c for v in r])])
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    e.turso([(f"INSERT OR REPLACE INTO {SECTION}_readme VALUES (?,?),(?,?)", ["use", f"Eurostat series. {LICENCE}.", "updated_at", stamp]),
             ("INSERT OR REPLACE INTO meta VALUES (?,?)", ["eurostat_at", stamp])])
    last = max(v[5] for v in series.values())
    print(f"{stamp} wrote {len(new_s)} series and {len(new_y)} year rows of {len(series)} series, to {last}", flush=True)


if __name__ == "__main__":
    main()
