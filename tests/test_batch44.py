"""Tests for the batch 44 fixes. Database and AI are faked; nothing here needs a network."""
import json

import pytest

import app as vyra

H = {"X-Requested-With": "t"}
USER = {"id": 42, "username": "dev", "is_verified": True, "is_admin": False, "plan": "free", "plan_expired": False, "trial_active": False,
        "checked_in_today": False}
ADMIN = {**USER, "id": 1, "username": "boss", "is_admin": True}


@pytest.fixture
def client(monkeypatch):
    vyra.app.config["TESTING"] = True
    monkeypatch.setattr(vyra, "init_db", lambda: None)
    monkeypatch.setattr(vyra, "rate_limit", lambda *a, **k: True)
    return vyra.app.test_client()


def sign_in(monkeypatch, user):
    monkeypatch.setattr(vyra, "current_user", lambda: user)


# ---------------------------------------------------------------- rate limiter clean-up
def test_limiter_cleanup_only_touches_its_own_window(monkeypatch):
    seen = {"one": [], "run": []}
    monkeypatch.setattr(vyra, "q_one", lambda sql, params=None: seen["one"].append(params) or {"hits": 1})
    monkeypatch.setattr(vyra, "q_run", lambda sql, params=None: seen["run"].append((sql, params)) or 1)
    monkeypatch.setattr(vyra.secrets, "randbelow", lambda n: 0)   # force the clean-up to run
    assert vyra.rate_limit("register:1.2.3.4", 8, 3600) is True
    key, bucket = seen["one"][0]
    assert key == "register:1.2.3.4|3600"
    sql, (pattern, cutoff) = seen["run"][0]
    assert "key LIKE" in sql and pattern == "%|3600" and cutoff == bucket - 5   # an hourly clean-up cannot touch daily or per-minute rows


def test_limiter_key_always_fits_the_column():
    assert len(vyra._rl_key("x" * 400, 86400)) <= 160
    assert vyra._rl_key("a", 60) != vyra._rl_key("a", 3600)   # the same name with different windows never shares a counter


# ---------------------------------------------------------------- private keys in uploaded archives
def test_private_key_blocks_are_redacted():
    pem = "before\n-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA1234\nabcd+/==\n-----END RSA PRIVATE KEY-----\nafter"
    assert vyra.ARCHIVE_SECRET_RE.sub("[REDACTED]", pem) == "before\n[REDACTED]\nafter"
    assert vyra.ARCHIVE_SECRET_RE.sub("[REDACTED]", "token gsk_" + "a" * 30) == "token [REDACTED]"


# ---------------------------------------------------------------- daily check-in
def test_second_tap_at_the_same_moment_gets_no_bonus(client, monkeypatch):
    sign_in(monkeypatch, dict(USER))
    sqls, runs = [], []
    monkeypatch.setattr(vyra, "q_one", lambda sql, params=None: sqls.append(sql) or None)   # the guarded UPDATE matched no row
    monkeypatch.setattr(vyra, "q_run", lambda sql, params=None: runs.append(sql) or 1)
    r = client.post("/api/checkin", headers=H)
    assert r.status_code == 400 and "already checked in" in r.get_data(as_text=True)
    assert "IS DISTINCT FROM" in sqls[0] and not runs


def test_first_tap_gets_the_bonus_once(client, monkeypatch):
    sign_in(monkeypatch, dict(USER))
    runs = []
    monkeypatch.setattr(vyra, "q_one", lambda sql, params=None: {"streak_count": 7})
    monkeypatch.setattr(vyra, "q_run", lambda sql, params=None: runs.append(params) or 1)
    r = client.post("/api/checkin", headers=H)
    assert r.status_code == 200 and r.get_json()["bonus"] == vyra.checkin_bonus(7) and len(runs) == 1


# ---------------------------------------------------------------- branching respects the chat limit
CONV = "11111111-1111-1111-1111-111111111111"


def test_branch_is_refused_at_the_chat_limit(client, monkeypatch):
    sign_in(monkeypatch, dict(USER))   # Free plan: 15 chats
    def q_one(sql, params=None):
        if "SELECT title,project_id,folder_id FROM evil_conversations" in sql: return {"title": "Hi", "project_id": None, "folder_id": None}
        if "FROM evil_messages WHERE id=%s" in sql: return {"id": 5}
        if "COUNT(*) AS n FROM evil_conversations" in sql: return {"n": 15}
        return None
    monkeypatch.setattr(vyra, "q_one", q_one)
    r = client.post(f"/api/conversations/{CONV}/branch", json={"messageId": 5}, headers=H)
    assert r.status_code == 403 and r.get_json()["code"] == "chat_limit"


