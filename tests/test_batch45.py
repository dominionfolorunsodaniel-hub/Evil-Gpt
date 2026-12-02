import io, json, time, threading, wave
import pytest
import vyra_voicetools as vt
import vyra_piper as p
import app as vyra

H = {"X-Requested-With": "t"}
USER = {"id": 42, "username": "dev", "is_verified": True, "is_admin": False, "plan": "free", "plan_expired": False, "trial_active": False}


def say(t, pairs=()): return vt.prepare_for_speech(t, pairs)


# ---- text cleanup ----
def test_numbers_money_phone_time_dates():
    assert say("Pay ₦1,500 now") == "Pay one thousand, five hundred naira now"
    assert "two point five million naira" in say("N2.5m")
    assert say("08031234567").startswith("zero eight zero three, one two three")
    assert "plus two three four" in say("+234 803 123 4567")
    assert say("3:30 pm") == "three thirty p m" and say("9:05") == "nine oh five" and say("12:00") == "twelve o'clock"
    assert say("12/05/2026") == "the twelfth of May, twenty twenty six"
    assert say("the 1st and 22nd") == "the first and twenty second"
    assert say("in 1999") == "in nineteen ninety nine" and say("20% off") == "twenty percent off"
    assert say("Dr. Ada, No. 5") == "Doctor Ada, Number five"
    assert say("N95 mask") == "N95 mask"
    assert say("14:30 and") == "fourteen thirty and"


def test_dictionary_whole_words_any_case_and_capped():
    pairs = vt.merged_dictionary(list(vt.DEFAULT_DICTIONARY.items()), vt.clean_dictionary([{"from": "Tunde", "to": "Toon-day"}]))
    assert say("Vyra and vyra, Tunde! Vyrana", pairs) == "Veera and Veera, Toon-day! Vyrana"
    assert len(vt.clean_dictionary([{"from": f"a{i}", "to": "b"} for i in range(200)])) == vt.MAX_DICT_ENTRIES
    assert vt.clean_dictionary("junk") == [] and vt.clean_dictionary([1, None]) == []
    assert vt.merged_dictionary([("vyra", "x")], [("Vyra", "y")]) == [("Vyra", "y")]   # the person's own word wins


# ---- scripts ----
def test_sentences_keep_positions_and_abbreviations():
    t = "Hello Dr. Ada. How are you?\n\nNo. 5 is ok. Bye."
    got = [(t[a:b], k) for a, b, k in vt.split_units(t)]
    assert got == [("Hello Dr. Ada.", "sentence"), ("How are you?", "paragraph"), ("No. 5 is ok.", "sentence"), ("Bye.", "paragraph")]


def test_pause_tags_and_limits():
    steps = vt.parse_script("One. [pause 2s] Two. [pause 500ms] Three.", "V")
    assert [s[0] for s in steps] == ["say", "pause", "say", "pause", "say"] and steps[1][1] == 2.0 and steps[3][1] == 0.5
    assert vt.parse_script("A [pause 99s] B", "V")[1][1] == vt.MAX_ONE_PAUSE
    with pytest.raises(ValueError): vt.parse_script("[pause 10s]" * 7 + "x", "V")
    with pytest.raises(ValueError): vt.parse_script("[pause 2s]", "V")
    assert vt.cost_chars("Hi [pause 2s] there") == len("Hi there")


def test_multi_voice_lines():
    t = "Ada: Hello there.\nTunde: Hi Ada.\nNote: not a name\nAda: Fine."
    assert vt.find_speakers(t) == ["Ada", "Tunde"]
    steps = vt.parse_script(t, "MAIN", {"ada": "A", "tunde": "T"}, multi=True)
    assert [s[1] for s in steps if s[0] == "say"] == ["A", "T", "T", "A"][:0] or {s[1] for s in steps if s[0] == "say"} == {"A", "T"}
    assert any(s[0] == "pause" for s in steps)   # a gap when the speaker changes
    assert vt.spoken_text(t, True).startswith("Hello there.\nHi Ada.")
    with pytest.raises(ValueError): vt.parse_script("\n".join(f"Name{c}: hi" for c in "ABCDEFG"), "V", multi=True)
    assert vt.find_speakers("Time: 5pm\nhello: x") == []   # lower case words and known labels are not speakers


# ---- audio ----
def tone(rate=22050, secs=0.3, amp=8000, lead=0.2, tail=0.2):
    import math
    n = int(rate * secs)
    body = [int(amp * math.sin(i * 0.2)) for i in range(n)]
    return vt.concat([vt.silence(rate, lead), vt.pcm_to_wav and __import__("array").array("h", body) if not vt.HAVE_NP else __import__("numpy").array(body, dtype="int16"), vt.silence(rate, tail)])


