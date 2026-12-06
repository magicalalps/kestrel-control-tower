"""Ingest carrier freight invoices from the Kestrel Logistics Partner API.

This is the only source of actual freight cost (deliveries.fuel_cost_inr is driver-entered
and is never used as freight cost).

The API is deliberately hostile:
  * ~1 in 9 requests -> 429 with Retry-After. We sleep exactly Retry-After (+ jitter).
  * ~1 in 25 -> 503. Exponential backoff with jitter, capped.
  * Slow first page per cursor walk -> generous read timeout.
  * Cursor pagination, 200/page. We checkpoint the cursor in SQLite after every page, so
    a killed run resumes where it stopped instead of starting over.
  * A hard cap on total attempts per page and a max-pages guard so a misbehaving
    cursor (e.g. one that never returns null) cannot loop forever.
  * `amount` and `detention_charge` are paise. Timestamps are UTC; converted to IST.

Do we need all of it? Yes for 18 months of cost-per-case trend; the full walk is ~210
pages (~1-2 min). `from`/`to` are passed through for incremental refreshes, but note the
server filters *within* each page, so a date filter does not reduce the page count.

Run:  python -m controltower.freight [--from YYYY-MM-DD] [--to YYYY-MM-DD] [--restart]
"""
import json
import random
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

from . import config as C

IST = timezone(timedelta(hours=5, minutes=30))
MAX_ATTEMPTS_PER_PAGE = 8
MAX_PAGES = 2000          # 41,500 / 200 = 208 expected; 10x headroom then stop loudly


class PartnerAPIError(RuntimeError):
    pass


