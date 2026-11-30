"""Test setup. The real psycopg2 / openai / PyPDF2 packages are not needed for these tests, so tiny stand-ins are installed
before app.py is imported. Nothing here talks to a real database or to Groq."""
import os, sys, types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path: sys.path.insert(0, ROOT)


def _stub(name, **attrs):
    if name in sys.modules: return sys.modules[name]
    m = types.ModuleType(name)
    for k, v in attrs.items(): setattr(m, k, v)
    sys.modules[name] = m
    return m


try:
    import psycopg2  # noqa: F401
except ImportError:
    pg = _stub("psycopg2")
    pg.pool = _stub("psycopg2.pool", ThreadedConnectionPool=object)
    pg.errors = _stub("psycopg2.errors")
    pg.extras = _stub("psycopg2.extras", RealDictCursor=object)
    pg.Binary = lambda b: bytes(b)

try:
    import openai  # noqa: F401
except ImportError:
    class _FakeOpenAI:
        def __init__(self, *a, **k): pass
    _stub("openai", OpenAI=_FakeOpenAI)

try:
    import PyPDF2  # noqa: F401
except ImportError:
    _stub("PyPDF2", PdfReader=object)

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("GROQ_API_KEY", "test")