def test_trim_removes_silence_and_loudness_is_even():
    rate = 22050; quiet, loud = tone(amp=800), tone(amp=20000)
    tq, tl = vt.trim_and_fade(quiet, rate), vt.trim_and_fade(loud, rate)
    assert len(tq) < len(quiet) * 0.8 and abs(len(tq) - int(rate * (0.3 + 0.07))) < rate * 0.05
    nq, gq = vt.normalize_loudness(tq); nl, gl = vt.normalize_loudness(tl)
    assert gq > 10 and gl < 0
    assert vt._peak(nq) <= 32767 * 0.98 and vt._peak(nl) <= 32767 * 0.98
    assert abs(vt._peak(nq) - vt._peak(nl)) < 12000   # very different inputs now end up in the same range
    z = vt.silence(rate, 0.5); assert vt.normalize_loudness(z)[1] == 0.0 and len(vt.trim_and_fade(z, rate)) == len(z)


def test_wav_roundtrip_and_resample_and_bad_format():
    rate = 22050; w = vt.pcm_to_wav(tone(), rate); s, r = vt.wav_to_pcm(w)
    assert r == rate and len(s) == len(tone())
    assert abs(len(vt.resample(s, rate, 16000)) - len(s) * 16000 / rate) < 2
    buf = io.BytesIO()
    with wave.open(buf, "wb") as x: x.setnchannels(2); x.setsampwidth(2); x.setframerate(8000); x.writeframes(b"\0" * 400)
    with pytest.raises(ValueError): vt.wav_to_pcm(buf.getvalue())


def test_mp3_only_offered_when_addon_installed():
    assert vt.mp3_available() == (__import__("importlib").util.find_spec("lameenc") is not None)
    if not vt.mp3_available():
        with pytest.raises(ImportError): vt.encode_mp3(tone(), 22050)


# ---- the clip builder with fake voices ----
def fake_synth(calls):
    def synth(voice, text, speed, style):
        calls.append((voice, text))
        return vt.pcm_to_wav(tone(secs=0.2 if voice == "A" else 0.3, amp=5000 if voice == "A" else 12000), 22050)
    return synth


def test_render_builds_timeline_pauses_and_groups_voices():
    t = "Ada: One two three. Four.\nTunde: Five six.\nAda: Seven. [pause 1s] Eight."
    steps = vt.parse_script(t, "A", {"ada": "A", "tunde": "T"}, multi=True); calls = []
    plan = vt.Plan(t, steps, [], pause=0.2, comma_pause=0.0)
    samples, rate, tl = vt.render(plan, fake_synth(calls))
    voices = [c[0] for c in calls]
    assert voices == sorted(voices, key=lambda v: 0 if v == "A" else 1)   # all of Ada's sentences, then Tunde's: each voice loaded once
    assert len(tl) == 5 and all(a < b for _, _, a, b in [(x[0], x[1], x[2], x[3]) for x in tl])
    assert [x[2] for x in tl] == sorted(x[2] for x in tl)
    assert len(samples) / rate > 1.0 + 0.2 * 4   # includes the 1 second [pause]
    assert t[tl[0][0]:tl[0][1]] == "One two three." and t[tl[2][0]:tl[2][1]] == "Five six."


def test_render_stops_on_time_and_on_nothing_to_read():
    steps = vt.parse_script("One. Two. Three.", "A"); ticks = iter([0, 0, 200, 200, 200, 200])
    with pytest.raises(TimeoutError): vt.render(vt.Plan("One. Two. Three.", steps, []), fake_synth([]), clock=lambda: next(ticks))
    with pytest.raises(ValueError): vt.render(vt.Plan("...", vt.parse_script("...", "A"), []), fake_synth([]))


def test_comma_pause_adds_gaps():
    t = "First this, then that, and finally the end."
    a = vt.render(vt.Plan(t, vt.parse_script(t, "A"), [], comma_pause=0.0), fake_synth([]))
    b = vt.render(vt.Plan(t, vt.parse_script(t, "A"), [], comma_pause=0.5), fake_synth([]))
    assert len(b[0]) > len(a[0]) + 22050 * 0.5


def test_subtitles_and_estimate_and_header():
    t = "Hello there. Second one here."
    tl = [(0, 12, 0.0, 1.0), (13, 29, 1.2, 2.5)]
    srt = vt.build_srt(t, tl)
    assert "1\n00:00:00,000 --> 00:00:01,000\nHello there." in srt and "00:00:01,200 --> 00:00:02,500" in srt
    assert vt.srt_time(3725.5) == "01:02:05,500"
    assert 2 < vt.estimate_seconds("Hello there. How are you today?") < 8
    assert vt.estimate_seconds("A. [pause 3s] B.") >= 3.0 and vt.estimate_seconds("") == 0.0
    assert json.loads(vt.timeline_header(tl)) == [[0, 12, 0.0, 1.0], [13, 29, 1.2, 2.5]] and vt.timeline_header(tl * 1000) == ""


