import os
import pytest
import vyra_piper as p
import app as vyra

H = {"X-Requested-With": "t"}
USER = {"id": 42, "username": "dev", "is_verified": True, "is_admin": False, "plan": "free", "plan_expired": False, "trial_active": False}


def index():
    d = {}
    for i in range(30):
        d[f"en_US-voice{i}-medium"] = {"language": {"code": "en_US"}, "quality": "medium", "num_speakers": 1}
    d["en_GB-vctk-medium"] = {"language": {"code": "en_GB"}, "quality": "medium", "num_speakers": 109}
    d["fr_FR-siwis-low"] = {"language": {"code": "fr_FR"}, "quality": "low", "num_speakers": 1}
    d["../evil"] = {"language": {"code": "en_US"}, "quality": "high", "num_speakers": 1}
    return d


def test_ids_are_validated_against_path_tricks():
    assert p.parse_id("piper:en_US-lessac-medium") == ("en_US-lessac-medium", None)
    assert p.parse_id("piper:en_GB-vctk-medium#12") == ("en_GB-vctk-medium", 12)
    for bad in ("piper:../../etc/passwd", "piper:en_US-x-medium/../../a", "en_US-lessac-medium", "piper:", "piper:en_US-a-medium#x"):
        assert p.parse_id(bad) is None


def test_catalog_english_first_capped_and_no_bad_names():
    cat = p.curate(index(), limit=40)
    assert len(cat) == 40 and cat[0]["lang"].startswith("en") and not any("evil" in v["id"] for v in cat)
    assert len({v["id"] for v in cat}) == 40
    assert sum(v["id"].startswith("piper:en_GB-vctk") for v in cat) <= 12   # one big multi-speaker file cannot take over the list
    assert len(p.curate(index())) <= 150


def fake_voice(frames=b"\x00\x00" * 100):
    class V:
        def synthesize_wav(self, text, wf, syn_config=None):
            wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(22050); wf.writeframes(frames)
    return V()


class Resp:
    status_code = 200; content = b"model"


def test_synthesize_downloads_once_and_returns_wav(tmp_path, monkeypatch):
    monkeypatch.setattr(p, "VOICE_DIR", str(tmp_path)); monkeypatch.setitem(p._loaded, "name", None)
    calls = []
    def get(url, timeout=0): calls.append(url); return Resp()
    out = p.synthesize("piper:en_US-lessac-medium", "Hello", 1.0, get, loader=lambda path: fake_voice())
    assert out[:4] == b"RIFF" and len(calls) == 2 and calls[0].startswith("https://huggingface.co/rhasspy/piper-voices/")
    p.synthesize("piper:en_US-lessac-medium", "Again", 1.0, get, loader=lambda path: fake_voice())
    assert len(calls) == 2   # files are kept, not downloaded again


def test_failed_download_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(p, "VOICE_DIR", str(tmp_path)); monkeypatch.setitem(p._loaded, "name", None)
    class Bad: status_code = 404; content = b""
    with pytest.raises(RuntimeError): p.synthesize("piper:en_US-lessac-medium", "Hi", 1.0, lambda u, timeout=0: Bad(), loader=lambda x: fake_voice())
    assert not [f for f in os.listdir(tmp_path / "en_US-lessac-medium") if f.endswith(".onnx")]


@pytest.fixture
def client(monkeypatch):
    vyra.app.config["TESTING"] = True
    monkeypatch.setattr(vyra, "init_db", lambda: None); monkeypatch.setattr(vyra, "rate_limit", lambda *a, **k: True)
    monkeypatch.setattr(vyra, "current_user", lambda: dict(USER))
    monkeypatch.setattr(vyra, "GOOGLE_TTS_API_KEY", ""); monkeypatch.setattr(vyra, "VOICE_ENGINE", "")
    monkeypatch.setattr(vyra.vyra_piper, "available", lambda: True)
    cat = p.curate(index(), limit=40)
    monkeypatch.setitem(vyra._VOICE_CACHE, "voices", cat); monkeypatch.setitem(vyra._VOICE_CACHE, "at", __import__("time").time())
    monkeypatch.setattr(vyra, "voice_state", lambda uid: {"plan": vyra.voicepol.PLANS[0], "free": 3000, "paid": 0, "expires": None})
    return vyra.app.test_client(), cat


def test_piper_is_the_default_when_no_google_key(client):
    assert vyra.voice_engine() == "piper" and vyra.voice_enabled()


def test_route_returns_wav_and_charges(client, monkeypatch):
    c, cat = client; took = []
    monkeypatch.setattr(vyra, "_voice_take", lambda uid, n: took.append(n) or {"id": uid})
    monkeypatch.setattr(vyra.vyra_piper, "render_plan", lambda plan, get, **k: (__import__("array").array("h", [1000, -1000] * 2205), 22050, [(0, 11, 0.0, 0.2)]))
    r = c.post("/api/voice/generate", json={"text": "Hello world", "voice": cat[0]["id"]}, headers=H)
    assert r.status_code == 200 and r.mimetype == "audio/wav" and took == [11] and r.data[:4] == b"RIFF"


def test_route_refunds_when_engine_fails(client, monkeypatch):
    c, cat = client; gave = []
    monkeypatch.setattr(vyra, "_voice_take", lambda uid, n: {"id": uid}); monkeypatch.setattr(vyra, "_voice_give_back", lambda uid, n: gave.append(n))
    def boom(*a, **k): raise RuntimeError("voice download failed")
    monkeypatch.setattr(vyra.vyra_piper, "render_plan", boom)
    r = c.post("/api/voice/generate", json={"text": "Hello world", "voice": cat[0]["id"]}, headers=H)
    assert r.status_code == 502 and gave == [11]


