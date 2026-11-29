"""End-to-end checks of the developer API rules through Flask's test client, with the database and the AI faked."""
import types
from datetime import datetime, timedelta, timezone

import pytest

import app as vyra

NOW = datetime.now(timezone.utc)
KEY = "vy-" + "a" * 43


class World:
    """A tiny fake database + AI. Tests set the fields they care about."""
    def __init__(self):
        self.key = {"id": 7, "user_id": 42, "revoked": False, "expires_at": NOW + timedelta(days=20), "is_suspended": False,
                    "api_trial_ends_at": NOW + timedelta(days=10), "api_credit_micro": 0}
        self.active_keys = 0
        self.trial_started_returns = 1
        self.limiter_hits = []          # names passed to rate_limit
        self.blocked = False            # rate_blocked() answer
        self.trial_cap_ok = True        # whether the per-day trial cap allows the call
        self.hold_ok = True             # whether the credit hold succeeds
        self.runs = []                  # (sql, params) from q_run
        self.inserts = []               # params of INSERT INTO evil_api_keys
        self.ai_calls = []
        self.user = {"id": 42, "username": "dev", "is_verified": True, "is_admin": False}

    # fakes
    def q_one(self, sql, params=None):
        if "FROM evil_api_keys k JOIN evil_users u" in sql: return self.key
        if "INSERT INTO evil_api_keys" in sql:
            self.inserts.append(params); return {"id": 99, "expires_at": NOW + timedelta(days=params[-1])}
        if "SELECT COUNT(*) AS n FROM evil_api_keys" in sql: return {"n": self.active_keys}
        if "SELECT api_trial_started_at, api_trial_ends_at" in sql: return {"api_trial_started_at": NOW, "api_trial_ends_at": NOW + timedelta(days=30)}
        return None

    def q_run(self, sql, params=None):
        self.runs.append((sql, params))
        if "api_credit_micro = api_credit_micro - %s" in sql: return 1 if self.hold_ok else 0
        if "SET api_trial_started_at" in sql: return self.trial_started_returns
        return 1

    def rate_limit(self, key, limit, window, closed=False):
        self.limiter_hits.append(key)
        if key.startswith("apitrial:"): return self.trial_cap_ok
        return True

    def chat_create(self, **kw):
        self.ai_calls.append(kw)
        msg = types.SimpleNamespace(content="hello there")
        return types.SimpleNamespace(choices=[types.SimpleNamespace(message=msg, finish_reason="stop")],
                                     usage=types.SimpleNamespace(prompt_tokens=100, completion_tokens=50))


@pytest.fixture
def w(monkeypatch):
    world = World()
    monkeypatch.setattr(vyra, "init_db", lambda: None)
    monkeypatch.setattr(vyra, "q_one", world.q_one)
    monkeypatch.setattr(vyra, "q_run", world.q_run)
    monkeypatch.setattr(vyra, "rate_limit", world.rate_limit)
    monkeypatch.setattr(vyra, "rate_blocked", lambda *a, **k: world.blocked)
    monkeypatch.setattr(vyra, "chat_create", world.chat_create)
    monkeypatch.setattr(vyra, "current_user", lambda: world.user)
    monkeypatch.setattr(vyra, "audit", lambda *a, **k: None)
    return world


@pytest.fixture
def client():
    vyra.app.config["TESTING"] = True
    return vyra.app.test_client()


def call(client, key=KEY, **over):
    payload = {"model": "vyra-fast", "messages": [{"role": "user", "content": "Hi"}], **over}
    h = {"Authorization": f"Bearer {key}"} if key else {}
    return client.post("/v1/chat/completions", json=payload, headers=h)


def err_code(resp): return resp.get_json()["error"]["code"]


# ------------------------------------------------------------------ the key itself
def test_good_key_in_trial_works_and_is_free(w, client):
    r = call(client)
    assert r.status_code == 200
    body = r.get_json()
    assert body["choices"][0]["message"]["content"] == "hello there"
    assert body["usage"]["cost_usd"] == 0.0
    assert not any("api_credit_micro" in sql for sql, _ in w.runs), "trial calls must not touch credit"
    usage_insert = [p for sql, p in w.runs if "INSERT INTO evil_api_usage" in sql][0]
    assert usage_insert[-1] == 0  # cost_micro logged as 0


