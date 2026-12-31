"""Daily top-up of the Turso database rehyn-prices-personal from EODHD. Runs on GitHub Actions.

EODHD's data is cleared for use on Rehyn Markets, including display to its readers (owner, 26 November 2026). This job has its own private repository and a token for this one database only.

Each run:
  1. takes the last few US trading days from the bulk files and merges them into every US stock and ETF already stored;
  2. refreshes our non-US assets one by one;
  3. downloads the whole history again for any asset with a split or dividend since the last run, or whose stored
     adjustment moved, because those change every earlier adjusted close;
  4. adds US stocks and ETFs listed since the last run, and the shares abroad in listings_abroad.json not stored yet;
  5. refreshes the last week of hourly bars for our assets.
Days and hours that have not finished are left for the next run. Rows that did not change are not written.

  python prices/eodhd_daily.py            the top-up
  python prices/eodhd_daily.py --abroad   only step 4's shares abroad: adds those not stored yet, with their whole history

Environment: EODHD_API_KEY, TURSO_URL (https://...turso.io) and TURSO_TOKEN (read and write, this database only).
Keys are never printed. Uses the Python standard library only.
"""
import concurrent.futures as cf
import datetime as dt
import http.client
import json
import os
import pathlib
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

API = "https://eodhd.com/api"
LICENCE = "EODHD: cleared for use on Rehyn Markets, including display to its readers (owner, 26 November 2026)"
US_EXCHANGES = {"NYSE", "NASDAQ", "NYSE ARCA", "NYSE MKT", "BATS", "AMEX"}
US_TYPES = {"Common Stock", "ETF"}
OVERLAP = 8          # calendar days taken again each run, so late corrections are picked up
MAX_GAP = 40         # a longer silence needs a full download, not a top-up
MAX_CALLS = 30_000   # stop well before the plan's 100,000 a day if something loops
MAX_FAILED = 0.02    # the run counts as failed when more than this share of assets failed
ABROAD = pathlib.Path(__file__).resolve().parent / "listings_abroad.json"
ABROAD_TYPES = {"Common Stock"}
NOW = dt.datetime.now(dt.timezone.utc)
TODAY = NOW.date()
calls = {"n": 0}
lock = threading.Lock()


def get(path, cost=1, **params):
    """One EODHD request, retried on rate limits, dropped connections and server errors."""
    with lock:
        calls["n"] += cost
        if calls["n"] > MAX_CALLS:
            raise RuntimeError(f"stopped at {MAX_CALLS:,} API calls")
    q = urllib.parse.urlencode({**params, "api_token": os.environ["EODHD_API_KEY"].strip(), "fmt": "json"})
    for attempt in range(6):
        try:
            with urllib.request.urlopen(f"{API}/{path}?{q}", timeout=120) as r:
                return json.loads(r.read() or b"[]")
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if e.code not in (429, 500, 502, 503, 504) or attempt == 5:
                raise RuntimeError(f"HTTP {e.code} for {path}") from None
        except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException, json.JSONDecodeError) as e:
            if attempt == 5:
                raise RuntimeError(f"{type(e).__name__} for {path}") from None
        time.sleep(5 * (attempt + 1))


def arg(v):
    if v is None:
        return {"type": "null"}
    if isinstance(v, int):
        return {"type": "integer", "value": str(v)}
    if isinstance(v, float):
        return {"type": "float", "value": v}
    return {"type": "text", "value": str(v)}


