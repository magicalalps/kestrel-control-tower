"""Build the curated analytics layer from the read-only operational DB.

Design: the source DB is attached read-only and never modified. Every cleaning rule is a
named, visible transformation here, and every data problem we find is counted into the
`dq_issue` table so the dashboard can show it (instead of silently "fixing" it).

Run:  python -m controltower.build
"""
import sqlite3
import sys
import time
from datetime import datetime

from . import config as C
from .dq import run_dq_checks

# Free-text city names (KP-2288). Canonical spelling on the right.
CITY_ALIASES = {
    "Bangalore": "Bengaluru",
    "New Delhi": "Delhi",
}


def _fy_sql(col: str) -> str:
    """SQL expression for the Kestrel FY label, e.g. 2026-05-12 -> 'FY27'."""
    return (f"'FY' || substr(CAST(CAST(substr({col},1,4) AS INTEGER) + "
            f"(CAST(substr({col},6,2) AS INTEGER) >= {C.FY_START_MONTH}) AS TEXT), 3, 2)")


def _fq_sql(col: str) -> str:
    """SQL expression for the fiscal quarter label, e.g. 2026-05-12 -> 'FY27-Q1'."""
    m = f"CAST(substr({col},6,2) AS INTEGER)"
    return f"{_fy_sql(col)} || '-Q' || CAST(((({m} - {C.FY_START_MONTH} + 12) % 12) / 3 + 1) AS TEXT)"


def _week_sql(col: str) -> str:
    """Monday that starts the week containing col."""
    return f"date({col}, '-6 days', 'weekday 1')"


def connect_build(path=None) -> sqlite3.Connection:
    path = path or C.ANALYTICS_DB
    C.BUILD_DIR.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path.resolve().as_uri() if hasattr(path, "resolve") else path, uri=True)
    con.execute("PRAGMA journal_mode=WAL")
    return con