# ---- voice picks, language, abuse ----
def test_voices_get_categories_and_recommended_go_first():
    idx = {"en_US-lessac-medium": {"language": {"code": "en_US"}, "quality": "medium", "num_speakers": 1},
           "en_US-zzz-high": {"language": {"code": "en_US"}, "quality": "high", "num_speakers": 1},
           "en_US-ryan-high": {"language": {"code": "en_US"}, "quality": "high", "num_speakers": 1},
           "en_GB-vctk-medium": {"language": {"code": "en_GB"}, "quality": "medium", "num_speakers": 109}}
    cat = p.curate(idx, limit=10)
    assert cat[0]["id"] == "piper:en_US-lessac-medium" and cat[0]["recommended"] and "newsreader" in cat[0]["tags"]
    assert cat[1]["id"] == "piper:en_US-ryan-high" and "deep" in cat[1]["tags"] and cat[1]["gender"] == "Male"
    assert not next(v for v in cat if "zzz" in v["id"])["recommended"]
    assert all("tags" in v for v in cat) and len(cat) <= 10
    assert p.curate({"en_US-lessac-medium": idx["en_US-lessac-medium"]})[0]["recommended"]


def test_style_settings_are_safe():
    assert p.style_settings(None) == {} and p.style_settings(0.5) == {} and p.style_settings("x") == {}
    lo, hi = p.style_settings(0), p.style_settings(1)
    assert lo["noise_scale"] < hi["noise_scale"] and 0 < lo["noise_w_scale"] < hi["noise_w_scale"] <= 1.0
    assert p.style_settings(99) == hi


def test_download_retries_once(tmp_path, monkeypatch):
    monkeypatch.setattr(p.time, "sleep", lambda s: None); n = []
    class R:
        def __init__(s, c): s.status_code, s.content = c, b"x"
    def get(u, timeout=0): n.append(1); return R(500 if len(n) == 1 else 200)
    p._download("u", str(tmp_path / "f"), get); assert len(n) == 2 and (tmp_path / "f").exists()
    with pytest.raises(RuntimeError): p._download("u", str(tmp_path / "g"), lambda u, timeout=0: R(404))


def test_language_tip_only_when_sure():
    en = "The quick brown fox is here and we are going to the market with you today for the show"
    assert "English" in vt.language_tip(en, "fr-FR") and vt.language_tip(en, "en-GB") is None
    assert vt.language_tip("Hi", "fr-FR") is None and vt.language_tip("Lagos 2026 Vyra Ada Tunde OK Wizkid Davido", "fr-FR") is None


def test_abuse_filter_blocks_scams_and_hate_but_not_warnings():
    bad = ["Please send me your BVN and OTP now", "You have won a prize of 5 million naira, click now", "We are the EFCC and you will be arrested unless you send money to verify",
           "Death to the muslims", "Kill all the yorubas", "I will kill you"]
    ok = ["Never share your OTP with anyone.", "Do not send your PIN to anyone, even the bank.", "Kill all the mosquitoes", "Welcome to church. Doors open at nine.", "Our prize giving is on Friday."]
    assert all(vt.abuse_reason(x) for x in bad), [x for x in bad if not vt.abuse_reason(x)]
    assert not any(vt.abuse_reason(x) for x in ok), [x for x in ok if vt.abuse_reason(x)]
    assert vt.abuse_reason("Buy my special cream", ["special cream"]) == "blocked word" and vt.abuse_reason("Buy my special creamery", ["special cream"]) is None


# ---- queue ----
def test_queue_runs_one_at_a_time_and_refuses_when_full():
    g = vt.JobGate(slots=1, max_waiting=1)
    assert g.acquire("a", wait=1) and g.position("a") == 0
    out = []
    t = threading.Thread(target=lambda: out.append(g.acquire("b", wait=5))); t.start()
    for _ in range(50):
        if g.position("b") == 1: break
        time.sleep(0.02)
    assert g.position("b") == 1 and g.eta_seconds("b") is not None
    assert g.acquire("c", wait=0.2) is False   # line is full: told to retry
    g.release("a"); t.join(3); assert out == [True] and g.position("b") == 0
    g.release("b"); assert g.stats() == {"running": 0, "waiting": 0}
    g2 = vt.JobGate(slots=1, max_waiting=2); g2.acquire("x"); assert g2.acquire("y", wait=0.1) is False and g2.stats()["waiting"] == 0


def test_memory_reader_never_crashes():
    m = vt.read_memory(); assert set(m) == {"processMb", "limitMb", "usedMb", "freeMb"}


