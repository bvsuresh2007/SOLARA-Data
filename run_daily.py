"""SOLARA full daily scraper pipeline.

This is the pipeline the "SOLARA Daily Scraper" Windows task runs (via
run_scrapers.bat). It reproduces the manual dailyrun that had been run by hand
while run_scrapers.bat was missing.

Pipeline (NO EasyEcom — standing rule; WH stock is authoritative from Atlas):
  1. Amazon SP-API real-time sales (settled)  -> daily_sales
  2. Shopify re-pull (settles the target day) -> daily_sales + city_daily_sales
  3. Blinkit / Swiggy / Zepto sales + SOH      -> daily_sales + inventory_snapshots
  4. Atlas WH stock (ERPNext Bin, live)        -> inventory_snapshots.solara_stock (easyecom portal)
  5. Amazon PI city                             -> city_daily_sales
  6. Data Kiosk FC inventory (today-2, ~34h lag)-> inventory_snapshots.amazon_fc_stock

Design:
  - Each step is isolated: one step failing never aborts the rest.
  - Blinkit gets a SINGLE attempt (partnersbiz.com is behind Cloudflare and
    blocks on repeated fresh logins).
  - Target date defaults to yesterday (IST machine clock). FC targets today-2.
  - Logs to data/logs/daily_run_<date>.log; prints a one-line SUMMARY.

Usage:
  python run_daily.py                # yesterday
  python run_daily.py 2026-10-16     # explicit target date
  python run_daily.py --check        # validate imports + print plan; run nothing
"""
import importlib
import logging
import os
import sys
from datetime import date, timedelta
from pathlib import Path

os.chdir(Path(__file__).resolve().parent)
sys.path.insert(0, os.getcwd())
from dotenv import load_dotenv
load_dotenv(".env", override=True)

_args = sys.argv[1:]
CHECK = "--check" in _args
PORTAL = _args[_args.index("--portal") + 1] if "--portal" in _args else None  # self-dispatch subprocess
_dates = [a for a in _args if not a.startswith("--")]
D = date.fromisoformat(_dates[0]) if _dates else (date.today() - timedelta(days=1))
FC_DATE = date.today() - timedelta(days=2)  # Data Kiosk lags ~34h

Path("data/logs").mkdir(parents=True, exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
    handlers=[logging.FileHandler(f"data/logs/daily_run_{D}.log", encoding="utf-8")],
)
log = logging.getLogger("daily_run")
results: dict[str, str] = {}


def _say(msg):
    """print() that survives a closed stdout (some scraper imports close fd1)."""
    try:
        print(msg, flush=True)
    except Exception:
        pass
    log.info("%s", msg)


def step(name, fn):
    if CHECK:
        _say(f"  [plan] {name}")
        return
    log.info("=== STEP: %s (target %s) ===", name, D)
    try:
        results[name] = fn() or "OK"
        log.info("STEP %s -> %s", name, results[name])
    except Exception as e:  # never let one step abort the pipeline
        results[name] = f"ERR {e}"
        log.exception("STEP %s FAILED", name)


# ---------------- step implementations ----------------
def _amazon_sales():
    from scrapers.amazon_sp_api_scraper import AmazonSPAPIScraper
    from ingest_daily import ingest_amazon_sp_api
    r = AmazonSPAPIScraper().run(D)
    if r.get("status") == "success":
        ingest_amazon_sp_api(D)
        return f"OK {r.get('total_units')}u INR{r.get('total_revenue', 0) / 1e5:.1f}L"
    return f"scrape {r.get('status')}: {r.get('error')}"


def _shopify():
    from scrapers.hourly_shopify_sync import sync
    sync(D)
    return "OK"


def _qcomm(portal, ScraperCls, soh_ingest_name):
    def run():
        from ingest_daily import ingest as ingest_sales
        soh_fn = getattr(importlib.import_module("ingest_daily"), soh_ingest_name)
        r = ScraperCls(headless=True).run(D)
        parts = [f"scrape={r.get('status')}"]

        def _find(kind, exts):
            for e in exts:
                p = Path(f"data/raw/{portal}/{portal}_{kind}_{D}.{e}")
                if p.exists():
                    return p
            return None

        sp = _find("sales", ["xlsx", "csv"])
        parts.append("sales=OK" if sp and (ingest_sales(portal, str(sp)) or True) else "sales=NOFILE")
        shp = _find("soh", ["csv", "xlsx"])
        parts.append("soh=OK" if shp and (soh_fn(str(shp), D) or True) else "soh=NOFILE")
        return " ".join(parts)
    return run


def _atlas():
    from scrapers.atlas_wh_stock_sync import sync
    r = sync()
    return f"OK {r.get('rows')}SKUs {int(r.get('total_units', 0))}u" if isinstance(r, dict) else "OK"


def _amazon_pi():
    from scrapers.amazon_pi_scraper import AmazonPIScraper
    from ingest_daily import ingest_amazon_pi
    try:
        from scrapers.profile_sync import download_profile, upload_profile
    except ImportError:
        from profile_sync import download_profile, upload_profile
    sc = AmazonPIScraper(headless=False)
    ok = False
    try:
        download_profile("amazon_pi")
        sc._init_browser()
        sc.login()
        ok = True
        sc.download_report(D)
    finally:
        try:
            sc._close_browser()
        except Exception:
            pass
        if ok:
            try:
                upload_profile("amazon_pi")
            except Exception:
                pass
    ingest_amazon_pi(D)
    return "OK"


