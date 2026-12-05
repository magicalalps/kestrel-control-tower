"""BazaarPulse scraper.

Polite by construction: reads robots.txt, honours Disallow (/internal/ holds a confidential
retailer margin sheet; we never fetch it) and Crawl-delay, identifies itself, and only
follows links from the sitemap's city entry points.

Known traps on this site, handled explicitly:
  * Four different price markups, one per city template.
  * Bengaluru/Chennai pager links use `index.html?p=N`. A static server ignores the query
    string and returns page 1 again. We detect "this page is a repeat" and fall back to
    `index_p{N}.html`, logging that we did.
  * Some listings appear on more than one page -> de-duplicated by listing id.
  * Card pack size is sometimes wrong ("400 kg" namkeen); the title is parsed separately.

Only listing pages are fetched (66 pages + 32 fallbacks, ~100s at the 1s crawl delay). The 1,137 detail
pages carry a price history we do not need for "today's gap" and would take ~20 minutes.

Run:  python -m controltower.scrape
"""
import html
import json
import re
import sqlite3
import time
import urllib.error
import urllib.request
import urllib.robotparser
from datetime import datetime
from typing import Callable, Optional
from urllib.parse import urljoin, urlparse

from . import config as C

USER_AGENT = "KestrelControlTower/1.0 (price-position research)"
CITY_NAMES = {"mumbai": "Mumbai", "delhi": "Delhi", "bengaluru": "Bengaluru", "chennai": "Chennai"}

CARD_RE = re.compile(r'<div class="card product-item" data-listing-id="(\d+)">(.*?)</div></div>', re.S)
PAGER_RE = re.compile(r"<p class='pager'>(.*?)</p>", re.S)
HREF_RE = re.compile(r'href="([^"]+)"')

# Ordered price strategies. Each returns rupees or None. A card no strategy understands
# is recorded with price NULL and counted, never guessed.
PRICE_STRATEGIES = [
    ("paise_attr", re.compile(r'data-price-paise="(\d+)"'), lambda m: int(m.group(1)) / 100),
    ("span_price", re.compile(r'<span class="price">\s*(?:&#8377;|₹)\s*([\d,]+(?:\.\d+)?)'),
     lambda m: float(m.group(1).replace(",", ""))),
    ("div_amt", re.compile(r'<div class="amt">\s*<em>Rs\.</em>\s*([\d,]+(?:\.\d+)?)'),
     lambda m: float(m.group(1).replace(",", ""))),
    ("selling_price", re.compile(r'<b class="sellingPrice">\s*INR\s*([\d,]+(?:\.\d+)?)'),
     lambda m: float(m.group(1).replace(",", ""))),
]


def parse_listing_page(page_html: str) -> list:
    """Parse every listing card on a city page into dicts."""
    out = []
    for lid, body in CARD_RE.findall(page_html):
        body += "</div>"  # the card regex consumes the last muted div's closing tag
        title = re.search(r"<strong>(.*?)</strong>", body, re.S)
        muted = re.findall(r'<div class="muted">(.*?)</div>', body, re.S)
        rec = {"listing_id": int(lid), "title": html.unescape(title.group(1)).strip() if title else None,
               "retailer": None, "pack_text": None, "category": None, "price_inr": None,
               "price_markup": None, "mrp_inr": None, "in_stock": None, "rating": None,
               "reviews": None, "last_seen": None}
        if muted:
            parts = [html.unescape(p).strip() for p in muted[0].split("&middot;")]
            if len(parts) == 3:
                rec["retailer"], rec["pack_text"], rec["category"] = parts
        for name, rx, conv in PRICE_STRATEGIES:
            m = rx.search(body)
            if m:
                rec["price_inr"], rec["price_markup"] = round(conv(m), 2), name
                break
        for line in muted[1:]:
            m = re.search(r"MRP (?:&#8377;|₹)\s*([\d,.]+)", line)
            if m:
                rec["mrp_inr"] = float(m.group(1).replace(",", ""))
                rec["in_stock"] = 0 if "unavailable" in line.lower() or "out of stock" in line.lower() else 1
                r = re.search(r"rated ([\d.]+) \((\d+)\)", line)
                if r:
                    rec["rating"], rec["reviews"] = float(r.group(1)), int(r.group(2))
            m = re.search(r"Last seen: (\d{4}-\d{2}-\d{2})", line)
            if m:
                rec["last_seen"] = m.group(1)
        out.append(rec)
    return out


def pager_links(page_html: str, page_url: str) -> list:
    m = PAGER_RE.search(page_html)
    if not m:
        return []
    return [urljoin(page_url, h) for h in HREF_RE.findall(m.group(1))]