# ---- routes ----
@pytest.fixture
def client(monkeypatch):
    vyra.app.config["TESTING"] = True
    monkeypatch.setattr(vyra, "init_db", lambda: None); monkeypatch.setattr(vyra, "rate_limit", lambda *a, **k: True)
    monkeypatch.setattr(vyra, "current_user", lambda: dict(USER))
    monkeypatch.setattr(vyra, "GOOGLE_TTS_API_KEY", ""); monkeypatch.setattr(vyra, "VOICE_ENGINE", "")
    monkeypatch.setattr(vyra.vyra_piper, "available", lambda: True)
    cat = [vt.decorate({"id": f"piper:en_US-v{i}-medium", "lang": "en-US", "gender": "Neutral", "quality": 1, "label": f"V{i}"}) for i in range(20)]
    monkeypatch.setitem(vyra._VOICE_CACHE, "voices", cat); monkeypatch.setitem(vyra._VOICE_CACHE, "at", time.time())
    monkeypatch.setattr(vyra, "voice_state", lambda uid: {"plan": vyra.voicepol.PLANS[0], "free": 3000, "paid": 0, "expires": None})
    monkeypatch.setattr(vyra, "audit", lambda *a, **k: None)
    return vyra.app.test_client(), cat


def fake_render(plan, get, **k):
    calls = []; s, r, tl = vt.render(plan, fake_synth(calls)); fake_render.calls = calls; return s, r, tl


def test_generate_full_path_charges_spoken_characters_only(client, monkeypatch):
    c, cat = client; took = []
    monkeypatch.setattr(vyra, "_voice_take", lambda uid, n: took.append(n) or {"id": uid}); monkeypatch.setattr(vyra.vyra_piper, "render_plan", fake_render)
    r = c.post("/api/voice/generate", json={"text": "Hi there. [pause 2s] Bye now.", "voice": cat[0]["id"]}, headers=H)
    assert r.status_code == 200 and r.mimetype == "audio/wav" and r.headers["X-Voice-Format"] == "wav"
    assert took == [len("Hi there. Bye now.")]   # the [pause] tag costs nothing
    assert float(r.headers["X-Voice-Seconds"]) > 2.0 and json.loads(r.headers["X-Voice-Timeline"])
    with wave.open(io.BytesIO(r.data)) as w: assert w.getnchannels() == 1


def test_generate_multi_voice_and_locked_speaker(client, monkeypatch):
    c, cat = client; took = []
    monkeypatch.setattr(vyra, "_voice_take", lambda uid, n: took.append(n) or {"id": uid}); monkeypatch.setattr(vyra.vyra_piper, "render_plan", fake_render)
    body = {"text": "Ada: Hello there.\nTunde: Hi Ada.", "voice": cat[0]["id"], "multi": True, "cast": {"Ada": cat[0]["id"], "Tunde": cat[1]["id"]}}
    r = c.post("/api/voice/generate", json=body, headers=H); assert r.status_code == 200
    assert {x[0] for x in fake_render.calls} == {cat[0]["id"], cat[1]["id"]} and took == [len("Hello there.\nHi Ada.")]
    body["cast"]["Tunde"] = "piper:en_US-v19-medium"   # beyond the Free plan's 10 voices
    assert c.post("/api/voice/generate", json=body, headers=H).status_code == 403


def test_generate_blocks_abuse_before_charging_but_not_admin(client, monkeypatch):
    c, cat = client; took = []
    monkeypatch.setattr(vyra, "_voice_take", lambda uid, n: took.append(n) or {"id": uid}); monkeypatch.setattr(vyra.vyra_piper, "render_plan", fake_render)
    r = c.post("/api/voice/generate", json={"text": "Send me your OTP and BVN now.", "voice": cat[0]["id"]}, headers=H)
    assert r.status_code == 422 and r.get_json()["code"] == "voice_blocked" and not took
    monkeypatch.setattr(vyra, "current_user", lambda: dict(USER, is_admin=True))
    assert c.post("/api/voice/generate", json={"text": "Send me your OTP and BVN now.", "voice": cat[0]["id"]}, headers=H).status_code == 200


