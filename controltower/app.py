"""Control tower web app. Serves the dashboard and a small JSON API.

Run:  python -m controltower.app   (http://localhost:8000)
"""
import os
import sqlite3
from functools import lru_cache
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import ask as askmod
from . import config as C
from . import metrics

STATIC = Path(__file__).parent / "static"
app = FastAPI(title="Kestrel Control Tower", version="1.0")
app.mount("/static", StaticFiles(directory=STATIC), name="static")
VALID_REGIONS = {"WST", "STH", "NTH", "EST", "CEN"}
VALID_PERIODS = {"quarter", "month", "week"}


def _con() -> sqlite3.Connection:
    if not C.ANALYTICS_DB.exists():
        raise HTTPException(503, "Analytics database not built. Run: python -m controltower.pipeline")
    return askmod.readonly_connection()


def _db_version() -> float:
    return C.ANALYTICS_DB.stat().st_mtime if C.ANALYTICS_DB.exists() else 0.0


@lru_cache(maxsize=64)
def _overview_cached(region, period, version):
    con = _con()
    try:
        return metrics.overview(con, region, period)
    finally:
        con.close()


def _check(region, period="quarter"):
    region = (region or "").upper() or None
    if region and region not in VALID_REGIONS:
        raise HTTPException(400, f"region must be one of {sorted(VALID_REGIONS)}")
    if period not in VALID_PERIODS:
        raise HTTPException(400, f"period must be one of {sorted(VALID_PERIODS)}")
    return region, period


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/api/health")
def health():
    return {"ok": True, "db_built": C.ANALYTICS_DB.exists()}


@app.get("/api/meta")
def meta():
    con = _con()
    try:
        info = dict(con.execute("SELECT key, value FROM meta").fetchall())
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        scrape = con.execute("SELECT run_at, listings FROM scrape_run ORDER BY run_at DESC LIMIT 1").fetchone() \
            if "scrape_run" in tables else None
        freight = con.execute("SELECT COUNT(*), MAX(service_date) FROM fact_freight_invoice").fetchone() \
            if "fact_freight_invoice" in tables else None
        regions = [dict(zip(("code", "name", "manager"), r)) for r in
                   con.execute("SELECT region_code, region_name, regional_manager FROM dim_region")]
    finally:
        con.close()
    return {
        "periods": metrics.periods(), "build": info, "regions": regions,
        "llm_available": askmod.llm_available(), "llm_model": C.LLM_MODEL,
        "sources": {
            "operational_db": {"ok": True, "built_at": info.get("built_at")},
            "bazaarpulse": {"ok": bool(scrape), "run_at": scrape[0] if scrape else None,
                            "listings": scrape[1] if scrape else 0},
            "partner_api": {"ok": bool(freight and freight[0]), "invoices": freight[0] if freight else 0,
                            "through": freight[1] if freight else None},
        },
    }


@app.get("/api/overview")
def overview(region: str = Query(None), period: str = Query("quarter")):
    region, period = _check(region, period)
    return JSONResponse(_overview_cached(region, period, _db_version()))


@app.get("/api/dq")
def dq():
    con = _con()
    try:
        return metrics.dq(con)
    finally:
        con.close()


@app.get("/api/ask/suggestions")
def suggestions():
    return [v["question"] for v in askmod.vetted_questions()]


class AskBody(BaseModel):
    question: str = Field(..., max_length=1000)
    region: str | None = None


@app.post("/api/ask")
def ask(body: AskBody):
    region, _ = _check(body.region)
    con = _con()
    try:
        return askmod.ask(con, body.question, region)
    finally:
        con.close()


def main():
    import uvicorn
    port = int(os.environ.get("CT_PORT", "8000"))
    print(f"Control tower on http://localhost:{port}")
    uvicorn.run(app, host=os.environ.get("CT_HOST", "127.0.0.1"), port=port, log_level="warning")


if __name__ == "__main__":
    main()
