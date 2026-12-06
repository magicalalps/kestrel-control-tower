"""Ask-anything: plain-English questions answered with numbers.

How it works
  Claude gets one tool, `run_sql`, over the curated analytics tables (not the raw source),
  plus the metric definitions the dashboard uses. It may run several queries (drill-down
  for "why" questions), then answers in prose with the numbers, and we return the SQL it
  ran so every number is auditable.

Guardrails
  * Read-only SQLite connection (mode=ro) AND an authorizer that permits SELECT/READ only:
    no ATTACH, no PRAGMA, no writes, no access to the raw source DB.
  * Per-query wall-clock timeout, row cap, tool-call cap.
  * Region-scoped users: the question is answered with the region pinned in the prompt.

Without an API key the endpoint still works: it matches the question to a library of
vetted queries (the same ones we use as regression checks) and says so.
"""
import json
import os
import re
import sqlite3
import time

from . import config as C
from .metrics import periods

CURATED_TABLES = {
    "fact_order": "One row per sales order with its delivery (1:1). Service metrics live here.",
    "fact_order_line": "One row per order line, quantities normalised to cases and eaches.",
    "fact_return": "One row per credit note line. return_qty is already absolute.",
    "fact_inventory": "Weekly (Monday) warehouse x SKU x batch stock with recomputed days_to_expiry.",
    "fact_freight_invoice": "Carrier freight invoices from the partner API, in INR (converted from paise).",
    "freight_region_share": "Share of each warehouse's delivered cases going to each region, per fiscal quarter "
                            "(used to allocate freight to regions).",
    "fact_competitor_price": "BazaarPulse shelf prices (latest observation) matched to Kestrel SKUs.",
    "dim_outlet": "Outlets. is_reportable=0 for test and soft-deleted outlets.",
    "dim_product": "SKUs (current state). mrp_inr is today's MRP.",
    "dim_price_history": "SKU MRP / list price validity windows.",
    "dim_region": "Five sales regions.",
    "dim_warehouse": "Eight distribution centres.",
    "dim_route": "Delivery routes; is_reefer = refrigerated vehicle.",
    "dim_carrier": "Five freight carriers.",
    "dq_issue": "Known data quality issues and how they are treated.",
}


def _definitions():
    p = periods()
    return f"""
Business definitions (use exactly these; the dashboard does):
- Today is {p['as_of']} (last day of data). Last complete week = week_start '{p['week_start']}'
  (Mon-Sun). Last month = '{p['month']}'. Kestrel FY runs Apr-Mar: FY27 = Apr 2026-Mar 2027.
  Current/last complete quarter = '{p['quarter']}' ({p['quarter_label']}); previous = '{p['prev_quarter']}';
  same quarter last year = '{p['ly_quarter']}'. fiscal_quarter columns hold labels like 'FY27-Q1'.
- Always filter outlet_reportable = 1 (fact tables) or dim_outlet.is_reportable = 1 unless asked about
  test/deleted outlets. "Closed" outlets have dim_outlet.status = 'CLOSED'.
- Fill rate = SUM(delivered_cases)/SUM(ordered_cases) over rows with in_fill_scope = 1. ALWAYS report
  the eaches version too (SUM(delivered_eaches)/SUM(ordered_eaches)): Supply Chain commits on cases,
  Sales / modern trade measure eaches.
- On time = delay_minutes <= {C.ON_TIME_GRACE_MINUTES}. In full = delivered_cases >= {C.IN_FULL_THRESHOLD} x
  ordered_cases. OTIF = AVG(otif) over orders with a delivery. Note: every order line in the data is
  short, so in-full and OTIF are near zero everywhere; say so rather than presenting it as a regional issue.
- "More than 2 hours late" = delay_minutes > 120. Trust delay_minutes, not arrival timestamps.
- Chilled delivery = fact_order.has_chilled = 1 AND delivery_id IS NOT NULL. Excursions: report both
  temperature_excursion_flag and max_temp_celsius > {C.CHILLED_MAX_TEMP_C} (they disagree; see dq_issue DQ15).
- Near expiry = fact_inventory.near_expiry = 1 (<= {C.NEAR_EXPIRY_DAYS} days to expiry). Use the latest
  snapshot_date for "current" stock.
- Returns value = SUM(credit_note_value_inr) excluding status = 'REJECTED'. Dispatch value =
  fact_order.dispatch_value_inr (or fact_order_line.delivered_value_inr) for delivered orders.
- Freight cost per delivered case = SUM(fact_freight_invoice.billed_inr) / SUM(fact_order.delivered_cases)
  for the same warehouse and fiscal_quarter. Invoice route_code is unreliable; do not use it.
  The denominator is ALL delivered cases (delivery_id IS NOT NULL), not only reportable outlets:
  freight was paid for every delivery.
  Invoices carry no region. Regional freight = SUM(billed_inr * freight_region_share.share) joined on
  fiscal_quarter and warehouse_code for that region_code; say it is an allocation, not a measured cost.
  deliveries' fuel cost is driver-entered and is NOT freight cost.
- Price position: fact_competitor_price.gap_vs_mrp_pct = (shelf price - Kestrel MRP)/MRP. Only rows with
  product_id IS NOT NULL are matched. Shelf price above MRP is a compliance flag in India.
- Region = the outlet's sales region (fact_*.region_code), not the warehouse's.
"""