# ---------------------------------------------------------------- per-chat cap cannot be skipped
def test_truncate_value_is_checked_against_the_chat():
    src = open(vyra.__file__, encoding="utf-8").read()
    guard = 'cur.execute("SELECT 1 FROM evil_messages WHERE id=%s AND conversation_id=%s AND user_id=%s", (trunc, str(conv_id), u["id"]))'
    assert guard in src and src.index(guard) < src.index("if mlim and not trunc:")


# ---------------------------------------------------------------- admin approve
def approve(client, **payload):
    return client.post("/api/admin/approve/5", json={"plan": "pro", **payload}, headers=H)


def test_approve_does_not_credit_twice(client, monkeypatch):
    sign_in(monkeypatch, dict(ADMIN))
    activated = []
    monkeypatch.setattr(vyra, "q_one", lambda sql, params=None: None)                # nothing pending: it was approved elsewhere already
    monkeypatch.setattr(vyra, "activate_plan", lambda *a: activated.append(a))
    monkeypatch.setattr(vyra, "audit", lambda *a, **k: None)
    r = approve(client)
    assert r.status_code == 409 and not activated


def test_approve_uses_the_pending_request_once(client, monkeypatch):
    sign_in(monkeypatch, dict(ADMIN))
    activated = []
    monkeypatch.setattr(vyra, "q_one", lambda sql, params=None: {"duration_days": 90} if "UPDATE evil_payment_requests" in sql else None)
    monkeypatch.setattr(vyra, "activate_plan", lambda *a: activated.append(a))
    monkeypatch.setattr(vyra, "audit", lambda *a, **k: None)
    assert approve(client).status_code == 200 and activated == [(5, "pro", 90)]


def test_approve_can_still_set_a_plan_directly_on_purpose(client, monkeypatch):
    sign_in(monkeypatch, dict(ADMIN))
    activated = []
    monkeypatch.setattr(vyra, "q_one", lambda sql, params=None: None)
    monkeypatch.setattr(vyra, "activate_plan", lambda *a: activated.append(a))
    monkeypatch.setattr(vyra, "audit", lambda *a, **k: None)
    assert approve(client, direct=True).status_code == 200 and len(activated) == 1


# ---------------------------------------------------------------- gifts never replace a higher paid plan
def gift(client, plan="starter"):
    return client.post("/api/admin/gift-plan", json={"user": "bob", "plan": plan, "days": 7}, headers=H)


def test_gift_will_not_downgrade_a_pro_customer(client, monkeypatch):
    sign_in(monkeypatch, dict(ADMIN))
    runs = []
    def q_one(sql, params=None):
        if "FROM evil_users WHERE is_admin=FALSE" in sql: return {"id": 9, "username": "bob"}
        if "plan<>'free' AND plan_expires_at > NOW()" in sql: return {"plan": "pro"}
        return None
    monkeypatch.setattr(vyra, "q_one", q_one)
    monkeypatch.setattr(vyra, "q_run", lambda sql, params=None: runs.append(sql) or 1)
    monkeypatch.setattr(vyra, "audit", lambda *a, **k: None)
    r = gift(client, "starter")
    assert r.status_code == 409 and "already has Pro" in r.get_json()["error"] and not runs


def test_gift_of_the_same_or_higher_plan_stacks(client, monkeypatch):
    sign_in(monkeypatch, dict(ADMIN))
    runs = []
    def q_one(sql, params=None):
        if "FROM evil_users WHERE is_admin=FALSE" in sql: return {"id": 9, "username": "bob"}
        if "plan<>'free' AND plan_expires_at > NOW()" in sql: return {"plan": "starter"}
        return None
    monkeypatch.setattr(vyra, "q_one", q_one)
    monkeypatch.setattr(vyra, "q_run", lambda sql, params=None: runs.append(sql) or 1)
    monkeypatch.setattr(vyra, "audit", lambda *a, **k: None)
    assert gift(client, "plus").status_code == 200
    assert any("plan_expires_at + (%s || ' days')" in sql for sql in runs)


