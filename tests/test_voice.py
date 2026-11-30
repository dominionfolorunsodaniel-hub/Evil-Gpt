from datetime import datetime, timedelta, timezone
import pytest
import vyra_voice as v
import app as vyra

H = {"X-Requested-With": "t"}
USER = {"id": 42, "username": "dev", "is_verified": True, "is_admin": False, "plan": "free", "plan_expired": False, "trial_active": False}
RAW = [{"name": f"en-US-Standard-{c}", "languageCodes": ["en-US"], "ssmlGender": "FEMALE"} for c in "ABCDEFGHIJ"] + \
      [{"name": f"en-US-Neural2-{c}", "languageCodes": ["en-US"], "ssmlGender": "MALE"} for c in "ABCDEFGHIJ"] + [{"name": "fr-FR-Wavenet-A", "languageCodes": ["fr-FR"]}]


def test_seven_plans_rising_and_free_first():
    assert len(v.PLANS) == 7 and v.PLANS[0]["key"] == "free"
    assert [p["price_ngn"] for p in v.PLANS] == sorted(p["price_ngn"] for p in v.PLANS)
    assert max(p["voices"] for p in v.PLANS) == 150 and all(p["voices"] <= v.CATALOG_SIZE for p in v.PLANS)


def test_catalog_best_quality_first_and_nested_by_plan():
    cat = v.curate(RAW)
    assert cat[0]["id"].startswith("en-US-Neural2") and cat[-1]["id"].startswith("en-US-Standard") or cat[-1]["id"].startswith("fr")
    free, starter = v.voices_for(cat, v.PLANS[0]), v.voices_for(cat, v.PLANS[1])
    assert [x["id"] for x in free] == [x["id"] for x in starter][:len(free)]
    assert v.can_use_voice(cat, v.PLANS[0], cat[0]["id"]) and not v.can_use_voice(cat, v.PLANS[0], "nope")


def test_plan_expiry_falls_back_to_free():
    now = datetime.now(timezone.utc)
    assert v.effective_plan("pro", now + timedelta(days=3))["key"] == "pro"
    assert v.effective_plan("pro", now - timedelta(days=1))["key"] == "free"
    assert v.effective_plan("pro", None)["key"] == "free"


def test_free_allowance_refills_each_month():
    assert v.free_left(v.month_key(), 120) == 120
    assert v.free_left("1999-01", 0) == v.FREE_MONTHLY_CHARS


def test_text_limits():
    assert v.text_problem("") and v.text_problem("a" * 5000) and v.text_problem("é" * 3000)
    assert v.text_problem("Hello there") is None


@pytest.fixture
def client(monkeypatch):
    vyra.app.config["TESTING"] = True
    monkeypatch.setattr(vyra, "init_db", lambda: None)
    monkeypatch.setattr(vyra, "rate_limit", lambda *a, **k: True)
    monkeypatch.setattr(vyra, "current_user", lambda: dict(USER))
    monkeypatch.setattr(vyra, "GOOGLE_TTS_API_KEY", "k")
    monkeypatch.setitem(vyra._VOICE_CACHE, "voices", v.curate(RAW)); monkeypatch.setitem(vyra._VOICE_CACHE, "at", __import__("time").time())
    return vyra.app.test_client()


def test_generate_refunds_when_provider_fails(client, monkeypatch):
    gave = []
    monkeypatch.setattr(vyra, "voice_state", lambda uid: {"plan": v.PLANS[0], "free": 3000, "paid": 0, "expires": None})
    monkeypatch.setattr(vyra, "_voice_take", lambda uid, n: {"id": uid})
    monkeypatch.setattr(vyra, "_voice_give_back", lambda uid, n: gave.append(n))
    class R: status_code = 500
    monkeypatch.setattr(vyra.requests, "post", lambda *a, **k: R())
    vid = v.curate(RAW)[0]["id"]
    r = client.post("/api/voice/generate", json={"text": "Hello world", "voice": vid}, headers=H)
    assert r.status_code == 502 and gave == [11]


def test_generate_blocks_locked_voice_and_no_credit(client, monkeypatch):
    monkeypatch.setattr(vyra, "voice_state", lambda uid: {"plan": v.PLANS[0], "free": 3000, "paid": 0, "expires": None})
    cat = v.curate(RAW)
    locked = cat[-1]["id"]
    assert client.post("/api/voice/generate", json={"text": "Hi", "voice": locked}, headers=H).status_code == 403 or v.can_use_voice(cat, v.PLANS[0], locked)
    monkeypatch.setattr(vyra, "_voice_take", lambda uid, n: None)
    r = client.post("/api/voice/generate", json={"text": "Hi", "voice": cat[0]["id"]}, headers=H)
    assert r.status_code == 402 and r.get_json()["code"] == "voice_credit"


