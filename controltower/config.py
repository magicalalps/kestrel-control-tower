"""Central configuration. Every threshold that encodes a business judgement lives here,
so it can be argued about in one place (see DECISIONS.md)."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Source operational DB is supplied by Kestrel; never committed, never written to.
SOURCE_DB = Path(os.environ.get("KESTREL_DB", ROOT / "data" / "kestrel_ops.db"))
# Everything we derive goes here. Safe to delete; `python -m controltower.pipeline` rebuilds it.
BUILD_DIR = Path(os.environ.get("CT_BUILD_DIR", ROOT / "build"))
ANALYTICS_DB = BUILD_DIR / "control_tower.db"

# The data ends on 30 Jun 2026. "Today" for every relative phrase (last week, last month,
# last complete quarter) is the last day of data, not the wall clock.
AS_OF_DATE = os.environ.get("CT_AS_OF", "2026-06-30")

# Kestrel's financial year runs April to March. FY27 = Apr 2026 - Mar 2027, Q1 = Apr-Jun.
FY_START_MONTH = 4

# Service definitions
ON_TIME_GRACE_MINUTES = 60      # arrival up to 60 min after the planned slot counts as on time
IN_FULL_THRESHOLD = 0.95        # order counts as "in full" at >= 95% of ordered cases delivered
                                # (strict 100% is 0% for every order: every line in the data is short)
NEAR_EXPIRY_DAYS = 30           # batch within 30 days of expiry on the snapshot date
CHILLED_MAX_TEMP_C = 8.0        # upper bound of the 2-8 C chilled band

# Cancellation reasons that are *not* a service failure: they leave the fill-rate denominator.
# CR03_NO_STOCK stays in: the customer asked, we could not supply.
CANCEL_REASONS_EXCLUDED_FROM_FILL = ("CR01_CREDIT", "CR02_OUTLET_CLOSED", "CR04_DUPLICATE")

# PARTNER_API order headers carry net = (gross - discount + tax) * 1.085 (KP-2301).
PARTNER_API_NET_INFLATION = 1.085

# External surfaces
BAZAARPULSE_BASE = os.environ.get("BAZAARPULSE_URL", "http://localhost:8080")
PARTNER_API_BASE = os.environ.get("PARTNER_API_URL", "http://localhost:8088")
PARTNER_API_KEY = os.environ.get("PARTNER_API_KEY", "kp_live_7f3a9c21")

# Ask-anything
LLM_MODEL = os.environ.get("CT_LLM_MODEL", "claude-opus-5-5")
ASK_MAX_TOOL_CALLS = 8
ASK_MAX_ROWS = 200
ASK_QUERY_TIMEOUT_S = 10