def schema_text(con) -> str:
    out = []
    for t, desc in CURATED_TABLES.items():
        cols = con.execute(f"PRAGMA table_info({t})").fetchall()
        if not cols:
            continue
        out.append(f"{t}: {desc}\n  columns: " + ", ".join(f"{c[1]} {c[2] or ''}".strip() for c in cols))
    return "\n".join(out)


# --- safe SQL execution -------------------------------------------------------------

_ALLOWED_ACTIONS = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION}
_RECURSIVE = getattr(sqlite3, "SQLITE_RECURSIVE", None)
if _RECURSIVE is not None:
    _ALLOWED_ACTIONS.add(_RECURSIVE)


def _authorizer(action, arg1, arg2, db, trigger):
    if action in _ALLOWED_ACTIONS:
        if action == sqlite3.SQLITE_READ and arg1 and arg1.startswith("sqlite_") and arg1 != "sqlite_master":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


class _Connection(sqlite3.Connection):
    authorizer = staticmethod(_authorizer)


def _region_filters(region: str) -> dict:
    """Row filter per table for a regional manager. Values are inlined into TEMP VIEWs, so the
    region must already be validated (it is: app.py only accepts the five known codes)."""
    from .metrics import REGION_CITIES
    if not re.fullmatch(r"[A-Z]{3}", region or ""):
        raise ValueError(f"bad region {region!r}")
    by_region = f"region_code = '{region}'"
    filters = {t: by_region for t in ("fact_order", "fact_order_line", "fact_return", "dim_outlet",
                                      "freight_region_share")}
    filters["fact_inventory"] = (f"warehouse_code IN (SELECT warehouse_code FROM main.dim_warehouse "
                                 f"WHERE region_code = '{region}')")
    cities = REGION_CITIES.get(region)
    if cities:
        filters["fact_competitor_price"] = "city IN (" + ",".join(f"'{c}'" for c in cities) + ")"
    return filters


def readonly_connection(path=None, region=None) -> sqlite3.Connection:
    """Read-only connection. With a region, every region-bearing table is replaced by a TEMP VIEW
    of that region's rows (TEMP shadows MAIN for unqualified names), and the authorizer refuses
    direct reads of the underlying main tables, so `main.fact_order` cannot bypass the view."""
    path = path or C.ANALYTICS_DB
    con = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, check_same_thread=False,
                          factory=_Connection)
    if region:
        filters = _region_filters(region)
        existing = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        filters = {t: w for t, w in filters.items() if t in existing}
        for t, where in filters.items():
            con.execute(f"CREATE TEMP VIEW {t} AS SELECT * FROM main.{t} WHERE {where}")
        guarded = set(filters)

        def scoped(action, arg1, arg2, db, trigger):
            if action == sqlite3.SQLITE_READ and db == "main" and arg1 in guarded and trigger is None:
                return sqlite3.SQLITE_DENY
            return _authorizer(action, arg1, arg2, db, trigger)
        con.authorizer = scoped
    return con