def turso(stmts):
    """Runs statements and returns each one's rows. Every write here can be repeated safely, so any error is retried."""
    body = json.dumps({"requests": [{"type": "execute", "stmt": {"sql": s, "args": [arg(a) for a in args]}} for s, args in stmts] + [{"type": "close"}]}).encode()
    url = os.environ["TURSO_URL"].strip().replace("libsql://", "https://").rstrip("/") + "/v2/pipeline"
    for attempt in range(6):
        try:
            req = urllib.request.Request(url, body, {"Authorization": "Bearer " + os.environ["TURSO_TOKEN"].strip(), "Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=180) as r:
                results = json.loads(r.read())["results"][:len(stmts)]
            bad = next((x for x in results if x["type"] != "ok"), None)
            if not bad:
                return [[[c.get("value") for c in row] for row in x["response"]["result"]["rows"]] for x in results]
            problem = "Turso: " + bad.get("error", {}).get("message", "statement failed")[:200]
        except urllib.error.HTTPError as e:
            problem = f"Turso: HTTP {e.code}"
            if e.code in (400, 401, 403, 404):
                raise RuntimeError(problem) from None
        except (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException, json.JSONDecodeError) as e:
            problem = f"Turso: {type(e).__name__}"
        if attempt == 5:
            raise RuntimeError(problem)
        time.sleep(3 * (attempt + 1))


def num(v):
    return None if v is None else float(f"{v:.6g}")


def day(r):
    d = r["date"]
    return [int(d[5:7] + d[8:10]), num(r.get("open")), num(r.get("high")), num(r.get("low")), num(r.get("close")), num(r.get("adjusted_close")), r.get("volume")]


def finished(rows):
    return [r for r in rows or [] if r.get("date") and r["date"] < TODAY.isoformat() and r.get("close") is not None]


def chunks(rows, size):
    for i in range(0, len(rows), size):
        yield rows[i:i + size]


def pack(rows):
    return json.dumps(rows, separators=(",", ":"))


def store(table, keyed):
    """Merges new lines into stored rows. keyed: {(code, period): [line, ...]}. Returns the rows written and, for each
    key, what was stored before. A stored line is only ever replaced by a newer copy of itself, never dropped."""
    column, period = ("bars", "month") if table == "eodhd_month" else ("days", "year")
    before, written, jobs = {}, 0, []
    by_period = {}
    for code, p in keyed:
        by_period.setdefault(p, []).append(code)
    for p, codes in by_period.items():
        jobs += [(p, c) for c in chunks(sorted(codes), 40)]

    def one(job):
        p, codes = job
        rows = turso([(f"SELECT code, {column} FROM {table} WHERE {period} = ? AND code IN ({','.join('?' * len(codes))})", [p, *codes])])[0]
        old = {c: json.loads(v) for c, v in rows}
        out = []
        for c in codes:
            lines = {x[0]: x for x in old.get(c, [])}
            lines.update({x[0]: x for x in keyed[(c, p)]})
            new = [lines[k] for k in sorted(lines)]
            if new != old.get(c):
                out.append((c, p, pack(new)))
        for part in chunks(out, 20):
            turso([(f"INSERT OR REPLACE INTO {table} VALUES " + ",".join(["(?,?,?)"] * len(part)), [x for r in part for x in r])])
        return len(out), {(c, p): old.get(c, []) for c in codes}

    with cf.ThreadPoolExecutor(6) as pool:
        for n, old in pool.map(one, jobs):
            written += n
            before.update(old)
    return written, before


def by_year(fresh):
    keyed = {}
    for code, rows in fresh.items():
        for r in rows:
            keyed.setdefault((code, int(r["date"][:4])), []).append(day(r))
    return keyed


def whole(code, info=None, empty_ok=True):
    """Downloads one asset's whole daily history and replaces what is stored. Returns the rows written. A new asset
    (info given) is listed even before it has a close, unless empty_ok is False."""
    rows = finished(get(f"eod/{code}", **{"from": "1985-01-01"}))
    if not rows and not empty_ok:
        raise RuntimeError("no daily prices")
    if not rows and info is None:
        return 0
    years = {}
    for r in rows:
        years.setdefault(int(r["date"][:4]), []).append(day(r))
    out = [(code, y, pack(d)) for y, d in years.items()]
    for part in chunks(out, 20):
        turso([("INSERT OR REPLACE INTO eodhd_year VALUES " + ",".join(["(?,?,?)"] * len(part)), [x for r in part for x in r])])
    first, last = (rows[0]["date"], rows[-1]["date"]) if rows else (None, None)
    if info:
        turso([("INSERT OR REPLACE INTO eodhd_asset VALUES (?,?,?,?,?,?,?,?,?)", [code, *info, None, first, last, LICENCE])])
    else:
        turso([("UPDATE eodhd_asset SET first = ?, last = ? WHERE code = ?", [first, last, code])])
    return len(out) + 1


def many(work, items, failed, workers=6):
    """Runs work over items; one failing item never stops the rest."""
    total = 0
    with cf.ThreadPoolExecutor(workers) as pool:
        futures = {pool.submit(work, i): i for i in items}
        for f in cf.as_completed(futures):
            try:
                total += f.result()
            except Exception as e:  # noqa: BLE001
                failed[str(futures[f])] = str(e)[:150]
    return total


def abroad_wanted():
    """The shares abroad to hold, from listings_abroad.json: {code: [name, type, exchange, currency]}. A whole exchange
    named there is read from EODHD's list of its listings (one API call), keeping the listing types it names and, when
    it names one, only the listings in that money (CNY keeps China's A-shares and leaves out its B-shares, which
    Shanghai quotes in dollars and Shenzhen in Hong Kong dollars), leaving out the codes that start as its skip list
    says (EODHD lists China's REIT funds, 508 in Shanghai and 18 in Shenzhen, and two Shenzhen B-shares, 2, as stocks)."""
    m = json.loads(ABROAD.read_text(encoding="utf-8"))
    out = {c: [v.get("name"), v.get("type"), v.get("exchange"), v.get("currency")] for c, v in (m.get("codes") or {}).items()}
    for ex, how in (m.get("exchanges") or {}).items():
        types = set((how or {}).get("types") or ABROAD_TYPES)
        money = (how or {}).get("currency")
        skip = tuple((how or {}).get("skip") or ())
        for r in get(f"exchange-symbol-list/{ex}") or []:
            code = f"{r.get('Code')}.{ex}"
            if r.get("Code") and r.get("Type") in types and (not money or r.get("Currency") == money) and not (skip and str(r["Code"]).startswith(skip)) and code not in out:
                out[code] = [r.get("Name"), r.get("Type"), ex, r.get("Currency")]
    return out


def add_abroad(known, failed):
    """Adds the listed shares abroad that are not stored yet, each with its whole daily history (one API call each). From
    then on the top-up refreshes them with the other non-US assets. Returns (assets added, Turso rows written)."""
    new = {c: info for c, info in abroad_wanted().items() if c not in known}
    n = many(lambda c: whole(c, new[c], empty_ok=False), sorted(new), failed)
    return len([c for c in new if c not in failed]), n


def abroad_only():
    """python prices/eodhd_daily.py --abroad: only the shares abroad, at once, without waiting for the next top-up."""
    missing = [k for k in ("EODHD_API_KEY", "TURSO_URL", "TURSO_TOKEN") if not os.environ.get(k, "").strip()]
    if missing:
        sys.exit("not set: " + ", ".join(missing))
    failed = {}
    added, n = add_abroad({c for c, *_ in turso([("SELECT code FROM eodhd_asset", [])])[0]}, failed)
    for code, why in failed.items():
        print("  failed:", code, why)
    say(f"shares abroad: {added} added, {n:,} Turso rows, {len(failed)} failed")
    if failed:
        sys.exit(1)


def market_day(when):
    """The US trading day whose close is the latest one out at a moment: the day 22 hours earlier, or the weekday before
    it. A run at 23:47 UTC on a Tuesday belongs to Tuesday's close; one at 14:27 UTC to Monday's."""
    d = (when - dt.timedelta(hours=22)).date()
    while d.weekday() >= 5:
        d -= dt.timedelta(days=1)
    return d


def done_today(meta, key):
    """True when a scheduled run has nothing left to do: an earlier run already wrote the latest close. Counted by trading
    day, not by the date of the run, since GitHub may start a schedule many hours late."""
    stamp = meta.get(key) or ""
    if os.environ.get("ONCE_A_DAY") != "1" or len(stamp) < 19:
        return False
    return market_day(dt.datetime.fromisoformat(stamp[:19]).replace(tzinfo=dt.timezone.utc)) == market_day(NOW)


def say(text):
    print(f"{time.strftime('%H:%M:%S', time.gmtime())} {text}; {calls['n']:,} API calls so far", flush=True)


def main():
    missing = [k for k in ("EODHD_API_KEY", "TURSO_URL", "TURSO_TOKEN") if not os.environ.get(k, "").strip()]
    if missing:
        sys.exit("not set: " + ", ".join(missing))
    failed, rows_written = {}, 0
    assets, meta = turso([("SELECT code, our_symbol, last FROM eodhd_asset", []), ("SELECT key, value FROM meta WHERE key LIKE 'eodhd%'", [])])
    meta = dict(meta)
    if done_today(meta, "eodhd_updated_at"):
        say("already updated today")
        return
    if not assets:
        sys.exit("eodhd_asset is empty: this is a top-up, the first download has to be done first")
    last_run = dt.date.fromisoformat((meta.get("eodhd_updated_at") or meta["eodhd_daily_at"])[:10])
    if (TODAY - last_run).days > MAX_GAP:
        sys.exit(f"last update was {last_run}, more than {MAX_GAP} days ago: download everything again instead")
    known = {c for c, *_ in assets}
    last = {c: d for c, _, d in assets}
    us = {c for c in known if c.endswith(".US")}
    ours = [c for c, sym, _ in assets if sym]
    others = sorted(known - us)
    since = min(last_run, TODAY - dt.timedelta(days=1)) - dt.timedelta(days=OVERLAP - 1)
    say(f"{len(known):,} assets ({len(us):,} US, {len(others)} other), last update {last_run}")

    # US daily prices from the bulk files, and the assets whose earlier adjusted closes changed.
    fresh, changed = {}, set()
    # The close this run is for (market_day): a run late in the evening UTC belongs to that same day's close, so its bulk
    # file is read too. Before that, today's bulk file is skipped and today is read only for splits and dividends, since
    # EODHD adjusts earlier closes as soon as the ex-date begins.
    target = market_day(NOW)
    d = since
    while d <= TODAY:
        if d.weekday() < 5:
            for r in (get("eod-bulk-last-day/US", cost=100, date=d.isoformat()) or [] if d < TODAY or d <= target else []):
                code = f"{r.get('code')}.US"
                if code in us and r.get("date") == d.isoformat():
                    fresh.setdefault(code, []).extend(finished([r]))
            if d >= last_run - dt.timedelta(days=2):
                for kind in ("splits", "dividends"):
                    changed |= {f"{r.get('code')}.US" for r in get("eod-bulk-last-day/US", cost=100, date=d.isoformat(), type=kind) or []} & us
        d += dt.timedelta(days=1)
    say(f"US bulk files from {since}: {len(fresh):,} assets with prices, {len(changed):,} with a split or dividend")
    if not fresh:
        sys.exit("the US bulk files held no prices for assets we store")

    # Our non-US assets, one request each.
    from_day = (since - dt.timedelta(days=5)).isoformat()

    def recent(code):
        got = finished(get(f"eod/{code}", **{"from": from_day}))
        with lock:
            fresh[code] = got
        return 1
    many(recent, others, failed)
    n, before = store("eodhd_year", by_year(fresh))
    rows_written += n
    # A stored day whose adjustment (adjusted close over close) moved means every earlier day's did too.
    for code, rows in fresh.items():
        for r in rows:
            new = day(r)
            old = next((x for x in before.get((code, int(r["date"][:4])), []) if x[0] == new[0]), None)
            if old and all((old[4], old[5], new[4], new[5])) and abs((new[5] / new[4]) / (old[5] / old[4]) - 1) > 0.0005:
                changed.add(code)
                break
    ends = [(max(r["date"] for r in rows), c) for c, rows in fresh.items() if rows]
    ends = [(e, c) for e, c in ends if e > (last.get(c) or "")]
    for part in chunks(ends, 200):
        turso([("UPDATE eodhd_asset SET last = ?, first = coalesce(first, ?) WHERE code = ?", [e, e, c]) for e, c in part])
    say(f"recent days: {n:,} Turso rows, {len(ends):,} assets moved forward")

    n = many(whole, sorted(changed), failed)
    rows_written += n
    say(f"whole history again for {len(changed):,} assets: {n:,} Turso rows")

    # New US listings.
    listed = get("exchange-symbol-list/US") or []
    new = {f"{r['Code']}.US": [r.get("Name"), r.get("Type"), r.get("Exchange"), r.get("Currency")] for r in listed
           if r.get("Exchange") in US_EXCHANGES and r.get("Type") in US_TYPES and f"{r['Code']}.US" not in known}
    n = many(lambda c: whole(c, new[c]), sorted(new), failed)
    rows_written += n
    say(f"new listings: {len(new)}")
    added, n = add_abroad(known, failed)
    rows_written += n
    say(f"shares abroad from listings_abroad.json: {added} added")

    # Hourly bars for our assets, a week at a time.
    start = dt.datetime.combine(since - dt.timedelta(days=2), dt.time(), dt.timezone.utc)
    hour = int(NOW.replace(minute=0, second=0, microsecond=0).timestamp())
    keyed = {}

    def hourly(code):
        got = get(f"intraday/{code}", cost=5, interval="1h", **{"from": int(start.timestamp()), "to": int(NOW.timestamp())}) or []
        for r in got:
            if r.get("timestamp") and int(r["timestamp"]) < hour and r.get("close") is not None:
                t = dt.datetime.fromtimestamp(int(r["timestamp"]), dt.timezone.utc)
                with lock:
                    keyed.setdefault((code, t.year * 100 + t.month), []).append(
                        [t.day * 100 + t.hour, num(r.get("open")), num(r.get("high")), num(r.get("low")), num(r.get("close")), r.get("volume")])
        return 1
    many(hourly, ours, failed)
    n, _ = store("eodhd_month", keyed)
    rows_written += n
    say(f"hourly bars: {len({c for c, _ in keyed}):,} of {len(ours)} assets, {n:,} Turso rows")

    for code, why in list(failed.items())[:20]:
        print("  failed:", code, why)
    ok = len(failed) <= MAX_FAILED * len(known)
    # The mark says the close this run is for is stored, so it moves only once that close is in: on 11 December 2026 a
    # late run marked the day done without its close, and every later run that day and the next skipped as already
    # updated. A run before EODHD has the close leaves the mark for the next run to try again.
    newest_us = max((r["date"] for c, rows in fresh.items() if c in us for r in rows), default="")
    have_close = newest_us >= target.isoformat()
    if not have_close:
        say(f"the close for {target} is not out yet (newest US close {newest_us or 'none'}); the next run will try again")
    if ok and have_close:   # only a good, complete run moves the mark, so the next one covers a bad run's days again
        turso([("INSERT OR REPLACE INTO meta VALUES (?,?)", ["eodhd_updated_at", NOW.strftime("%Y-%m-%dT%H:%M:%SZ")])])
    say(f"{'done' if ok else 'FAILED'}: {rows_written:,} Turso rows written, {len(failed)} failed, {time.time() - NOW.timestamp():.0f} s")
    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    abroad_only() if "--abroad" in sys.argv else main()