def test_generate_returns_mp3(client, monkeypatch):
    import base64
    monkeypatch.setattr(vyra, "voice_state", lambda uid: {"plan": v.PLANS[0], "free": 3000, "paid": 0, "expires": None})
    monkeypatch.setattr(vyra, "_voice_take", lambda uid, n: {"id": uid})
    class R:
        status_code = 200
        def json(self): return {"audioContent": base64.b64encode(b"ID3audio").decode()}
    monkeypatch.setattr(vyra.requests, "post", lambda *a, **k: R())
    r = client.post("/api/voice/generate", json={"text": "Hi", "voice": v.curate(RAW)[0]["id"]}, headers=H)
    assert r.status_code == 200 and r.mimetype == "audio/mpeg" and r.data == b"ID3audio"


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 40


def order_post(client, data, shot=True):
    import io
    if shot: data = {**data, "screenshot": (io.BytesIO(PNG), "pay.png")}
    return client.post("/api/voice/orders", data=data, content_type="multipart/form-data", headers=H)


def test_order_price_comes_from_server_and_admins_are_told(client, monkeypatch):
    ins, notes = [], []
    monkeypatch.setattr(vyra, "q_one", lambda sql, p=None: {"n": 0})
    def q_run(sql, p=None):
        (notes if "evil_notifications" in sql else ins).append(p); return 1
    monkeypatch.setattr(vyra, "q_run", q_run)
    monkeypatch.setattr(vyra, "GOOGLE_TTS_API_KEY", "k")   # Google-sized amounts for this test
    r = order_post(client, {"kind": "plan", "plan": "pro", "amountNgn": "1"})
    assert r.status_code == 200 and ins[0][3] == 25000 and ins[0][4] == 200000 and ins[0][6] == "image/png"
    assert notes and "New voice payment from dev" in notes[0][0] and "25,000" in notes[0][0]


def test_order_without_screenshot_or_with_fake_image_is_refused(client, monkeypatch):
    monkeypatch.setattr(vyra, "q_one", lambda sql, p=None: {"n": 0}); monkeypatch.setattr(vyra, "q_run", lambda *a, **k: 1)
    assert order_post(client, {"kind": "plan", "plan": "pro"}, shot=False).status_code == 400
    import io
    r = client.post("/api/voice/orders", data={"kind": "plan", "plan": "pro", "screenshot": (io.BytesIO(b"<html>"), "x.png")}, content_type="multipart/form-data", headers=H)
    assert r.status_code == 400
    assert order_post(client, {"kind": "plan", "plan": "free"}).status_code == 400


def test_piper_plans_keep_prices_but_shrink_characters_and_drop_cloning(client, monkeypatch):
    monkeypatch.setattr(vyra, "GOOGLE_TTS_API_KEY", ""); monkeypatch.setattr(vyra, "VOICE_ENGINE", "")
    monkeypatch.setattr(vyra.vyra_piper, "available", lambda: True)
    monkeypatch.setitem(vyra._VOICE_CACHE, "voices", [{"id": f"piper:en_US-v{i}-medium", "lang": "en-US", "gender": "Neutral", "quality": 1} for i in range(40)])
    monkeypatch.setitem(vyra._VOICE_CACHE, "at", __import__("time").time())
    plans = {p["key"]: p for p in vyra._voice_plans_public()}
    assert plans["pro"]["priceNgn"] == 25000 and plans["pro"]["chars"] == 40000
    assert plans["free"]["chars"] == 3000 and plans["pro"]["customVoices"] == 0 and plans["pro"]["commercial"] is False
    assert plans["business"]["voices"] == 40   # never promises more voices than exist
    assert vyra._scaled(15000) == 3000


def test_approve_order_only_once(client, monkeypatch):
    monkeypatch.setattr(vyra, "current_user", lambda: {**USER, "is_admin": True})
    monkeypatch.setattr(vyra, "q_one", lambda sql, p=None: None)   # already handled
    monkeypatch.setattr(vyra, "audit", lambda *a, **k: None)
    assert client.post("/api/admin/voice/orders/3/approve", headers=H).status_code == 409


def test_preview_text_matches_language():
    assert "my voice" in v.preview_text("en-GB") and v.preview_text("fr-FR").startswith("Bonjour") and "my voice" in v.preview_text("yo-NG")


def test_preview_route_plays_cached_sample_and_rejects_unknown_voice(client, monkeypatch):
    monkeypatch.setattr(vyra, "GOOGLE_TTS_API_KEY", "")
    monkeypatch.setattr(vyra.vyra_piper, "available", lambda: True)
    cat = [{"id": "piper:en_US-a-medium", "lang": "en-US", "gender": "Neutral", "quality": 1}]
    monkeypatch.setitem(vyra._VOICE_CACHE, "voices", cat)
    seen = []
    monkeypatch.setattr(vyra.vyra_piper, "cached_preview", lambda vid, text, get, loader=None: seen.append(text) or b"RIFFxx")
    r = client.get("/api/voice/preview?voice=piper:en_US-a-medium", headers=H)
    assert r.status_code == 200 and r.mimetype == "audio/wav" and "this is my voice" in seen[0]
    assert client.get("/api/voice/preview?voice=piper:../x", headers=H).status_code == 404