def run_sql(con: sqlite3.Connection, sql: str, max_rows=C.ASK_MAX_ROWS, timeout_s=C.ASK_QUERY_TIMEOUT_S) -> dict:
    sql = sql.strip().rstrip(";")
    if ";" in sql:
        return {"error": "Only a single statement is allowed."}
    if not re.match(r"(?is)^\s*(select|with)\b", sql):
        return {"error": "Only SELECT queries are allowed."}
    deadline = time.time() + timeout_s
    con.set_authorizer(getattr(con, "authorizer", _authorizer))
    con.set_progress_handler(lambda: 1 if time.time() > deadline else 0, 10_000)
    try:
        cur = con.execute(sql)
        cols = [c[0] for c in cur.description or []]
        rows = cur.fetchmany(max_rows + 1)
        truncated = len(rows) > max_rows
        rows = [[round(v, 4) if isinstance(v, float) else v for v in r] for r in rows[:max_rows]]
        return {"columns": cols, "rows": rows, "row_count": len(rows), "truncated": truncated}
    except sqlite3.DatabaseError as e:
        msg = str(e)
        if "interrupted" in msg:
            msg = f"Query exceeded {timeout_s}s; aggregate more or add filters."
        return {"error": msg}
    finally:
        con.set_progress_handler(None, 0)
        con.set_authorizer(None)


# --- LLM path -------------------------------------------------------------------------

TOOL = {
    "name": "run_sql",
    "description": ("Run one read-only SQLite SELECT against Kestrel's curated analytics tables and "
                    "get back columns and rows (max 200). Use aggregates; do not select raw rows "
                    "unless listing a handful. Call it as many times as needed to drill down."),
    "input_schema": {
        "type": "object",
        "properties": {
            "sql": {"type": "string", "description": "A single SQLite SELECT statement."},
            "purpose": {"type": "string", "description": "One short phrase: what this query checks."},
        },
        "required": ["sql", "purpose"],
        "additionalProperties": False,
    },
    "strict": True,
}

SYSTEM_TEMPLATE = """You are the analyst inside Kestrel Provisions' supply chain control tower. \
Kestrel is a food & grocery distributor (8 DCs, ~700 outlets, 5 regions in India). The user is the \
Head of Supply Chain Operations or a regional manager. They want an answer with the numbers behind it, \
not a chart to interpret.

Work like this:
1. Use run_sql to get the facts. For "why" questions, first confirm the change, then decompose it \
(by warehouse, route, category, short_reason_code, channel, outlet) and compare against a baseline \
period, until you can say what drove it and how much of the change it explains.
2. Answer in at most ~180 words: lead with the direct answer in one sentence, then the supporting \
numbers (a short markdown table is fine). State the period and filters you used. If data quality \
affects the answer (see dq_issue), say so in one line. If the data cannot answer the question, say \
what is missing instead of guessing. Never invent numbers that did not come from a query.
3. Format INR in lakh/crore where large (1 lakh = 100,000; 1 crore = 10,000,000).

{definitions}
Tables:
{schema}
"""


def _client():
    try:
        import anthropic
    except ImportError:
        return None
    if not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
        return None
    return anthropic.Anthropic(timeout=120.0, max_retries=3)


def llm_available() -> bool:
    return _client() is not None


