"""Match BazaarPulse listings to Kestrel SKUs.

Titles carry no SKU key. They are Kestrel catalogue names with retailer noise:
case changes, "Combo"/"Pack of 1" prefixes, "(New)"/"| Best Before 6M"/"- Family Pack"
suffixes, and abbreviations (Sel., Inst., Frzn, AmritValley).

Rule: normalise title -> (name, pack size number). Candidates are SKUs with the same
normalised name and pack number (unit ignored: the catalogue itself has wrong units, e.g.
"Rice 400ml"). If more than one SKU survives (the catalogue has duplicate names), the
listing's printed MRP picks the SKU whose current or historical MRP equals it.

Confidence:
  exact       one candidate and its MRP (current or historical) equals the site MRP
  mrp_split   several candidates, exactly one MRP equals the site MRP
  name_only   one candidate but MRP differs (kept, flagged; shelf MRP may be stale)
  ambiguous   several candidates, MRP does not separate them (not used in gap metrics)
  unmatched   no candidate
"""
import re
import sqlite3
from collections import defaultdict

NOISE_PREFIX = re.compile(r"^(combo|pack of \d+)\s+", re.I)
NOISE_SUFFIX = re.compile(r"\s*(\(new\)|\|\s*best before \w+|-\s*family pack)\s*$", re.I)
ABBREV = [(r"\bsel\.", "select"), (r"\binst\.", "instant"), (r"\bfrzn\b", "frozen"),
          (r"\bamritvalley\b", "amrit valley")]
SIZE_RE = re.compile(r"\s(\d+(?:\.\d+)?)\s*(g|kg|ml|l)\b", re.I)


def normalise(title: str):
    t = title.strip()
    for _ in range(3):  # noise can stack: "Combo X 400ML (New) | Best Before 6M"
        t = NOISE_PREFIX.sub("", t)
        t = NOISE_SUFFIX.sub("", t)
    t = t.lower()
    for pat, rep in ABBREV:
        t = re.sub(pat, rep, t)
    m = SIZE_RE.search(" " + t)
    size = float(m.group(1)) if m else None
    name = SIZE_RE.sub(" ", " " + t).strip() if m else t
    name = re.sub(r"\s+", " ", name)
    return name, size


def match_listings(con: sqlite3.Connection) -> dict:
    products = con.execute("SELECT product_id, product_name, mrp_inr FROM dim_product").fetchall()
    hist = defaultdict(set)
    for pid, mrp in con.execute("SELECT product_id, mrp_inr FROM dim_price_history"):
        hist[pid].add(round(mrp))
    index = defaultdict(list)
    for pid, pname, mrp in products:
        index[normalise(pname)].append(pid)
        hist[pid].add(round(mrp))

    rows, stats = [], defaultdict(int)
    for lid, title, site_mrp in con.execute(
            "SELECT listing_id, title, mrp_inr FROM raw_competitor_listing"):
        key = normalise(title or "")
        cands = index.get(key, [])
        mrp_hits = [p for p in cands if site_mrp is not None and round(site_mrp) in hist[p]]
        if not cands:
            pid, conf = None, "unmatched"
        elif len(cands) == 1:
            pid, conf = cands[0], ("exact" if mrp_hits else "name_only")
        elif len(mrp_hits) == 1:
            pid, conf = mrp_hits[0], "mrp_split"
        else:
            pid, conf = None, "ambiguous"
        stats[conf] += 1
        rows.append((lid, key[0], key[1], pid, conf))

    con.execute("DROP TABLE IF EXISTS listing_match")
    con.execute("CREATE TABLE listing_match (listing_id INTEGER PRIMARY KEY, norm_name TEXT, "
                "pack_size REAL, product_id INTEGER, match_confidence TEXT)")
    con.executemany("INSERT INTO listing_match VALUES (?,?,?,?,?)", rows)

    # Curated table the dashboard and ask-anything use.
    con.executescript("""
    DROP TABLE IF EXISTS fact_competitor_price;
    CREATE TABLE fact_competitor_price AS
    SELECT l.listing_id, l.city, l.retailer, l.title, l.category AS site_category,
           l.price_inr AS shelf_price_inr, l.mrp_inr AS site_mrp_inr, l.in_stock, l.last_seen,
           m.product_id, p.sku_code, p.product_name, p.brand, p.category,
           p.mrp_inr AS kestrel_mrp_inr, p.list_price_inr AS kestrel_list_price_inr,
           m.match_confidence,
           CASE WHEN p.mrp_inr > 0 THEN ROUND(100.0 * (l.price_inr - p.mrp_inr) / p.mrp_inr, 2) END
             AS gap_vs_mrp_pct
    FROM raw_competitor_listing l
    JOIN listing_match m USING(listing_id)
    LEFT JOIN dim_product p ON p.product_id = m.product_id;
    """)
    con.commit()
    return dict(stats)
