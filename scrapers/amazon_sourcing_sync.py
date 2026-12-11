"""SOURCING-view sales fallback sync (recoded ASINs).

Amazon sometimes recodes an ASIN under a manufacturer code that is not ours; it then
vanishes from manufacturingView / the real-time report and the SKU shows zero Amazon
sales (e.g. SOL-INS-TUM-252 / B0DPSVZZV1). This pulls the SOURCING distributor view of
GET_VENDOR_SALES_REPORT for days D-2..D-7 and ingests shipped units (revenue 0,
data_source='sp_api_sourcing') for ASINs the normal reports have NOT returned.

Queue hygiene: GET_VENDOR_SALES_REPORT runs ONE at a time; a redundant raise can block
Amazon's queue 20-35 min. So each day reuses any matching report already in the queue,
and the run raises at most `max_new` NEW reports; days still processing are picked up on
the next run (nothing is re-raised).

Usage:
  python -m scrapers.amazon_sourcing_sync                  # D-2..D-7, raise <= 2 new
  python -m scrapers.amazon_sourcing_sync --max-new 1
  python -m scrapers.amazon_sourcing_sync --dry-run        # reuse-only, never raises
  python -m scrapers.amazon_sourcing_sync 2026-12-01 2026-12-05
"""
import json
import logging
import sys
import time
from datetime import date, timedelta
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
                    stream=sys.stderr)
logger = logging.getLogger("scrapers.amazon_sourcing_sync")

# Days already pulled + ingested, so the daily sync doesn't re-raise a report for
# them (the 12h report-reuse window can't dedupe across days).
CHECKED_FILE = Path("data/raw/amazon_sp_api/.sourcing_checked.json")


def _load_checked() -> set:
    try:
        return set(json.loads(CHECKED_FILE.read_text()))
    except Exception:
        return set()


def _save_checked(s: set) -> None:
    try:
        CHECKED_FILE.parent.mkdir(parents=True, exist_ok=True)
        CHECKED_FILE.write_text(json.dumps(sorted(s)))
    except Exception:
        pass


def sync(start_day=None, end_day=None, lag_days: int = 2, back_days: int = 7,
         max_new: int = 2, dry_run: bool = False,
         max_polls: int = 30, interval: int = 20, force: bool = False) -> dict:
    from scrapers.amazon_sp_api_scraper import AmazonSPAPIScraper
    from ingest_daily import ingest_amazon_sourcing

    end = end_day or (date.today() - timedelta(days=lag_days))
    start = start_day or (date.today() - timedelta(days=back_days))
    if isinstance(start, str):
        start = date.fromisoformat(start)
    if isinstance(end, str):
        end = date.fromisoformat(end)

    scraper = AmazonSPAPIScraper()
    checked = _load_checked()
    results, new_raised = {}, 0
    d = end  # newest day first (freshest data); older days reuse if already queued
    while d >= start:
        di = d.isoformat()
        if di in checked and not force:
            results[di] = "already-pulled"
            d -= timedelta(days=1)
            continue
        allow_raise = (not dry_run) and (new_raised < max_new)
        try:
            res = scraper.pull_sourcing_sales(d, max_polls=max_polls, interval=interval,
                                              raise_if_absent=allow_raise)
        except Exception as e:
            res = {"status": "error", "error": str(e)}
        st = res.get("status")
        if st == "success":
            if res.get("source") == "new":
                new_raised += 1
            rows = res.get("rows") or []
            n = ingest_amazon_sourcing(d, rows)
            checked.add(di); _save_checked(checked)
            results[di] = f"ok({res.get('source')}) rows={len(rows)} upserted={n}"
        elif st == "pending":
            if res.get("raised"):
                new_raised += 1
            results[d.isoformat()] = f"pending(report={res.get('report_id')})"
        else:
            results[d.isoformat()] = f"error: {res.get('error')}"
        logger.info("%s -> %s  (new raised so far: %d/%d)", d, results[d.isoformat()],
                    new_raised, max_new)
        time.sleep(8)  # be gentle on the queue
        d -= timedelta(days=1)

    summary = " | ".join(f"{k}={v}" for k, v in sorted(results.items()))
    logger.info("SOURCING SYNC %s..%s (max_new=%d dry_run=%s): %s",
                start, end, max_new, dry_run, summary)
    print(f"SOURCING_SYNC_COMPLETE {start}..{end} :: {summary}")
    return results


if __name__ == "__main__":
    args = sys.argv[1:]
    dry = "--dry-run" in args
    mx = 2
    if "--max-new" in args:
        mx = int(args[args.index("--max-new") + 1])
    dates = [a for a in args if not a.startswith("--") and a[:2].isdigit()]
    s = dates[0] if len(dates) >= 1 else None
    e = dates[1] if len(dates) >= 2 else None
    sync(start_day=s, end_day=e, max_new=mx, dry_run=dry)
