"""Test-wide safety net, loaded by pytest before any test module imports the app.

database.py loads the local .env on import, and a developer's .env usually holds the
production Supabase DATABASE_URL. Without this file, a plain `pytest` run would point
database.engine (and the app lifespan: create_all, migrations, seeding, the push
notification worker) at production. load_dotenv(override=False) keeps values that are
already set, so setting them here wins over .env.
"""
import os
import tempfile

_TEST_DB_DIR = tempfile.mkdtemp(prefix="apartment_pytest_")
os.environ["DATABASE_URL"] = "sqlite:///" + os.path.join(_TEST_DB_DIR, "pytest_default.db").replace("\\", "/")

# Never let a test reach a real (paid) AI provider with keys from .env; tests mock providers explicitly.
for _key in ("GEMINI_API_KEY", "MISTRAL_API_KEY", "GROQ_API_KEY", "OPENROUTER_API_KEY"):
    os.environ[_key] = ""

# Pin deterministic test auth secrets so a real APP_PASSCODE/SECRET_KEY in .env never breaks local tests.
os.environ.setdefault("APP_PASSCODE", "apartment123")
os.environ.setdefault("SECRET_KEY", "apartment-hub-secret-salt-2026")