def test_expired_key_stops_working(w, client):
    w.key["expires_at"] = NOW - timedelta(seconds=5)
    r = call(client)
    assert r.status_code == 401 and err_code(r) == "api_key_expired"
    assert not w.ai_calls


def test_key_without_expiry_date_is_treated_as_expired(w, client):
    w.key["expires_at"] = None
    r = call(client)
    assert r.status_code == 401 and err_code(r) == "api_key_expired"


def test_revoked_key_is_refused(w, client):
    w.key["revoked"] = True
    assert call(client).status_code == 401


def test_suspended_account_keys_stop_working(w, client):
    w.key["is_suspended"] = True
    r = call(client)
    assert r.status_code == 403 and err_code(r) == "account_suspended"
    assert not w.ai_calls


def test_unknown_key_is_refused_and_counted(w, client, monkeypatch):
    monkeypatch.setattr(w, "q_one", lambda sql, params=None: None)
    monkeypatch.setattr(vyra, "q_one", w.q_one)
    r = call(client)
    assert r.status_code == 401 and err_code(r) == "invalid_api_key"
    assert any(k.startswith("apibad:") for k in w.limiter_hits)


def test_missing_or_malformed_key(w, client):
    assert call(client, key=None).status_code == 401
    assert call(client, key="sk-not-ours").status_code == 401
    assert call(client, key="vy-" + "x" * 200).status_code == 401


def test_ip_with_too_many_wrong_keys_is_blocked_before_any_lookup(w, client):
    w.blocked = True
    r = call(client)
    assert r.status_code == 429 and err_code(r) == "too_many_bad_keys"


# ------------------------------------------------------------------ trial, recharge
def test_trial_over_and_no_credit_pauses_the_key(w, client):
    w.key["api_trial_ends_at"] = NOW - timedelta(days=1)
    r = call(client)
    assert r.status_code == 402 and err_code(r) == "trial_ended"
    assert "2,000" in r.get_json()["error"]["message"]
    assert not w.ai_calls


def test_after_recharge_the_key_works_and_is_billed(w, client):
    w.key["api_trial_ends_at"] = NOW - timedelta(days=1)
    w.key["api_credit_micro"] = 5_000_000
    r = call(client)
    assert r.status_code == 200
    assert r.get_json()["usage"]["cost_usd"] > 0
    assert any("api_credit_micro = api_credit_micro - %s" in sql for sql, _ in w.runs), "paid calls hold credit first"


def test_recharged_but_not_enough_for_this_call_is_402(w, client):
    w.key["api_trial_ends_at"] = NOW - timedelta(days=1)
    w.key["api_credit_micro"] = 1
    w.hold_ok = False
    r = call(client)
    assert r.status_code == 402 and err_code(r) == "insufficient_credit"


def test_trial_reply_length_is_capped(w, client):
    call(client, max_tokens=4096)
    assert w.ai_calls[0]["max_tokens"] == vyra.API_TRIAL_MAX_TOKENS


def test_trial_daily_cap_without_credit_is_429(w, client):
    w.trial_cap_ok = False
    r = call(client)
    assert r.status_code == 429 and err_code(r) == "trial_daily_limit"
    assert not w.ai_calls


def test_trial_daily_cap_with_credit_falls_back_to_paid(w, client):
    w.trial_cap_ok = False
    w.key["api_credit_micro"] = 5_000_000
    r = call(client, max_tokens=4000)
    assert r.status_code == 200 and r.get_json()["usage"]["cost_usd"] > 0
    assert w.ai_calls[0]["max_tokens"] == 4000  # paid calls are not held to the trial cap


def test_failed_ai_call_refunds_the_hold(w, client, monkeypatch):
    w.key["api_trial_ends_at"] = NOW - timedelta(days=1); w.key["api_credit_micro"] = 5_000_000
    def boom(**kw): raise RuntimeError("down")
    monkeypatch.setattr(vyra, "chat_create", boom)
    r = call(client)
    assert r.status_code == 502
    holds = [p for sql, p in w.runs if "api_credit_micro = api_credit_micro - %s" in sql]
    refunds = [p for sql, p in w.runs if "GREATEST(api_credit_micro + %s" in sql]
    assert holds and refunds and refunds[0][0] == holds[0][0]