def test_route_enforces_piper_length_limit_before_charging(client, monkeypatch):
    c, cat = client; took = []
    monkeypatch.setattr(vyra, "_voice_take", lambda uid, n: took.append(n) or {"id": uid})
    r = c.post("/api/voice/generate", json={"text": "a" * 3500, "voice": cat[0]["id"]}, headers=H)
    assert r.status_code == 400 and not took


def test_off_when_package_missing(client, monkeypatch):
    c, cat = client
    monkeypatch.setattr(vyra.vyra_piper, "available", lambda: False)
    assert c.post("/api/voice/generate", json={"text": "Hi", "voice": cat[0]["id"]}, headers=H).status_code == 503


def test_prefetch_gets_the_free_voices_and_never_fails(tmp_path, monkeypatch):
    import prefetch_voices
    monkeypatch.setattr(p, "VOICE_DIR", str(tmp_path))
    class R:
        status_code = 200; content = b"x"
        def json(self): return index()
    calls = []
    def get(url, timeout=0): calls.append(url); return R()
    assert prefetch_voices.main(http_get=get, count=3) == 0
    assert len([f for f in os.listdir(tmp_path)]) == 3
    def down(url, timeout=0): raise OSError("no network")
    assert prefetch_voices.main(http_get=down, count=3) == 0   # a failure is reported, not raised


def test_unwritable_project_folder_falls_back_to_tmp(tmp_path, monkeypatch):
    target = tmp_path / "blocked"; target.write_text("a file, so a folder cannot be made inside it")
    monkeypatch.setattr(p, "VOICE_DIR", str(target))
    monkeypatch.setattr(p.os, "makedirs", lambda path, exist_ok=False: (_ for _ in ()).throw(OSError()) if str(path).startswith(str(target)) else None)
    try: p.ensure_files("en_US-lessac-medium", lambda u, timeout=0: type("R", (), {"status_code": 200, "content": b"x"})())
    except Exception: pass
    assert p.VOICE_DIR == "/tmp/vyra-voices"
    monkeypatch.setattr(p, "VOICE_DIR", str(tmp_path))


def test_preview_is_made_once_then_read_from_disk(tmp_path, monkeypatch):
    monkeypatch.setattr(p, "VOICE_DIR", str(tmp_path)); monkeypatch.setitem(p._loaded, "name", None)
    made = []
    def loader(path): made.append(path); return fake_voice()
    get = lambda url, timeout=0: Resp()
    a = p.cached_preview("piper:en_US-lessac-medium", "this is my voice", get, loader=loader)
    b = p.cached_preview("piper:en_US-lessac-medium", "this is my voice", get, loader=loader)
    assert a == b and a[:4] == b"RIFF" and len(made) == 1
    assert (tmp_path / "previews" / "en_US-lessac-medium.wav").exists()
    with pytest.raises(ValueError): p.cached_preview("piper:../../x", "hi", get)


def test_text_is_cleaned_for_speaking():
    t = p.clean_text("Pay ₦1,500 (20% off) & get $5 😀 at https://x.com/a **now**")
    assert "1,500 naira" in t and "20 percent" in t and " and " in t and "5 dollars" in t and "link" in t
    assert "😀" not in t and "*" not in t and "http" not in t


def test_text_splits_into_sentences_with_paragraph_pauses():
    pieces = p.split_pieces("Hello there. How are you?\n\nSecond paragraph here.")
    assert [x[0] for x in pieces] == ["Hello there.", "How are you?", "Second paragraph here."]
    assert [x[1] for x in pieces] == ["sentence", "paragraph", "paragraph"]
    long = p.split_pieces("word " * 300)
    assert all(len(x[0]) <= 400 for x in long) and len(long) > 1


def test_long_text_is_joined_with_silence_and_stops_on_time(tmp_path, monkeypatch):
    import wave, io
    monkeypatch.setattr(p, "VOICE_DIR", str(tmp_path)); monkeypatch.setitem(p._loaded, "name", None)
    get = lambda url, timeout=0: Resp()
    loader = lambda path: fake_voice(b"\x01\x00" * 2205)   # 0.1 s of sound per sentence at 22050 Hz
    out = p.synthesize_long("piper:en_US-lessac-medium", "One. Two. Three.", 1.0, 0.5, get, loader=loader)
    with wave.open(io.BytesIO(out)) as w: secs = w.getnframes() / w.getframerate()
    assert abs(secs - (0.3 + 2 * 0.5)) < 0.01   # three sentences plus two half-second pauses
    ticks = iter([0, 0, 200, 200, 200])
    with pytest.raises(TimeoutError): p.synthesize_long("piper:en_US-lessac-medium", "One. Two. Three.", 1.0, 0.3, get, loader=loader, clock=lambda: next(ticks))


def test_poor_quality_voices_are_not_offered():
    d = {"en_US-ok-medium": {"language": {"code": "en_US"}, "quality": "medium", "num_speakers": 1},
         "en_US-bad-x_low": {"language": {"code": "en_US"}, "quality": "x_low", "num_speakers": 1}}
    assert [v["id"] for v in p.curate(d)] == ["piper:en_US-ok-medium"]
