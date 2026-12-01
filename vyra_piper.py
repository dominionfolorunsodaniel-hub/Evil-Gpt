"""Free voice engine for Voice Studio: Piper (open source, runs on your own server, no key, no per-character cost).

Voice files come from the public Piper voice library and are downloaded the first time a voice is used.
The heavy part (the `piper` package) is imported lazily, so the site still starts if it is not installed.
"""
import io
import os
import re
import threading
import time
import wave

import vyra_voicetools as vt

HF_BASE = "https://huggingface.co/rhasspy/piper-voices/resolve/main/"
VOICES_JSON_URL = HF_BASE + "voices.json"
VOICE_DIR = os.environ.get("VOICE_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "voices")   # inside the project, so voices fetched at build time survive restarts
MAX_TEXT_CHARS = int(os.environ.get("PIPER_MAX_TEXT", "3000") or 3000)   # long texts are read sentence by sentence and joined; the time budget below is the real safety net
TIME_BUDGET_SECONDS = 90       # a request is stopped before the server's 120 second limit would kill the whole worker
SPEAKERS_PER_MODEL = 12        # multi-speaker models (many people in one file) contribute this many voices each

_NAME_RE = re.compile(r"^[a-z]{2,3}_[A-Z]{2}-[a-z0-9_]+-(?:x_low|low|medium|high)$")
_ID_RE = re.compile(r"^piper:([A-Za-z0-9_\-]+)(?:#(\d{1,4}))?$")
_QUALITY_RANK = {"high": 0, "medium": 1, "low": 2, "x_low": 3}
_DROP_QUALITY = {"x_low"}   # these sound poor, so they are never offered
_LANG_ORDER = ("en_US", "en_GB", "en_NG", "en_IN", "en_AU", "fr_FR", "es_ES", "es_MX", "de_DE", "pt_BR", "ar_JO", "hi_IN", "sw_CD")
_lock = threading.Lock()
_loaded = {"name": None, "voice": None}   # one voice kept in memory per worker (each is roughly 60 MB)


def available():
    try:
        import piper  # noqa: F401
        return True
    except Exception:
        return False


def parse_id(voice_id):
    """'piper:en_US-lessac-medium' or 'piper:en_GB-vctk-medium#12' -> (name, speaker or None). None if it is not a safe, well formed id."""
    m = _ID_RE.match(voice_id or "")
    if not m or not _NAME_RE.match(m.group(1)): return None
    return m.group(1), (int(m.group(2)) if m.group(2) is not None else None)


def curate(voices_json, limit=150):
    """Turns the library index into our voice list, best first: English first, higher quality first, stable order."""
    rows = []
    for name, info in (voices_json or {}).items():
        if not _NAME_RE.match(name or ""): continue
        lang = (info.get("language") or {}).get("code") or name.split("-")[0]
        quality = info.get("quality") or name.rsplit("-", 1)[-1]
        if quality in _DROP_QUALITY: continue
        speakers = int(info.get("num_speakers") or 1)
        rows.append((name, lang, quality, speakers))
    rows.sort(key=lambda r: (0 if r[1].startswith("en") else 1, _LANG_ORDER.index(r[1]) if r[1] in _LANG_ORDER else len(_LANG_ORDER), _QUALITY_RANK.get(r[2], 4), r[0]))
    out = []
    for name, lang, quality, speakers in rows:
        base = name.split("-")[1] if name.count("-") >= 2 else name
        if speakers <= 1:
            out.append({"id": f"piper:{name}", "lang": lang.replace("_", "-"), "gender": "Neutral", "quality": _QUALITY_RANK.get(quality, 4), "label": f"{base.title()} ({quality})"})
        else:
            for s in range(min(speakers, SPEAKERS_PER_MODEL)):
                out.append({"id": f"piper:{name}#{s}", "lang": lang.replace("_", "-"), "gender": "Neutral", "quality": _QUALITY_RANK.get(quality, 4), "label": f"{base.title()} {s + 1} ({quality})"})
    out = [vt.decorate(v) for v in out]
    top = vt.recommended_first([v for v in out if v["recommended"]])   # the hand-picked voices always make the list, best first
    rest = [v for v in out if not v["recommended"]]
    return top[:limit] + _spread(rest, max(0, limit - len(top)))


def _spread(voices, limit):
    """Take up to `limit`, but never let one huge multi-speaker model crowd out everything else: at most 2 per model name per pass."""
    picked, count = [], {}
    for pass_cap in (2, 6, 10**6):
        for v in voices:
            if len(picked) >= limit: return picked
            key = v["id"].split("#")[0]
            if v in picked or count.get(key, 0) >= pass_cap: continue
            picked.append(v); count[key] = count.get(key, 0) + 1
    return picked


def _paths(name):
    d = os.path.join(VOICE_DIR, name)
    return d, os.path.join(d, name + ".onnx"), os.path.join(d, name + ".onnx.json")


def _rel(name):
    lang, rest = name.split("-", 1)           # en_US, lessac-medium
    voice, quality = rest.rsplit("-", 1)
    return f"{lang.split('_')[0]}/{lang}/{voice}/{quality}/{name}"


def _download(url, dest, http_get, retries=1, delay=0.8):
    """Fetches one voice file. Tries again once after a short wait, because the public library sometimes answers slowly the first time."""
    r = None
    for attempt in range(retries + 1):
        try: r = http_get(url, timeout=120)
        except Exception: r = None
        if r is not None and r.status_code == 200 and r.content: break
        if attempt < retries: time.sleep(delay)
    if r is None or r.status_code != 200 or not r.content: raise RuntimeError("voice download failed")
    tmp = dest + ".part"
    with open(tmp, "wb") as f: f.write(r.content)
    os.replace(tmp, dest)


def ensure_files(name, http_get):
    global VOICE_DIR
    try: os.makedirs(os.path.join(VOICE_DIR, name), exist_ok=True)
    except OSError: VOICE_DIR = "/tmp/vyra-voices"; os.makedirs(os.path.join(VOICE_DIR, name), exist_ok=True)   # project folder not writable: use temporary storage
    d, onnx, cfg = _paths(name)
    if not os.path.exists(onnx): _download(HF_BASE + _rel(name) + ".onnx", onnx, http_get)
    if not os.path.exists(cfg): _download(HF_BASE + _rel(name) + ".onnx.json", cfg, http_get)
    return onnx


def cached_preview(voice_id, text, http_get, loader=None):
    """The short 'this is my voice' sample. Made once per voice, then served from disk, so repeated taps cost nothing."""
    parsed = parse_id(voice_id)
    if not parsed: raise ValueError("bad voice id")
    name, speaker = parsed
    d = os.path.join(VOICE_DIR, "previews")
    try: os.makedirs(d, exist_ok=True)
    except OSError: d = "/tmp/vyra-voices/previews"; os.makedirs(d, exist_ok=True)
    path = os.path.join(d, f"{name}{'' if speaker is None else '_' + str(speaker)}.wav")
    if os.path.exists(path):
        with open(path, "rb") as f: return f.read()
    audio = synthesize(voice_id, text, 1.0, http_get, loader)
    tmp = path + ".part"
    with open(tmp, "wb") as f: f.write(audio)
    os.replace(tmp, path)
    return audio


# ---- reading text naturally ---------------------------------------------------------------------------------------------------
_EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200d]")
_ABBR = (("e.g.", "for example"), ("i.e.", "that is"), ("etc.", "etcetera"), ("vs.", "versus"), ("Mr.", "Mister"), ("Mrs.", "Missus"), ("Dr.", "Doctor"), ("No.", "Number"))


