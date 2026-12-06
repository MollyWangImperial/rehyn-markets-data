"""Revenue by geography and by business segment for the companies in co_fact, from the SEC's Financial Statement Data
Sets: one zip a quarter, every XBRL fact filed that quarter, with its dimensions in the segments column.

Kept: revenue facts in US dollars for a quarter (3 months) or a year (12 months), reported by the company itself, split
along one axis only: Geographical (countries and regions) or BusinessSegments (operating segments, which for some
companies, such as Apple, are regions). The same filing's undivided figure is kept as the total, so shares add up.
Each fact keeps its first reported value and filing date, as co_fact does, so a backtest can avoid look-ahead, and the
latest value when a later filing revised it.

The first run reads every quarter from 2009 (about 70 files of 50 to 130 MB, an hour or two); later runs read new
quarters and the last two again. Files are streamed to disk and deleted, and the SEC's limits and declared user agent
apply (core.fetch's host gap). SEC data is public.
"""
import datetime as dt
import io
import os
import re
import tempfile
import zipfile

from core import BOT_UA, DB_PATH, Run, _session, _wait, scrub

URL = "https://www.sec.gov/files/dera/data/financial-statement-data-sets/{}.zip"
FIRST = (2009, 2)
REVENUE = {"RevenueFromContractWithCustomerExcludingAssessedTax": 0, "Revenues": 1, "RevenueFromContractWithCustomerIncludingAssessedTax": 2,
           "SalesRevenueNet": 3, "SalesRevenueGoodsNet": 4}   # lower is preferred where a company reports several
AXES = {"Geographical": "geography", "BusinessSegments": "business"}
COUNTRIES = {
    "US": "United States", "CN": "China", "HK": "Hong Kong", "TW": "Taiwan", "JP": "Japan", "KR": "South Korea", "IN": "India", "SG": "Singapore",
    "GB": "United Kingdom", "DE": "Germany", "FR": "France", "IT": "Italy", "ES": "Spain", "NL": "Netherlands", "IE": "Ireland", "CH": "Switzerland",
    "BE": "Belgium", "SE": "Sweden", "DK": "Denmark", "NO": "Norway", "FI": "Finland", "AT": "Austria", "PL": "Poland", "LU": "Luxembourg",
    "CA": "Canada", "MX": "Mexico", "BR": "Brazil", "AR": "Argentina", "CL": "Chile", "CO": "Colombia", "PE": "Peru", "AU": "Australia",
    "NZ": "New Zealand", "MY": "Malaysia", "TH": "Thailand", "ID": "Indonesia", "PH": "Philippines", "VN": "Vietnam", "IL": "Israel",
    "SA": "Saudi Arabia", "AE": "United Arab Emirates", "TR": "Turkey", "ZA": "South Africa", "RU": "Russia", "EG": "Egypt", "NG": "Nigeria",
}
SCHEMA = """CREATE TABLE IF NOT EXISTS co_segment(
  cik INTEGER NOT NULL,
  symbol TEXT,
  axis TEXT NOT NULL,          -- geography, business, or total for the undivided figure
  member TEXT NOT NULL,        -- as filed, without its namespace, such as CN, AsiaPacific or GreaterChinaSegment
  label TEXT,                  -- the member in words
  tag TEXT NOT NULL,
  period_end TEXT NOT NULL,
  months INTEGER NOT NULL,     -- 3 for a quarter, 12 for a year
  value REAL,                  -- as last reported
  first_value REAL,            -- as first reported
  first_filed TEXT,
  first_form TEXT,
  first_accession TEXT,
  last_filed TEXT,
  PRIMARY KEY(cik, axis, member, tag, period_end, months)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS ix_segment_symbol ON co_segment(symbol, period_end);
CREATE TABLE IF NOT EXISTS cat_fsds_done(quarter TEXT PRIMARY KEY, facts INTEGER, done_at TEXT);"""
UPSERT = """INSERT INTO co_segment VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
ON CONFLICT(cik, axis, member, tag, period_end, months) DO UPDATE SET
  symbol=excluded.symbol, label=excluded.label,
  value=CASE WHEN excluded.last_filed >= last_filed THEN excluded.value ELSE value END,
  last_filed=max(last_filed, excluded.last_filed),
  first_value=CASE WHEN (excluded.first_filed, excluded.first_accession) < (first_filed, first_accession) THEN excluded.first_value ELSE first_value END,
  first_form=CASE WHEN (excluded.first_filed, excluded.first_accession) < (first_filed, first_accession) THEN excluded.first_form ELSE first_form END,
  first_accession=CASE WHEN (excluded.first_filed, excluded.first_accession) < (first_filed, first_accession) THEN excluded.first_accession ELSE first_accession END,
  first_filed=min(first_filed, excluded.first_filed)"""


def label(member):
    """CN to China, AsiaPacific to Asia Pacific, GreaterChinaSegment to Greater China."""
    if member in COUNTRIES:
        return COUNTRIES[member]
    words = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", member)
    words = re.sub(r"\s+(Segment|Member)$", "", words).strip()
    return {"Non Us": "Outside the US", "Us": "United States"}.get(words, words)