def ask_llm(con, question: str, region=None, locked=False) -> dict:
    import anthropic
    client = _client()
    system = SYSTEM_TEMPLATE.format(definitions=_definitions(), schema=schema_text(con))
    q = question.strip()
    if region:
        if locked:
            q += (f"\n\n(The user is the regional manager for region_code = '{region}' and may only see "
                  f"that region. The tables are already filtered to it: query them by their plain names "
                  f"(never main.<table>); other regions are not visible, so say so if asked for them.)")
        else:
            q += (f"\n\n(The user is viewing region_code = '{region}'. Restrict every "
                  f"query to that region unless the question explicitly compares regions.)")
    messages = [{"role": "user", "content": q}]
    trail, calls = [], 0
    t0 = time.time()
    while True:
        try:
            resp = client.beta.messages.create(
                model=C.LLM_MODEL,
                max_tokens=16000,
                system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
                thinking={"type": "adaptive"},
                output_config={"effort": "medium"},
                tools=[TOOL],
                messages=messages,
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
            )
        except anthropic.AuthenticationError:
            return {"mode": "error", "answer": "The Anthropic API key was rejected.", "trail": trail}
        except anthropic.RateLimitError:
            return {"mode": "error", "answer": "The language model is rate limited; try again shortly.",
                    "trail": trail}
        except anthropic.APIStatusError as e:
            return {"mode": "error", "answer": f"Language model error ({e.status_code}).", "trail": trail}
        except anthropic.APIConnectionError:
            return {"mode": "error", "answer": "Could not reach the language model.", "trail": trail}

        if resp.stop_reason == "refusal":
            return {"mode": "llm", "answer": "The model declined to answer this question.", "trail": trail}
        messages.append({"role": "assistant", "content": resp.content})
        tool_uses = [b for b in resp.content if b.type == "tool_use"]
        if resp.stop_reason != "tool_use" or not tool_uses:
            text = "\n".join(b.text for b in resp.content if b.type == "text").strip()
            return {"mode": "llm", "answer": text or "(no answer)", "trail": trail,
                    "seconds": round(time.time() - t0, 1), "model": resp.model}
        results = []
        for tu in tool_uses:
            calls += 1
            inp = tu.input if isinstance(tu.input, dict) else {}
            sql = inp.get("sql", "")
            if calls > C.ASK_MAX_TOOL_CALLS:
                res = {"error": f"Query budget of {C.ASK_MAX_TOOL_CALLS} reached. Answer with what you have."}
            elif not isinstance(sql, str) or not sql.strip():
                res = {"error": "Missing sql."}
            else:
                res = run_sql(con, sql)
            trail.append({"purpose": inp.get("purpose"), "sql": sql, **res})
            results.append({"type": "tool_result", "tool_use_id": tu.id,
                            "content": json.dumps(res, default=str)[:60_000],
                            "is_error": "error" in res})
        messages.append({"role": "user", "content": results})


# --- Offline path: vetted queries -------------------------------------------------------

