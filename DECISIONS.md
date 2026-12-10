# Decisions

## What I built

One web page with a data pipeline behind it.

- **Pipeline:** builds clean, curated tables from `kestrel_ops.db` (opened read-only), scrapes BazaarPulse, and pulls every carrier invoice from the partner API.
- **Dashboard:** Q1 against the same quarter last year, a "needs attention" list with numbers, the worst outlets, routes and DCs (fill in cases and eaches side by side), cold chain, freight per case and carrier leakage, shelf price against MRP, and a data-quality register.
- **Ask box:** Claude answers plain-English questions using one read-only SQL tool and the same metric definitions as the dashboard. Every answer shows the SQL it ran.
- **Sign-in:** each regional manager sees only their own region's data, with the all-India figure beside each headline tile for comparison (never another region's). The server and the ask box's SQL both enforce this.

## What I chose not to build

| Not built | Why |
|---|---|
| Real logins | Managers pick their name with no password, since they only see their own region. National users' surname passwords stand in for SSO. |
| Scheduler | `run.sh` refreshes the data each time it starts. |
| Product detail pages (1,137) | "Today's gap" only needs the current price, and the detail pages would add ~20 min at the site's crawl delay. |
| Weather and holiday data | Neither explains anything I found. |
| `/internal/` pages | robots.txt disallows them, and they hold a confidential margin sheet. Never fetched. |
| Charting library or frontend build | Fewer things to install or break. |

## Where the brief was unclear, what I decided

| Question | Decision |
|---|---|
| **Cases or eaches?** | **Both, side by side, everywhere.** Divya commits on cases; modern trade penalises on eaches. Picking one would restart their argument. Q1: 84.4% cases vs 84.2% eaches (22% of lines are booked in eaches). |
| **Which Q1?** | Fiscal Q1 = Apr–Jun. Data ends 30 Jun 2026, so the front page shows Q1 FY27 (complete) against Q1 FY26. |
| **What is "today"?** | 30 Jun 2026, the last day of data, not the wall clock. |
| **Which orders count for fill rate?** | Delivered, partial, and cancelled for no stock. Cancellations for credit, closed outlet or duplicate are not service failures; OPEN orders are not finished. Both are left out. |
| **OTIF** | All 511k order lines are delivered short, so strict OTIF is 0%. I use in-full ≥ 95% of cases and on time ≤ 60 min late. OTIF is still ~1%, network-wide. **I report it as is rather than tuning it to look normal.** |
| **On time from which field?** | `delay_minutes`. It matches `failure_reason_code` exactly at > 120 min. The arrival timestamps put 3,700 arrivals before dispatch. |
| **Temperature excursions** | The flag and the sensor disagree (3.0 vs 21.3 per 100 chilled deliveries), so I show both. |
| **Freight per case** | (base + fuel surcharge + detention) ÷ delivered cases, by warehouse and quarter. Invoices have no region and their route codes don't match the route master, so nothing is split by route. Region views split each warehouse's bill by the cases it delivered to each region, and say so. Driver fuel entries are never used as cost. |

**Data clean-up.** Excluded test and soft-deleted outlets. Recomputed PARTNER_API net value (it is inflated ×1.085). Made negative credit-note quantities positive. Recomputed near-expiry, because `ageing_bucket` is wrong.
**Shown, not fixed:** 2,493 orders after the outlet closed, credit notes worth only ~8% of the goods returned (so returns look like 0.04% of dispatch when goods returned are ~0.55%), discontinued SKUs still being ordered. All 24 issues are in the register with counts.

## Findings worth a conversation

- **West case fill fell from 85.1% to 81.9%** in the week of 22 Jun, mostly at WH01, WH02 and WH04.
- **77% of chilled orders** travel on non-reefer routes.
- **193 listings** are priced above MRP.
- **795 Q1 invoices (₹4.1 cr)** bill temperature-controlled freight from carriers with no reefers.

## With two more weeks

1. **Test the ask box:** the nine vetted questions plus Divya's real questions, scored on the numbers in each answer.
2. **Agree definitions** of OTIF, in-full and on-time with Divya and Rakesh, and write them down as a signed-off spec.
3. **Incremental loads:** freight by date, orders by a date watermark.
4. **SSO** instead of the demo sign-in.
5. **Price history** from the detail pages, for trends and promotion checks.

## What breaks first in production

- **The ask box, not the database.** It needs an API key and network access, and each question costs money. The real risk is a confident answer to a misread question. Showing the SQL helps, but it is not a fix.
- **100× more data:** `build.py` rebuilds everything every run, and SQLite allows one writer at a time. Fix: move to Postgres or DuckDB with incremental models (dbt), and pre-aggregate daily tables for the dashboard.
- **The scraper** depends on four hand-written markup patterns. It records unpriced cards rather than guessing, but a site template change shows up as missing data, not as an error.
