"""Data quality register.

Each check is (id, area, severity, description, SQL returning a count, treatment). The count
is recomputed on every build, so if Kestrel fixes something upstream the dashboard shows it.
"Treatment" says what the control tower does about it; we notice and handle, we do not
rewrite Kestrel's data.
"""
import sqlite3

from . import config as C

CHECKS = [
    ("DQ01", "Outlets", "high",
     "Test / migration outlets present in production (KP-2377)",
     "SELECT COUNT(*) FROM dim_outlet WHERE is_test = 1",
     "Excluded from every metric (is_reportable = 0)."),
    ("DQ02", "Outlets", "medium",
     "Orders from test outlets",
     "SELECT COUNT(*) FROM fact_order o JOIN dim_outlet d USING(outlet_id) WHERE d.is_test = 1",
     "Excluded."),
    ("DQ03", "Outlets", "medium",
     "Orders from soft-deleted outlets (is_deleted = 1); direct SQL does not filter these",
     "SELECT COUNT(*) FROM fact_order o JOIN dim_outlet d USING(outlet_id) WHERE d.is_deleted = 1",
     "Excluded, matching application behaviour."),
    ("DQ04", "Outlets", "high",
     "Orders dated after the outlet's closed_date",
     "SELECT COUNT(*) FROM src.orders o JOIN src.outlets t USING(outlet_id) "
     "WHERE t.status = 'CLOSED' AND o.order_date > t.closed_date",
     "Kept in metrics (goods moved), surfaced here. Either closure dates or outlet ids are wrong."),
    ("DQ05", "Outlets", "low",
     "City names with more than one spelling (KP-2288): Bangalore/Bengaluru, New Delhi/Delhi",
     "SELECT COUNT(*) FROM dim_outlet WHERE city <> city_raw",
     "Mapped to one canonical spelling (build.CITY_ALIASES)."),
    ("DQ06", "Outlets", "low",
     "Outlet pairs sharing GST number and coordinates with a different code (KP-2211)",
     "SELECT COUNT(*) FROM src.outlets a JOIN src.outlets b ON a.gst_number = b.gst_number "
     "AND a.latitude = b.latitude AND a.outlet_id < b.outlet_id",
     "Only one real pair found (OUT00018/OUT90118, both deleted). Test outlets clone OUT00001."),
    ("DQ07", "Orders", "high",
     "PARTNER_API order net value = (gross - discount + tax) x 1.085 (KP-2301)",
     "SELECT COUNT(*) FROM src.orders WHERE ABS(order_value_net_inr - "
     "(order_value_gross_inr - discount_amount_inr + tax_amount_inr)) > 1",
     "Net value recomputed from components. Gross ties to lines for all sources."),
    ("DQ08", "Orders", "medium",
     "created_at format differs by source (dd/mm/yyyy, ISO, ISO+Z UTC)",
     "SELECT COUNT(*) FROM src.orders WHERE created_at NOT LIKE '____-__-__ __:__:__'",
     "Not used; order_date is consistent and is what we report on."),
    ("DQ09", "Order lines", "medium",
     "Lines booked in EACH rather than CASE (KP-2340)",
     "SELECT COUNT(*) FROM src.order_lines WHERE qty_uom = 'EACH'",
     "Normalised to both cases and eaches using case_pack_at_order."),
    ("DQ10", "Order lines", "high",
     "Every order line is delivered short; 'DELIVERED' and 'PARTIAL' orders have the same fill",
     "SELECT COUNT(*) FROM src.order_lines WHERE delivered_qty < ordered_qty",
     f"Strict in-full is 0% everywhere, so in-full uses a {int(C.IN_FULL_THRESHOLD*100)}% case threshold. "
     "order_status is not trusted as a service signal."),
    ("DQ11", "Order lines", "medium",
     "OPEN orders with delivered quantities but no delivery note",
     "SELECT COUNT(DISTINCT ol.order_id) FROM src.order_lines ol JOIN src.orders o USING(order_id) "
     "WHERE o.order_status = 'OPEN' AND ol.delivered_qty > 0",
     "OPEN orders excluded from fill rate and OTIF."),
    ("DQ12", "Order lines", "medium",
     "Order lines for a SKU dated after its discontinuation date",
     "SELECT COUNT(*) FROM fact_order_line WHERE after_discontinuation = 1",
     "Kept in metrics; listed in the 'discontinued SKU' exception view."),
    ("DQ13", "Deliveries", "high",
     "actual_arrival disagrees with planned_arrival + delay_minutes; some arrivals precede dispatch",
     "SELECT COUNT(*) FROM src.deliveries WHERE telematics_vendor = 'TELEMATICS_A' "
     "AND actual_arrival < dispatch_datetime",
     "delay_minutes is used for on-time (it agrees exactly with failure_reason_code > 120 min); "
     "timestamps are not. Count shown is TELEMATICS_A arrivals before dispatch only."),
    ("DQ14", "Deliveries", "low",
     "actual_arrival format depends on telematics vendor (ISO vs 03-Jan-2025 12:43 PM)",
     "SELECT COUNT(*) FROM src.deliveries WHERE telematics_vendor = 'TELEMATICS_B'",
     "Not parsed for metrics (see DQ13)."),
    ("DQ15", "Cold chain", "high",
     "temperature_excursion_flag does not agree with max_temp_celsius (flagged and unflagged "
     "deliveries have the same mean peak temperature)",
     f"SELECT COUNT(*) FROM fact_order WHERE has_chilled = 1 AND max_temp_celsius > {C.CHILLED_MAX_TEMP_C} "
     "AND temperature_excursion_flag = 0",
     "Both are reported: 'flagged excursions' and 'sensor > 8C'. Count = chilled loads over 8C "
     "with no flag."),
    ("DQ16", "Cold chain", "high",
     "Orders containing chilled SKUs dispatched on non-reefer routes",
     "SELECT COUNT(*) FROM fact_order WHERE has_chilled = 1 AND is_reefer = 0 AND delivery_id IS NOT NULL",
     "Reported as a cold-chain risk on the dashboard."),
    ("DQ17", "Inventory", "medium",
     "ageing_bucket does not agree with expiry_date - snapshot_date",
     "SELECT COUNT(*) FROM src.inventory_snapshots WHERE NOT ("
     "(ageing_bucket = '0-30' AND julianday(expiry_date)-julianday(snapshot_date) <= 30) OR "
     "(ageing_bucket = '31-60' AND julianday(expiry_date)-julianday(snapshot_date) BETWEEN 31 AND 60) OR "
     "(ageing_bucket = '61-90' AND julianday(expiry_date)-julianday(snapshot_date) BETWEEN 61 AND 90) OR "
     "(ageing_bucket = '90+' AND julianday(expiry_date)-julianday(snapshot_date) > 90))",
     "Near-expiry is recomputed from expiry_date."),
    ("DQ18", "Returns", "medium",
     "Credit note lines with negative quantity (KP-2402)",
     "SELECT COUNT(*) FROM src.returns_credit_notes WHERE return_qty < 0",
     "Absolute value used; flagged in fact_return.qty_sign_flipped."),
    ("DQ19", "Returns", "medium",
     "Returned quantity exceeds delivered quantity on the originating line",
     "SELECT COUNT(*) FROM src.returns_credit_notes r JOIN src.order_lines ol USING(order_line_id) "
     "WHERE ABS(r.return_qty) > ol.delivered_qty",
     "Kept; flagged for finance."),
    ("DQ20", "Returns", "high",
     "Credit note value is far below the value of the goods returned (qty x order-line price after "
     "discount): ~8% overall, median 13% on CASE lines and 1% on EACH lines, the same whatever the "
     "disposition or status. Count = lines credited at under half the goods value.",
     "SELECT COUNT(*) FROM src.returns_credit_notes r JOIN src.order_lines ol USING(order_line_id) "
     "WHERE r.credit_note_value_inr < 0.5 * ABS(r.return_qty) * ol.unit_price_inr "
     "* (1 - ol.line_discount_pct / 100.0)",
     "credit_note_value_inr reported as issued (it is what was credited), so returns % of dispatch "
     "(~0.04%) understates returns by goods value (~0.55%, matching ~0.58% of cases returned). "
     "Either customers are under-credited or the field is not the credited amount; verify with finance."),
    ("DQ21", "Returns", "low",
     "approval_date never populated (known defect)",
     "SELECT COUNT(*) FROM src.returns_credit_notes WHERE approval_date IS NULL OR approval_date = ''",
     "Not used."),
    ("DQ22", "Products", "medium",
     "Pack size UOM says KG for 100-1000 unit packs (unit weight says grams)",
     "SELECT COUNT(*) FROM src.products WHERE pack_size_uom = 'KG' AND pack_size_value >= 100",
     "Treated as G."),
    ("DQ23", "Products", "low",
     "Different SKUs with an identical product name",
     "SELECT COALESCE(SUM(c),0) FROM (SELECT COUNT(*) c FROM src.products GROUP BY product_name HAVING c > 1)",
     "Competitor price matching disambiguates by MRP; otherwise flagged ambiguous."),
    ("DQ24", "Geography", "low",
     "Orders served from a warehouse outside the outlet's sales region",
     "SELECT COUNT(*) FROM src.orders o JOIN src.warehouses w USING(warehouse_id) "
     "WHERE o.region_id <> w.region_id",
     "'Region' always means the outlet's sales region; warehouse is a separate dimension."),
]


def run_dq_checks(con: sqlite3.Connection) -> int:
    con.execute("DROP TABLE IF EXISTS dq_issue")
    con.execute("""CREATE TABLE dq_issue (check_id TEXT PRIMARY KEY, area TEXT, severity TEXT,
                   description TEXT, affected_rows INTEGER, treatment TEXT)""")
    n = 0
    for cid, area, sev, desc, sql, treat in CHECKS:
        try:
            cnt = con.execute(sql).fetchone()[0]
        except sqlite3.Error as e:  # a broken check must not break the build
            cnt, treat = None, f"CHECK FAILED: {e}"
        con.execute("INSERT INTO dq_issue VALUES (?,?,?,?,?,?)", (cid, area, sev, desc, cnt, treat))
        n += 1 if cnt else 0
    return n