# ------------------------------------------------------------------ OpenAI-shaped errors and /v1/models
def test_error_shape_matches_openai(w, client):
    r = call(client, model="nope")
    e = r.get_json()["error"]
    assert set(e) == {"message", "type", "param", "code"} and e["param"] == "model" and e["code"] == "model_not_found"


def test_models_endpoint(w, client):
    ok = client.get("/v1/models", headers={"Authorization": f"Bearer {KEY}"})
    assert ok.status_code == 200 and ok.get_json()["object"] == "list"
    assert {m["id"] for m in ok.get_json()["data"]} == {"vyra-fast", "vyra-deep"}
    assert client.get("/v1/models").status_code == 401
    w.key["expires_at"] = NOW - timedelta(days=1)
    assert client.get("/v1/models", headers={"Authorization": f"Bearer {KEY}"}).status_code == 401


# ------------------------------------------------------------------ creating keys
def create(client, **payload):
    return client.post("/api/dev/keys", json=payload, headers={"X-Requested-With": "t"})


@pytest.mark.parametrize("bad", ["never", "forever", 0, -5, 61, 90, 365, "abc", True])
def test_cannot_create_a_key_that_never_expires_or_lasts_over_60_days(w, client, bad):
    r = create(client, name="x", expiresInDays=bad)
    assert r.status_code == 400 and not w.inserts


def test_admin_gets_the_same_60_day_ceiling(w, client):
    w.user = {**w.user, "is_admin": True}
    assert create(client, expiresInDays="never").status_code == 400
    assert create(client, expiresInDays=365).status_code == 400
    assert create(client, expiresInDays=60).status_code == 200
    assert w.inserts[-1][-1] == 60


def test_default_is_30_days_and_key_is_returned_once(w, client):
    r = create(client, name="my key")
    assert r.status_code == 200
    b = r.get_json()
    assert b["key"].startswith("vy-") and b["expiresInDays"] == 30 and b["expiresAt"]
    assert w.inserts[0][-1] == 30
    stored_hash = w.inserts[0][3]
    assert stored_hash != b["key"] and len(stored_hash) == 64  # only the hash is stored


def test_first_key_starts_the_trial_and_later_keys_cannot_restart_it(w, client):
    r = create(client, expiresInDays=30)
    assert r.get_json()["trialJustStarted"] is True
    trial_sql = [sql for sql, _ in w.runs if "SET api_trial_started_at" in sql][0]
    assert "api_trial_started_at IS NULL" in trial_sql
    w.trial_started_returns = 0   # database says the trial already existed
    assert create(client, expiresInDays=30).get_json()["trialJustStarted"] is False


def test_unverified_email_cannot_create_keys(w, client):
    w.user = {**w.user, "is_verified": False}
    r = create(client, expiresInDays=30)
    assert r.status_code == 403 and not w.inserts


def test_five_active_keys_is_the_limit(w, client):
    w.active_keys = 5
    r = create(client, expiresInDays=30)
    assert r.status_code == 400 and not w.inserts


def test_user_must_be_signed_in(w, client, monkeypatch):
    monkeypatch.setattr(vyra, "current_user", lambda: None)
    assert create(client, expiresInDays=30).status_code == 401


# ------------------------------------------------------------------ rate limiter modes
def test_limiter_fails_open_by_default_and_closed_for_security(monkeypatch):
    def boom(*a, **k): raise RuntimeError("db down")
    monkeypatch.setattr(vyra, "q_one", boom)
    assert vyra.rate_limit("x", 5, 60) is True
    assert vyra.rate_limit("x", 5, 60, closed=True) is False
    assert vyra.rate_blocked("x", 5, 60) is True  # when it cannot tell, it blocks


def test_security_routes_use_closed_limiters():
    src = open(vyra.__file__, encoding="utf-8").read()
    for name in ("register", "resend", "verify", "login", "login2fa", "forgot", "reset", "devkey", "devtopup", "2fa_enable", "2fa_disable"):
        line = [l for l in src.splitlines() if l.startswith(f'@limited("{name}"')]
        assert line and "closed=True" in line[0], name


