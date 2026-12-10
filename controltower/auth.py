"""Sign-in and region access.

Who can sign in:
  * National users (see all regions): Divya Raghavan (Head of Supply Chain Operations) and
    Rakesh Menon (National Sales Manager), from the brief.
  * One regional manager per region, read from dim_region. They only ever see their region
    (plus all-India totals on the headline tiles for comparison; never another region).

Regional managers sign in by choosing their name; no password. They can only ever see their own
region, so picking a name grants nothing beyond that region. National users (all regions) need a
password: their surname in lower case by default, which is a demo stand-in, not a credential scheme
(see DECISIONS.md). Override with CT_PASSWORDS='divya:...,rakesh:...'.

Sessions are a signed cookie (HMAC-SHA256 over user id + expiry). The signing key comes from
CT_SECRET, or a random per-process key, in which case a restart signs everyone out.
"""
import base64
import hashlib
import hmac
import os
import secrets
import time

SESSION_COOKIE = "ct_session"
SESSION_TTL_S = 12 * 3600
_SECRET = (os.environ.get("CT_SECRET") or secrets.token_hex(32)).encode()

NATIONAL_USERS = [
    {"id": "divya", "name": "Divya Raghavan", "role": "Head of Supply Chain Operations", "region": None},
    {"id": "rakesh", "name": "Rakesh Menon", "role": "National Sales Manager", "region": None},
]


def _surname(name: str) -> str:
    return name.strip().split()[-1].lower()


def users(con) -> list[dict]:
    """National users plus one regional manager per row of dim_region."""
    out = [dict(u) for u in NATIONAL_USERS]
    for code, rname, manager in con.execute(
            "SELECT region_code, region_name, regional_manager FROM dim_region ORDER BY region_id"):
        out.append({"id": code.lower(), "name": manager, "role": f"Regional Manager, {rname}",
                    "region": code})
    return out


def _password_for(user: dict) -> str:
    overrides = dict(p.split(":", 1) for p in os.environ.get("CT_PASSWORDS", "").split(",") if ":" in p)
    return overrides.get(user["id"], _surname(user["name"]))


def needs_password(user: dict) -> bool:
    return user["region"] is None


def check_login(con, user_id: str, password: str | None) -> dict | None:
    user = next((u for u in users(con) if u["id"] == (user_id or "").lower()), None)
    if user and not needs_password(user):
        return user
    # Compare digests so a wrong user id and a wrong password take the same path.
    expected = _password_for(user) if user else secrets.token_hex(8)
    ok = hmac.compare_digest(hashlib.sha256((password or "").encode()).digest(),
                             hashlib.sha256(expected.encode()).digest())
    return user if (user and ok) else None


def _sign(payload: str) -> str:
    return hmac.new(_SECRET, payload.encode(), hashlib.sha256).hexdigest()


def make_token(user_id: str, now: float | None = None) -> str:
    exp = int((time.time() if now is None else now) + SESSION_TTL_S)
    payload = f"{user_id}|{exp}"
    return base64.urlsafe_b64encode(f"{payload}|{_sign(payload)}".encode()).decode()


def read_token(token: str | None, now: float | None = None) -> str | None:
    """User id from a valid, unexpired token; otherwise None."""
    if not token:
        return None
    try:
        user_id, exp, sig = base64.urlsafe_b64decode(token.encode()).decode().split("|")
    except Exception:
        return None
    if not hmac.compare_digest(sig, _sign(f"{user_id}|{exp}")):
        return None
    if int(exp) < (time.time() if now is None else now):
        return None
    return user_id