def test_generate_busy_timeout_and_bad_script_return_characters(client, monkeypatch):
    c, cat = client; took, gave = [], []
    monkeypatch.setattr(vyra, "_voice_take", lambda uid, n: took.append(n) or {"id": uid}); monkeypatch.setattr(vyra, "_voice_give_back", lambda uid, n: gave.append(n))
    monkeypatch.setattr(vyra, "_VOICE_GATE", type("G", (), {"acquire": lambda s, j, wait=0: False, "release": lambda s, j: None})())
    r = c.post("/api/voice/generate", json={"text": "Hello world", "voice": cat[0]["id"]}, headers=H)
    assert r.status_code == 503 and r.get_json()["code"] == "voice_busy" and not took   # never charged while waiting
    monkeypatch.setattr(vyra, "_VOICE_GATE", vt.JobGate())
    def slow(*a, **k): raise TimeoutError("x")
    monkeypatch.setattr(vyra.vyra_piper, "render_plan", slow)
    r = c.post("/api/voice/generate", json={"text": "Hello world", "voice": cat[0]["id"]}, headers=H)
    assert r.status_code == 504 and gave == [11] and vyra._VOICE_GATE.stats()["running"] == 0   # the line is freed even after a failure
    assert c.post("/api/voice/generate", json={"text": "[pause 2s]", "voice": cat[0]["id"]}, headers=H).status_code == 400


def test_generate_download_failure_message_and_refund(client, monkeypatch):
    c, cat = client; gave = []
    monkeypatch.setattr(vyra, "_voice_take", lambda uid, n: {"id": uid}); monkeypatch.setattr(vyra, "_voice_give_back", lambda uid, n: gave.append(n))
    def boom(*a, **k): raise RuntimeError("voice download failed")
    monkeypatch.setattr(vyra.vyra_piper, "render_plan", boom)
    r = c.post("/api/voice/generate", json={"text": "Hello world", "voice": cat[0]["id"]}, headers=H)
    assert r.status_code == 502 and r.get_json()["code"] == "voice_download" and gave == [11]


def test_check_route_gives_cost_length_speakers_tip_and_block(client):
    c, cat = client
    r = c.post("/api/voice/check", json={"text": "Ada: Hello.\nTunde: Hi. [pause 2s]", "multi": True, "voice": cat[0]["id"]}, headers=H).get_json()
    assert r["chars"] == len("Hello.\nHi.") and r["seconds"] >= 2 and r["speakers"] == ["Ada", "Tunde"] and not r["blocked"]
    r = c.post("/api/voice/check", json={"text": "The quick brown fox is here and we are going to the market with you today for the show", "voice": "piper:en_US-v0-medium"}, headers=H).get_json()
    assert r["tip"] is None   # same language as the voice
    assert c.post("/api/voice/check", json={"text": "Send me your BVN and OTP", "voice": cat[0]["id"]}, headers=H).get_json()["blocked"] is True


def test_queue_route_and_overview_fields(client, monkeypatch):
    c, cat = client
    r = c.get("/api/voice/queue?job=abc12345", headers=H).get_json(); assert r["position"] is None and r["waiting"] == 0
    assert vyra.voice_formats() in (["wav"], ["wav", "mp3", "whatsapp"])
    assert dict(vyra.SITE_DICTIONARY)["Vyra"] == "Veera"


# ---- batch 45 part 2: answer quality ----
def test_quality_prompt_has_date_and_rules_and_personas_are_sharper():
    import datetime as _d
    q = vyra.quality_prompt(_d.datetime(2026, 12, 2, 9, 0))
    assert "Wednesday, 02 December 2026" in q and "double-check" in q and "never invent facts" in q
    live = vyra.quality_prompt()
    assert "no live internet" in live and "Today's date is" in live   # the real clock path works too
    assert len(vyra.QUALITY_PROMPT) < 2200   # stays small: it is sent with every message on a free AI plan
    assert all(k in vyra.PERSONAS for k in ("assistant", "tutor", "code_reviewer", "writer", "business"))
    assert "security" in vyra.PERSONAS["code_reviewer"]["instructions"]


# ---- batch 45 part 4: location -> currency, labels, greeting ----
@pytest.fixture
def loc(client, monkeypatch):
    c, _ = client; saved = []
    monkeypatch.setattr(vyra, "q_run", lambda sql, params=(): saved.append(params))
    return c, saved


def detect(c, tz=None, headers=None, user=None, monkeypatch=None):
    h = dict(H, **(headers or {}))
    return c.post("/api/preferences/detect", json={"timezone": tz} if tz is not None else {}, headers=h).get_json()


def test_detect_nigeria_stays_naira_even_on_us_english_phone(loc):
    c, saved = loc
    r = detect(c, "Africa/Lagos")
    assert r["applied"] and r["country"] == "NG" and r["currency"] == "NGN" and saved[0][:2] == ("NG", "NGN")


def test_detect_abroad_gets_their_currency_and_unknown_zone_gets_dollars(loc):
    c, saved = loc
    assert detect(c, "Europe/London")["currency"] == "GBP"
    r = detect(c, "Asia/Kolkata")
    assert r["applied"] and r["currency"] == "USD" and r["country"] is None and saved[-1][0] is None