def quarters(today=None):
    today = today or dt.date.today()
    y, q = FIRST
    while (y, q) <= (today.year, (today.month - 1) // 3 + 1):
        yield f"{y}q{q}"
        y, q = (y + 1, 1) if q == 4 else (y, q + 1)


def _download(quarter, folder):
    """The quarter's zip on disk, or None while the SEC has not published it. Streamed, with the SEC's host gap."""
    url = URL.format(quarter)
    _wait("www.sec.gov")
    ua = os.environ.get("REHYN_USER_AGENT") or BOT_UA
    with _session.get(url, headers={"User-Agent": ua, "Accept": "*/*"}, stream=True, timeout=600) as r:
        if r.status_code in (403, 404):
            return None
        r.raise_for_status()
        path = os.path.join(folder, f"{quarter}.zip")
        with open(path, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)
    return path


def read_quarter(path, companies):
    """Rows for co_segment from one quarter's zip: (cik, symbol, axis, member, label, tag, period_end, months, value, filed, form, accession)."""
    z = zipfile.ZipFile(path)
    subs = {}
    with z.open("sub.txt") as h:
        head = h.readline().decode().rstrip("\n").split("\t")
        ia, ic, iform, ifiled = head.index("adsh"), head.index("cik"), head.index("form"), head.index("filed")
        for line in io.TextIOWrapper(h, encoding="utf-8", errors="replace"):
            p = line.rstrip("\n").split("\t")
            cik = int(p[ic])
            if cik in companies:
                subs[p[ia]] = (cik, p[iform], f"{p[ifiled][:4]}-{p[ifiled][4:6]}-{p[ifiled][6:8]}")
    out = []
    with z.open("num.txt") as h:
        head = h.readline().decode().rstrip("\n").split("\t")
        ix = {k: head.index(k) for k in ("adsh", "tag", "ddate", "qtrs", "uom", "segments", "coreg", "value")}
        for line in io.TextIOWrapper(h, encoding="utf-8", errors="replace"):
            p = line.rstrip("\n").split("\t")
            sub = subs.get(p[ix["adsh"]])
            if not sub or p[ix["tag"]] not in REVENUE or p[ix["uom"]] != "USD" or p[ix["qtrs"]] not in ("1", "4") or p[ix["coreg"]] or not p[ix["value"]]:
                continue
            parts = dict(x.split("=", 1) for x in p[ix["segments"]].split(";") if "=" in x)
            if parts.get("ConsolidationItems", "OperatingSegments") != "OperatingSegments":
                continue   # eliminations and corporate items are not a segment's revenue
            parts.pop("ConsolidationItems", None)
            if not parts:
                axis, member = "total", "Total"
            elif len(parts) == 1 and next(iter(parts)) in AXES:
                (name, member), = parts.items()
                axis = AXES[name]
            else:
                continue   # split along two axes at once, such as a segment within a region
            cik, form, filed = sub
            d = p[ix["ddate"]]
            out.append((cik, companies[cik], axis, member, "Total revenue" if axis == "total" else label(member), p[ix["tag"]],
                        f"{d[:4]}-{d[4:6]}-{d[6:8]}", 3 if p[ix["qtrs"]] == "1" else 12, float(p[ix["value"]]), filed, form, p[ix["adsh"]]))
    return out


def segments(con):
    """Revenue by geography and by business segment, first and latest reported, for every company in co_fact."""
    con.executescript(SCHEMA)
    with Run(con, "sec_segments") as run_:
        companies = {r[0]: r[1] for r in con.execute("SELECT cik, min(symbol) FROM ref_asset WHERE cik IS NOT NULL AND asset_class='Equity' GROUP BY cik")}
        done = {r[0] for r in con.execute("SELECT quarter FROM cat_fsds_done")}
        todo = [q for q in quarters() if q not in done]
        todo += [q for q in sorted(done)[-2:] if q not in todo]   # the newest files are sometimes published again
        folder = tempfile.mkdtemp(prefix="fsds_", dir=str(DB_PATH.parent))   # on the data disk, beside the database
        read = 0
        try:
            for q in todo:
                path = _download(q, folder)
                if not path:
                    run_.note(f"{q} not published yet")
                    continue
                rows = read_quarter(path, companies)
                os.remove(path)
                con.executemany(UPSERT, [(c, s, ax, m, lb, t, pe, mo, v, v, f, fo, acc, f) for c, s, ax, m, lb, t, pe, mo, v, f, fo, acc in rows])
                con.execute("INSERT OR REPLACE INTO cat_fsds_done VALUES(?,?,?)", (q, len(rows), dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")))
                con.commit()
                read += 1
                run_.rows += len(rows)
        finally:
            for f in os.listdir(folder):
                os.remove(os.path.join(folder, f))
            os.rmdir(folder)
        stored = con.execute("SELECT count(*), count(DISTINCT cik) FROM co_segment").fetchone()
        run_.note(scrub(f"{read} quarters read, {stored[0]} facts for {stored[1]} companies"))
        if read and not stored[0]:
            raise RuntimeError("the quarters were read but no segment revenue was found")