def _latest_held_fc():
    """Latest FC snapshot_date already in the DB — lets _fc() skip re-pulling a
    date we already hold (window-aware catch-up, quota-safe). None if unknown."""
    try:
        import psycopg2
        dsn = os.environ.get("DATABASE_URL") or os.environ.get("DB_URL")
        conn = psycopg2.connect(dsn)
        cur = conn.cursor()
        cur.execute("SELECT MAX(snapshot_date) FROM inventory_snapshots "
                    "WHERE amazon_fc_stock IS NOT NULL AND amazon_fc_stock > 0")
        v = cur.fetchone()[0]
        conn.close()
        return v
    except Exception:
        return None


def _fc():
    # Window-aware: Amazon publishes FC ~today-3, but we target today-2, so a plain
    # pull FATALs most days. sync_latest_available() instead pulls the newest date
    # Amazon actually has (that we don't already hold) — no spurious daily error.
    from scrapers.amazon_inventory_sync import sync_latest_available
    r = sync_latest_available(FC_DATE, _latest_held_fc())
    if not isinstance(r, dict):
        return "OK"
    st = r.get("status")
    if st == "success":
        return f"OK {r.get('date')} {r.get('with_stock', '?')}w/stock {r.get('asins', '?')}ASINs"
    if st == "uptodate":
        return f"uptodate (newest {r.get('newest_available')} already held)"
    return str(st)


def _sourcing():
    # Recoded-ASIN fallback: pull SOURCING-view sales for ASINs the normal Amazon
    # reports don't return (e.g. SOL-INS-TUM-252). Reuse-first + capped new raises,
    # so it never blocks Amazon's single-at-a-time GET_VENDOR_SALES_REPORT queue;
    # reports raised on one run are reused/ingested on a later run.
    from scrapers.amazon_sourcing_sync import sync
    r = sync(max_new=2, max_polls=10, interval=15)  # ~2.5 min per new report; reuse is instant
    ok = sum(1 for v in r.values() if v.startswith("ok"))
    pend = sum(1 for v in r.values() if v.startswith("pending"))
    return f"{ok}ingested/{pend}pending of {len(r)}d"


def _run_portal(name):
    """Run one browser scraper's scrape+ingest IN THIS process (subprocess mode)."""
    if name == "amazon_pi":
        return _amazon_pi()
    cfg = {
        "blinkit": ("scrapers.blinkit_scraper", "BlinkitScraper", "ingest_blinkit_soh"),
        "swiggy": ("scrapers.swiggy_scraper", "SwiggyScraper", "ingest_swiggy_soh"),
        "zepto": ("scrapers.zepto_scraper", "ZeptoScraper", "ingest_zepto_soh"),
    }[name]
    cls = getattr(importlib.import_module(cfg[0]), cfg[1])
    return _qcomm(name, cls, cfg[2])()


def _subprocess_portal(name):
    """Orchestrator side: run one browser scraper in a FRESH process, so its
    stdout-close (from the Google-Drive profile upload) can't break other steps.
    The scrapers' own DB writes commit regardless; this just isolates them."""
    import subprocess
    r = subprocess.run([sys.executable, str(Path(__file__).resolve()), D.isoformat(), "--portal", name],
                       cwd=os.getcwd(), capture_output=True, text=True, timeout=1500)
    for line in ((r.stdout or "") + (r.stderr or "")).splitlines():
        if line.startswith("PORTAL_RESULT:"):
            return line.split("::", 1)[1].strip()
    return f"subprocess rc={r.returncode} (no result line)"


if PORTAL:  # subprocess mode: run just this one browser scraper, then exit
    log.info("=== SUBPROCESS portal=%s target=%s ===", PORTAL, D)
    try:
        _res = _run_portal(PORTAL)
    except Exception as e:
        _res = f"ERR {e}"
        log.exception("portal %s failed", PORTAL)
    _say(f"PORTAL_RESULT: {PORTAL} :: {_res}")
    sys.exit(0)


if CHECK:
    _say(f"DAILY RUN plan - target {D}, FC target {FC_DATE}")
    for m in ("scrapers.amazon_sp_api_scraper", "scrapers.hourly_shopify_sync",
              "scrapers.blinkit_scraper", "scrapers.swiggy_scraper", "scrapers.zepto_scraper",
              "scrapers.atlas_wh_stock_sync", "scrapers.amazon_pi_scraper",
              "scrapers.amazon_inventory_sync", "scrapers.amazon_sourcing_sync", "ingest_daily"):
        try:
            importlib.import_module(m)
            _say(f"  import OK: {m}")
        except Exception as e:
            _say(f"  import FAIL: {m} :: {e}")

log.info("######## DAILY RUN target=%s FC=%s ########", D, FC_DATE)
# API-only steps run in-process (they don't touch the Drive profile upload that
# closes stdout). Browser scrapers run in their own subprocess for isolation.
step("amazon_sales", _amazon_sales)
step("shopify", _shopify)
step("blinkit", lambda: _subprocess_portal("blinkit"))
step("swiggy", lambda: _subprocess_portal("swiggy"))
step("zepto", lambda: _subprocess_portal("zepto"))
step("atlas_wh", _atlas)
step("amazon_pi", lambda: _subprocess_portal("amazon_pi"))
step("datakiosk_fc", _fc)
step("amazon_sourcing", _sourcing)

summary = " | ".join(f"{k}={v}" for k, v in results.items())
if not CHECK:
    log.info("SUMMARY %s: %s", D, summary)
    try:
        Path(f"data/logs/daily_run_{D}_summary.txt").write_text(f"{D}: {summary}\n", encoding="utf-8")
    except Exception:
        pass
_say(f"DAILY_RUN {D} COMPLETE :: {summary or '(check mode - nothing run)'}")
