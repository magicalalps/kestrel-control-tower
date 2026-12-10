"""Dashboard metrics. One function per panel; every number on screen comes from here.

Conventions (also given to the ask-anything model, see ask.py):
  * Scope: outlet_reportable = 1 (no test, no soft-deleted outlets).
  * Fill rate = delivered / ordered over in_fill_scope orders (DELIVERED, PARTIAL, and
    CANCELLED for no-stock). Reported in cases AND eaches, side by side.
  * OTIF = on_time (delay <= grace) AND in_full (>= threshold of ordered cases).
  * Region = outlet's sales region.
"""
import sqlite3
from datetime import date, timedelta

from . import config as C

REGION_CITIES = {"WST": ("Mumbai",), "STH": ("Bengaluru", "Chennai"), "NTH": ("Delhi",),
                 "EST": (), "CEN": ()}
PRICE_FALLBACK_NOTE = ("BazaarPulse has no cities in this region (it covers Mumbai, Bengaluru, "
                       "Chennai and Delhi); showing all-India prices.")


def _price_cities(region):
    """Cities to filter BazaarPulse to, and a note when the region has none and we fall back."""
    if not region:
        return None, None
    cities = REGION_CITIES.get(region) or None
    return cities, (None if cities else PRICE_FALLBACK_NOTE)


def _freight_from(region):
    """FROM clause and weight for freight invoices. All-India: every invoice at weight 1.
    Region: each invoice weighted by its warehouse's share of delivered cases to that region
    in that quarter (see freight.build_region_share)."""
    if not region:
        return "fact_freight_invoice f", "1.0", ()
    return ("fact_freight_invoice f JOIN freight_region_share s ON s.fiscal_quarter = f.fiscal_quarter "
            "AND s.warehouse_code = f.warehouse_code AND s.region_code = ?"), "s.share", (region,)