# ------------------------------------------------------------------ schema order
def test_schema_adds_columns_before_backfilling_them():
    s = vyra.SCHEMA
    def idx(text): return next(i for i, x in enumerate(s) if text in x)
    assert idx("ADD COLUMN IF NOT EXISTS expires_at TIMESTAMPTZ") < idx("UPDATE evil_api_keys SET expires_at")
    assert idx("ADD COLUMN IF NOT EXISTS api_trial_ends_at") < idx("UPDATE evil_users u SET api_trial_started_at")
    assert "INTERVAL '60 days'" in s[idx("UPDATE evil_api_keys SET expires_at")]


# ------------------------------------------------------------------ streaming (stream: true)
import json as _json


def _chunk(text=None, finish=None, usage=None, x_usage=None):
    delta = types.SimpleNamespace(content=text)
    ch = types.SimpleNamespace(choices=[types.SimpleNamespace(delta=delta, finish_reason=finish)], usage=usage)
    if x_usage is not None: ch.x_groq = types.SimpleNamespace(usage=x_usage)
    return ch


def _stream_with(monkeypatch, chunks, boom_after=None):
    def fake(**kw):
        assert kw.get("stream") is True
        def it():
            for i, c in enumerate(chunks):
                if boom_after is not None and i == boom_after: raise RuntimeError("upstream died")
                yield c
        return it()
    monkeypatch.setattr(vyra, "chat_create", fake)


def _events(resp):
    out = []
    for block in resp.get_data(as_text=True).split("\n\n"):
        if block.startswith("data: "): out.append(block[6:])
    return out


def _stream_call(client, **over):
    return call(client, stream=True, **over)


def test_stream_trial_is_openai_shaped_and_free(w, client, monkeypatch):
    _stream_with(monkeypatch, [_chunk("Hel"), _chunk("lo"), _chunk(None, "stop")])
    r = _stream_call(client)
    assert r.status_code == 200 and r.mimetype == "text/event-stream"
    ev = _events(r)
    assert ev[-1] == "[DONE]"
    objs = [_json.loads(e) for e in ev[:-1]]
    assert objs[0]["choices"][0]["delta"] == {"role": "assistant", "content": ""}
    assert "".join(o["choices"][0]["delta"].get("content", "") for o in objs) == "Hello"
    assert objs[-1]["choices"][0]["finish_reason"] == "stop"
    assert all(o["object"] == "chat.completion.chunk" and o["model"] == "vyra-fast" for o in objs)
    assert not any("api_credit_micro" in sql for sql, _ in w.runs), "trial streams must not touch credit"
    usage_row = [p for sql, p in w.runs if "INSERT INTO evil_api_usage" in sql]
    assert len(usage_row) == 1 and usage_row[0][-1] == 0


def test_stream_paid_holds_then_settles_once(w, client, monkeypatch):
    w.key["api_trial_ends_at"] = NOW - timedelta(days=1); w.key["api_credit_micro"] = 5_000_000
    _stream_with(monkeypatch, [_chunk("Hi there"), _chunk(None, "stop", x_usage=types.SimpleNamespace(prompt_tokens=100, completion_tokens=900))])
    r = _stream_call(client)
    assert r.status_code == 200
    _events(r)  # read the whole stream: billing is settled when it ends
    holds = [p for sql, p in w.runs if "api_credit_micro = api_credit_micro - %s" in sql]
    settles = [p for sql, p in w.runs if "GREATEST(api_credit_micro + %s" in sql]
    inserts = [p for sql, p in w.runs if "INSERT INTO evil_api_usage" in sql]
    assert len(holds) == 1 and len(settles) == 1 and len(inserts) == 1, "billed exactly once"
    assert inserts[0][4] == 900 and inserts[0][5] > 0, "provider-reported usage is respected when it is larger than the estimate"
    assert settles[0][0] == holds[0][0] - inserts[0][5]