def clean_text(text):
    """Makes written text easier to read aloud: money and percent in words, no symbols or emojis, one space between words."""
    t = str(text or "")
    t = _EMOJI.sub(" ", t)
    t = re.sub(r"[₦]\s?([0-9][0-9,\.]*)", r"\1 naira", t)
    t = re.sub(r"\$\s?([0-9][0-9,\.]*)", r"\1 dollars", t)
    t = re.sub(r"£\s?([0-9][0-9,\.]*)", r"\1 pounds", t)
    t = re.sub(r"([0-9])\s?%", r"\1 percent", t)
    t = t.replace("&", " and ").replace("@", " at ").replace("+", " plus ")
    for a, b in _ABBR: t = t.replace(a, b)
    t = re.sub(r"https?://\S+", " link ", t)
    t = re.sub(r"[*#_`~^|<>{}\[\]\\]", " ", t)
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip()


_SENT = re.compile(r"(?<=[.!?…])\s+|\n+")


def split_pieces(text):
    """[(sentence, 'sentence' | 'paragraph')]: where the voice should pause longer (after a blank line) or shorter (after a sentence)."""
    pieces = []
    for para in re.split(r"\n\s*\n", text):
        sents = [x.strip() for x in _SENT.split(para) if x and x.strip()]
        for i, snt in enumerate(sents):
            while len(snt) > 400:   # very long run-on: cut at a comma or space so one piece never takes too long
                cut = max(snt.rfind(", ", 0, 400), snt.rfind(" ", 0, 400)); cut = cut if cut > 100 else 400
                pieces.append((snt[:cut].strip(), "sentence")); snt = snt[cut:].strip(" ,")
            if snt: pieces.append((snt, "paragraph" if i == len(sents) - 1 else "sentence"))
    return pieces