# ---------------------------------------------------------------- money-moving admin actions are audited
def test_api_credit_grant_is_audited(client, monkeypatch):
    sign_in(monkeypatch, dict(ADMIN))
    logged, adjusted = [], []
    monkeypatch.setattr(vyra, "q_one", lambda sql, params=None: {"id": 7})
    monkeypatch.setattr(vyra, "api_credit_adjust", lambda uid, d: adjusted.append((uid, d)))
    monkeypatch.setattr(vyra, "audit", lambda *a, **k: logged.append(a))
    r = client.post("/api/admin/dev/grant", json={"username": "bob", "amountUsd": 5}, headers=H)
    assert r.status_code == 200 and adjusted == [(7, 5_000_000)]
    assert logged and logged[0][1] == "dev_credit_grant" and "bob" not in logged[0][2]


def test_api_topup_decision_is_audited(client, monkeypatch):
    sign_in(monkeypatch, dict(ADMIN))
    logged = []
    monkeypatch.setattr(vyra, "q_one", lambda sql, params=None: {"user_id": 7, "amount_ngn": 2000})
    monkeypatch.setattr(vyra, "q_run", lambda sql, params=None: 1)
    monkeypatch.setattr(vyra, "api_credit_adjust", lambda *a: None)
    monkeypatch.setattr(vyra, "audit", lambda *a, **k: logged.append(a))
    paths = [r.rule for r in vyra.app.url_map.iter_rules() if "dev/topups" in r.rule or "dev/topup" in r.rule]
    rule = next(r for r in paths if "<" in r)
    url = rule.replace("<int:tid>", "3").replace("<action>", "approve").replace("<string:action>", "approve")
    assert client.post(url, headers=H).status_code == 200
    assert logged and logged[0][1] == "dev_topup_approve"


# ---------------------------------------------------------------- analysis mode
def test_analysis_prompt_asks_for_verified_ranked_findings():
    p = vyra.ANALYSIS_PROMPT.lower()
    for phrase in ("re-read the source", "unconfirmed", "most important first", "confidence", "could not check", "next step", "never invent"):
        assert phrase in p, phrase
    assert 0 < vyra.ANALYSIS_TEMP <= 0.4


def test_chat_create_passes_thinking_effort_and_does_not_leak_it(monkeypatch):
    got = {}
    class Fake:
        class chat:
            class completions:
                @staticmethod
                def create(**kw): got.update(kw); return "ok"
    monkeypatch.setattr(vyra, "make_client", lambda: Fake)
    monkeypatch.setattr(vyra, "DEEP_API_KEY", "")
    out = vyra.chat_create(sampling=False, model=vyra.GROQ_MODEL, messages=[{"role": "user", "content": "hi"}], max_tokens=100, effort="high")
    assert out == "ok" and got["reasoning_effort"] == "high" and "effort" not in got
    got.clear()
    vyra.chat_create(sampling=False, model=vyra.GROQ_MODEL, messages=[{"role": "user", "content": "hi"}], max_tokens=100, effort="bogus")
    assert got["reasoning_effort"] == vyra.REASONING_EFFORT   # an invalid value is ignored, not sent


def test_unfunded_deep_provider_is_paused_for_an_hour_not_a_minute(monkeypatch):
    import time
    class Boom(Exception): status_code = 402
    calls = []
    class Fake:
        class chat:
            class completions:
                @staticmethod
                def create(**kw):
                    calls.append(kw["model"])
                    if kw["model"] == "deep-x": raise Boom("Insufficient Balance")
                    return "groq-ok"
    monkeypatch.setattr(vyra, "DEEP_API_KEY", "k"); monkeypatch.setattr(vyra, "DEEP_MODEL", "deep-x")
    monkeypatch.setattr(vyra, "OpenAI", lambda **kw: Fake); monkeypatch.setattr(vyra, "make_client", lambda: Fake)
    vyra._EXT_DOWN_UNTIL[0] = 0.0
    assert vyra.chat_create(sampling=False, model=vyra.GROQ_MODEL, messages=[{"role": "user", "content": "hi"}], max_tokens=50) == "groq-ok"
    assert vyra._EXT_DOWN_UNTIL[0] - time.time() > 3000
    calls.clear()
    vyra.chat_create(sampling=False, model=vyra.GROQ_MODEL, messages=[{"role": "user", "content": "hi"}], max_tokens=50)
    assert "deep-x" not in calls   # skipped while paused