def build(source_db=None, target_db=None, verbose=True) -> None:
    src = source_db or C.SOURCE_DB
    if not src.exists():
        sys.exit(f"Source database not found at {src}. Set KESTREL_DB=/path/to/kestrel_ops.db")
    t0 = time.time()
    con = connect_build(target_db)
    # Read-only attach: the build physically cannot write to Kestrel's database.
    con.execute("ATTACH DATABASE ? AS src", (src.resolve().as_uri() + "?mode=ro",))

    def step(name, sql):
        s = time.time()
        con.executescript(sql)
        if verbose:
            print(f"  {name:<28} {time.time() - s:5.1f}s")

    city_case = "CASE o.city " + " ".join(
        f"WHEN '{k}' THEN '{v}'" for k, v in CITY_ALIASES.items()) + " ELSE o.city END"

    step("dimensions", f"""
    DROP TABLE IF EXISTS dim_region;
    CREATE TABLE dim_region AS
      SELECT region_id, region_code, region_name, regional_manager, hq_city FROM src.regions;

    DROP TABLE IF EXISTS dim_warehouse;
    CREATE TABLE dim_warehouse AS
      SELECT w.warehouse_id, w.warehouse_code, w.warehouse_name, w.city, r.region_code
      FROM src.warehouses w JOIN src.regions r USING(region_id);

    DROP TABLE IF EXISTS dim_route;
    CREATE TABLE dim_route AS
      SELECT rt.route_id, rt.route_code, rt.route_name, w.warehouse_code, rt.vehicle_type,
             rt.is_reefer, rt.planned_km, rt.cost_per_km
      FROM src.routes rt JOIN src.warehouses w USING(warehouse_id);

    DROP TABLE IF EXISTS dim_outlet;
    CREATE TABLE dim_outlet AS
      SELECT o.outlet_id, o.outlet_code, o.outlet_name, o.channel, o.outlet_format,
             {city_case} AS city, o.city AS city_raw, o.state,
             r.region_code, r.region_name, o.route_id, o.chiller_available,
             o.status, o.closed_date, o.is_deleted, o.onboarded_date,
             -- KP-2377: test / migration outlets live in production
             CASE WHEN o.outlet_code LIKE 'TST%' OR upper(o.outlet_name) LIKE '%TEST%'
                       OR upper(o.outlet_name) LIKE '%DO NOT USE%'
                       OR upper(o.outlet_name) LIKE '%DUMMY%' THEN 1 ELSE 0 END AS is_test
      FROM src.outlets o JOIN src.regions r USING(region_id);
    ALTER TABLE dim_outlet ADD COLUMN is_reportable INTEGER;
    -- The application filters soft-deleted rows; direct SQL does not. We do.
    UPDATE dim_outlet SET is_reportable = CASE WHEN is_test = 0 AND is_deleted = 0 THEN 1 ELSE 0 END;
    CREATE UNIQUE INDEX ix_dim_outlet ON dim_outlet(outlet_id);

    DROP TABLE IF EXISTS dim_product;
    CREATE TABLE dim_product AS
      SELECT product_id, sku_code, product_name, brand, category, subcategory,
             pack_size_value,
             pack_size_uom AS pack_size_uom_raw,
             -- 51 SKUs say KG for 100-1000 unit packs whose unit weight is grams. Treat as G.
             CASE WHEN pack_size_uom = 'KG' AND pack_size_value >= 100 THEN 'G'
                  ELSE pack_size_uom END AS pack_size_uom,
             case_pack, mrp_inr, list_price_inr, is_chilled, storage_temp_band,
             shelf_life_days, abc_class, status, discontinued_date
      FROM src.products;
    CREATE UNIQUE INDEX ix_dim_product ON dim_product(product_id);

    -- products holds today's price only; history gives price as at any date.
    DROP TABLE IF EXISTS dim_price_history;
    CREATE TABLE dim_price_history AS
      SELECT product_id, effective_from, effective_to, mrp_inr, list_price_inr, change_reason
      FROM src.product_price_history;
    """)

    step("fact_order_line", f"""
    DROP TABLE IF EXISTS fact_order_line;
    CREATE TABLE fact_order_line AS
    SELECT ol.order_line_id, ol.order_id, o.order_number, o.order_date,
           substr(o.order_date,1,7) AS month, {_week_sql('o.order_date')} AS week_start,
           {_fy_sql('o.order_date')} AS fy, {_fq_sql('o.order_date')} AS fiscal_quarter,
           o.outlet_id, r.region_code, w.warehouse_code, rt.route_code, o.channel,
           o.source_system, o.order_status, o.cancelled_reason_code,
           ol.product_id, p.sku_code, p.category, p.is_chilled,
           ol.qty_uom, ol.case_pack_at_order AS case_pack,
           -- KP-2340: unit of measure varies per line. Normalise both ways.
           CASE ol.qty_uom WHEN 'CASE' THEN ol.ordered_qty
                ELSE ol.ordered_qty * 1.0 / ol.case_pack_at_order END AS ordered_cases,
           CASE ol.qty_uom WHEN 'CASE' THEN ol.delivered_qty
                ELSE ol.delivered_qty * 1.0 / ol.case_pack_at_order END AS delivered_cases,
           CASE ol.qty_uom WHEN 'CASE' THEN ol.ordered_qty * ol.case_pack_at_order
                ELSE ol.ordered_qty END AS ordered_eaches,
           CASE ol.qty_uom WHEN 'CASE' THEN ol.delivered_qty * ol.case_pack_at_order
                ELSE ol.delivered_qty END AS delivered_eaches,
           ol.line_value_inr,
           ol.delivered_qty * ol.unit_price_inr * (1 - ol.line_discount_pct / 100.0) AS delivered_value_inr,
           ol.short_reason_code,
           CASE WHEN o.order_status IN ('DELIVERED','PARTIAL') THEN 1
                WHEN o.order_status = 'CANCELLED' AND o.cancelled_reason_code
                     NOT IN {C.CANCEL_REASONS_EXCLUDED_FROM_FILL} THEN 1
                ELSE 0 END AS in_fill_scope,
           d.is_reportable AS outlet_reportable,
           CASE WHEN p.discontinued_date IS NOT NULL AND o.order_date > p.discontinued_date
                THEN 1 ELSE 0 END AS after_discontinuation
    FROM src.order_lines ol
    JOIN src.orders o USING(order_id)
    JOIN dim_product p ON p.product_id = ol.product_id
    JOIN dim_outlet d ON d.outlet_id = o.outlet_id
    JOIN src.regions r ON r.region_id = o.region_id
    JOIN src.warehouses w ON w.warehouse_id = o.warehouse_id
    JOIN src.routes rt ON rt.route_id = o.route_id;
    CREATE INDEX ix_fol_order ON fact_order_line(order_id);
    CREATE INDEX ix_fol_date ON fact_order_line(order_date);
    CREATE INDEX ix_fol_prod ON fact_order_line(product_id);
    """)

    step("fact_order (+delivery)", f"""
    DROP TABLE IF EXISTS fact_order;
    CREATE TABLE fact_order AS
    WITH l AS (
      SELECT order_id, SUM(ordered_cases) oc, SUM(delivered_cases) dc,
             SUM(ordered_eaches) oe, SUM(delivered_eaches) de,
             SUM(line_value_inr) lv, SUM(delivered_value_inr) dv,
             MAX(is_chilled) has_chilled
      FROM fact_order_line GROUP BY order_id)
    SELECT o.order_id, o.order_number, o.order_date, substr(o.order_date,1,7) AS month,
           {_week_sql('o.order_date')} AS week_start,
           {_fy_sql('o.order_date')} AS fy, {_fq_sql('o.order_date')} AS fiscal_quarter,
           o.outlet_id, r.region_code, w.warehouse_code, rt.route_code, o.channel,
           o.source_system, o.order_status, o.cancelled_reason_code,
           o.order_value_gross_inr,
           -- KP-2301: PARTNER_API headers inflate net by exactly 8.5%. Recompute net.
           ROUND(o.order_value_gross_inr - o.discount_amount_inr + o.tax_amount_inr, 2) AS order_value_net_inr,
           o.order_value_net_inr AS order_value_net_inr_raw,
           l.oc AS ordered_cases, l.dc AS delivered_cases,
           l.oe AS ordered_eaches, l.de AS delivered_eaches,
           l.dv AS dispatch_value_inr, l.has_chilled,
           CASE WHEN o.order_status IN ('DELIVERED','PARTIAL') THEN 1
                WHEN o.order_status = 'CANCELLED' AND o.cancelled_reason_code
                     NOT IN {C.CANCEL_REASONS_EXCLUDED_FROM_FILL} THEN 1
                ELSE 0 END AS in_fill_scope,
           dout.is_reportable AS outlet_reportable,
           d.delivery_id, d.delivery_status, d.telematics_vendor,
           d.planned_arrival, d.actual_arrival AS actual_arrival_raw,
           d.delay_minutes,
           CASE WHEN d.delivery_id IS NULL THEN NULL
                WHEN d.delay_minutes <= {C.ON_TIME_GRACE_MINUTES} THEN 1 ELSE 0 END AS on_time,
           CASE WHEN d.delivery_id IS NULL THEN NULL
                WHEN l.dc >= {C.IN_FULL_THRESHOLD} * l.oc THEN 1 ELSE 0 END AS in_full,
           d.failure_reason_code, d.temperature_excursion_flag, d.max_temp_celsius,
           rt.is_reefer, d.returned_cases, d.distance_km, d.pod_captured
    FROM src.orders o
    JOIN l USING(order_id)
    JOIN dim_outlet dout ON dout.outlet_id = o.outlet_id
    JOIN src.regions r ON r.region_id = o.region_id
    JOIN src.warehouses w ON w.warehouse_id = o.warehouse_id
    JOIN dim_route rt ON rt.route_id = o.route_id
    LEFT JOIN src.deliveries d ON d.order_id = o.order_id;
    ALTER TABLE fact_order ADD COLUMN otif INTEGER;
    UPDATE fact_order SET otif = on_time * in_full WHERE delivery_id IS NOT NULL;
    CREATE UNIQUE INDEX ix_fo ON fact_order(order_id);
    CREATE INDEX ix_fo_date ON fact_order(order_date);
    """)

    step("fact_return", f"""
    DROP TABLE IF EXISTS fact_return;
    CREATE TABLE fact_return AS
    SELECT rc.return_id, rc.credit_note_number, rc.return_date,
           substr(rc.return_date,1,7) AS month, {_fq_sql('rc.return_date')} AS fiscal_quarter,
           rc.order_id, rc.order_line_id, rc.outlet_id, o.region_code, o.warehouse_code,
           o.route_code, o.channel, rc.product_id, p.sku_code, p.category, p.is_chilled,
           rc.qty_uom,
           -- KP-2402: one feed sends negative quantities. Magnitude is what was returned.
           ABS(rc.return_qty) AS return_qty,
           CASE WHEN rc.return_qty < 0 THEN 1 ELSE 0 END AS qty_sign_flipped,
           CASE rc.qty_uom WHEN 'CASE' THEN ABS(rc.return_qty)
                ELSE ABS(rc.return_qty) * 1.0 / ol.case_pack_at_order END AS return_cases,
           rc.return_reason_code, rc.credit_note_value_inr, rc.status, rc.disposition,
           o.outlet_reportable
    FROM src.returns_credit_notes rc
    JOIN src.order_lines ol ON ol.order_line_id = rc.order_line_id
    JOIN fact_order o ON o.order_id = rc.order_id
    JOIN dim_product p ON p.product_id = rc.product_id;
    """)

    step("fact_inventory", f"""
    DROP TABLE IF EXISTS fact_inventory;
    CREATE TABLE fact_inventory AS
    SELECT i.snapshot_date, w.warehouse_code, i.product_id, p.sku_code, p.category, p.is_chilled,
           i.batch_id, i.on_hand_cases, i.on_hand_eaches, i.available_cases,
           i.damaged_cases, i.blocked_cases, i.expiry_date,
           -- ageing_bucket in the source does not agree with expiry_date; recompute.
           CAST(julianday(i.expiry_date) - julianday(i.snapshot_date) AS INTEGER) AS days_to_expiry,
           CASE WHEN julianday(i.expiry_date) - julianday(i.snapshot_date) <= {C.NEAR_EXPIRY_DAYS}
                THEN 1 ELSE 0 END AS near_expiry,
           i.on_hand_eaches * p.list_price_inr AS stock_value_inr,
           i.storage_temp_celsius
    FROM src.inventory_snapshots i
    JOIN src.warehouses w USING(warehouse_id)
    JOIN dim_product p USING(product_id);
    CREATE INDEX ix_fi_date ON fact_inventory(snapshot_date);
    """)

    con.execute("DROP TABLE IF EXISTS meta")
    con.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    con.executemany("INSERT INTO meta VALUES (?,?)", [
        ("built_at", datetime.now().isoformat(timespec="seconds")),
        ("source_db", str(src)),
        ("as_of_date", C.AS_OF_DATE),
        ("on_time_grace_minutes", str(C.ON_TIME_GRACE_MINUTES)),
        ("in_full_threshold", str(C.IN_FULL_THRESHOLD)),
    ])
    con.commit()

    n = run_dq_checks(con)
    if verbose:
        print(f"  {'data quality checks':<28} {n} issues logged")
    con.commit()
    con.execute("DETACH DATABASE src")
    con.close()
    if verbose:
        print(f"Built {target_db or C.ANALYTICS_DB} in {time.time() - t0:.1f}s")


if __name__ == "__main__":
    build()
