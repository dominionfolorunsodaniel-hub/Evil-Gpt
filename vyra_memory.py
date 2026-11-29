"""Picks which saved memories go into a chat. Pure Python (no database), so it can be unit tested.

Old behaviour: count shared words of 4+ letters. New behaviour: BM25 ranking, which weighs rare words more than common ones,
ignores filler words and treats simple plural / -ing / -ed forms as the same word. Newest memories still fill any spare room.
"""
import math
import re

_WORD = re.compile(r"[a-z0-9]{3,}")
_STOP = frozenset("""the and for are but not you your yours with that this these those have has had was were will would could should can
from they them their there then than what when where which who whom why how about into over under out off all any some more most other
just like also very been being does did done get got let make made want need please tell give show help know think say said use used using
mine our ours his her hers its it's i'm i've dont don't doesn't isn't aren't""".split())


def _undouble(w):
    return w[:-1] if len(w) > 3 and w[-1] == w[-2] and w[-1] not in "lsz" else w  # runn -> run, but fall stays fall


def _stem(w):
    """Very light stemming: plurals, -ing and -ed. Good enough to match 'shoes' with 'shoe' and 'running' with 'run'."""
    if len(w) > 4 and w.endswith("ies"): return w[:-3] + "y"
    if len(w) > 4 and w.endswith(("sses", "xes", "ches", "shes", "ses")): return w[:-2]
    if len(w) > 3 and w.endswith("s") and not w.endswith(("ss", "us", "is")): return w[:-1]
    if len(w) > 5 and w.endswith("ing"): return _undouble(w[:-3])
    if len(w) > 4 and w.endswith("ied"): return w[:-3] + "y"
    if len(w) > 4 and w.endswith("ed"): return _undouble(w[:-2])
    return w


def tokens(text):
    return [_stem(w) for w in _WORD.findall((text or "").lower()) if w not in _STOP]


def rank_memories(question, rows, limit=12, key="memory", k1=1.2, b=0.75):
    """rows: dicts that have a text field (default 'memory'), newest first. Returns at most `limit` of them.

    About two thirds of the room goes to the best word matches, the rest to the newest memories not already picked.
    """
    rows = list(rows)
    if len(rows) <= limit: return rows
    q = set(tokens(question))
    docs = [tokens(r[key]) for r in rows]
    n = len(docs)
    avg = (sum(len(d) for d in docs) / n) or 1.0
    df = {}
    for d in docs:
        for t in set(d): df[t] = df.get(t, 0) + 1
    scores = []
    for i, d in enumerate(docs):
        if not d or not q: scores.append(0.0); continue
        tf = {}
        for t in d: tf[t] = tf.get(t, 0) + 1
        s = 0.0
        for t in q:
            f = tf.get(t)
            if not f: continue
            idf = math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5))
            s += idf * (f * (k1 + 1)) / (f + k1 * (1 - b + b * len(d) / avg))
        scores.append(s)
    want = max(1, (limit * 2 + 2) // 3)
    order = sorted(range(n), key=lambda i: (-scores[i], i))  # ties keep newest first
    chosen = [i for i in order if scores[i] > 0][:want]
    for i in range(n):  # fill with the newest
        if len(chosen) >= limit: break
        if i not in chosen: chosen.append(i)
    return [rows[i] for i in chosen]
