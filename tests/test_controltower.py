"""Run: .venv/bin/python -m unittest discover -s tests -v"""
import json
import sqlite3
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from controltower import config as C  # noqa: E402
from controltower import freight, scrape  # noqa: E402
from controltower.ask import readonly_connection, run_sql  # noqa: E402
from controltower.match import normalise  # noqa: E402
from controltower.metrics import periods  # noqa: E402

CARD = ('<div class="card product-item" data-listing-id="{id}">\n<a href="/product/{id}.html"><strong>{title}</strong></a>\n'
        '<div class="muted">FreshCart &middot; 400 ml &middot; Staples</div>\n{price}\n'
        '<div class="muted">MRP &#8377;288 &middot; Currently unavailable &middot; rated 3.9 (1993)</div>\n'
        '<div class="muted">Last seen: 2026-06-14</div></div>')


def page(cards, pager=""):
    return f"<div class='grid'>{''.join(cards)}</div><p class='pager'>{pager}</p>"


class TestScraperParsing(unittest.TestCase):
    def test_four_price_markups(self):
        markups = {
            "span_price": '<span class="price">&#8377;267.74</span>',
            "div_amt": '<div class="amt"><em>Rs.</em> 267.74 <small>incl. taxes</small></div>',
            "paise_attr": '<span class="pricing-block" data-price-paise="26774" data-currency="INR">Price on card</span>',
            "selling_price": '<b class="sellingPrice">INR 267.74</b>',
        }
        for i, (name, html) in enumerate(markups.items()):
            rec = scrape.parse_listing_page(page([CARD.format(id=i, title="X 400ML", price=html)]))[0]
            self.assertEqual(rec["price_inr"], 267.74, name)
            self.assertEqual(rec["price_markup"], name)
            self.assertEqual(rec["mrp_inr"], 288)
            self.assertEqual(rec["in_stock"], 0)
            self.assertEqual(rec["last_seen"], "2026-06-14")

    def test_unknown_markup_is_null_not_guessed(self):
        rec = scrape.parse_listing_page(page([CARD.format(id=1, title="X", price="<i>299</i>")]))[0]
        self.assertIsNone(rec["price_inr"])


class FakeSite:
    """Static host that ignores query strings, like python -m http.server."""

    def __init__(self, files):
        self.files, self.hits = files, []

    def __call__(self, url):
        path = url.split("://", 1)[1].split("/", 1)[1].split("?")[0]
        self.hits.append("/" + path)
        if "/" + path not in self.files:
            import urllib.error
            raise urllib.error.HTTPError(url, 404, "nf", {}, None)
        return self.files["/" + path]


class TestCrawl(unittest.TestCase):
    def setUp(self):
        p1 = page([CARD.format(id=1, title="A 100G", price='<b class="sellingPrice">INR 10</b>')],
                  '<b>1</b> <a href="/city/chennai/index.html?p=2">2</a>')
        p2 = page([CARD.format(id=2, title="B 100G", price='<b class="sellingPrice">INR 20</b>'),
                   CARD.format(id=1, title="A 100G", price='<b class="sellingPrice">INR 10</b>')])
        self.site = FakeSite({
            "/robots.txt": "User-agent: *\nDisallow: /internal/\nCrawl-delay: 1\n",
            "/sitemap.txt": "/index.html\n/city/chennai/index.html\n",
            "/city/chennai/index.html": p1,
            "/city/chennai/index_p2.html": p2,
        })
        self.f = scrape.Fetcher("http://x", delay_override=0, opener=self.site)

    def test_query_pager_falls_back_and_dedupes(self):
        listings, events = scrape.crawl(self.f, log=lambda *a: None)
        self.assertEqual(sorted(r["listing_id"] for r in listings), [1, 2])
        self.assertTrue(any(e["event"] == "pager_repeat_or_missing" and e["fallback_ok"] for e in events))
        self.assertTrue(any(e["event"] == "duplicate_listing" for e in events))

    def test_robots_disallow_is_enforced(self):
        with self.assertRaises(PermissionError):
            self.f.get("http://x/internal/margin-sheet.html")
        self.assertNotIn("/internal/margin-sheet.html", self.site.hits)

    def test_crawl_delay_read_from_robots(self):
        self.assertEqual(scrape.Fetcher("http://x", opener=self.site).delay, 1.0)


class TestTitleMatching(unittest.TestCase):
    def test_noise_and_abbreviations(self):
        self.assertEqual(normalise("Combo AMRITVALLEY RICE 400ML (New)"), ("amrit valley rice", 400))
        self.assertEqual(normalise("Pack of 1 Kestrel Sel. Inst. Noodles 100G | Best Before 6M"),
                         ("kestrel select instant noodles", 100))
        self.assertEqual(normalise("Combo Marwar Chutney 750g - Family Pack"), ("marwar chutney", 750))
        self.assertEqual(normalise("Kestrel Select Milk 200kg"), ("kestrel select milk", 200))
        self.assertEqual(normalise("Hillfare Frzn Peas 500g"), ("hillfare frozen peas", 500))


class FakeAPI:
    def __init__(self, script):
        self.script, self.calls = list(script), []

    def __call__(self, url):
        self.calls.append(url)
        return self.script.pop(0)


