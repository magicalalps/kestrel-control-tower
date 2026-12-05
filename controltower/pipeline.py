"""Refresh everything: operational DB -> curated tables, BazaarPulse scrape, carrier invoices.

Each external source is optional. If one is down, the run says so, keeps the last good copy
of that source's data, and the dashboard shows which sources are stale. The operational DB
is the only hard requirement.

Run:  python -m controltower.pipeline [--skip-scrape] [--skip-freight]
"""
import argparse
import sys
import urllib.request

from . import config as C
from .build import build, connect_build


def _reachable(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=3):
            return True
    except Exception:
        return False


def _has(con, table):
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--skip-scrape", action="store_true")
    ap.add_argument("--skip-freight", action="store_true")
    ap.add_argument("--refresh-freight", action="store_true",
                    help="re-walk all invoices even if a previous walk completed")
    ap.add_argument("--crawl-delay", type=float, default=None,
                    help="override robots.txt Crawl-delay (only for local testing)")
    a = ap.parse_args(argv)

    print("1/3 Building curated tables from", C.SOURCE_DB)
    build()

    print("2/3 BazaarPulse")
    if a.skip_scrape:
        print("  skipped (--skip-scrape)")
    elif _reachable(C.BAZAARPULSE_BASE + "/robots.txt"):
        from . import scrape
        scrape.main(delay=a.crawl_delay)
    else:
        print(f"  WARNING: {C.BAZAARPULSE_BASE} unreachable; keeping previous scrape if any")

    print("3/3 Partner API freight invoices")
    con = connect_build()
    done = _has(con, "freight_checkpoint") and con.execute(
        "SELECT done FROM freight_checkpoint WHERE id = 1").fetchone() == (1,)
    con.close()
    if a.skip_freight:
        print("  skipped (--skip-freight)")
    elif done and not a.refresh_freight:
        print("  previous walk complete; reusing it (--refresh-freight to re-walk)")
    elif _reachable(C.PARTNER_API_BASE + "/v1/health"):
        from . import freight
        con = connect_build()
        try:
            stats = freight.ingest(con, freight.PartnerClient())
            print(f"  {stats}")
        except freight.PartnerAPIError as e:
            print(f"  WARNING: freight ingest stopped: {e}. Partial data kept; rerun resumes.")
    else:
        print(f"  WARNING: {C.PARTNER_API_BASE} unreachable; keeping previous invoices if any")

    # Derived tables that depend on rebuilt dimensions are refreshed from cached raw data.
    con = connect_build()
    if _has(con, "raw_competitor_listing"):
        from .match import match_listings
        match_listings(con)
    if _has(con, "raw_freight_invoice"):
        from .freight import build_fact
        build_fact(con)
    con.close()
    print("Done.")


if __name__ == "__main__":
    sys.exit(main())
