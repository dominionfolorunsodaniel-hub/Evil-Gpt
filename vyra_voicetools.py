"""Voice Studio toolbox (batch 45): everything that makes Piper sound better and easier to use, in plain Python.

No database, no network, no Piper in here, so it can be unit tested anywhere. Contents:
  - reading numbers, money, times, dates and phone numbers naturally, plus a pronunciation dictionary
  - splitting a script into sentences (keeping their place in the person's own text), [pause 2s] tags and "Ada: Hello" speaker lines
  - audio clean-up: trim silence and clicks, one loudness for every clip, WAV and optional MP3
  - cost, length and language checks, a simple abuse filter, a small queue so a free server is never overloaded
Voice picks and categories (VOICE_TRAITS, RECOMMENDED) are written by hand from what is publicly known about the Piper voices.
They were NOT listened to in the build sandbox, so treat them as a good first guess and edit the tables below if your ears disagree.
"""
import io
import json
import math
import os
import re
import sys
import threading
import time
import wave
from array import array

try:
    import numpy as _np
except Exception:   # numpy is normally installed with piper (through onnxruntime) but the code works without it, just slower
    _np = None

HAVE_NP = _np is not None


# ======================================================================================================================
# 1. Numbers, money, times, dates, phone numbers, abbreviations
# ======================================================================================================================
_ONES = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve", "thirteen", "fourteen",
         "fifteen", "sixteen", "seventeen", "eighteen", "nineteen"]
_TENS = ["", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"]
_SCALES = [(10**12, "trillion"), (10**9, "billion"), (10**6, "million"), (10**3, "thousand")]
_ORD_IRREG = {"one": "first", "two": "second", "three": "third", "five": "fifth", "eight": "eighth", "nine": "ninth", "twelve": "twelfth"}
_MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]
_MONTH_RE = "(?:" + "|".join(_MONTHS) + "|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept|Sep|Oct|Nov|Dec)\\.?"
_MONTH_FULL = {m[:3].lower(): m for m in _MONTHS}


