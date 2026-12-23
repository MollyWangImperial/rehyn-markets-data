"""Daily top-up of EODHD news sentiment for our assets in the personal database. Cleared for use on Rehyn Markets (owner, 26 November 2026).

Takes the last ten days again for every asset, because EODHD adds late articles, and merges them into eodhd_sentiment.
An asset new to the list gets its whole history. Days that have not finished are left for the next run.
Same environment as eodhd_daily.py.
"""
import datetime as dt
import sys

import eodhd_daily as e

BACK = 10


def main():
    codes, have, marks = e.turso([("SELECT code FROM eodhd_asset WHERE our_symbol IS NOT NULL", []), ("SELECT DISTINCT code FROM eodhd_sentiment", []),
                                  ("SELECT value FROM meta WHERE key = 'eodhd_sentiment_at'", [])])
    if marks and e.done_today({"at": marks[0][0]}, "at"):
        e.say("sentiment already updated today")
        return
    have = {r[0] for r in have}
    last = dt.date.fromisoformat(marks[0][0][:10]) if marks else dt.date(2005, 1, 1)
    start = (min(last, e.TODAY) - dt.timedelta(days=BACK)).isoformat()
    keyed, failed = {}, {}

    def one(code):
        got = e.get("sentiments", cost=5, s=code, **{"from": start if code in have else "2005-01-01", "to": e.TODAY.isoformat()}) or {}
        for r in next(iter(got.values()), []) if isinstance(got, dict) else []:
            d = r.get("date") or ""
            if d and d < e.TODAY.isoformat():
                with e.lock:
                    keyed.setdefault((code, int(d[:4])), []).append([int(d[5:7] + d[8:10]), r.get("count"), e.num(r.get("normalized"))])
        return 1
    e.many(one, [r[0] for r in codes], failed)
    n, _ = e.store("eodhd_sentiment", keyed)
    for code, why in list(failed.items())[:10]:
        print("  failed:", code, why)
    ok = bool(keyed) and len(failed) <= e.MAX_FAILED * len(codes)
    if ok:
        e.turso([("INSERT OR REPLACE INTO meta VALUES (?,?)", ["eodhd_sentiment_at", e.NOW.strftime("%Y-%m-%dT%H:%M:%SZ")])])
    e.say(f"sentiment {'done' if ok else 'FAILED'}: {len({c for c, _ in keyed}):,} of {len(codes)} assets since {start}, {n:,} Turso rows, {len(failed)} failed")
    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
