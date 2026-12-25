from app.config import Settings


def test_the_default_model_is_not_a_retired_one(monkeypatch):
    monkeypatch.delenv("GEMINI_MODEL", raising=False)

    settings = Settings(_env_file=None, database_url="postgresql://unused.invalid/none")

    assert settings.gemini_model == "gemini-3.5-flash-lite"


def test_the_times_of_the_emoji_are_settings(monkeypatch):
    for name in ("EMOJI_TIMEOUT_SECONDS", "BACKFILL_AFTER_CHANGE_SECONDS"):
        monkeypatch.delenv(name, raising=False)
    usual = Settings(_env_file=None, database_url="postgresql://unused.invalid/none")
    monkeypatch.setenv("EMOJI_TIMEOUT_SECONDS", "0.5")
    monkeypatch.setenv("BACKFILL_AFTER_CHANGE_SECONDS", "7")
    set_by_hand = Settings(_env_file=None, database_url="postgresql://unused.invalid/none")

    assert 1 <= usual.emoji_timeout_seconds <= 3  # about two seconds: a lookup is not held back longer for a decoration
    assert 1 <= usual.backfill_after_change_seconds <= 10  # a few seconds after the change of a phone
    assert (set_by_hand.emoji_timeout_seconds, set_by_hand.backfill_after_change_seconds) == (0.5, 7)