def ok(data, cursor):
    return 200, {}, json.dumps({"data": data, "next_cursor": cursor}).encode()


class TestFreightClient(unittest.TestCase):
    def client(self, script):
        slept = []
        c = freight.PartnerClient(base="http://x", key="k", opener=FakeAPI(script),
                                  sleep=slept.append, log=lambda *a: None)
        return c, slept

    def test_retry_after_and_503_then_success(self):
        c, slept = self.client([(429, {"Retry-After": "2"}, b"{}"), (503, {}, b"{}"), ok([], None)])
        self.assertEqual(c.get("/v1/freight_invoices")["data"], [])
        self.assertGreaterEqual(slept[0], 2.0)
        self.assertEqual((c.stats["429"], c.stats["503"]), (1, 1))

    def test_gives_up_after_budget(self):
        c, _ = self.client([(503, {}, b"{}")] * freight.MAX_ATTEMPTS_PER_PAGE)
        with self.assertRaises(freight.PartnerAPIError):
            c.get("/v1/freight_invoices")

    def test_401_is_not_retried(self):
        c, _ = self.client([(401, {}, b"{}")])
        with self.assertRaises(freight.PartnerAPIError):
            c.get("/v1/carriers")

    def test_repeating_cursor_is_refused(self):
        carriers = (200, {}, json.dumps({"data": []}).encode())
        c, _ = self.client([carriers, ok([], "cur_5"), ok([], "cur_5"), ok([], "cur_5")])
        con = sqlite3.connect(":memory:")
        with self.assertRaises(freight.PartnerAPIError):
            freight.ingest(con, c)

    def test_paise_and_utc_to_ist(self):
        self.assertEqual(freight._to_ist("2026-06-30T20:15:00Z"), "2026-07-01 01:45:00")


class TestPeriods(unittest.TestCase):
    def test_fiscal_quarter_at_data_end(self):
        p = periods("2026-06-30")
        self.assertEqual(p["quarter"], "FY27-Q1")
        self.assertEqual(p["ly_quarter"], "FY26-Q1")
        self.assertEqual(p["prev_quarter"], "FY26-Q4")
        self.assertEqual(p["month"], "2026-06")          # 30 Jun is the last day: June is complete
        self.assertEqual(p["week_start"], "2026-06-22")  # last complete Mon-Sun week

    def test_mid_month(self):
        p = periods("2026-02-10")
        self.assertEqual(p["quarter"], "FY26-Q4")
        self.assertEqual(p["month"], "2026-01")


@unittest.skipUnless(C.ANALYTICS_DB.exists(), "build the analytics DB first")
class TestBuiltDatabase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.con = readonly_connection()

    def q(self, sql):
        return self.con.execute(sql).fetchone()

    def test_sql_guardrails(self):
        self.assertIn("error", run_sql(self.con, "DELETE FROM dim_region"))
        self.assertIn("error", run_sql(self.con, "SELECT 1; DROP TABLE dim_region"))
        self.assertIn("error", run_sql(self.con, "SELECT * FROM pragma_table_info('dim_region')"))
        self.assertIn("error", run_sql(self.con, "WITH RECURSIVE c(n) AS (SELECT 1 UNION ALL "
                                                 "SELECT n+1 FROM c) SELECT COUNT(*) FROM c", timeout_s=1))
        self.assertEqual(run_sql(self.con, "SELECT COUNT(*) FROM dim_region")["rows"], [[5]])

    def test_case_each_normalisation_is_consistent(self):
        bad = self.q("SELECT COUNT(*) FROM fact_order_line WHERE "
                     "ABS(ordered_eaches - ordered_cases * case_pack) > 0.001")[0]
        self.assertEqual(bad, 0)

    def test_test_and_deleted_outlets_not_reportable(self):
        self.assertEqual(self.q("SELECT COUNT(*) FROM dim_outlet WHERE is_reportable = 1 "
                                "AND (is_test = 1 OR is_deleted = 1)")[0], 0)
        self.assertEqual(self.q("SELECT COUNT(*) FROM dim_outlet WHERE is_test = 1")[0], 3)

    def test_net_value_recomputed(self):
        r = self.q("SELECT AVG(order_value_net_inr_raw / order_value_net_inr) FROM fact_order "
                   "WHERE source_system = 'PARTNER_API'")[0]
        self.assertAlmostEqual(r, C.PARTNER_API_NET_INFLATION, places=3)

    def test_fill_rate_bounds(self):
        lo, hi = self.q("SELECT MIN(delivered_cases / ordered_cases), MAX(delivered_cases / ordered_cases) "
                        "FROM fact_order WHERE in_fill_scope = 1")
        self.assertGreaterEqual(lo, 0)
        self.assertLessEqual(hi, 1)

    def test_returns_quantities_positive(self):
        self.assertEqual(self.q("SELECT COUNT(*) FROM fact_return WHERE return_qty < 0")[0], 0)

    def test_every_delivery_kept(self):
        self.assertEqual(self.q("SELECT COUNT(*) FROM fact_order WHERE delivery_id IS NOT NULL")[0], 76889)


if __name__ == "__main__":
    unittest.main()