class PartnerClient:
    def __init__(self, base=None, key=None, opener=None, sleep=time.sleep, log=print):
        self.base = (base or C.PARTNER_API_BASE).rstrip("/")
        self.key = key or C.PARTNER_API_KEY
        self._open = opener or self._http
        self._sleep = sleep
        self.log = log
        self.stats = {"requests": 0, "429": 0, "503": 0, "other_errors": 0, "slept_s": 0.0}

    def _http(self, url):
        req = urllib.request.Request(url, headers={"X-API-Key": self.key, "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers or {}), e.read()

    def get(self, path, params=None):
        url = self.base + path + ("?" + urllib.parse.urlencode(params) if params else "")
        for attempt in range(1, MAX_ATTEMPTS_PER_PAGE + 1):
            self.stats["requests"] += 1
            try:
                status, headers, body = self._open(url)
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                status, headers, body = None, {}, str(e).encode()
            if status == 200:
                return json.loads(body)
            if status == 401:
                raise PartnerAPIError("401 from partner API: check PARTNER_API_KEY")
            if status == 429:
                self.stats["429"] += 1
                ra = {k.lower(): v for k, v in headers.items()}.get("retry-after", "1")
                try:
                    wait = float(ra)
                except ValueError:
                    wait = 2.0
                wait += random.uniform(0, 0.25)
            else:  # 503, other 5xx, network error
                self.stats["503" if status == 503 else "other_errors"] += 1
                wait = min(30.0, 0.5 * 2 ** (attempt - 1)) * random.uniform(0.5, 1.0)
            self.stats["slept_s"] += wait
            self._sleep(wait)
        raise PartnerAPIError(f"giving up on {url} after {MAX_ATTEMPTS_PER_PAGE} attempts")


SCHEMA = """
CREATE TABLE IF NOT EXISTS raw_freight_invoice (
  invoice_id TEXT PRIMARY KEY, carrier_id TEXT, carrier_name TEXT, warehouse_code TEXT,
  route_code TEXT, invoice_date TEXT, service_date TEXT, amount_paise INTEGER,
  fuel_surcharge_pct REAL, detention_paise INTEGER, distance_km REAL, weight_kg REAL,
  temperature_controlled INTEGER, status TEXT, created_at_utc TEXT, created_at_ist TEXT);
CREATE TABLE IF NOT EXISTS freight_checkpoint (
  id INTEGER PRIMARY KEY CHECK (id = 1), cursor TEXT, pages INTEGER, done INTEGER,
  params TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS fuel_surcharge_index (
  month TEXT PRIMARY KEY, surcharge_pct REAL, diesel_index REAL);
CREATE TABLE IF NOT EXISTS dim_carrier (
  carrier_id TEXT PRIMARY KEY, name TEXT, mode TEXT, reefer_capable INTEGER, sla_hours INTEGER,
  regions TEXT);
"""


def _to_ist(utc_str):
    try:
        dt = datetime.fromisoformat(utc_str.replace("Z", "+00:00"))
        return dt.astimezone(IST).strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, AttributeError):
        return None


def ingest(con: sqlite3.Connection, client: PartnerClient, date_from=None, date_to=None,
           restart=False) -> dict:
    con.executescript(SCHEMA)
    params = {k: v for k, v in (("from", date_from), ("to", date_to)) if v}
    cp = con.execute("SELECT cursor, pages, done, params FROM freight_checkpoint WHERE id = 1").fetchone()
    if restart or cp is None or cp[3] != json.dumps(params) or cp[2]:
        cursor, pages = None, 0
        if restart or (cp and cp[3] != json.dumps(params)):
            client.log("  starting a fresh cursor walk")
    else:
        cursor, pages = cp[0], cp[1]
        client.log(f"  resuming from checkpoint after {pages} pages")

    carriers = client.get("/v1/carriers")["data"]
    con.executemany("INSERT OR REPLACE INTO dim_carrier VALUES (?,?,?,?,?,?)", [
        (c["carrier_id"], c["name"], c["mode"], int(c["reefer_capable"]), c["sla_hours"],
         ",".join(c["regions"])) for c in carriers])

    seen_cursors = set()
    t0 = time.time()
    while True:
        if pages >= MAX_PAGES:
            raise PartnerAPIError(f"exceeded {MAX_PAGES} pages; cursor is not terminating")
        q = dict(params, limit=200)
        if cursor:
            if cursor in seen_cursors:
                raise PartnerAPIError(f"cursor {cursor} repeated; refusing to loop")
            seen_cursors.add(cursor)
            q["cursor"] = cursor
        page = client.get("/v1/freight_invoices", q)
        rows = [(r["invoice_id"], r["carrier_id"], r["carrier_name"], r["warehouse_code"],
                 r["route_code"], r["invoice_date"], r["service_date"], int(r["amount"]),
                 float(r["fuel_surcharge_pct"]), int(r["detention_charge"]), r["distance_km"],
                 r["weight_kg"], int(bool(r["temperature_controlled"])), r["status"],
                 r["created_at_utc"], _to_ist(r["created_at_utc"])) for r in page["data"]]
        cursor = page.get("next_cursor")
        pages += 1
        # Rows and checkpoint commit together: a crash never loses or double-counts a page.
        con.executemany(f"INSERT OR REPLACE INTO raw_freight_invoice VALUES ({','.join('?' * 16)})", rows)
        con.execute("INSERT OR REPLACE INTO freight_checkpoint VALUES (1,?,?,?,?,?)",
                    (cursor, pages, int(cursor is None), json.dumps(params),
                     datetime.now().isoformat(timespec="seconds")))
        con.commit()
        if pages % 25 == 0:
            client.log(f"  {pages} pages, {time.time() - t0:.0f}s, {client.stats}")
        if not cursor:
            break
    # Monthly fuel surcharge index: lets us test each invoice's surcharge against it.
    months = [m for (m,) in con.execute(
        "SELECT DISTINCT substr(service_date,1,7) FROM raw_freight_invoice ORDER BY 1")]
    for m in months:
        fs = client.get("/v1/fuel_surcharge", {"month": m})
        con.execute("INSERT OR REPLACE INTO fuel_surcharge_index VALUES (?,?,?)",
                    (m, fs["surcharge_pct"], fs["diesel_index"]))
    con.commit()
    build_fact(con)
    return {"pages": pages, **client.stats}


def build_fact(con: sqlite3.Connection) -> None:
    """Curated freight table. Billed cost = base + fuel surcharge on base + detention.
    DISPUTED invoices are included in cost (money is at risk) and flagged.
    Leakage signals: surcharge above the month's index; temperature-controlled billing from
    a carrier that is not reefer-capable; carrier billing a warehouse outside its regions."""
    con.executescript("""
    DROP TABLE IF EXISTS fact_freight_invoice;
    CREATE TABLE fact_freight_invoice AS
    SELECT f.invoice_id, f.carrier_id, f.carrier_name, f.warehouse_code, f.route_code,
           f.service_date, f.invoice_date, substr(f.service_date,1,7) AS month,
           'FY' || substr(CAST(CAST(substr(f.service_date,1,4) AS INTEGER) +
               (CAST(substr(f.service_date,6,2) AS INTEGER) >= 4) AS TEXT), 3, 2) || '-Q' ||
               CAST((((CAST(substr(f.service_date,6,2) AS INTEGER) - 4 + 12) % 12) / 3 + 1) AS TEXT)
             AS fiscal_quarter,
           amount_paise / 100.0 AS base_inr,
           amount_paise / 100.0 * fuel_surcharge_pct / 100.0 AS fuel_surcharge_inr,
           detention_paise / 100.0 AS detention_inr,
           amount_paise / 100.0 * (1 + fuel_surcharge_pct / 100.0) + detention_paise / 100.0 AS billed_inr,
           f.status, f.temperature_controlled, f.distance_km, f.weight_kg, f.created_at_ist,
           x.surcharge_pct AS index_surcharge_pct, f.fuel_surcharge_pct,
           CASE WHEN x.surcharge_pct IS NOT NULL AND f.fuel_surcharge_pct > x.surcharge_pct
                THEN amount_paise / 100.0 * (f.fuel_surcharge_pct - x.surcharge_pct) / 100.0
                ELSE 0 END AS surcharge_over_index_inr,
           CASE WHEN f.temperature_controlled = 1 AND c.reefer_capable = 0 THEN 1 ELSE 0 END
             AS reefer_claim_by_non_reefer_carrier,
           CASE WHEN instr(',' || c.regions || ',', ',' || r.region_name || ',') = 0 THEN 1 ELSE 0 END
             AS carrier_outside_regions
    FROM raw_freight_invoice f
    LEFT JOIN fuel_surcharge_index x ON x.month = substr(f.service_date,1,7)
    LEFT JOIN dim_carrier c ON c.carrier_id = f.carrier_id
    LEFT JOIN dim_warehouse w ON w.warehouse_code = f.warehouse_code
    LEFT JOIN dim_region r ON r.region_code = w.region_code;
    """)
    build_region_share(con)
    con.commit()


def build_region_share(con: sqlite3.Connection) -> None:
    """Invoices carry a warehouse and a route but nothing that identifies a region: routes serve
    outlets in 3-4 regions, a warehouse ships ~80% of its cases outside its home region, and
    invoice route codes agree with the route master's warehouse only at chance level. So each
    warehouse's freight for a fiscal quarter is allocated to sales regions in proportion to the
    cases that warehouse delivered to each region in that quarter. Region freight per case is
    therefore a mix of warehouse rates, not a measured per-region cost."""
    con.executescript("""
    DROP TABLE IF EXISTS freight_region_share;
    CREATE TABLE freight_region_share AS
    WITH d AS (SELECT fiscal_quarter, warehouse_code, region_code, SUM(delivered_cases) AS cases
               FROM fact_order WHERE delivery_id IS NOT NULL GROUP BY 1, 2, 3)
    SELECT fiscal_quarter, warehouse_code, region_code, cases AS delivered_cases,
           cases / SUM(cases) OVER (PARTITION BY fiscal_quarter, warehouse_code) AS share
    FROM d;
    CREATE INDEX ix_frs ON freight_region_share(fiscal_quarter, warehouse_code, region_code);
    """)


def main():
    import argparse
    from .build import connect_build
    ap = argparse.ArgumentParser()
    ap.add_argument("--from", dest="date_from")
    ap.add_argument("--to", dest="date_to")
    ap.add_argument("--restart", action="store_true")
    ap.add_argument("--base", default=None)
    a = ap.parse_args()
    con = connect_build()
    client = PartnerClient(base=a.base)
    t0 = time.time()
    stats = ingest(con, client, a.date_from, a.date_to, a.restart)
    n = con.execute("SELECT COUNT(*) FROM raw_freight_invoice").fetchone()[0]
    print(f"Freight: {n} invoices in {time.time() - t0:.0f}s; {stats}")


if __name__ == "__main__":
    main()
