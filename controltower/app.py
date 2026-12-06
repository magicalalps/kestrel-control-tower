"""Control tower web app. Serves the dashboard and a small JSON API.

Run:  python -m controltower.app   (http://localhost:8000)
"""
import os
import sqlite3
from functools import lru_cache
from pathlib import Path

from fastapi import Cookie, Depends, FastAPI, HTTPException, Query, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import ask as askmod
from . import auth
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


def _check(region, period="quarter", user=None):
    region = (region or "").upper() or None
    if region and region not in VALID_REGIONS:
        raise HTTPException(400, f"region must be one of {sorted(VALID_REGIONS)}")
    if period not in VALID_PERIODS:
        raise HTTPException(400, f"period must be one of {sorted(VALID_PERIODS)}")
    if user and user["region"]:
        # A regional manager always gets their own region, whatever the request asked for.
        if region and region != user["region"]:
            raise HTTPException(403, f"{user['name']} can only view region {user['region']}")
        region = user["region"]
    return region, period


def _users():
    con = _con()
    try:
        return auth.users(con)
    finally:
        con.close()


def current_user(ct_session: str | None = Cookie(None)) -> dict:
    user_id = auth.read_token(ct_session)
    user = next((u for u in _users() if u["id"] == user_id), None) if user_id else None
    if not user:
        raise HTTPException(401, "Sign in required")
    return user


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/api/health")
def health():
    return {"ok": True, "db_built": C.ANALYTICS_DB.exists()}


@app.get("/api/users")
def users():
    """Names for the sign-in list. No passwords, no regions beyond the role label."""
    return [{"id": u["id"], "name": u["name"], "role": u["role"], "needs_password": auth.needs_password(u)}
            for u in _users()]


class LoginBody(BaseModel):
    user: str = Field(..., max_length=40)
    password: str | None = Field(None, max_length=200)


@app.post("/api/login")
def login(body: LoginBody, response: Response):
    con = _con()
    try:
        user = auth.check_login(con, body.user, body.password)
    finally:
        con.close()
    if not user:
        raise HTTPException(401, "Wrong name or password")
    response.set_cookie(auth.SESSION_COOKIE, auth.make_token(user["id"]), max_age=auth.SESSION_TTL_S,
                        httponly=True, samesite="lax")
    return user


@app.post("/api/logout")
def logout(response: Response):
    response.delete_cookie(auth.SESSION_COOKIE)
    return {"ok": True}


@app.get("/api/me")
def me(user: dict = Depends(current_user)):
    return user


@app.get("/api/meta")
def meta(user: dict = Depends(current_user)):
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
        if user["region"]:
            regions = [r for r in regions if r["code"] == user["region"]]
    finally:
        con.close()
    return {
        "periods": metrics.periods(), "build": info, "regions": regions, "user": user,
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
def overview(region: str = Query(None), period: str = Query("quarter"), user: dict = Depends(current_user)):
    region, period = _check(region, period, user)
    return JSONResponse(_overview_cached(region, period, _db_version()))


@app.get("/api/dq")
def dq(user: dict = Depends(current_user)):
    con = _con()
    try:
        return metrics.dq(con)
    finally:
        con.close()


@app.get("/api/ask/suggestions")
def suggestions(user: dict = Depends(current_user)):
    return [v["question"] for v in askmod.vetted_questions()]


class AskBody(BaseModel):
    question: str = Field(..., max_length=1000)
    region: str | None = None


@app.post("/api/ask")
def ask(body: AskBody, user: dict = Depends(current_user)):
    region, _ = _check(body.region, user=user)
    if not C.ANALYTICS_DB.exists():
        raise HTTPException(503, "Analytics database not built. Run: python -m controltower.pipeline")
    # Regional managers get a connection that can only see their region's rows (TEMP VIEWs plus
    # an authorizer), so the model cannot read other regions even if it ignores the prompt.
    con = askmod.readonly_connection(region=user["region"]) if user["region"] else _con()
    try:
        return askmod.ask(con, body.question, region, locked=bool(user["region"]))
    finally:
        con.close()


def main():
    import uvicorn
    port = int(os.environ.get("CT_PORT", "8000"))
    print(f"Control tower on http://localhost:{port}")
    uvicorn.run(app, host=os.environ.get("CT_HOST", "127.0.0.1"), port=port, log_level="warning")


if __name__ == "__main__":
    main()
