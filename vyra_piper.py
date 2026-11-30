"""Free voice engine for Voice Studio: Piper (open source, runs on your own server, no key, no per-character cost).

Voice files come from the public Piper voice library and are downloaded the first time a voice is used.
The heavy part (the `piper` package) is imported lazily, so the site still starts if it is not installed.
"""
import io
import os
import re
import threading
import wave

HF_BASE = "https://huggingface.co/rhasspy/piper-voices/resolve/main/"
VOICES_JSON_URL = HF_BASE + "voices.json"
VOICE_DIR = os.environ.get("VOICE_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "voices")   # inside the project, so voices fetched at build time survive restarts
MAX_TEXT_CHARS = 2000          # keeps a clip well inside the server's time limit
SPEAKERS_PER_MODEL = 12        # multi-speaker models (many people in one file) contribute this many voices each

_NAME_RE = re.compile(r"^[a-z]{2,3}_[A-Z]{2}-[a-z0-9_]+-(?:x_low|low|medium|high)$")
_ID_RE = re.compile(r"^piper:([A-Za-z0-9_\-]+)(?:#(\d{1,4}))?$")
_QUALITY_RANK = {"high": 0, "medium": 1, "low": 2, "x_low": 3}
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
    return _spread(out, limit)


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


def _download(url, dest, http_get):
    r = http_get(url, timeout=120)
    if r.status_code != 200 or not r.content: raise RuntimeError("voice download failed")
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


def synthesize(voice_id, text, speed, http_get, loader=None):
    """Returns WAV bytes. `loader` exists so tests can run without the real piper package."""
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
            cfg = SynthesisConfig(length_scale=length_scale, speaker_id=speaker)
        except Exception:
            cfg = None
        with wave.open(buf, "wb") as wf:
            voice.synthesize_wav(text, wf, syn_config=cfg) if cfg is not None else voice.synthesize_wav(text, wf)
        return buf.getvalue()