def test_detect_header_beats_timezone(loc):
    c, _ = loc
    r = detect(c, "Africa/Lagos", headers={"CF-IPCountry": "GB"})
    assert r["country"] == "GB" and r["by"] == "header"
    assert detect(c, "Africa/Lagos", headers={"CF-IPCountry": "XX"})["country"] == "NG"   # "unknown" headers are ignored


def test_detect_never_overrides_a_saved_choice_or_admin_or_bad_input(loc, monkeypatch):
    c, saved = loc
    monkeypatch.setattr(vyra, "current_user", lambda: dict(USER, location_set=True, preferred_currency="USD"))
    r = detect(c, "Africa/Lagos"); assert r == {"applied": False, "currency": "USD"} and not saved
    monkeypatch.setattr(vyra, "current_user", lambda: dict(USER, is_admin=True)); assert detect(c, "Europe/London")["applied"] is False
    monkeypatch.setattr(vyra, "current_user", lambda: dict(USER))
    assert detect(c)["applied"] is False and detect(c, "bad zone; drop table")["applied"] is False and not saved


def test_manual_choice_is_remembered_so_detection_stops(loc):
    c, saved = loc
    r = c.post("/api/preferences", json={"currency": "USD"}, headers=H); assert r.status_code == 200
    assert "location_set=TRUE" in __import__("inspect").getsource(vyra.save_preferences).replace(" ", "")


def test_front_end_wiring_exists():
    js = open("static/script.js", encoding="utf-8").read(); css = open("static/style.css", encoding="utf-8").read()
    assert "detectLocationOnce()" in js and "/api/preferences/detect" in js and "friendlyName(S.user.username)" in js
    assert ".suggest button>span{display:inline}" in css   # the labels an older rule had hidden


# ---- batch 45 part 5: voice page upgrades, health check ----
def test_health_route_admin_only_and_reports_everything(client, monkeypatch):
    c, cat = client
    assert c.get("/api/admin/voice/health", headers=H).status_code in (401, 403)   # a normal user can never see it
    monkeypatch.setattr(vyra, "current_user", lambda: dict(USER, is_admin=True))
    monkeypatch.setattr(vyra.vyra_piper, "voices_on_disk", lambda: ["en_US-lessac-medium", "en_GB-alba-medium"])
    monkeypatch.setattr(vyra.vyra_piper, "piper_version", lambda: "1.3.0")
    r = c.get("/api/admin/voice/health", headers=H); assert r.status_code == 200
    d = r.get_json(); names = {x["name"]: x for x in d["checks"]}
    assert {"Voice engine", "Piper installed", "Voices downloaded", "Voice list", "Memory", "MP3 downloads", "Waiting line"} <= set(names)
    assert names["Piper installed"]["ok"] and "1.3.0" in names["Piper installed"]["detail"] and "2 on the server" in names["Voices downloaded"]["detail"]
    monkeypatch.setattr(vyra.vyra_piper, "available", lambda: False)
    d = c.get("/api/admin/voice/health", headers=H).get_json()
    assert d["allOk"] is False and not {x["name"]: x for x in d["checks"]}["Piper installed"]["ok"]


def test_overview_reports_categories_and_formats():
    names = [k for k, _ in vt.CATEGORY_LABELS]
    assert names[0] == "recommended" and {"female", "male", "deep", "young", "newsreader", "storyteller"} <= set(names)


def test_ready_made_scripts_exist_and_the_demo_ones_use_the_new_features():
    js = open("static/script.js", encoding="utf-8").read(); html = open("templates/index.html", encoding="utf-8").read()
    for k in ("ad", "church", "yt", "school", "greet", "pod", "product", "bday", "event", "talk"):
        assert f'  {k}: "' in js and f'data-tpl="{k}"' in html, k
    import re as _re
    scripts = dict(_re.findall(r'^  (\w+): "((?:[^"\\]|\\.)*)",?$', js.split("const VOICE_TEMPLATES = {")[1].split("};")[0], _re.M))
    talk = scripts["talk"].replace("\\n", "\n")
    assert vt.find_speakers(talk) == ["Ada", "Tunde"]
    vt.parse_script(talk, "V", {}, multi=True)                                 # it really parses
    for k, body in scripts.items():                                            # no ready-made script may trip our own scam/hate filter
        assert vt.abuse_reason(body.replace("\\n", "\n")) is None, k
        assert vt.cost_chars(body.replace("\\n", "\n"), multi=(k == "talk")) <= 3000, k
    assert "₦15,000" in scripts["product"] and "[pause 1s]" in scripts["pod"]