class Fetcher:
    """HTTP GET with robots.txt, crawl delay and a small retry budget."""

    def __init__(self, base: str, delay_override: Optional[float] = None,
                 opener: Optional[Callable[[str], str]] = None):
        self.base = base.rstrip("/")
        self.robots = urllib.robotparser.RobotFileParser()
        self._open = opener or self._http_get
        try:
            self.robots.parse(self._open(self.base + "/robots.txt").splitlines())
        except Exception:
            # No robots.txt reachable: be conservative and still crawl slowly.
            self.robots.parse([])
        delay = self.robots.crawl_delay(USER_AGENT)
        self.delay = delay_override if delay_override is not None else float(delay or 1.0)
        self._last = 0.0
        self.requests = 0

    @staticmethod
    def _http_get(url: str) -> str:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.read().decode("utf-8", "replace")

    def allowed(self, url: str) -> bool:
        return self.robots.can_fetch(USER_AGENT, url)

    def get(self, url: str) -> Optional[str]:
        if not self.allowed(url):
            raise PermissionError(f"robots.txt disallows {url}")
        for attempt in range(3):
            wait = self._last + self.delay - time.time()
            if wait > 0:
                time.sleep(wait)
            self._last = time.time()
            self.requests += 1
            try:
                return self._open(url)
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    return None
                if attempt == 2:
                    raise
            except (urllib.error.URLError, TimeoutError):
                if attempt == 2:
                    raise
            time.sleep(2 ** attempt)
        return None


def crawl(fetcher: Fetcher, log=print) -> tuple:
    """Return (listings, crawl_log). Entry points come from the sitemap."""
    sitemap = fetcher.get(fetcher.base + "/sitemap.txt") or ""
    entries = [l.strip() for l in sitemap.splitlines() if l.strip().startswith("/city/")]
    listings, events = {}, []

    for entry in entries:
        slug = entry.split("/")[2]
        city = CITY_NAMES.get(slug, slug.title())
        first_url = fetcher.base + entry
        first = fetcher.get(first_url)
        if first is None:
            events.append({"city": city, "url": first_url, "event": "entry_unreachable"})
            continue
        pages = [(first_url, first)]
        first_ids = {r["listing_id"] for r in parse_listing_page(first)}
        for n, link in enumerate(pager_links(first, first_url), start=2):
            if urlparse(link).path == urlparse(first_url).path and not urlparse(link).query:
                continue  # link back to page 1
            body = fetcher.get(link)
            ids = {r["listing_id"] for r in parse_listing_page(body)} if body else set()
            if body is None or (ids and ids == first_ids):
                # Static host ignored ?p=N and served page 1 again. Try the on-disk name.
                num = re.search(r"[?&]p=(\d+)", link) or re.search(r"/(\d+)\.html$", link)
                alt = urljoin(first_url, f"index_p{num.group(1)}.html") if num else None
                alt_body = fetcher.get(alt) if alt else None
                events.append({"city": city, "url": link, "event": "pager_repeat_or_missing",
                               "fallback": alt, "fallback_ok": alt_body is not None})
                if alt_body is None:
                    continue
                link, body = alt, alt_body
            pages.append((link, body))
        city_count = 0
        for url, body in pages:
            for rec in parse_listing_page(body):
                rec["city"], rec["source_url"] = city, url
                if rec["listing_id"] in listings:
                    events.append({"city": city, "url": url, "event": "duplicate_listing",
                                   "listing_id": rec["listing_id"]})
                    continue
                listings[rec["listing_id"]] = rec
                city_count += 1
        log(f"  {city:<10} {len(pages):>3} pages  {city_count:>4} listings")
    return list(listings.values()), events


def save(con: sqlite3.Connection, listings: list, events: list, requests: int) -> None:
    con.execute("DROP TABLE IF EXISTS raw_competitor_listing")
    con.execute("""CREATE TABLE raw_competitor_listing (
        listing_id INTEGER PRIMARY KEY, city TEXT, retailer TEXT, title TEXT, pack_text TEXT,
        category TEXT, price_inr REAL, price_markup TEXT, mrp_inr REAL, in_stock INTEGER,
        rating REAL, reviews INTEGER, last_seen TEXT, source_url TEXT)""")
    cols = ["listing_id", "city", "retailer", "title", "pack_text", "category", "price_inr",
            "price_markup", "mrp_inr", "in_stock", "rating", "reviews", "last_seen", "source_url"]
    con.executemany(f"INSERT INTO raw_competitor_listing VALUES ({','.join('?' * len(cols))})",
                    [[r.get(c) for c in cols] for r in listings])
    con.execute("CREATE TABLE IF NOT EXISTS scrape_run (run_at TEXT, listings INTEGER, "
                "unpriced INTEGER, requests INTEGER, events_json TEXT)")
    con.execute("INSERT INTO scrape_run VALUES (?,?,?,?,?)", (
        datetime.now().isoformat(timespec="seconds"), len(listings),
        sum(1 for r in listings if r["price_inr"] is None), requests, json.dumps(events)))
    con.commit()


def main(base=None, delay=None):
    from .build import connect_build
    from .match import match_listings
    fetcher = Fetcher(base or C.BAZAARPULSE_BASE, delay_override=delay)
    print(f"Scraping {fetcher.base} (crawl delay {fetcher.delay}s)")
    listings, events = crawl(fetcher)
    con = connect_build()
    save(con, listings, events, fetcher.requests)
    stats = match_listings(con)
    print(f"Saved {len(listings)} listings in {fetcher.requests} requests; "
          f"{sum(1 for e in events if e['event'] == 'pager_repeat_or_missing')} pager fallbacks; "
          f"match: {stats}")


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=None)
    ap.add_argument("--delay", type=float, default=None, help="override robots.txt crawl delay")
    a = ap.parse_args()
    main(a.base, a.delay)
