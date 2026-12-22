from app.config import Settings


def test_the_default_model_is_not_a_retired_one(monkeypatch):
    monkeypatch.delenv("GEMINI_MODEL", raising=False)

    settings = Settings(_env_file=None, database_url="postgresql://unused.invalid/none")

    assert settings.gemini_model == "gemini-3.5-flash-lite"
