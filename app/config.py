from functools import lru_cache
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    database_url: str
    http_timeout_seconds: float = 20.0  # product photos

    # The app gives up a few seconds after each of these limits.
    source_timeout_seconds: float = 5.0  # one request to a shop or Open Food Facts
    search_timeout_seconds: float = 8.0
    product_timeout_seconds: float = 8.0
    barcode_timeout_seconds: float = 20.0
    ai_timeout_seconds: float = 25.0
    account_timeout_seconds: float = 25.0  # deleting an account; a repeat finishes what is left
    gemini_timeout_seconds: float = 60.0  # one request to Gemini, longer than any lookup: a late answer is still saved
    emoji_timeout_seconds: float = 2.0  # how long a product that Gemini found waits for its emoji; a later answer is kept
    database_timeout_seconds: float = 2.0  # one answer of the database

    zakaz_search_store: str = "482010105"
    zakaz_barcode_stores: str = "482010105,48246401,48215611,48225531,48267601,48221130"
    zakaz_search_limit: int = 30

    silpo_branch_id: str = "1ed43e73-051b-6842-a111-a5ad042eb496"
    silpo_search_limit: int = 12
    silpo_enrich_top_k: int = 12
    silpo_max_concurrent_detail: int = 5

    varus_search_limit: int = 30

    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    gemini_thinking_level: str = "medium"  # minimal, low, medium or high; not every model has all of them
    gemini_neg_cache_days: int = 1

    public_base_url: str = "https://caloriest-api.comeodore.services"
    image_cache_dir: str = "/data/images"
    recipe_image_dir: str = "/data/images/recipe"
    recipe_share_max_bytes: int = 1024 * 1024
    recipe_image_max_bytes: int = 5 * 1024 * 1024
    recipe_image_max_per_user: int = 500

    # Sign in with Apple. Without the first two or the file the service runs and answers 503 to a sign-in.
    apple_team_id: str = ""
    apple_key_id: str = ""
    apple_bundle_id: str = "comeodore.Caloriest"
    apple_key_file: str = "/app/apple-key.p8"

    admin_token: str = ""
    moved_uids: str = ""  # Firebase uids whose accounts move to the new server, from before the last export on
    firebase_project_id: str = "caloriest-febf1"
    # The emoji job, each night and after a change of a phone; deploy.sh turns it off in the container it only tries.
    backfill_enabled: bool = True
    backfill_gemini_model: str = ""
    backfill_start_hour: int = 2
    backfill_end_hour: int = 6
    backfill_delay_seconds: float = 2.0
    backfill_after_change_seconds: float = 3.0  # from the last change of an account to the look at its rows
    backfill_max_per_run: int = 0
    backfill_check_interval_seconds: int = 600

    class Config:
        env_file = ".env"
        extra = "ignore"


@lru_cache
def get_settings() -> Settings:
    return Settings()