def int_words(n):
    """12345 -> 'twelve thousand, three hundred and forty five' (British style, which is how Nigerians say it)."""
    n = int(n)
    if n < 0: return "minus " + int_words(-n)
    if n < 20: return _ONES[n]
    if n < 100: return _TENS[n // 10] + ("" if n % 10 == 0 else " " + _ONES[n % 10])
    if n < 1000:
        rest = n % 100
        return _ONES[n // 100] + " hundred" + ("" if rest == 0 else " and " + int_words(rest))
    for size, name in _SCALES:
        if n >= size:
            head, rest = divmod(n, size)
            out = int_words(head) + " " + name
            if rest == 0: return out
            return out + (" and " + int_words(rest) if rest < 100 else ", " + int_words(rest))
    return str(n)   # beyond trillions: leave it alone


def digits_words(s):
    return " ".join(_ONES[int(c)] if c != "0" else "zero" for c in s if c.isdigit())


def ordinal_words(n):
    w = int_words(n)
    head, _, last = w.rpartition(" ")
    last = last.rstrip(",")
    if last in _ORD_IRREG: last = _ORD_IRREG[last]
    elif last.endswith("y"): last = last[:-1] + "ieth"
    else: last += "th"
    return (head + " " if head else "") + last


def year_words(y):
    """1999 -> nineteen ninety nine, 2005 -> two thousand and five, 2026 -> twenty twenty six."""
    y = int(y)
    if 2000 <= y <= 2009: return "two thousand" + ("" if y == 2000 else " and " + _ONES[y - 2000])
    if 1000 <= y <= 2099:
        hi, lo = divmod(y, 100)
        if lo == 0: return int_words(hi) + " hundred"
        return int_words(hi) + " " + ("oh " + _ONES[lo] if lo < 10 else int_words(lo))
    return int_words(y)


def _num_to_words(s):
    """'1,500.5' -> 'one thousand, five hundred point five'. Leading-zero or very long strings are read digit by digit."""
    raw = s.replace(",", "")
    if "." in raw:
        whole, frac = raw.split(".", 1)
        base = _num_to_words(whole) if whole else "zero"
        return base + " point " + digits_words(frac)
    if len(raw) > 15 or (len(raw) > 1 and raw.startswith("0")): return digits_words(raw)
    return int_words(int(raw))


_NUM = r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?"
_SUFFIX = {"k": "thousand", "m": "million", "mn": "million", "b": "billion", "bn": "billion", "million": "million", "billion": "billion", "thousand": "thousand", "trillion": "trillion"}
_CUR = {"₦": ("naira", "kobo"), "N": ("naira", "kobo"), "NGN": ("naira", "kobo"), "$": ("dollars", "cents"), "USD": ("dollars", "cents"),
        "£": ("pounds", "pence"), "GBP": ("pounds", "pence"), "€": ("euros", "cents"), "EUR": ("euros", "cents")}
_MONEY = re.compile(r"(?<![A-Za-z0-9])(₦|NGN|N|\$|USD|£|GBP|€|EUR)\s?(" + _NUM + r")\s?(k|mn|m|bn|b|million|billion|thousand|trillion)?\b(?!\w)", re.I)


def _money(m):
    sym = m.group(1).upper()
    unit, sub = _CUR.get(sym, ("", ""))
    amount, suffix = m.group(2), (m.group(3) or "").lower()
    if not unit: return m.group(0)
    if sym == "N" and not suffix and len(re.sub(r"\D", "", amount)) < 3: return m.group(0)   # "N95 mask" is not ninety-five naira
    if suffix: return f"{_num_to_words(amount)} {_SUFFIX[suffix]} {unit}"
    raw = amount.replace(",", "")
    if "." in raw:
        whole, frac = raw.split(".", 1)
        frac = (frac + "0")[:2]
        out = f"{_num_to_words(whole or '0')} {unit}"
        if int(frac): out += f", {int_words(int(frac))} {sub}"
        return out
    return f"{_num_to_words(raw)} {unit if raw != '1' else unit.rstrip('s')}"


_TIME = re.compile(r"(?<![\d:.])([01]?\d|2[0-3]):([0-5]\d)(?!\d)(?:\s?(a\.?m\.?|p\.?m\.?)(?!\w))?", re.I)
_TIME_AMPM = re.compile(r"(?<![\w.])(1[0-2]|0?[1-9])\s?(a\.?m\.?|p\.?m\.?)(?!\w)", re.I)


def _ampm(s):
    return " ".join(ch for ch in (s or "").lower() if ch in "ap") + (" m" if s else "")


def _time(m):
    h, mi, ap = int(m.group(1)), int(m.group(2)), m.group(3)
    suffix = (" " + _ampm(ap)) if ap else ""
    if mi == 0: return (int_words(h) + " o'clock" if not ap else int_words(h) + suffix) if h else "midnight"
    return f"{int_words(h)} {'oh ' + _ONES[mi] if mi < 10 else int_words(mi)}{suffix}"


def _time_ampm(m):
    return f"{int_words(int(m.group(1)))} {_ampm(m.group(2))}"


_DATE_NUM = re.compile(r"(?<![\d/.-])(0?[1-9]|[12]\d|3[01])[/.-](0?[1-9]|1[0-2])[/.-]((?:19|20)\d{2})(?![\d/.-])")   # day/month/year, the Nigerian and British order
_DATE_ISO = re.compile(r"(?<![\d-])((?:19|20)\d{2})-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])(?![\d-])")
_ORD_NUM = re.compile(r"\b(\d{1,3})(st|nd|rd|th)\b", re.I)
_DATE_MY = re.compile(r"\b(" + _MONTH_RE + r")\s+((?:19|20)\d{2})\b")
_YEAR_CTX = re.compile(r"\b(in|since|year|by|until|till|from|before|after|during|circa)\s+((?:19|20)\d{2})\b", re.I)


def _date_dmy(m):
    d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
    return f"the {ordinal_words(d)} of {_MONTHS[mo - 1]}, {year_words(y)}"


def _date_iso(m):
    return f"the {ordinal_words(int(m.group(3)))} of {_MONTHS[int(m.group(2)) - 1]}, {year_words(int(m.group(1)))}"


def _month_name(tok):
    return _MONTH_FULL.get(tok.rstrip(".").lower()[:3], tok)


_PHONE_PATTERNS = (
    re.compile(r"(?<![\w.,])\+?234[\s-]?\(?0?\)?[\s-]?[789][01]\d[\s-]?\d{3}[\s-]?\d{4}(?![\d])"),   # Nigerian international
    re.compile(r"(?<![\w.,])0[789][01]\d[\s-]?\d{3}[\s-]?\d{4}(?![\d])"),                           # Nigerian local, 11 digits
    re.compile(r"(?<![\w.,])\+\d{1,3}[\s-]?\d[\d\s-]{6,12}\d(?![\d])"),                              # any other international number
)


def _phone(m):
    s = m.group(0).strip()
    plus = "plus " if s.startswith("+") else ""
    digits = re.sub(r"\D", "", s)
    if digits.startswith("234") and plus:
        groups = ["234", digits[3:6], digits[6:9], digits[9:]]
        return (plus + ", ".join(digits_words(g) for g in groups if g)).strip()
    if len(digits) == 11 and digits.startswith("0"): groups = [digits[:4], digits[4:7], digits[7:]]
    else: groups = [digits[:3], digits[3:6], digits[6:]] if len(digits) > 6 else [digits]
    return plus + ", ".join(digits_words(g) for g in groups if g)


_ABBR_WORDS = {"Mr.": "Mister", "Mrs.": "Missus", "Ms.": "Miss", "Dr.": "Doctor", "Prof.": "Professor", "Rev.": "Reverend", "Engr.": "Engineer", "Pst.": "Pastor",
               "Fr.": "Father", "Bro.": "Brother", "Sis.": "Sister", "Hon.": "Honourable", "Sen.": "Senator", "Gov.": "Governor", "Rd.": "Road", "Ave.": "Avenue",
               "Dept.": "Department", "Govt.": "Government", "Govt": "Government", "approx.": "approximately", "vs.": "versus", "etc.": "etcetera", "e.g.": "for example",
               "i.e.": "that is", "Ltd.": "Limited", "Ltd": "Limited", "Inc.": "Incorporated", "Co.": "Company", "est.": "established", "tel.": "telephone",
               "ASAP": "as soon as possible", "OK": "okay", "Plc": "P L C", "PLC": "P L C", "RSVP": "R S V P"}
_SPELL = ("AI", "CEO", "CFO", "COO", "TV", "UK", "USA", "UN", "ATM", "BVN", "NIN", "SMS", "USB", "PDF", "FAQ", "NGO", "ID", "DJ", "PR", "HR", "GPS", "VIP", "FM",
          "PC", "SUV", "DIY", "OTP", "USSD", "CV", "EU", "UAE", "FCT", "NYSC", "NNPC", "EFCC", "CBN", "INEC", "APC", "PDP")
_ABBR_RE = re.compile(r"(?<![\w.])(" + "|".join(re.escape(k) for k in sorted(_ABBR_WORDS, key=len, reverse=True)) + r")(?=$|[\s,;:!?)\"'])")
_SPELL_RE = re.compile(r"\b(" + "|".join(_SPELL) + r")\b")
_NO_BEFORE_NUM = re.compile(r"\bNo\.\s?(?=\d)")
_AMPM_PERIODS = re.compile(r"\b([ap])\.m\.", re.I)


def normalize_text(text):
    """Written text -> text that is easy to say. Order matters: dates and times before plain numbers, and everything before symbols are stripped."""
    t = str(text or "")
    t = _AMPM_PERIODS.sub(lambda m: m.group(1).lower() + "m", t)
    for pat in _PHONE_PATTERNS: t = pat.sub(_phone, t)
    t = _DATE_ISO.sub(_date_iso, t)
    t = _DATE_NUM.sub(_date_dmy, t)
    t = _DATE_MY.sub(lambda m: f"{_month_name(m.group(1))} {year_words(m.group(2))}", t)
    t = _YEAR_CTX.sub(lambda m: f"{m.group(1)} {year_words(m.group(2))}", t)
    t = _ORD_NUM.sub(lambda m: ordinal_words(int(m.group(1))), t)
    t = _TIME.sub(_time, t)
    t = _TIME_AMPM.sub(_time_ampm, t)
    t = _MONEY.sub(_money, t)
    t = re.sub(r"(" + _NUM + r")\s?%", lambda m: _num_to_words(m.group(1)) + " percent", t)
    t = re.sub(r"\b24/7\b", "twenty four seven", t)
    t = re.sub(r"(?<![\w/])(1/2|1/4|3/4)(?![\w/])", lambda m: {"1/2": "one half", "1/4": "one quarter", "3/4": "three quarters"}[m.group(1)], t)
    t = _NO_BEFORE_NUM.sub("Number ", t)
    t = _ABBR_RE.sub(lambda m: _ABBR_WORDS[m.group(1)], t)
    t = _SPELL_RE.sub(lambda m: " ".join(m.group(1)), t)
    t = re.sub(r"(?<![\w.])(" + _NUM + r")(?![\w])", lambda m: _num_to_words(m.group(1)), t)
    return t


# ---- pronunciation dictionary -------------------------------------------------------------------------------------------------
DEFAULT_DICTIONARY = {"Vyra": "Veera"}
MAX_DICT_ENTRIES = 60


def clean_dictionary(entries):
    """Accepts {'Vyra': 'Veera'} or [{'from':..,'to':..}] from the browser; returns a safe, capped list of (word, spoken) pairs."""
    pairs = []
    if isinstance(entries, dict): entries = [{"from": k, "to": v} for k, v in entries.items()]
    for e in entries if isinstance(entries, list) else []:
        if not isinstance(e, dict): continue
        a, b = str(e.get("from") or "").strip(), str(e.get("to") or "").strip()
        if a and b and len(a) <= 40 and len(b) <= 80 and "\n" not in a + b: pairs.append((a, b))
        if len(pairs) >= MAX_DICT_ENTRIES: break
    return pairs


def apply_dictionary(text, pairs):
    """Whole-word, any-capitals replacement, longest words first. The person's own list wins over the site-wide one."""
    for a, b in sorted(pairs, key=lambda p: -len(p[0])):
        pat = r"(?<![\w])" + re.escape(a) + r"(?![\w])"
        text = re.sub(pat, lambda _m, b=b: b, text, flags=re.I)
    return text


def merged_dictionary(site, personal):
    seen, out = set(), []
    for a, b in list(personal) + list(site):
        if a.lower() in seen: continue
        seen.add(a.lower()); out.append((a, b))
    return out


_LINK = re.compile(r"(?:https?://|www\.)\S+", re.I)
_EMAIL = re.compile(r"\b([\w.+-]+)@([\w-]+(?:\.[\w-]+)+)\b")
_EMOJI = re.compile("[\U0001F000-\U0001FAFF☀-➿️‍]")


def prepare_for_speech(text, pairs=()):
    """The full clean-up used before the voice reads a sentence."""
    t = str(text or "")
    t = _LINK.sub(" link ", t)
    t = _EMAIL.sub(lambda m: f"{m.group(1)} at {m.group(2).replace('.', ' dot ')}", t)
    t = apply_dictionary(t, pairs)
    t = normalize_text(t)
    t = _EMOJI.sub(" ", t)
    t = t.replace("&", " and ").replace("@", " at ").replace("+", " plus ")
    t = re.sub(r"[*#_`~^|<>{}\[\]\\=]", " ", t)
    t = re.sub(r"\s*/\s*", " or ", t) if re.search(r"[A-Za-z]\s*/\s*[A-Za-z]", t) else t
    t = re.sub(r"[ \t]+", " ", t)
    return t.strip()


# ======================================================================================================================
# 2. Scripts: sentences (with their place in the original text), [pause] tags, "Name: line" speakers
# ======================================================================================================================
_PAUSE_TAG = re.compile(r"\[\s*pause(?:\s+(\d+(?:\.\d+)?)\s*(ms|s|sec|secs|second|seconds)?)?\s*\]", re.I)
MAX_ONE_PAUSE = 10.0
MAX_TOTAL_PAUSE = 60.0
_NO_SPLIT_AFTER = {"mr", "mrs", "ms", "dr", "prof", "rev", "engr", "pst", "fr", "bro", "sis", "hon", "sen", "gov", "vs", "approx", "dept", "est", "tel", "inc", "ltd", "e.g", "i.e"}
_NO_SPLIT_BEFORE_DIGIT = {"no"}   # "No. 5 Main Street" is one sentence, "I said no. Then I left." is two
_SENTENCE = re.compile(r"\S.*?(?:[.!?…]+[\"'”’)\]]*(?=\s|$)|$)")


def strip_pause_tags(text):
    return _PAUSE_TAG.sub(" ", text or "")


def split_units(text, base=0):
    """[(start, end, kind)] sentences of `text` as positions in the ORIGINAL text. kind is 'paragraph' for the last sentence of a paragraph, else 'sentence'.

    Knows that 'Dr. Ada' and 'No. 5' are not sentence ends, so a sentence is never cut in the wrong place.
    """
    units, pos = [], 0
    paras = [(m.start(), m.end()) for m in re.finditer(r"(?:[^\n]|\n(?!\s*\n))+", text)]   # blocks separated by a blank line
    for ps, pe in paras:
        block, found = text[ps:pe], []
        for line in re.finditer(r"[^\n]+", block):
            for s in _SENTENCE.finditer(line.group(0)):
                st, en = ps + line.start() + s.start(), ps + line.start() + s.end()
                if found:
                    prev_text = text[found[-1][0]:found[-1][1]]
                    last_word = re.findall(r"([A-Za-z.]+)\.$", prev_text)
                    same_line = "\n" not in text[found[-1][1]:st]
                    word = last_word[-1].lower().rstrip(".") if last_word else ""
                    nxt_char = text[st:st + 1]
                    if same_line and word and (word in _NO_SPLIT_AFTER or (word in _NO_SPLIT_BEFORE_DIGIT and nxt_char.isdigit())):
                        found[-1] = (found[-1][0], en); continue
                found.append((st, en))
        for i, (st, en) in enumerate(found):
            seg = text[st:en]
            if seg.strip(" .!?…-—\"'") == "": continue
            units.append((base + st, base + en, "paragraph" if i == len(found) - 1 else "sentence"))
    return units


_LABEL = re.compile(r"^[ \t]*([A-Z][A-Za-z0-9 .'_-]{0,23}?)[ \t]*:[ \t]*(\S.*)?$")
MAX_SPEAKERS = 6
_NOT_NAMES = {"note", "ps", "p.s", "time", "date", "tel", "phone", "email", "e-mail", "address", "price", "venue", "http", "https", "warning", "tip", "example", "step", "total", "re", "subject"}


def _match_label(raw):
    """('Ada', index where her words start) for a line like 'Ada: Hello', else None. Names are 1 to 3 words starting with a capital."""
    m = _LABEL.match(raw)
    if not m: return None
    name = m.group(1).strip()
    if name.lower() in _NOT_NAMES or len(name.split()) > 3 or name.endswith("."): return None
    return name, (m.start(2) if m.group(2) else len(raw))


def find_speakers(text):
    """The names that start a line like 'Ada: Hello', in order of first appearance."""
    names = []
    for line in str(text or "").split("\n"):
        hit = _match_label(line)
        if hit and hit[0] not in names: names.append(hit[0])
    return names


def parse_script(text, voice, cast=None, multi=False, turn_gap=0.45):
    """Turns the text into steps: ('say', voice_id, start, end) and ('pause', seconds). Positions point into the original text.

    [pause 2s] tags become silence. In multi mode a line starting with 'Name:' is spoken by that name's voice (from `cast`, else the main voice),
    and a short gap is left whenever the speaker changes.
    """
    text = str(text or "")
    cast = {str(k).strip().lower(): v for k, v in (cast or {}).items()}
    steps, total_pause = [], 0.0
    names = find_speakers(text) if multi else []
    if len(names) > MAX_SPEAKERS: raise ValueError(f"Use at most {MAX_SPEAKERS} different speakers in one clip.")
    offset, lines = 0, []
    for raw in text.split("\n"):
        lines.append((offset, raw)); offset += len(raw) + 1
    who, who_name, last_name = voice, None, None
    for off, raw in lines:
        body_start = 0
        if multi:
            hit = _match_label(raw)
            if hit:
                who_name = hit[0]; who = cast.get(who_name.lower()) or voice; body_start = hit[1]
        cursor = body_start
        while True:
            pm = _PAUSE_TAG.search(raw, cursor)
            chunk = raw[cursor:pm.start()] if pm else raw[cursor:]
            if chunk.strip():
                if multi and last_name is not None and who_name != last_name and steps and steps[-1][0] == "say": steps.append(("pause", turn_gap))
                steps.append(("say", who, off + cursor, off + cursor + len(chunk)))
                last_name = who_name
            if not pm: break
            n = float(pm.group(1)) if pm.group(1) else 1.0
            unit = (pm.group(2) or "s").lower()
            secs = min(MAX_ONE_PAUSE, max(0.0, n / 1000.0 if unit == "ms" else n)); total_pause += secs
            if total_pause > MAX_TOTAL_PAUSE: raise ValueError(f"Too much silence in one clip. Keep [pause] tags under {int(MAX_TOTAL_PAUSE)} seconds in total.")
            if secs: steps.append(("pause", secs))
            cursor = pm.end()
    if not any(st[0] == "say" for st in steps): raise ValueError("Type something to say.")
    return steps


def spoken_text(text, multi=False):
    """The characters that are actually spoken (no [pause] tags, no 'Name:' labels). This is what a clip costs."""
    text = str(text or "")
    if not multi and "[" not in text: return text.strip()
    out = []
    for raw in text.split("\n"):
        hit = _match_label(raw) if multi else None
        if hit: raw = raw[hit[1]:]
        out.append(re.sub(r"[ \t]+", " ", strip_pause_tags(raw)).strip())
    return "\n".join(x for x in out if x).strip()


def cost_chars(text, multi=False):
    return len(spoken_text(text, multi))


# ======================================================================================================================
# 3. Audio: trim silence and clicks, even loudness, joining clips, WAV and optional MP3
# ======================================================================================================================
def wav_to_pcm(data):
    """WAV bytes -> (samples, sample rate). Piper always makes 16-bit mono; anything else is refused."""
    with wave.open(io.BytesIO(data), "rb") as w:
        if w.getsampwidth() != 2 or w.getnchannels() != 1: raise ValueError("unsupported audio format")
        rate, frames = w.getframerate(), w.readframes(w.getnframes())
    return _from_bytes(frames), rate


def _from_bytes(b):
    if HAVE_NP: return _np.frombuffer(b, dtype="<i2").astype(_np.int16, copy=True)
    a = array("h"); a.frombytes(b[: len(b) // 2 * 2])
    if sys.byteorder == "big": a.byteswap()
    return a


def _to_bytes(s):
    if HAVE_NP: return _np.asarray(s, dtype="<i2").tobytes()
    a = array("h", s)
    if sys.byteorder == "big": a.byteswap()
    return a.tobytes()


def pcm_to_wav(samples, rate):
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(int(rate)); w.writeframes(_to_bytes(samples))
    return out.getvalue()


def _len(s): return int(len(s))


def silence(rate, secs):
    n = max(0, int(round(rate * secs)))
    return _np.zeros(n, dtype=_np.int16) if HAVE_NP else array("h", bytes(2 * n))


def _peak(s):
    if not _len(s): return 0
    if HAVE_NP: return int(_np.abs(s.astype(_np.int32)).max())
    return max(max(s), -min(s))


def trim_and_fade(samples, rate, keep_ms=35, fade_ms=8):
    """Cuts the silence (and any tiny click) at both ends, leaves a short breath, and fades the edges so joins never pop."""
    n = _len(samples)
    if n == 0: return samples
    peak = _peak(samples)
    if peak < 50: return samples   # all silence: leave it alone
    thr = max(40, int(peak * 0.012))
    if HAVE_NP:
        idx = _np.nonzero(_np.abs(samples.astype(_np.int32)) > thr)[0]
        first, last = int(idx[0]), int(idx[-1])
    else:
        first = next(i for i, v in enumerate(samples) if abs(v) > thr)
        last = n - 1 - next(i for i, v in enumerate(reversed(samples)) if abs(v) > thr)
    keep = int(rate * keep_ms / 1000)
    a, b = max(0, first - keep), min(n, last + keep + 1)
    out = samples[a:b]
    fade = min(int(rate * fade_ms / 1000), _len(out) // 2)
    if fade > 1:
        if HAVE_NP:
            out = out.astype(_np.float32); ramp = _np.linspace(0.0, 1.0, fade, dtype=_np.float32)
            out[:fade] *= ramp; out[-fade:] *= ramp[::-1]
            out = out.astype(_np.int16)
        else:
            out = array("h", out)
            for i in range(fade):
                g = i / fade
                out[i] = int(out[i] * g); out[-1 - i] = int(out[-1 - i] * g)
    return out


def normalize_loudness(samples, target_dbfs=-20.0, peak_limit=0.97, max_gain_db=18.0):
    """Every clip ends up about equally loud: average speech level near -20 dBFS, and never clipping.

    Returns the samples and the gain used in dB. Silence or near silence is returned unchanged.
    """
    n = _len(samples)
    if n == 0: return samples, 0.0
    peak = _peak(samples)
    if peak < 50: return samples, 0.0
    thr = max(40, int(peak * 0.02))
    if HAVE_NP:
        f = samples.astype(_np.float64); act = f[_np.abs(f) > thr]
        rms = float(_np.sqrt(_np.mean(act * act))) if act.size else float(_np.sqrt(_np.mean(f * f)))
    else:
        act = [v for v in samples if abs(v) > thr] or list(samples)
        rms = (sum(v * v for v in act) / len(act)) ** 0.5
    if rms <= 0: return samples, 0.0
    want = 32767.0 * (10 ** (target_dbfs / 20.0))
    gain = want / rms
    gain = min(gain, (32767.0 * peak_limit) / peak, 10 ** (max_gain_db / 20.0))
    if HAVE_NP: out = _np.clip(_np.rint(samples.astype(_np.float64) * gain), -32768, 32767).astype(_np.int16)
    else: out = array("h", (max(-32768, min(32767, int(round(v * gain)))) for v in samples))
    return out, 20.0 * math.log10(gain)


def resample(samples, r_in, r_out):
    """Straight-line resampling. Only used when two voices in one clip have different sample rates."""
    if r_in == r_out or _len(samples) == 0: return samples
    n_out = int(_len(samples) * r_out / r_in)
    if HAVE_NP:
        x = _np.linspace(0, _len(samples) - 1, n_out)
        return _np.rint(_np.interp(x, _np.arange(_len(samples)), samples.astype(_np.float64))).astype(_np.int16)
    out = array("h", bytes(2 * n_out)); ratio = (_len(samples) - 1) / max(1, n_out - 1)
    for i in range(n_out):
        p = i * ratio; j = int(p); frac = p - j
        nxt = samples[j + 1] if j + 1 < _len(samples) else samples[j]
        out[i] = int(samples[j] + (nxt - samples[j]) * frac)
    return out


def concat(parts):
    if HAVE_NP: return _np.concatenate(parts) if parts else _np.zeros(0, dtype=_np.int16)
    out = array("h")
    for p in parts: out.extend(p)
    return out


# ---- MP3 (optional: needs the free `lameenc` package; without it the page simply does not offer MP3) ---------------------------
def mp3_available():
    try:
        import lameenc  # noqa: F401
        return True
    except Exception:
        return False


MP3_BITRATES = {"mp3": 96, "whatsapp": 48}


def encode_mp3(samples, rate, kind="mp3"):
    import lameenc   # raises ImportError when the add-on is not installed
    enc = lameenc.Encoder()
    enc.set_bit_rate(MP3_BITRATES.get(kind, 96)); enc.set_in_sample_rate(int(rate)); enc.set_channels(1); enc.set_quality(2)
    return bytes(enc.encode(_to_bytes(samples)) + enc.flush())


# ======================================================================================================================
# 4. The clip builder
# ======================================================================================================================
TIME_BUDGET = 90.0
SPEECH_CHARS_PER_SECOND = 14.0   # a calm reading pace for English; used for the "about how long" estimate


class Plan:
    """What to speak and how. Built once per request."""
    def __init__(self, text, steps, pairs, speed=1.0, pause=0.3, comma_pause=0.0, style=None, loudness=True, trim=True):
        self.text, self.steps, self.pairs = text, steps, pairs
        self.speed, self.pause, self.comma_pause, self.style = speed, pause, comma_pause, style
        self.loudness, self.trim = loudness, trim


def _comma_parts(prepared):
    """Splits at commas/semicolons/colons for a longer pause there. Tiny fragments are kept attached so nothing sounds chopped."""
    if not re.search(r"[,;:]\s", prepared): return [prepared]
    parts = [p.strip() for p in re.split(r"(?<=[,;:])\s+", prepared) if p.strip()]
    merged = []
    for p in parts:
        if merged and (len(p) < 12 or len(merged[-1]) < 12): merged[-1] += " " + p
        else: merged.append(p)
    return merged


def _cut_long(snt, limit=400):
    out = []
    while len(snt) > limit:
        cut = max(snt.rfind(", ", 0, limit), snt.rfind(" ", 0, limit)); cut = cut if cut > 100 else limit
        out.append(snt[:cut].strip()); snt = snt[cut:].strip(" ,")
    if snt: out.append(snt)
    return out


def build_tasks(plan):
    """Plan -> ordered list of jobs. Each job is ('pause', secs) or ('unit', voice, start, end, kind, [chunks]) where chunks are [(prepared text, 'comma'|'end')]."""
    jobs = []
    for step in plan.steps:
        if step[0] == "pause": jobs.append(("pause", step[1])); continue
        _, voice, a, b = step
        seg = plan.text[a:b]
        for s, e, kind in split_units(seg, base=a):
            original = plan.text[s:e]
            prepared = prepare_for_speech(original, plan.pairs)
            if not re.search(r"\w", prepared): continue
            chunks = []
            for part in (_comma_parts(prepared) if plan.comma_pause > 0 else [prepared]):
                pieces = _cut_long(part)
                for i, pc in enumerate(pieces): chunks.append((pc, "end" if i == len(pieces) - 1 else "cut"))
            if chunks: chunks[-1] = (chunks[-1][0], "end")
            for i in range(len(chunks) - 1):
                if chunks[i][1] == "end": chunks[i] = (chunks[i][0], "comma")
            jobs.append(("unit", voice, s, e, kind, chunks))
    return jobs


def render(plan, synth, budget=TIME_BUDGET, clock=time.monotonic):
    """Makes the whole clip. `synth(voice_id, text, speed, style) -> WAV bytes` is the Piper call (a fake one in tests).

    Returns (samples, rate, timeline) where timeline is [(char_start, char_end, seconds_start, seconds_end)] in the person's own text.
    Sentences are spoken grouped by voice so a two-voice script loads each voice only once (loading is the slow, memory-hungry part).
    """
    jobs = build_tasks(plan)
    if not any(j[0] == "unit" for j in jobs): raise ValueError("nothing to read")
    start = clock()
    order = []   # voices in order of first use
    for j in jobs:
        if j[0] == "unit" and j[1] not in order: order.append(j[1])
    audio = {}   # (job index, chunk index) -> (samples, rate)
    for voice in order:
        for ji, j in enumerate(jobs):
            if j[0] != "unit" or j[1] != voice: continue
            for ci, (txt, _k) in enumerate(j[5]):
                if clock() - start > budget: raise TimeoutError("this text took too long to read")
                samples, rate = wav_to_pcm(synth(voice, txt, plan.speed, plan.style))
                audio[(ji, ci)] = (trim_and_fade(samples, rate) if plan.trim else samples, rate)
    rate = next(iter(audio.values()))[1]
    for k, (s, r) in list(audio.items()):
        if r != rate: audio[k] = (resample(s, r, rate), rate)
    parts, timeline, pos = [], [], 0
    for ji, j in enumerate(jobs):
        if j[0] == "pause":
            sil = silence(rate, j[1]); parts.append(sil); pos += _len(sil); continue
        _, _v, s, e, kind, chunks = j
        t0 = pos
        for ci, (_txt, ck) in enumerate(chunks):
            seg = audio[(ji, ci)][0]; parts.append(seg); pos += _len(seg)
            last = ci == len(chunks) - 1
            if ck == "comma": gap = plan.comma_pause
            elif last: gap = 0.0
            else: gap = 0.05
            if gap: sil = silence(rate, gap); parts.append(sil); pos += _len(sil)
        timeline.append((s, e, t0 / rate, pos / rate))
        nxt = next((x for x in jobs[ji + 1:]), None)
        if nxt is not None and nxt[0] == "unit":
            gap = plan.pause * (2.2 if kind == "paragraph" else 1.0)
            if gap: sil = silence(rate, gap); parts.append(sil); pos += _len(sil)
        elif nxt is not None and nxt[0] == "pause":
            pass   # the explicit [pause] tag decides the gap
    samples = concat(parts)
    if plan.loudness: samples, _gain = normalize_loudness(samples)
    return samples, rate, timeline


def timeline_header(timeline, limit=5500):
    """Compact JSON for the browser: [[charStart, charEnd, secStart, secEnd], ...]. Empty string when it would be too big for a header."""
    s = json.dumps([[a, b, round(c, 2), round(d, 2)] for a, b, c, d in timeline], separators=(",", ":"))
    return s if len(s) <= limit else ""


def srt_time(sec):
    ms = int(round(sec * 1000)); h, ms = divmod(ms, 3600000); m, ms = divmod(ms, 60000); s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def build_srt(text, timeline, max_line=84):
    """Subtitle file text for a clip. Long sentences are split into two lines' worth so subtitles stay readable."""
    out, n = [], 0
    for a, b, t0, t1 in timeline:
        sentence = re.sub(r"\s+", " ", strip_pause_tags(text[a:b])).strip()
        if not sentence: continue
        pieces = [sentence]
        if len(sentence) > max_line:
            words, pieces, cur = sentence.split(" "), [], ""
            for w in words:
                if cur and len(cur) + 1 + len(w) > max_line: pieces.append(cur); cur = w
                else: cur = (cur + " " + w).strip()
            if cur: pieces.append(cur)
        total = sum(len(p) for p in pieces) or 1; t = t0
        for p in pieces:
            n += 1; dur = (t1 - t0) * len(p) / total
            out.append(f"{n}\n{srt_time(t)} --> {srt_time(t + dur)}\n{p}\n"); t += dur
    return "\n".join(out)


def estimate_seconds(text, speed=1.0, pause=0.3, comma_pause=0.0, multi=False):
    """About how long the clip will be. An estimate only: the real length depends on the voice."""
    spoken = spoken_text(text, multi)
    if not spoken: return 0.0
    try: speed = min(2.0, max(0.5, float(speed)))
    except (TypeError, ValueError): speed = 1.0
    words = len(prepare_for_speech(spoken).split())
    secs = max(len(spoken) / SPEECH_CHARS_PER_SECOND, words / 2.6) / speed
    units = len(split_units(spoken))
    secs += max(0, units - 1) * float(pause) * 1.15
    secs += len(re.findall(r"[,;:]\s", spoken)) * float(comma_pause)
    for m in _PAUSE_TAG.finditer(text or ""):
        n = float(m.group(1)) if m.group(1) else 1.0
        secs += min(MAX_ONE_PAUSE, n / 1000.0 if (m.group(2) or "s").lower() == "ms" else n)
    return round(secs, 1)


# ======================================================================================================================
# 5. Voice picks, categories and the "Recommended" badge
# ======================================================================================================================
# Hand-written from public information about the Piper voices. NOT listened to here. Names that do not exist in the live library are skipped.
RECOMMENDED = ("en_US-lessac-high", "en_US-lessac-medium", "en_US-ryan-high", "en_GB-cori-high", "en_US-hfc_female-medium", "en_US-hfc_male-medium", "en_US-amy-medium",
               "en_GB-alba-medium", "en_GB-jenny_dioco-medium", "en_US-libritts_r-medium", "en_GB-northern_english_male-medium", "en_US-kristin-medium", "en_US-joe-medium",
               "en_US-norman-medium", "en_US-john-medium", "en_GB-alan-medium")
VOICE_TRAITS = {   # base voice name -> (gender, extra categories)
    "lessac": ("Female", ("newsreader",)), "ryan": ("Male", ("newsreader", "deep")), "amy": ("Female", ("storyteller", "young")),
    "hfc_female": ("Female", ("newsreader", "young")), "hfc_male": ("Male", ("newsreader",)), "joe": ("Male", ("storyteller",)),
    "john": ("Male", ("deep",)), "kathleen": ("Female", ("storyteller", "young")), "kristin": ("Female", ("storyteller", "young")),
    "kusal": ("Male", ("young",)), "bryce": ("Male", ("young",)), "norman": ("Male", ("deep", "storyteller")), "danny": ("Male", ("deep",)),
    "ljspeech": ("Female", ("newsreader",)), "reza_ibrahim": ("Male", ()),
    "alba": ("Female", ("storyteller",)), "cori": ("Female", ("newsreader", "storyteller")), "jenny_dioco": ("Female", ("storyteller",)),
    "alan": ("Male", ("newsreader", "deep")), "northern_english_male": ("Male", ("storyteller",)), "southern_english_female": ("Female", ("newsreader",)),
    "siwis": ("Female", ()), "thorsten": ("Male", ()), "eva_k": ("Female", ()), "ramona": ("Female", ()), "kerstin": ("Female", ()),
    "davefx": ("Male", ()), "faber": ("Male", ()),
}
CATEGORY_LABELS = (("recommended", "Recommended"), ("female", "Female"), ("male", "Male"), ("deep", "Deep"), ("young", "Young"), ("newsreader", "News reader"), ("storyteller", "Storyteller"))


def voice_model(voice_id):
    """'piper:en_US-lessac-high#3' -> ('en_US-lessac-high', 'lessac')."""
    name = str(voice_id).split(":", 1)[-1].split("#", 1)[0]
    return name, (name.split("-")[1] if name.count("-") >= 2 else name)


def decorate(voice):
    """Adds gender, categories and the Recommended flag to a catalogue entry (does not change anything else)."""
    name, base = voice_model(voice["id"])
    gender, extra = VOICE_TRAITS.get(base, (None, ()))
    single = "#" not in voice["id"]
    out = dict(voice)
    if gender and single: out["gender"] = gender
    tags = []
    if single and gender: tags.append(gender.lower())
    if single: tags.extend(extra)
    out["recommended"] = bool(single and name in RECOMMENDED)
    if out["recommended"]: tags.insert(0, "recommended")
    out["tags"] = tags
    return out


def recommended_first(voices):
    """English voices that are on the Recommended list go to the very top (in list order); everything else keeps its order."""
    rank = {n: i for i, n in enumerate(RECOMMENDED)}
    top = sorted([v for v in voices if v.get("recommended")], key=lambda v: rank.get(voice_model(v["id"])[0], 99))
    ids = {v["id"] for v in top}
    return top + [v for v in voices if v["id"] not in ids]


# ======================================================================================================================
# 6. Language tips
# ======================================================================================================================
_STOP = {
    "en": "the and is are was were to of in that it for with as on this you your have not be at we our will can from by but they or what when how",
    "fr": "le la les des est et un une du que qui dans pour pas sur avec nous vous ce sont au aux ne se je il elle mais ou où comment",
    "es": "el la los las de que y en un una es por con para no se su al lo como más pero sus le ya o este sí porque muy",
    "de": "der die das und ist nicht ein eine zu den mit von sich auf für auch es dem im ich sie wir aber wie wird bei",
    "pt": "o a os as de que e do da em um uma para com não se na por mais mas foi ao ele ela como você nós são",
}
_STOP = {k: set(v.split()) for k, v in _STOP.items()}


def guess_language(text):
    """('en' | 'fr' | 'es' | 'de' | 'pt' | 'yo' | 'ar' | 'hi' | None, confidence 0..1). Short or mixed texts return None, because a wrong warning is worse than none."""
    t = str(text or "")
    letters = [c for c in t if c.isalpha()]
    if len(letters) < 25: return None, 0.0
    ar = sum("؀" <= c <= "ۿ" for c in letters) / len(letters)
    hi = sum("ऀ" <= c <= "ॿ" for c in letters) / len(letters)
    if ar > 0.5: return "ar", ar
    if hi > 0.5: return "hi", hi
    words = re.findall(r"[^\W\d_]+", t.lower())
    if len(words) < 6: return None, 0.0
    yo = sum(c in "ẹọṣńàáèéìíòóùú" for c in t.lower()) / max(1, len(letters))
    if yo > 0.06 and sum(w in _STOP["en"] for w in words) / len(words) < 0.1: return "yo", min(1.0, yo * 5)
    scores = {k: sum(w in sw for w in words) / len(words) for k, sw in _STOP.items()}
    best = max(scores, key=scores.get); rest = sorted(scores.values())[-2]
    if scores[best] < 0.12 or scores[best] < rest * 1.4: return None, 0.0
    return best, min(1.0, scores[best] * 3)


_LANG_NAMES = {"en": "English", "fr": "French", "es": "Spanish", "de": "German", "pt": "Portuguese", "yo": "Yoruba", "ar": "Arabic", "hi": "Hindi"}


def language_tip(text, voice_lang):
    """A friendly warning when the text looks like a different language from the voice, else None."""
    guess, conf = guess_language(text)
    vl = str(voice_lang or "").replace("_", "-").split("-")[0].lower()
    if not guess or not vl or guess == vl or conf < 0.35: return None
    return f"This text looks like {_LANG_NAMES.get(guess, guess)}, but the voice speaks {_LANG_NAMES.get(vl, vl)}. It may sound wrong. For the best result, pick a voice that speaks {_LANG_NAMES.get(guess, guess)}."


# ======================================================================================================================
# 7. Abuse filter (deliberately simple; the owner can add words with VOICE_BLOCK_WORDS in Render)
# ======================================================================================================================
_GROUPS = r"(?:igbos?|yorubas?|hausas?|fulanis?|ijaws?|muslims?|christians?|jews?|jewish people|gays?|lesbians?|blacks?|whites?|arabs?|asians?|immigrants?|refugees?|foreigners?|women|girls)"
_HATE = (
    re.compile(r"\b(?:kill|exterminate|wipe out|massacre|slaughter|eliminate|gas|lynch|burn)\s+(?:all|every|the)\s+(?:the\s+)?" + _GROUPS + r"\b", re.I),
    re.compile(r"\bdeath to (?:all |the )?" + _GROUPS + r"\b", re.I),
    re.compile(r"\b" + _GROUPS + r"\s+(?:are|is)\s+(?:vermin|cockroaches|animals|subhuman|filth|a disease|parasites)\b", re.I),
)
_NEG = re.compile(r"(?:never|don'?t|do not|dont|won'?t|will not|not|should not|shouldn'?t|beware|avoid|warning)[^.!?\n]{0,25}$", re.I)
_SCAM = (
    ("scam", re.compile(r"\b(?:send|give|share|tell|provide|confirm|read out|forward)\s+(?:me|us|them)?\s*(?:your|ur|the)?\s*(?:otp|one[- ]time (?:pin|password|code)|pin|bvn|cvv|password|card number|atm pin|token|verification code)\b", re.I)),
    ("scam", re.compile(r"\byou (?:have|'ve|just) (?:just )?won\b.{0,60}?(?:prize|lottery|jackpot|naira|₦|\$|million|iphone|car)", re.I | re.S)),
    ("scam", re.compile(r"\byour (?:bank )?account (?:has been|is|will be|was) (?:blocked|suspended|closed|deactivated|frozen|compromised)\b.{0,100}?(?:click|call|send|verify|confirm|update)", re.I | re.S)),
    ("scam", re.compile(r"\b(?:pay|send|deposit)\b.{0,40}?\b(?:clearing|processing|release|delivery|activation|registration|unlock|insurance) fee\b.{0,60}?(?:claim|receive|release|collect|get your)", re.I | re.S)),
    ("scam", re.compile(r"\b(?:this is|we are|i am|calling from)\s+(?:the\s+)?(?:efcc|cbn|central bank|nibss|police|customs|immigration|your bank)\b.{0,100}?(?:arrest|blocked|suspend|verify|transfer|send|pay|bvn|otp)", re.I | re.S)),
    ("scam", re.compile(r"\bdouble your (?:money|investment|bitcoin|naira)\b|\bguaranteed (?:daily|weekly) (?:returns|profit)\b", re.I)),
)
_THREAT = re.compile(r"\b(?:i(?:'ll| will| am going to|'m going to)|we(?:'ll| will)|gonna)\s+(?:kill|shoot|stab|burn|hurt|rape)\s+(?:you|your|him|her|them)\b", re.I)


def abuse_reason(text, extra_words=()):
    """None when the text is fine, else a short reason ('hate', 'scam', 'threat', 'blocked word'). Never blocks a warning such as 'never share your OTP'."""
    t = re.sub(r"\s+", " ", str(text or ""))
    for pat in _HATE:
        if pat.search(t): return "hate"
    if _THREAT.search(t): return "threat"
    for label, pat in _SCAM:
        for m in pat.finditer(t):
            if _NEG.search(t[max(0, m.start() - 40):m.start()]): continue
            return label
    low = t.lower()
    for w in extra_words:
        w = str(w).strip().lower()
        if w and re.search(r"(?<!\w)" + re.escape(w) + r"(?!\w)", low): return "blocked word"
    return None


BLOCK_MESSAGE = "This script looks like it could hurt or deceive people, so we can't turn it into a voice. If you think this is a mistake, change the wording or contact support."


# ======================================================================================================================
# 8. A small queue, so a free server with 8 web threads is never swamped
# ======================================================================================================================
class JobGate:
    """Lets `slots` clips be made at once; a few more may wait in line; everyone else is told to come back in a moment.

    Waiting people each hold one web thread, so `max_waiting` is kept small (the site has 8 threads in total).
    """
    def __init__(self, slots=1, max_waiting=3, clock=time.monotonic):
        self.slots, self.max_waiting, self.clock = slots, max_waiting, clock
        self._cv = threading.Condition(); self._running = {}; self._queue = []; self._avg = 20.0

    def stats(self):
        with self._cv: return {"running": len(self._running), "waiting": len(self._queue)}

    def position(self, job):
        """0 = running now, 1 = next in line, ... None if unknown."""
        with self._cv:
            if job in self._running: return 0
            return self._queue.index(job) + 1 if job in self._queue else None

    def eta_seconds(self, job):
        pos = self.position(job)
        return None if pos is None else int(round(self._avg * pos))

    def acquire(self, job, wait=25.0):
        """True when the job may start. False when the line is full or the wait ran out (caller should say 'busy')."""
        end = self.clock() + wait
        with self._cv:
            if len(self._queue) >= self.max_waiting and len(self._running) >= self.slots: return False
            self._queue.append(job)
            while True:
                if self._queue[0] == job and len(self._running) < self.slots:
                    self._queue.pop(0); self._running[job] = self.clock(); return True
                left = end - self.clock()
                if left <= 0:
                    if job in self._queue: self._queue.remove(job)
                    self._cv.notify_all(); return False
                self._cv.wait(timeout=min(left, 1.0))

    def release(self, job):
        with self._cv:
            began = self._running.pop(job, None)
            if began is not None: self._avg = 0.7 * self._avg + 0.3 * max(1.0, self.clock() - began)
            self._cv.notify_all()


# ======================================================================================================================
# 9. Health check numbers (admin page)
# ======================================================================================================================
def read_memory():
    """Memory numbers in MB from the server itself (works on Linux, which Render uses). Missing numbers are simply None."""
    out = {"processMb": None, "limitMb": None, "usedMb": None, "freeMb": None}
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmRSS:"): out["processMb"] = round(int(line.split()[1]) / 1024, 1)
    except Exception: pass
    try:
        for lim, cur in (("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory.current"), ("/sys/fs/cgroup/memory/memory.limit_in_bytes", "/sys/fs/cgroup/memory/memory.usage_in_bytes")):
            if os.path.exists(lim) and os.path.exists(cur):
                raw = open(lim).read().strip()
                if raw.isdigit() and int(raw) < 1 << 50:
                    out["limitMb"] = round(int(raw) / 1048576, 1); out["usedMb"] = round(int(open(cur).read().strip()) / 1048576, 1)
                    out["freeMb"] = round(out["limitMb"] - out["usedMb"], 1); break
    except Exception: pass
    if out["freeMb"] is None:
        try:
            with open("/proc/meminfo") as f:
                info = {l.split(":")[0]: int(l.split()[1]) for l in f if ":" in l}
            out["freeMb"] = round(info.get("MemAvailable", 0) / 1024, 1); out["limitMb"] = round(info.get("MemTotal", 0) / 1024, 1)
            out["usedMb"] = round(out["limitMb"] - out["freeMb"], 1)
        except Exception: pass
    return out
