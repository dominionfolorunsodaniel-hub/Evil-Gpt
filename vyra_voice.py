"""Voice Studio rules: plans, free allowance, which voices each plan gets. Pure Python (no database, no network) so it can be unit tested.

Prices are in naira. Plan prices are set so a plan costs roughly 3x what the voice provider charges for the same characters.
Change PLANS here (or override prices with the VOICE_PRICE_MULTIPLIER env var in app.py) without touching the routes.
"""
from datetime import datetime, timezone

FREE_MONTHLY_CHARS = 3000
FREE_VOICES = 10
MAX_TEXT_CHARS = 4500   # Google accepts 5000 bytes; leave room for multi-byte characters
MAX_TEXT_BYTES = 4800
PLAN_DAYS = 30
PACK = {"chars": 15000, "price_ngn": 2000}   # top-up pack: characters never expire

# order matters: the list index is the plan's rank
PLANS = [
    {"key": "free",     "name": "Free",     "price_ngn": 0,      "chars": FREE_MONTHLY_CHARS, "voices": FREE_VOICES, "custom_voices": 0,  "commercial": False},
    {"key": "starter",  "name": "Starter",  "price_ngn": 3000,   "chars": 25000,              "voices": 30,          "custom_voices": 0,  "commercial": False},
    {"key": "plus",     "name": "Plus",     "price_ngn": 6000,   "chars": 50000,              "voices": 60,          "custom_voices": 0,  "commercial": False},
    {"key": "creator",  "name": "Creator",  "price_ngn": 12000,  "chars": 100000,             "voices": 100,         "custom_voices": 1,  "commercial": False},
    {"key": "pro",      "name": "Pro",      "price_ngn": 25000,  "chars": 200000,             "voices": 150,         "custom_voices": 3,  "commercial": True},
    {"key": "studio",   "name": "Studio",   "price_ngn": 50000,  "chars": 450000,             "voices": 150,         "custom_voices": 10, "commercial": True},
    {"key": "business", "name": "Business", "price_ngn": 100000, "chars": 900000,             "voices": 150,         "custom_voices": 25, "commercial": True},
]
PLAN_BY_KEY = {p["key"]: p for p in PLANS}
CATALOG_SIZE = 150


def plan_rank(key):
    return next((i for i, p in enumerate(PLANS) if p["key"] == key), 0)


def effective_plan(plan_key, expires_at, now=None):
    """The plan a person can use right now. A paid plan whose month has ended behaves as Free."""
    now = now or datetime.now(timezone.utc)
    if plan_key in PLAN_BY_KEY and plan_key != "free" and expires_at is not None:
        exp = expires_at if expires_at.tzinfo else expires_at.replace(tzinfo=timezone.utc)
        if exp > now: return PLAN_BY_KEY[plan_key]
    return PLAN_BY_KEY["free"]


def month_key(now=None):
    now = now or datetime.now(timezone.utc)
    return now.strftime("%Y-%m")


def free_left(free_month, free_left_value, now=None):
    """Free characters still available this month (the allowance refills on the 1st)."""
    return int(free_left_value or 0) if free_month == month_key(now) else FREE_MONTHLY_CHARS


def text_problem(text):
    """None when the text can be spoken, otherwise a short message for the person."""
    t = (text or "").strip()
    if not t: return "Type something to say."
    if len(t) > MAX_TEXT_CHARS: return f"That is too long for one clip. Keep it under {MAX_TEXT_CHARS:,} characters."
    if len(t.encode("utf-8")) > MAX_TEXT_BYTES: return "That text is too long for one clip. Please shorten it."
    return None


# ---- voice catalogue -------------------------------------------------------------------------------------------------------------
_QUALITY = (("studio", 0), ("chirp", 0), ("neural2", 1), ("journey", 1), ("polyglot", 2), ("wavenet", 2), ("news", 2), ("casual", 2), ("standard", 3))
_LANG_ORDER = ("en-US", "en-GB", "en-AU", "en-IN", "en-NG", "fr-FR", "es-ES", "es-US", "de-DE", "pt-BR", "ar-XA", "hi-IN", "sw-KE", "yo-NG")


def quality_of(name):
    n = (name or "").lower()
    for word, rank in _QUALITY:
        if word in n: return rank
    return 4


def _lang_rank(lang):
    return _LANG_ORDER.index(lang) if lang in _LANG_ORDER else len(_LANG_ORDER)


def curate(raw_voices, limit=CATALOG_SIZE):
    """Turns Google's voice list into the catalogue we show: best quality first, English first, at most `limit`, stable order.

    Every plan gets the first N voices of this list, so a higher plan always has everything a lower plan has.
    """
    seen, out = set(), []
    for v in raw_voices or []:
        name = str(v.get("name") or "")
        langs = v.get("languageCodes") or []
        if not name or not langs or name in seen: continue
        seen.add(name)
        out.append({"id": name, "lang": langs[0], "gender": str(v.get("ssmlGender") or "").title() or "Neutral", "quality": quality_of(name)})
    out.sort(key=lambda v: (v["quality"], _lang_rank(v["lang"]), v["lang"], v["id"]))
    # spread across qualities so the free voices are the nicest ones, but keep the order deterministic
    return out[:limit]


def voices_for(catalog, plan):
    return list(catalog[: int(plan["voices"])])


def can_use_voice(catalog, plan, voice_id):
    return any(v["id"] == voice_id for v in voices_for(catalog, plan))


_PREVIEW = {"en": "Hi, this is my voice. I can read your text out loud for you.", "fr": "Bonjour, voici ma voix. Je peux lire votre texte à voix haute.",
            "es": "Hola, esta es mi voz. Puedo leer tu texto en voz alta.", "de": "Hallo, das ist meine Stimme. Ich kann deinen Text vorlesen.",
            "pt": "Olá, esta é a minha voz. Posso ler o seu texto em voz alta."}


def preview_text(lang):
    """The sentence a voice says when someone taps it to hear it."""
    return _PREVIEW.get(str(lang or "en").split("-")[0].split("_")[0].lower(), _PREVIEW["en"])


def plan_public(p):
    return {"key": p["key"], "name": p["name"], "priceNgn": p["price_ngn"], "chars": p["chars"], "voices": p["voices"], "customVoices": p["custom_voices"], "commercial": p["commercial"]}