def test_stream_include_usage_chunk(w, client, monkeypatch):
    _stream_with(monkeypatch, [_chunk("abc"), _chunk(None, "stop")])
    r = _stream_call(client, stream_options={"include_usage": True})
    objs = [_json.loads(e) for e in _events(r)[:-1]]
    assert objs[-1]["choices"] == [] and objs[-1]["usage"]["total_tokens"] > 0


def test_stream_that_cannot_start_returns_json_error_and_refunds(w, client, monkeypatch):
    w.key["api_trial_ends_at"] = NOW - timedelta(days=1); w.key["api_credit_micro"] = 5_000_000
    def boom(**kw): raise RuntimeError("no upstream")
    monkeypatch.setattr(vyra, "chat_create", boom)
    r = _stream_call(client)
    assert r.status_code == 502 and r.mimetype == "application/json"
    holds = [p for sql, p in w.runs if "api_credit_micro = api_credit_micro - %s" in sql]
    refunds = [p for sql, p in w.runs if "GREATEST(api_credit_micro + %s" in sql]
    assert holds and refunds and refunds[0][0] == holds[0][0]


def test_stream_that_dies_halfway_bills_only_what_was_sent(w, client, monkeypatch):
    w.key["api_trial_ends_at"] = NOW - timedelta(days=1); w.key["api_credit_micro"] = 5_000_000
    _stream_with(monkeypatch, [_chunk("Partial answer"), _chunk(" more")], boom_after=1)
    r = _stream_call(client)
    ev = _events(r)
    assert ev[-1] == "[DONE]" and "error" in _json.loads(ev[-2])
    inserts = [p for sql, p in w.runs if "INSERT INTO evil_api_usage" in sql]
    assert len(inserts) == 1 and inserts[0][4] >= 1


def test_stream_that_dies_before_any_text_is_free(w, client, monkeypatch):
    w.key["api_trial_ends_at"] = NOW - timedelta(days=1); w.key["api_credit_micro"] = 5_000_000
    _stream_with(monkeypatch, [_chunk("x")], boom_after=0)
    _events(_stream_call(client))
    holds = [p for sql, p in w.runs if "api_credit_micro = api_credit_micro - %s" in sql]
    refunds = [p for sql, p in w.runs if "GREATEST(api_credit_micro + %s" in sql]
    assert refunds and refunds[0][0] == holds[0][0], "the whole hold comes back"
    assert not [1 for sql, _ in w.runs if "INSERT INTO evil_api_usage" in sql]


def test_client_hanging_up_still_settles_once(w, client, monkeypatch):
    w.key["api_trial_ends_at"] = NOW - timedelta(days=1); w.key["api_credit_micro"] = 5_000_000
    _stream_with(monkeypatch, [_chunk("one"), _chunk("two"), _chunk("three"), _chunk(None, "stop")])
    r = client.post("/v1/chat/completions", json={"model": "vyra-fast", "stream": True, "messages": [{"role": "user", "content": "Hi"}]},
                    headers={"Authorization": f"Bearer {KEY}"}, buffered=False)
    it = iter(r.response)
    next(it); next(it)          # read the role chunk and the first text chunk
    r.close()                   # then hang up
    inserts = [p for sql, p in w.runs if "INSERT INTO evil_api_usage" in sql]
    assert len(inserts) == 1, "partial answer is billed once, not zero and not twice"


def test_hanging_up_before_reading_anything_still_settles_once(w, client, monkeypatch):
    w.key["api_trial_ends_at"] = NOW - timedelta(days=1); w.key["api_credit_micro"] = 5_000_000
    _stream_with(monkeypatch, [_chunk("one"), _chunk(None, "stop")])
    r = client.post("/v1/chat/completions", json={"model": "vyra-fast", "stream": True, "messages": [{"role": "user", "content": "Hi"}]},
                    headers={"Authorization": f"Bearer {KEY}"}, buffered=False)
    r.close()   # hang up without reading a single chunk
    holds = [p for sql, p in w.runs if "api_credit_micro = api_credit_micro - %s" in sql]
    settles = [p for sql, p in w.runs if "GREATEST(api_credit_micro + %s" in sql]
    assert len(holds) == 1 and len(settles) == 1, "the hold is always settled, never left stuck"
