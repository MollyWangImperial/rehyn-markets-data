"""The daily price top-up, run by the cloud worker every three hours (worker.py) in place of the GitHub Actions workflow
"EODHD daily top-up" in the private repository personal-prices, whose schedule often started hours late or not at all
(moved 23 December 2026).

  python -I ingest/prices_job.py          a scheduled run: does nothing once the latest US close is stored
  python -I ingest/prices_job.py --all    every step, whatever is already stored

The steps are the scripts in prices/, in the workflow's order: EODHD prices into rehyn-prices-personal, then news
sentiment, Eurostat, Cboe's volatility indices, and last the site's own copy, rehyn-prices-licensed. A step that fails
does not stop the ones after it, as in the workflow. Each scheduled run checks in with the AI service's watchdog as the
job "prices".

Settings, from the service's environment: EODHD_API_KEY, TURSO_URL and TURSO_TOKEN (rehyn-prices-personal, read and
write), SITE_DB_URL and SITE_DB_TOKEN (rehyn-prices-licensed, read and write), and EIA_API_KEY for Brent spot (the
EIA's website refuses this network; its data interface does not). Without the first three nothing runs.
The weekly DoltHub refresh stays on GitHub Actions: it downloads tables of up to 3 GB, which the worker has no room for.
"""
import os
import pathlib
import subprocess
import sys
import time

HERE_INGEST = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE_INGEST))

import checkin  # noqa: E402
from core import ROOT  # noqa: E402

HERE = ROOT / "prices"
STEPS = (("prices", "eodhd_daily.py"), ("news sentiment", "sentiment_daily.py"), ("Eurostat", "eurostat_daily.py"),
         ("Cboe volatility", "cboe_daily.py"), ("site prices", "site_prices.py"))
NEEDED = ("EODHD_API_KEY", "TURSO_URL", "TURSO_TOKEN")
STEP_LIMIT = 50 * 60


def main():
    scheduled = "--all" not in sys.argv
    missing = [k for k in NEEDED if not os.environ.get(k, "").strip()]
    if missing:
        # Not set up on this service yet: said in the log, and no check-in, so the watchdog does not alert for it.
        print(f"prices: not set: {', '.join(missing)}; nothing run", flush=True)
        return 0
    env = {**os.environ, "ONCE_A_DAY": "1" if scheduled else "", "PYTHONIOENCODING": "utf-8"}
    failed, began = [], time.time()
    for name, script in STEPS:
        # Not isolated (-I): the steps import eodhd_daily from their own folder.
        try:
            code = subprocess.run([sys.executable, script], cwd=HERE, env=env, timeout=STEP_LIMIT).returncode
        except subprocess.TimeoutExpired:
            code = "timed out"
        if code != 0:
            failed.append(f"{name} ({code})")
    took = round((time.time() - began) / 60, 1)
    detail = f"failed: {', '.join(failed)}; took {took} minutes" if failed else f"all steps finished in {took} minutes"
    print(f"prices: {detail}", flush=True)
    if scheduled:
        # Every three hours, so a job quiet for a day and a half has missed several runs.
        checkin.send("prices", not failed, detail, every_minutes=36 * 60)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