def periods(as_of: str = C.AS_OF_DATE) -> dict:
    d = date.fromisoformat(as_of)
    fy = d.year + (1 if d.month >= C.FY_START_MONTH else 0)
    q = ((d.month - C.FY_START_MONTH) % 12) // 3 + 1
    q_start_month = (C.FY_START_MONTH + 3 * (q - 1) - 1) % 12 + 1
    q_start = date(d.year if q_start_month <= d.month else d.year - 1, q_start_month, 1)
    prev_q = (f"FY{(fy if q > 1 else fy - 1) % 100:02d}-Q{q - 1 if q > 1 else 4}")
    # A month/week/quarter counts as "complete" if as_of is its last day.
    month_end = (date(d.year + d.month // 12, d.month % 12 + 1, 1) - timedelta(days=1))
    if d == month_end:
        m = d.strftime("%Y-%m")
    else:
        m = (d.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    last_sunday = d - timedelta(days=(d.weekday() + 1) % 7)
    week = (last_sunday - timedelta(days=6)).isoformat()
    return {
        "as_of": as_of,
        "quarter": f"FY{fy % 100:02d}-Q{q}",
        "quarter_label": f"Q{q} FY{fy - 1}-{fy % 100:02d} ({q_start.strftime('%b')}-{d.strftime('%b %Y')})",
        "quarter_start": q_start.isoformat(),
        "prev_quarter": prev_q,
        "ly_quarter": f"FY{(fy - 1) % 100:02d}-Q{q}",
        "month": m,
        "week_start": week,
    }


def _rows(con, sql, params=()):
    cur = con.execute(sql, params)
    cols = [c[0] for c in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def _period_clause(period: str, p: dict, col_prefix=""):
    if period == "week":
        return f"{col_prefix}week_start = ?", (p["week_start"],)
    if period == "month":
        return f"{col_prefix}month = ?", (p["month"],)
    return f"{col_prefix}fiscal_quarter = ?", (p["quarter"],)


def _region_clause(region):
    if region:
        return " AND region_code = ?", (region,)
    return "", ()


SERVICE_COLS = """
  COUNT(*) AS orders,
  ROUND(SUM(ordered_cases), 0) AS ordered_cases,
  ROUND(100.0 * SUM(delivered_cases) / NULLIF(SUM(ordered_cases), 0), 2) AS fill_cases_pct,
  ROUND(100.0 * SUM(delivered_eaches) / NULLIF(SUM(ordered_eaches), 0), 2) AS fill_eaches_pct,
  ROUND(100.0 * AVG(on_time), 1) AS on_time_pct,
  ROUND(100.0 * AVG(in_full), 1) AS in_full_pct,
  ROUND(100.0 * AVG(otif), 1) AS otif_pct"""


def _quarter_kpis(con, fq, region=None):
    """Service, cold-chain and money tile values for one fiscal quarter."""
    rc, rp = _region_clause(region)
    svc = _rows(con, f"SELECT {SERVICE_COLS} FROM fact_order WHERE in_fill_scope = 1 "
                     f"AND outlet_reportable = 1 AND fiscal_quarter = ?{rc}", (fq, *rp))[0]
    cold = _rows(con, f"""SELECT COUNT(*) AS chilled_deliveries,
          ROUND(100.0 * SUM(temperature_excursion_flag) / NULLIF(COUNT(*),0), 2) AS excursions_per_100,
          ROUND(100.0 * SUM(max_temp_celsius > {C.CHILLED_MAX_TEMP_C}) / NULLIF(COUNT(*),0), 2) AS sensor_over_8c_per_100,
          ROUND(100.0 * SUM(is_reefer = 0) / NULLIF(COUNT(*),0), 1) AS chilled_on_non_reefer_pct
        FROM fact_order WHERE has_chilled = 1 AND delivery_id IS NOT NULL
          AND outlet_reportable = 1 AND fiscal_quarter = ?{rc}""", (fq, *rp))[0]
    money = _rows(con, f"""SELECT
          (SELECT SUM(dispatch_value_inr) FROM fact_order WHERE delivery_id IS NOT NULL
             AND outlet_reportable = 1 AND fiscal_quarter = ?{rc}) AS dispatch_value_inr,
          (SELECT SUM(credit_note_value_inr) FROM fact_return WHERE status <> 'REJECTED'
             AND outlet_reportable = 1 AND fiscal_quarter = ?{rc}) AS credit_notes_inr""",
                  (fq, *rp, fq, *rp))[0]
    dv, cn = money["dispatch_value_inr"] or 0, money["credit_notes_inr"] or 0
    money["returns_pct_of_dispatch"] = round(100 * cn / dv, 3) if dv else None
    return {"fiscal_quarter": fq, **svc, **cold, **money}


def headline(con, region=None, as_of=C.AS_OF_DATE):
    """The board's Q1 tile row: this fiscal quarter vs previous and same quarter last year.
    In a region view, `national` carries the all-India values for the same tiles, so a regional
    manager can see whether they are above or below the network. These are network-wide
    aggregates only; no other region's figures are exposed."""
    p = periods(as_of)
    out = {key: _quarter_kpis(con, p[key], region) for key in ("quarter", "prev_quarter", "ly_quarter")}
    out["freight_per_case"] = freight_per_case_total(con, p["quarter"], p["ly_quarter"], region)
    out["near_expiry"] = near_expiry_latest(con, region)
    out["price_gap"] = price_gap_summary(con, region)
    out["national"] = None
    if region:
        fr = freight_per_case_total(con, p["quarter"], p["ly_quarter"])
        out["national"] = {**_quarter_kpis(con, p["quarter"]),
                           "freight_per_case": fr["current"] if fr else None,
                           "near_expiry": near_expiry_latest(con),
                           "price_gap": price_gap_summary(con)}
    return {"periods": p, "region": region, **out}


def freight_per_case_total(con, fq, ly_fq, region=None):
    if not _has_table(con, "fact_freight_invoice"):
        return None
    if region and not _has_table(con, "freight_region_share"):
        return None
    frm, w, fp = _freight_from(region)
    rc, rp = _region_clause(region)
    res = {"allocated": bool(region)}
    for k, q in (("current", fq), ("ly", ly_fq)):
        r = _rows(con, f"""SELECT
            (SELECT SUM(f.billed_inr * {w}) FROM {frm} WHERE f.fiscal_quarter = ?) AS billed,
            (SELECT SUM(delivered_cases) FROM fact_order WHERE delivery_id IS NOT NULL
               AND fiscal_quarter = ?{rc}) AS cases""", (*fp, q, q, *rp))[0]
        res[k] = round(r["billed"] / r["cases"], 2) if r["billed"] and r["cases"] else None
    return res


def near_expiry_latest(con, region=None):
    """Near-expiry stock on the latest weekly snapshot. Region filter uses the warehouse's region."""
    wc = " AND warehouse_code IN (SELECT warehouse_code FROM dim_warehouse WHERE region_code = ?)" if region else ""
    wp = (region,) if region else ()
    return _rows(con, f"""SELECT snapshot_date,
          ROUND(SUM(CASE WHEN near_expiry = 1 THEN stock_value_inr END), 0) AS near_expiry_value_inr,
          ROUND(100.0 * SUM(CASE WHEN near_expiry = 1 THEN stock_value_inr END) / SUM(stock_value_inr), 1)
            AS near_expiry_pct_of_stock,
          ROUND(SUM(CASE WHEN near_expiry = 1 AND is_chilled = 1 THEN stock_value_inr END), 0)
            AS near_expiry_chilled_value_inr
        FROM fact_inventory WHERE snapshot_date = (SELECT MAX(snapshot_date) FROM fact_inventory){wc}""", wp)[0]


def price_gap_summary(con, region=None):
    if not _has_table(con, "fact_competitor_price"):
        return None
    cities, note = _price_cities(region)
    cc = f" AND city IN ({','.join('?' * len(cities))})" if cities else ""
    r = _rows(con, f"""SELECT COUNT(*) AS listings,
          ROUND(AVG(gap_vs_mrp_pct), 1) AS avg_gap_vs_mrp_pct,
          SUM(shelf_price_inr > kestrel_mrp_inr) AS listings_above_mrp,
          MAX(last_seen) AS latest_observation
        FROM fact_competitor_price WHERE product_id IS NOT NULL{cc}""", cities or ())[0]
    r["note"] = note
    return r


def worst(con, dim, period="quarter", region=None, as_of=C.AS_OF_DATE, limit=10):
    """Worst performers by case fill. Minimum volume avoids ranking noise from 2-order outlets."""
    p = periods(as_of)
    pc, pp = _period_clause(period, p)
    rc, rp = _region_clause(region)
    min_orders = {"outlet": 5 if period != "week" else 1, "route": 20 if period == "quarter" else 3,
                  "warehouse": 1, "region": 1}[dim]
    if dim == "outlet":
        if period == "week":
            min_orders = 1
        sel = ("o.outlet_id, d.outlet_code, d.outlet_name, d.city, d.channel, d.status AS outlet_status, "
               "o.region_code")
        grp = "o.outlet_id"
        frm = "fact_order o JOIN dim_outlet d USING(outlet_id)"
        pc = pc.replace("week_start", "o.week_start").replace("month", "o.month").replace(
            "fiscal_quarter", "o.fiscal_quarter")
        rc = rc.replace("region_code", "o.region_code")
    elif dim == "route":
        sel, grp, frm = "o.route_code, r.warehouse_code AS route_warehouse, r.is_reefer", "o.route_code", \
            "fact_order o JOIN dim_route r USING(route_code)"
    elif dim == "warehouse":
        sel, grp, frm = "warehouse_code", "warehouse_code", "fact_order o"
    else:
        sel, grp, frm = "region_code", "region_code", "fact_order o"
    cols = SERVICE_COLS
    return _rows(con, f"""SELECT {sel}, {cols} FROM {frm}
        WHERE in_fill_scope = 1 AND outlet_reportable = 1 AND {pc}{rc}
        GROUP BY {grp} HAVING COUNT(*) >= ?
        ORDER BY fill_cases_pct ASC LIMIT ?""", (*pp, *rp, min_orders, limit))


def weekly_trend(con, region=None, weeks=26, as_of=C.AS_OF_DATE):
    rc, rp = _region_clause(region)
    p = periods(as_of)
    return _rows(con, f"""SELECT week_start, {SERVICE_COLS} FROM fact_order
        WHERE in_fill_scope = 1 AND outlet_reportable = 1 AND week_start <= ?{rc}
        GROUP BY week_start ORDER BY week_start DESC LIMIT ?""", (p["week_start"], *rp, weeks))[::-1]


def cold_chain(con, region=None):
    rc, rp = _region_clause(region)
    monthly = _rows(con, f"""SELECT month, COUNT(*) AS chilled_deliveries,
          ROUND(100.0 * SUM(temperature_excursion_flag) / COUNT(*), 2) AS excursions_per_100,
          ROUND(100.0 * SUM(max_temp_celsius > {C.CHILLED_MAX_TEMP_C}) / COUNT(*), 2) AS sensor_over_8c_per_100,
          ROUND(100.0 * SUM(is_reefer = 0) / COUNT(*), 1) AS on_non_reefer_pct
        FROM fact_order WHERE has_chilled = 1 AND delivery_id IS NOT NULL AND outlet_reportable = 1{rc}
        GROUP BY month ORDER BY month""", rp)
    wc = " AND warehouse_code IN (SELECT warehouse_code FROM dim_warehouse WHERE region_code = ?)" if region else ""
    near = _rows(con, f"""SELECT warehouse_code,
          ROUND(SUM(CASE WHEN near_expiry = 1 THEN stock_value_inr END), 0) AS near_expiry_value_inr,
          ROUND(SUM(CASE WHEN near_expiry = 1 AND is_chilled = 1 THEN stock_value_inr END), 0) AS chilled_near_expiry_inr,
          SUM(near_expiry) AS batches
        FROM fact_inventory WHERE snapshot_date = (SELECT MAX(snapshot_date) FROM fact_inventory){wc}
        GROUP BY warehouse_code ORDER BY near_expiry_value_inr DESC""", (region,) if region else ())
    cc_returns = _rows(con, f"""SELECT month, COUNT(*) AS credit_notes,
          ROUND(SUM(credit_note_value_inr), 0) AS value_inr
        FROM fact_return WHERE return_reason_code LIKE 'RT06%' AND status <> 'REJECTED'
          AND outlet_reportable = 1{rc}
        GROUP BY month ORDER BY month""", rp)
    return {"monthly": monthly, "near_expiry_by_warehouse": near, "cold_chain_returns": cc_returns}


def money(con, region=None, as_of=C.AS_OF_DATE):
    p = periods(as_of)
    rc, rp = _region_clause(region)
    returns_by_cat = _rows(con, f"""
        WITH r AS (SELECT category, return_reason_code, SUM(credit_note_value_inr) v, COUNT(*) n
                   FROM fact_return WHERE status <> 'REJECTED' AND outlet_reportable = 1
                     AND fiscal_quarter = ?{rc} GROUP BY 1, 2),
             d AS (SELECT l.category, SUM(l.delivered_value_inr) dv FROM fact_order_line l
                   JOIN fact_order o USING(order_id)
                   WHERE o.delivery_id IS NOT NULL AND o.outlet_reportable = 1
                     AND o.fiscal_quarter = ?{rc.replace('region_code', 'o.region_code')} GROUP BY 1)
        SELECT r.category, ROUND(SUM(r.v), 0) AS credit_value_inr, SUM(r.n) AS credit_notes,
               ROUND(100.0 * SUM(r.v) / d.dv, 3) AS pct_of_dispatch,
               (SELECT return_reason_code FROM r r2 WHERE r2.category = r.category
                ORDER BY r2.v DESC LIMIT 1) AS leading_reason
        FROM r JOIN d USING(category) GROUP BY r.category ORDER BY credit_value_inr DESC""",
                           (p["quarter"], *rp, p["quarter"], *rp))
    out = {"returns_by_category": returns_by_cat, "freight_by_warehouse": None, "carriers": None,
           "freight_allocated": bool(region)}
    if _has_table(con, "fact_freight_invoice") and (not region or _has_table(con, "freight_region_share")):
        frm, w, fp = _freight_from(region)
        # In a region view a warehouse's billed amount and cases are that region's share of them,
        # so per-case stays the warehouse's rate and the totals add up across regions.
        out["freight_by_warehouse"] = _rows(con, f"""
            WITH f AS (SELECT f.warehouse_code, SUM(f.billed_inr * {w}) b FROM {frm}
                       WHERE f.fiscal_quarter = ? GROUP BY 1),
                 d AS (SELECT warehouse_code, SUM(delivered_cases) c, SUM(dispatch_value_inr) v
                       FROM fact_order WHERE delivery_id IS NOT NULL AND fiscal_quarter = ?{rc} GROUP BY 1),
                 lyf AS (SELECT f.warehouse_code, SUM(f.billed_inr * {w}) b FROM {frm}
                         WHERE f.fiscal_quarter = ? GROUP BY 1),
                 lyd AS (SELECT warehouse_code, SUM(delivered_cases) c FROM fact_order
                         WHERE delivery_id IS NOT NULL AND fiscal_quarter = ?{rc} GROUP BY 1)
            SELECT warehouse_code, w.warehouse_name, ROUND(f.b, 0) AS billed_inr, ROUND(d.c, 0) AS delivered_cases,
                   ROUND(f.b / d.c, 2) AS freight_per_case_inr, ROUND(lyf.b / lyd.c, 2) AS per_case_ly_inr,
                   ROUND(100.0 * f.b / d.v, 2) AS freight_pct_of_dispatch
            FROM f JOIN d USING(warehouse_code) JOIN dim_warehouse w USING(warehouse_code)
            LEFT JOIN lyf USING(warehouse_code) LEFT JOIN lyd USING(warehouse_code)
            ORDER BY freight_per_case_inr DESC""",
            (*fp, p["quarter"], p["quarter"], *rp, *fp, p["ly_quarter"], p["ly_quarter"], *rp))
        out["carriers"] = _rows(con, f"""SELECT f.carrier_name, ROUND(SUM({w}), 0) AS invoices,
              ROUND(SUM(f.billed_inr * {w}), 0) AS billed_inr,
              ROUND(SUM(CASE WHEN f.status = 'DISPUTED' THEN f.billed_inr * {w} END), 0) AS disputed_inr,
              ROUND(SUM(f.detention_inr * {w}), 0) AS detention_inr,
              ROUND(SUM(f.surcharge_over_index_inr * {w}), 0) AS surcharge_over_index_inr,
              ROUND(SUM(f.reefer_claim_by_non_reefer_carrier * {w}), 0) AS reefer_claims_non_reefer_carrier,
              ROUND(SUM(f.carrier_outside_regions * {w}), 0) AS invoices_outside_contracted_regions
            FROM {frm} WHERE f.fiscal_quarter = ?
            GROUP BY f.carrier_name ORDER BY billed_inr DESC""", (*fp, p["quarter"]))
    return out


def price_position(con, region=None):
    if not _has_table(con, "fact_competitor_price"):
        return None
    cities, note = _price_cities(region)
    cc = f" AND city IN ({','.join('?' * len(cities))})" if cities else ""
    cp = cities or ()
    grid = _rows(con, f"""SELECT city, category, COUNT(*) AS listings,
          ROUND(AVG(gap_vs_mrp_pct), 1) AS avg_gap_pct, ROUND(MIN(gap_vs_mrp_pct), 1) AS deepest_gap_pct,
          SUM(shelf_price_inr > kestrel_mrp_inr) AS above_mrp
        FROM fact_competitor_price WHERE product_id IS NOT NULL{cc}
        GROUP BY city, category ORDER BY city, category""", cp)
    above = _rows(con, f"""SELECT city, retailer, title, sku_code, shelf_price_inr, kestrel_mrp_inr,
          gap_vs_mrp_pct, last_seen
        FROM fact_competitor_price WHERE shelf_price_inr > kestrel_mrp_inr{cc}
        ORDER BY gap_vs_mrp_pct DESC LIMIT 15""", cp)
    match = _rows(con, "SELECT match_confidence, COUNT(*) AS listings FROM fact_competitor_price GROUP BY 1")
    run = _rows(con, "SELECT run_at, listings, unpriced, requests FROM scrape_run ORDER BY run_at DESC LIMIT 1")
    return {"grid": grid, "above_mrp": above, "match_quality": match, "scrape": run[0] if run else None,
            "note": note}


def dq(con):
    return _rows(con, "SELECT * FROM dq_issue ORDER BY CASE severity WHEN 'high' THEN 0 "
                      "WHEN 'medium' THEN 1 ELSE 2 END, check_id")


def _has_table(con, name):
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def alerts(con, region=None, as_of=C.AS_OF_DATE):
    """Exceptions worth a manager's attention, ranked. Each has a severity, a one-line
    headline with the number, and a suggested question for ask-anything."""
    p = periods(as_of)
    rc, rp = _region_clause(region)
    out = []
    # 1. Last week's case fill vs the prior four weeks, per region (and per warehouse in it).
    for r in _rows(con, f"""SELECT region_code,
            100.0 * SUM(CASE WHEN week_start = ? THEN delivered_cases END) /
                    SUM(CASE WHEN week_start = ? THEN ordered_cases END) AS lw,
            100.0 * SUM(CASE WHEN week_start < ? THEN delivered_cases END) /
                    SUM(CASE WHEN week_start < ? THEN ordered_cases END) AS base
          FROM fact_order WHERE in_fill_scope = 1 AND outlet_reportable = 1
            AND week_start BETWEEN date(?, '-28 days') AND ?{rc}
          GROUP BY region_code""", (p["week_start"],) * 4 + (p["week_start"],) * 2 + rp):
        if r["lw"] is not None and r["base"] - r["lw"] >= 2:
            name = con.execute("SELECT region_name FROM dim_region WHERE region_code = ?",
                               (r["region_code"],)).fetchone()[0]
            whs = _rows(con, """SELECT warehouse_code,
                    100.0 * SUM(CASE WHEN week_start = ? THEN delivered_cases END) /
                            SUM(CASE WHEN week_start = ? THEN ordered_cases END) AS lw
                  FROM fact_order WHERE in_fill_scope = 1 AND outlet_reportable = 1 AND region_code = ?
                    AND week_start = ? GROUP BY 1 ORDER BY lw LIMIT 3""",
                        (p["week_start"], p["week_start"], r["region_code"], p["week_start"]))
            out.append({"severity": "high", "area": "Service",
                        "headline": f"{name} case fill fell to {r['lw']:.1f}% in the week of "
                                    f"{p['week_start']} (prior 4 weeks {r['base']:.1f}%)",
                        "detail": "Lowest DCs serving it: " + ", ".join(
                            f"{w['warehouse_code']} {w['lw']:.1f}%" for w in whs),
                        "ask": f"Why did fill rate drop in the {name} last week?"})
    # 2. Chilled loads on non-reefer routes, this quarter.
    r = _rows(con, f"""SELECT COUNT(*) n, SUM(is_reefer = 0) nr FROM fact_order
          WHERE has_chilled = 1 AND delivery_id IS NOT NULL AND outlet_reportable = 1
            AND fiscal_quarter = ?{rc}""", (p["quarter"], *rp))[0]
    if r["n"]:
        out.append({"severity": "high", "area": "Cold chain",
                    "headline": f"{100 * r['nr'] / r['n']:.0f}% of orders with chilled SKUs went on "
                                f"non-reefer routes this quarter ({r['nr']:,} of {r['n']:,})",
                    "detail": "Either route master is wrong or chilled stock rides ambient vehicles.",
                    "ask": "Which warehouses send the most chilled orders on non-reefer routes this quarter?"})
    # 3. Sensor vs flag disagreement.
    r = _rows(con, f"""SELECT 100.0 * AVG(temperature_excursion_flag) f,
          100.0 * AVG(max_temp_celsius > {C.CHILLED_MAX_TEMP_C}) s FROM fact_order
          WHERE has_chilled = 1 AND delivery_id IS NOT NULL AND outlet_reportable = 1
            AND fiscal_quarter = ?{rc}""", (p["quarter"], *rp))[0]
    if r["f"] is not None:
        out.append({"severity": "medium", "area": "Cold chain",
                    "headline": f"Reefer sensors show >{C.CHILLED_MAX_TEMP_C:.0f}C on {r['s']:.1f} per 100 "
                                f"chilled deliveries; the excursion flag records only {r['f']:.1f}",
                    "detail": "The flag under-reports. Excursion KPIs built on it understate risk.",
                    "ask": "Temperature excursions per hundred chilled deliveries, by month."})
    # 4. Shelf prices above MRP.
    if _has_table(con, "fact_competitor_price"):
        cities, _ = _price_cities(region)
        if not region or cities:
            cc = f" AND city IN ({','.join('?' * len(cities))})" if cities else ""
            r = _rows(con, f"""SELECT COUNT(*) n, COUNT(DISTINCT retailer) rt FROM fact_competitor_price
                  WHERE shelf_price_inr > kestrel_mrp_inr{cc}""", cities or ())[0]
            if r["n"]:
                out.append({"severity": "medium", "area": "Price",
                            "headline": f"{r['n']} BazaarPulse listings are priced above Kestrel MRP "
                                        f"across {r['rt']} retailers",
                            "detail": "Selling above MRP is a Legal Metrology issue; check with key accounts.",
                            "ask": "Which retailers and cities are selling our SKUs above MRP?"})
    # 5. Carriers billing temperature-controlled loads they cannot carry.
    if _has_table(con, "fact_freight_invoice") and (not region or _has_table(con, "freight_region_share")):
        frm, w, fp = _freight_from(region)
        r = _rows(con, f"""SELECT SUM(f.reefer_claim_by_non_reefer_carrier * {w}) n,
              SUM(CASE WHEN f.reefer_claim_by_non_reefer_carrier = 1 THEN f.billed_inr * {w} END) v,
              SUM(CASE WHEN f.status = 'DISPUTED' THEN f.billed_inr * {w} END) d, SUM(f.billed_inr * {w}) t
            FROM {frm} WHERE f.fiscal_quarter = ?""", (*fp, p["quarter"]))[0]
        if r["n"]:
            share = " (this region's allocated share)" if region else ""
            out.append({"severity": "medium", "area": "Money",
                        "headline": f"{r['n']:,.0f} invoices this quarter bill temperature-controlled freight "
                                    f"from non-reefer carriers (Rs {r['v'] / 1e5:,.1f} lakh){share}",
                        "detail": f"Disputed invoices: Rs {r['d'] / 1e7:,.2f} crore of Rs "
                                  f"{r['t'] / 1e7:,.2f} crore billed.",
                        "ask": "Which carriers bill temperature-controlled freight without reefer capability?"})
    # 6. Discontinued SKUs still being ordered last month.
    r = _rows(con, f"""SELECT COUNT(*) n, COUNT(DISTINCT outlet_id) o FROM fact_order_line
          WHERE after_discontinuation = 1 AND outlet_reportable = 1 AND month = ?{rc}""",
              (p["month"], *rp))[0]
    if r["n"]:
        out.append({"severity": "low", "area": "Master data",
                    "headline": f"{r['n']} order lines for discontinued SKUs in {p['month']} "
                                f"from {r['o']} outlets",
                    "detail": "Order capture is not blocking discontinued SKUs.",
                    "ask": "Which outlets ordered a discontinued SKU after its discontinuation date?"})
    rank = {"high": 0, "medium": 1, "low": 2}
    return sorted(out, key=lambda a: rank[a["severity"]])


def overview(con: sqlite3.Connection, region=None, period="quarter"):
    return {
        "alerts": alerts(con, region),
        "headline": headline(con, region),
        "worst": {d: worst(con, d, period, region) for d in ("outlet", "route", "warehouse", "region")},
        "trend": weekly_trend(con, region),
        "cold_chain": cold_chain(con, region),
        "money": money(con, region),
        "price": price_position(con, region),
        "regions": _rows(con, "SELECT region_code, region_name, regional_manager FROM dim_region"),
        "period": period,
    }