def vetted_questions():
    p = periods()
    return [
        {"id": "worst_outlets_last_month",
         "question": "Which five outlets had the lowest case fill rate last month, excluding closed and test outlets?",
         "keywords": ["lowest", "outlet", "fill", "last month", "closed", "test"],
         "sql": f"""SELECT d.outlet_code, d.outlet_name, d.city, d.channel, COUNT(*) AS orders,
  ROUND(100.0*SUM(o.delivered_cases)/SUM(o.ordered_cases),1) AS fill_cases_pct,
  ROUND(100.0*SUM(o.delivered_eaches)/SUM(o.ordered_eaches),1) AS fill_eaches_pct
FROM fact_order o JOIN dim_outlet d USING(outlet_id)
WHERE o.month = '{p['month']}' AND o.in_fill_scope = 1 AND d.is_reportable = 1 AND d.status = 'ACTIVE'
GROUP BY o.outlet_id HAVING COUNT(*) >= 3 ORDER BY fill_cases_pct LIMIT 5""",
         "note": "Outlets with at least 3 in-scope orders in the month, so one bad order does not top the list."},
        {"id": "otif_by_region_quarter",
         "question": "What was OTIF by region for the last complete quarter?",
         "keywords": ["otif", "region", "quarter"],
         "sql": f"""SELECT r.region_name, COUNT(*) AS delivered_orders,
  ROUND(100.0*AVG(o.on_time),1) AS on_time_pct, ROUND(100.0*AVG(o.in_full),1) AS in_full_pct,
  ROUND(100.0*AVG(o.otif),1) AS otif_pct,
  ROUND(100.0*SUM(o.delivered_cases)/SUM(o.ordered_cases),1) AS fill_cases_pct
FROM fact_order o JOIN dim_region r USING(region_code)
WHERE o.fiscal_quarter = '{p['quarter']}' AND o.delivery_id IS NOT NULL AND o.outlet_reportable = 1
GROUP BY r.region_name ORDER BY otif_pct""",
         "note": f"{p['quarter_label']}. In-full is near zero because every order line is shipped short (DQ10)."},
        {"id": "returns_by_category",
         "question": "Which categories drive the largest value of returns, and what is the leading reason code?",
         "keywords": ["categor", "returns", "reason"],
         "sql": """WITH r AS (SELECT category, return_reason_code, SUM(credit_note_value_inr) v FROM fact_return
  WHERE status <> 'REJECTED' AND outlet_reportable = 1 GROUP BY 1,2)
SELECT category, ROUND(SUM(v)) AS credit_value_inr,
  (SELECT return_reason_code FROM r r2 WHERE r2.category = r.category ORDER BY v DESC LIMIT 1) AS leading_reason,
  ROUND(100.0*MAX(v)/SUM(v),1) AS leading_reason_share_pct
FROM r GROUP BY category ORDER BY credit_value_inr DESC""",
         "note": "All 18 months, approved and pending credit notes."},
        {"id": "excursions_by_month",
         "question": "Temperature excursions per hundred chilled deliveries, by month.",
         "keywords": ["temperature", "excursion", "chilled", "month"],
         "sql": f"""SELECT month, COUNT(*) AS chilled_deliveries,
  ROUND(100.0*SUM(temperature_excursion_flag)/COUNT(*),2) AS flagged_per_100,
  ROUND(100.0*SUM(max_temp_celsius > {C.CHILLED_MAX_TEMP_C})/COUNT(*),2) AS sensor_over_8c_per_100
FROM fact_order WHERE has_chilled = 1 AND delivery_id IS NOT NULL AND outlet_reportable = 1
GROUP BY month ORDER BY month""",
         "note": "Two measures because the flag and the sensor disagree (DQ15)."},
        {"id": "late_routes",
         "question": "Which routes are more than two hours late on more than one delivery in ten?",
         "keywords": ["route", "late", "two hours", "2 hours", "one in ten"],
         "sql": """SELECT o.route_code, r.warehouse_code, COUNT(*) AS deliveries,
  ROUND(100.0*AVG(o.delay_minutes > 120),1) AS pct_over_2h, ROUND(AVG(o.delay_minutes)) AS avg_delay_min
FROM fact_order o JOIN dim_route r USING(route_code)
WHERE o.delivery_id IS NOT NULL AND o.outlet_reportable = 1
GROUP BY o.route_code HAVING AVG(o.delay_minutes > 120) > 0.10 ORDER BY pct_over_2h DESC""",
         "note": "All 18 months. Uses delay_minutes (DQ13)."},
        {"id": "top_skus_vs_mumbai",
         "question": "For our top twenty SKUs by value, how does our MRP compare with the lowest observed competitor price in Mumbai?",
         "keywords": ["top", "sku", "mrp", "mumbai", "competitor", "lowest"],
         "sql": f"""WITH top AS (SELECT product_id, SUM(delivered_value_inr) v FROM fact_order_line
  WHERE fiscal_quarter = '{p['quarter']}' AND outlet_reportable = 1 GROUP BY 1 ORDER BY v DESC LIMIT 20)
SELECT p.sku_code, p.product_name, ROUND(top.v) AS q_value_inr, p.mrp_inr,
  MIN(c.shelf_price_inr) AS lowest_mumbai_price, COUNT(c.listing_id) AS mumbai_listings,
  ROUND(100.0*(MIN(c.shelf_price_inr)-p.mrp_inr)/p.mrp_inr,1) AS gap_pct
FROM top JOIN dim_product p USING(product_id)
LEFT JOIN fact_competitor_price c ON c.product_id = p.product_id AND c.city = 'Mumbai'
GROUP BY p.product_id ORDER BY top.v DESC""",
         "note": f"Top 20 by delivered value in {p['quarter_label']}. Blank price = not listed in Mumbai."},
        {"id": "freight_per_case",
         "question": "Freight cost per delivered case, by warehouse, for the last quarter.",
         "keywords": ["freight", "cost", "case", "warehouse"],
         "sql": f"""WITH f AS (SELECT warehouse_code, SUM(billed_inr) b FROM fact_freight_invoice
  WHERE fiscal_quarter = '{p['quarter']}' GROUP BY 1),
d AS (SELECT warehouse_code, SUM(delivered_cases) c FROM fact_order
  WHERE delivery_id IS NOT NULL AND fiscal_quarter = '{p['quarter']}' GROUP BY 1)
SELECT warehouse_code, ROUND(f.b) AS billed_inr, ROUND(d.c) AS delivered_cases,
  ROUND(f.b/d.c,2) AS freight_per_case_inr FROM f JOIN d USING(warehouse_code) ORDER BY freight_per_case_inr DESC""",
         "note": "Billed = base + fuel surcharge + detention, from the partner API. Includes disputed invoices."},
        {"id": "discontinued_orders",
         "question": "Which outlets ordered a discontinued SKU after its discontinuation date?",
         "keywords": ["discontinued", "sku", "after"],
         "sql": """SELECT d.outlet_code, d.outlet_name, d.city, COUNT(*) AS lines,
  COUNT(DISTINCT l.sku_code) AS discontinued_skus, MIN(l.order_date) AS first_order, MAX(l.order_date) AS last_order
FROM fact_order_line l JOIN dim_outlet d USING(outlet_id)
WHERE l.after_discontinuation = 1 AND d.is_reportable = 1
GROUP BY l.outlet_id ORDER BY lines DESC LIMIT 50""",
         "note": "Top 50 by lines; the issue is systemic (see DQ12 for the total)."},
        {"id": "west_fill_last_week",
         "question": "Why did fill rate drop in the West last week?",
         "keywords": ["why", "fill", "drop", "west", "last week"],
         "sql": f"""SELECT warehouse_code,
  ROUND(100.0*SUM(CASE WHEN week_start = '{p['week_start']}' THEN delivered_cases END)/
        SUM(CASE WHEN week_start = '{p['week_start']}' THEN ordered_cases END),1) AS last_week_fill_pct,
  ROUND(100.0*SUM(CASE WHEN week_start < '{p['week_start']}' THEN delivered_cases END)/
        SUM(CASE WHEN week_start < '{p['week_start']}' THEN ordered_cases END),1) AS prior_4wk_fill_pct,
  ROUND(SUM(CASE WHEN week_start = '{p['week_start']}' THEN ordered_cases END)) AS last_week_cases
FROM fact_order_line WHERE region_code = 'WST' AND in_fill_scope = 1 AND outlet_reportable = 1
  AND week_start BETWEEN date('{p['week_start']}', '-28 days') AND '{p['week_start']}'
GROUP BY warehouse_code ORDER BY last_week_fill_pct""",
         "note": "Offline mode shows the warehouse decomposition only; the LLM drills further."},
    ]


def ask_offline(con, question: str, region=None) -> dict:
    ql = question.lower()
    best, best_score = None, 0
    for v in vetted_questions():
        score = sum(1 for k in v["keywords"] if k in ql)
        if score > best_score:
            best, best_score = v, score
    if not best or best_score < 2:
        return {"mode": "offline", "answer": (
            "Ask-anything needs an Anthropic API key (set ANTHROPIC_API_KEY and restart) to answer "
            "free-form questions. Without it I can answer the vetted questions listed below."),
            "trail": [], "suggestions": [v["question"] for v in vetted_questions()]}
    res = run_sql(con, best["sql"])
    return {"mode": "offline", "answer": (
        f"Closest vetted question: **{best['question']}** {best['note']} "
        "(Free-form answers need ANTHROPIC_API_KEY.)"),
        "trail": [{"purpose": best["question"], "sql": best["sql"], **res}]}


def ask(con, question: str, region=None, locked=False) -> dict:
    if not question or len(question) > 1000:
        return {"mode": "error", "answer": "Please ask a question under 1000 characters.", "trail": []}
    if llm_available():
        return ask_llm(con, question, region, locked)
    return ask_offline(con, question, region)