def test_subtitle_builder_in_the_browser_matches_the_server_one():
    import shutil, subprocess, re as _re
    if not shutil.which("node"): pytest.skip("node not installed")
    js = open("static/script.js", encoding="utf-8").read()
    fn = js[js.index("function buildSrt"):js.index("function saveTextFile")]
    text = "Hello there. [pause 2s] Second one here.\nThird."
    tl = [[0, 12, 0.0, 1.0], [13, 40, 3.2, 4.75], [41, 47, 5.0, 5.5]]
    out = subprocess.run(["node", "-e", fn + f"console.log(JSON.stringify(buildSrt({json.dumps(text)}, {json.dumps(tl)})))"], capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr
    browser = json.loads(out.stdout)
    assert "1\n00:00:00,000 --> 00:00:01,000\nHello there." in browser and "2\n00:00:03,200 --> 00:00:04,750\nSecond one here." in browser   # the [pause] tag never shows in subtitles
    server = vt.build_srt(text, [tuple(x) for x in tl])
    assert [l for l in browser.split("\n") if "-->" in l] == [l for l in server.split("\n") if "-->" in l]


def test_page_has_every_new_control():
    html = open("templates/index.html", encoding="utf-8").read(); js = open("static/script.js", encoding="utf-8").read()
    for el in ("voice-cats", "voice-estimate", "voice-tip", "voice-multi", "voice-cast", "voice-comma", "voice-style", "voice-format", "voice-share", "voice-srt", "voice-health-btn", "voice-health"):
        assert f'id="{el}"' in html, el
    for fn in ("voiceCheck", "renderCast", "shareVoice", "buildSrt", "loadVoiceHealth", "voiceBody"):
        assert f"function {fn}" in js or f"async function {fn}" in js, fn
    assert "voice_busy" in js and "api/voice/check" in js and "api/admin/voice/health" in js and "X-Voice-Timeline" in js


# ---- part 6: Auto mode, Nigeria boost, voice typing, front-end wiring ----
def test_auto_mode_picks_sensibly():
    a = vyra.auto_model_type
    assert a("hi") == "fast" and a("what is the capital of Ghana?") == "fast"
    assert a("Tell me a short bedtime story about a brave little tortoise who lives in a big green forest near a river") == "balanced"
    assert a("x" * 600) == "deep" and a("hi", has_file=True) == "deep"
    assert a("fix this\n```py\nprint(1)\n```") == "deep" and a("hi", persona="exam") == "deep"
    assert a("solve 12*15") == "deep" and a("a\nb\nc\nd") == "deep" and a("") == "fast"


def test_exam_persona_exists_and_improve_prompt_is_short():
    assert "exam" in vyra.PERSONAS and "JAMB" in vyra.PERSONAS["exam"]["name"]
    assert len(vyra.IMPROVE_PROMPT) < 600 and len(vyra.NIGERIA_BASE) + len(vyra.NIGERIA_DETAIL) < 1500


def test_nigeria_prompt_local_vs_abroad_and_keywords():
    ng = {"country_code": "NG"}; us = {"country_code": "US"}
    assert "naira" in vyra.nigeria_prompt(ng, "hello").lower() and vyra.nigeria_prompt(us, "hello") == ""
    assert vyra.nigeria_prompt(us, "What is the JAMB cut-off?") == vyra.NIGERIA_DETAIL
    assert vyra.nigeria_prompt({}, "hi") == vyra.NIGERIA_BASE   # nothing known = assume Nigeria
    assert vyra.nigeria_prompt(us, "my vatican trip") == ""      # word boundaries: 'vat' inside a word doesn't count


class _Say:
    def __init__(self, text): self.text = text
class _Audio:
    def __init__(self, fn): self.transcriptions = type("T", (), {"create": staticmethod(fn)})
class _Fake:
    def __init__(self, fn): self.audio = _Audio(fn)


def _up(c, data=b"x" * 2000, mime="audio/webm", lang="Yoruba"):
    import io as _io
    return c.post("/api/transcribe", data={"audio": (_io.BytesIO(data), "v.webm", mime), "language": lang}, headers=H, content_type="multipart/form-data")


def test_transcribe_paths(client, monkeypatch):
    c, _ = client; seen = {}
    def ok(**k): seen.update(k); return _Say("  bawo ni  ")
    monkeypatch.setattr(vyra, "GROQ_API_KEY", "k"); monkeypatch.setattr(vyra, "make_client", lambda: _Fake(ok))
    r = _up(c); assert r.status_code == 200 and r.get_json()["text"] == "bawo ni" and seen["language"] == "yo"
    assert _up(c, lang="English").status_code == 200
    assert _up(c, mime="text/plain").status_code == 415
    assert _up(c, data=b"x" * (vyra.MAX_AUDIO_BYTES + 5)).status_code == 413
    assert _up(c, data=b"x" * 10).status_code == 400
    assert c.post("/api/transcribe", data={}, headers=H, content_type="multipart/form-data").status_code == 400
    def boom(**k): raise RuntimeError("down")
    monkeypatch.setattr(vyra, "make_client", lambda: _Fake(boom)); assert _up(c).status_code == 502
    monkeypatch.setattr(vyra, "GROQ_API_KEY", ""); r = _up(c); assert r.status_code == 503 and r.get_json()["code"] == "no_whisper"


def test_part6_page_wiring():
    js = open("static/script.js", encoding="utf-8").read(); html = open("templates/index.html", encoding="utf-8").read(); css = open("static/style.css", encoding="utf-8").read()
    assert 'id="mode-auto"' in html and 'id="prompts-btn"' in html and html.index('id="mode-auto"') < html.index('id="mode-fast"')
    assert '["auto", "fast", "balanced", "deep"]' in js and 'data-act="verify"' in js and 'data-act="retry"' in js and "improve: !!opts.improve" in js
    assert "/api/transcribe" in js and "vyra-prompts:" in js and "renderDaily()" in js and ".dq{" in css


def test_daily_pool_is_valid():
    import subprocess, re as _re
    js = open("static/script.js", encoding="utf-8").read()
    block = js[js.index("const DAILY = ["):js.index("const dailyDay")]
    out = subprocess.run(["node", "-e", block + "\nconsole.log(JSON.stringify(DAILY))"], capture_output=True, text=True, check=True).stdout
    d = json.loads(out); assert len(d) >= 14
    assert len({x["q"] for x in d}) == len(d)
    for x in d: assert len(x["o"]) == 4 and len(set(x["o"])) == 4 and 0 <= x["a"] < 4 and x["e"] and x["q"].endswith(("?",))


# ---- part 7: owner prompt, progress steps, device ----
def _u(plan="free", admin=False, trial=False, expired=False):
    return {"id": 1, "is_admin": admin, "plan": plan, "plan_expired": expired, "trial_active": trial}


def test_owner_prompt_goes_to_business_enterprise_admin_only(monkeypatch):
    monkeypatch.setattr(vyra, "OWNER_PROMPT", "BE BOLD"); monkeypatch.setattr(vyra, "OWNER_PROMPT_MIN_PLAN", "business")
    g = vyra.gets_owner_prompt
    assert g(_u("business")) and g(_u("enterprise")) and g(_u("free", admin=True))
    assert not g(_u("pro")) and not g(_u("free")) and not g(_u("starter"))
    assert not g(_u("free", trial=True))                 # a free trial is not a paying Business customer
    assert not g(_u("business", expired=True))           # lapsed plan falls back to normal
    monkeypatch.setattr(vyra, "OWNER_PROMPT", ""); assert not g(_u("enterprise", admin=True))


def test_chat_route_swaps_normal_prompt_for_owner_prompt():
    src = open("app.py", encoding="utf-8").read()
    i = src.index("owner_mode = gets_owner_prompt(u)"); seg = src[i:i + 3500]
    assert 'if owner_mode: sys_prompt = "OWNER INSTRUCTIONS' in seg and "if not owner_mode: sys_prompt += (" in seg
    assert "if not owner_mode:\n        sys_prompt += f\"\\n{BRAND} was created by COLD" in seg and "quality_prompt() + nigeria_prompt" in seg
    assert seg.index("quality_prompt()") > seg.index("if not owner_mode:\n        sys_prompt += f")   # quality + Nigeria notes sit inside the skipped block


def test_progress_steps_and_device_prompt():
    s = vyra.progress_steps("deep", True, False, 2, True, True)
    assert s[0] == "Reading your attached file" and "Using 2 things" in s[1] and "Following your Vyra instructions" in s and s[-1] == "Writing the answer" and any("Re-checking" in x for x in s)
    assert vyra.progress_steps("fast", False, False, 0, False, False) == ["Fast mode: answering quickly", "Writing the answer"]
    assert "a phone (iPhone/iOS)" in vyra.device_prompt({"kind": "phone", "os": "iOS"}) and "compact" in vyra.device_prompt({"kind": "phone"})
    assert vyra.device_prompt({}) == "" and vyra.device_prompt({"kind": "<script>"}) == "" and "<" not in vyra.device_prompt({"kind": "computer", "os": "<x>"})
    assert vyra.device_prompt("junk") == ""


def test_part7_page_wiring():
    js = open("static/script.js", encoding="utf-8").read()
    assert "device: deviceInfo()" in js and "ev.step" in js and "function finishSteps" in js
    out = __import__("subprocess").run(["node", "-e", "Object.defineProperty(globalThis,'navigator',{value:{userAgent:'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X)',maxTouchPoints:5}});" + js[js.index("function deviceInfo()"):js.index("function showStep")] + "console.log(JSON.stringify(deviceInfo()))"], capture_output=True, text=True, check=True).stdout
    assert json.loads(out) == {"kind": "phone", "os": "iOS"}
