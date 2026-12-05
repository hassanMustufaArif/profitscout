"""Remediation 2026-12-03 (Phase 2): local JWT verification, /stats RPC + single-flight. Offline."""
from __future__ import annotations

import threading
import time
import uuid

import jwt
import pytest

import test_security as ts          # sets env + patches supabase before importing main
from test_security import DB, H, client, main
import credits as credits_v2

SECRET = "test-jwt-secret-for-unit-tests-only-0123456789"


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    DB.reset()
    main._free_cache.clear()
    main.limiter.reset()
    main._manual_limits.storage.reset()
    monkeypatch.delenv("SUPABASE_JWT_SECRET", raising=False)
    yield


def token(sub=None, email="jwt@example.com", aud="authenticated", exp_in=3600, secret=SECRET, alg="HS256",
          verified=True, provider="email", **extra):
    now = int(time.time())
    claims = {"sub": sub or str(uuid.uuid4()), "email": email, "aud": aud, "role": "authenticated",
              "iat": now, "exp": now + exp_in, "app_metadata": {"provider": provider},
              "user_metadata": {"email_verified": True} if verified else {}}
    claims.update(extra)
    return jwt.encode(claims, secret, algorithm=alg)


class _Req:
    def __init__(self, tok):
        self.headers = {"Authorization": f"Bearer {tok}"}
        self.state = type("S", (), {})()


def test_local_verify_makes_no_gotrue_call(monkeypatch):
    monkeypatch.setenv("SUPABASE_JWT_SECRET", SECRET)
    uid = str(uuid.uuid4())
    u = credits_v2.user_from_request(_Req(token(sub=uid, email="JWT@Example.com")))
    assert (u.id, u.email, u.email_confirmed) == (uid, "jwt@example.com", True)
    assert DB.auth_calls == 0


@pytest.mark.parametrize("bad", [
    dict(exp_in=-3600),                       # expired
    dict(aud="anon"),                         # wrong audience
    dict(secret="another-secret-entirely-0123456789abcdef"),   # bad signature
    dict(email=""),                           # no email (anonymous user)
    dict(role="anon"),
])
def test_local_verify_failures_are_signed_out_without_gotrue(monkeypatch, bad):
    monkeypatch.setenv("SUPABASE_JWT_SECRET", SECRET)
    assert credits_v2.user_from_request(_Req(token(**bad))) is None
    assert DB.auth_calls == 0


def test_garbage_and_missing_token(monkeypatch):
    monkeypatch.setenv("SUPABASE_JWT_SECRET", SECRET)
    assert credits_v2.user_from_request(_Req("not.a.jwt")) is None
    r = _Req("x")
    r.headers = {}
    assert credits_v2.user_from_request(r) is None and DB.auth_calls == 0


def test_secret_unset_falls_back_to_gotrue():
    DB.add_user("opaque", "go@example.com")
    u = credits_v2.user_from_request(_Req("opaque"))
    assert u.email == "go@example.com" and DB.auth_calls == 1


def test_unknown_confirmation_asks_gotrue_once(monkeypatch):
    monkeypatch.setenv("SUPABASE_JWT_SECRET", SECRET)
    uid = str(uuid.uuid4())
    tok = token(sub=uid, verified=False)
    fu = DB.add_user(tok, "jwt@example.com", confirmed=False, uid=uid)
    u = credits_v2.user_from_request(_Req(tok))
    assert u.id == fu.id and u.email_confirmed is False and DB.auth_calls == 1
    # Google sign-in: provider proves the email, no GoTrue call
    DB.auth_calls = 0
    assert credits_v2.user_from_request(_Req(token(verified=False, provider="google"))).email_confirmed is True
    assert DB.auth_calls == 0


def test_non_hs256_token_goes_to_gotrue(monkeypatch):
    monkeypatch.setenv("SUPABASE_JWT_SECRET", SECRET)
    tok = jwt.encode({"sub": "x", "aud": "authenticated"}, SECRET * 2, algorithm="HS512")
    DB.add_user(tok, "rs@example.com")
    assert credits_v2.user_from_request(_Req(tok)).email == "rs@example.com" and DB.auth_calls == 1


def test_api_uses_local_jwt_end_to_end(monkeypatch):
    monkeypatch.setenv("SUPABASE_JWT_SECRET", SECRET)
    uid = str(uuid.uuid4())
    DB.tables["users"] = [{"user_email": "paid@example.com", "plan": "pro"}]
    tok = token(sub=uid, email="paid@example.com")
    me = client.get("/me", headers={"X-API-Key": "test-api-key", "Authorization": f"Bearer {tok}"}).json()
    assert me["signed_in"] is True and me["plan"] == "pro" and DB.auth_calls == 0
    bad = token(sub=uid, email="paid@example.com", exp_in=-10)
    me = client.get("/me", headers={"X-API-Key": "test-api-key", "Authorization": f"Bearer {bad}"}).json()
    assert me["signed_in"] is False


# ---------------------------------------------------------------- /stats RPC + single flight
def test_stats_uses_rpc_when_present(monkeypatch):
    DB.rpc_catalogue_stats = lambda: {"total": 7, "hot": 2, "rising": 2, "watch": 1, "low": 2,
                                      "stages": {"emerging": 3, "hot": 1}, "data_end_date": "2026-11-30",
                                      "categories": [{"name": "Beauty", "count": 4}], "window_days": [7]}
    try:
        st = client.get("/stats", headers=H()).json()["stats"]
    finally:
        del DB.rpc_catalogue_stats
    assert st["total_products"] == 7 and st["score_tiers"]["score_below_50"] == 2 and st["hot"] == 2
    assert st["stages"]["emerging"] == 3 and st["stages"]["saturated"] == 0 and st["stages"]["hot"] == 1
    assert st["window_days"] == 7 and st["top_categories"] == [{"name": "Beauty", "count": 4}]
    assert not any(t == "tiktok_products" for t, _ in DB.selected_columns)    # no table scan


def test_stats_rpc_and_python_scan_agree():
    rows = [{"id": str(uuid.UUID(int=i + 1)), "virality_score": s, "trend_phase": ph, "category": cat,
             "gmv_growth_pct": g, "data_end_date": "2026-11-30", "window_days": 7, "is_active": True}
            for i, (s, ph, cat, g) in enumerate([(95, "hot", "Beauty", 10), (81, "watch", "Beauty", None),
                                                 (70, "watch", "Home", 5), (55, "rising", None, 1), (10, "pass", "Home", -3)])]
    DB.tables["tiktok_products"] = rows
    scan = main._load_stats_scan()["stats"]
    assert scan["stages"] == {"emerging": 1, "rising": 1, "peaking": 1, "saturated": 1, "unknown": 1}
    assert (scan["hot"], scan["rising"], scan["watch"], scan["score_tiers"]["score_below_50"]) == (2, 1, 1, 1)


def test_stats_single_flight():
    calls = []

    def slow():
        calls.append(1)
        time.sleep(0.2)
        return {"ok": True}
    threads = [threading.Thread(target=main._cached_single_flight, args=("sf-test", slow, 60)) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(calls) == 1