def _read_wav(data):
    with wave.open(io.BytesIO(data), "rb") as w: return w.getparams(), w.readframes(w.getnframes())


def synthesize_long(voice_id, text, speed, pause, http_get, loader=None, budget=TIME_BUDGET_SECONDS, clock=time.monotonic):
    """Reads any length of text sentence by sentence with natural pauses and returns one WAV. Stops (raising) if it would run out of time."""
    pieces = split_pieces(clean_text(text))
    if not pieces: raise ValueError("nothing to read")
    pause = min(1.5, max(0.0, float(pause)))
    start, parts, params = clock(), [], None
    for snt, kind in pieces:
        if clock() - start > budget: raise TimeoutError("this text took too long to read")
        p, frames = _read_wav(synthesize(voice_id, snt, speed, http_get, loader))
        if params is None: params = p
        parts.append((frames, kind))
    width, rate, chans = params.sampwidth, params.framerate, params.nchannels
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(chans); w.setsampwidth(width); w.setframerate(rate)
        for i, (frames, kind) in enumerate(parts):
            w.writeframes(frames)
            if i < len(parts) - 1:
                secs = pause * (2.2 if kind == "paragraph" else 1.0)
                w.writeframes(b"\x00" * (int(rate * secs) * width * chans))
    return out.getvalue()


def style_settings(style):
    """Voice style 0 (steady) .. 1 (expressive) -> Piper's own noise settings. None (or about the middle) means: leave the voice exactly as its maker set it."""
    try: st = float(style)
    except (TypeError, ValueError): return {}
    st = min(1.0, max(0.0, st))
    if abs(st - 0.5) < 0.03: return {}
    return {"noise_scale": round(0.30 + 0.60 * st, 3), "noise_w_scale": round(0.45 + 0.55 * st, 3)}


def synthesize(voice_id, text, speed, http_get, loader=None, style=None):
    """Returns WAV bytes. `loader` exists so tests can run without the real piper package. `style` is the steady/expressive setting."""
    parsed = parse_id(voice_id)
    if not parsed: raise ValueError("bad voice id")
    name, speaker = parsed
    onnx = ensure_files(name, http_get)
    with _lock:   # one clip at a time per worker keeps memory and CPU in check on a small server
        if _loaded["name"] != name:
            _loaded["voice"] = None
            import gc; gc.collect()   # hand the old voice's memory back before loading the next one
            if loader is None:
                from piper import PiperVoice
                loader = PiperVoice.load
            _loaded["voice"], _loaded["name"] = loader(onnx), name
        voice = _loaded["voice"]
        buf = io.BytesIO()
        length_scale = 1.0 / min(2.0, max(0.5, float(speed)))
        try:
            from piper import SynthesisConfig
            try: cfg = SynthesisConfig(length_scale=length_scale, speaker_id=speaker, **style_settings(style))
            except TypeError: cfg = SynthesisConfig(length_scale=length_scale, speaker_id=speaker)   # an older Piper without these settings: ignore the style slider
        except Exception:
            cfg = None
        with wave.open(buf, "wb") as wf:
            voice.synthesize_wav(text, wf, syn_config=cfg) if cfg is not None else voice.synthesize_wav(text, wf)
        return buf.getvalue()


# ---- batch 45: the full clip builder (numbers, pauses, speakers, trimmed and evenly loud) -----------------------------------------
def render_plan(plan, http_get, loader=None, budget=TIME_BUDGET_SECONDS):
    """Plan (see vyra_voicetools.Plan) -> (samples, sample rate, timeline). One voice is in memory at a time; sentences are grouped by voice."""
    def synth(voice, text, speed, style): return synthesize(voice, text, speed, http_get, loader, style=style)
    return vt.render(plan, synth, budget=budget)


def voices_on_disk():
    """Names of voices already downloaded (both files present)."""
    out = []
    try:
        for name in sorted(os.listdir(VOICE_DIR)):
            d = os.path.join(VOICE_DIR, name)
            if os.path.isfile(os.path.join(d, name + ".onnx")) and os.path.isfile(os.path.join(d, name + ".onnx.json")): out.append(name)
    except OSError: pass
    return out


def piper_version():
    try:
        from importlib.metadata import version
        return version("piper-tts")
    except Exception:
        return None
