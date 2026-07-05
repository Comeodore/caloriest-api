from functools import lru_cache
from pydantic_settings import BaseSettings

BASE_URL = "https://www.tablycjakalorijnosti.com.ua"
AUTOCOMPLETE_PATH = "/autocomplete/foodstuff-activity-meal"
DETAIL_PREFIX = "/stravy/"
USER_AGENT = "Caloriest/1.0 (hello@caloriest.app)"


class Settings(BaseSettings):
    database_url: str
    http_timeout_seconds: float = 20.0
    search_page_size: int = 20
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"
    gemini_neg_cache_days: int = 1

    admin_token: str = ""
    firebase_project_id: str = "caloriest-febf1"
    backfill_gemini_model: str = ""
    backfill_collections: str = "foods,ingredients,dishes,diary"
    backfill_start_hour: int = 2
    backfill_end_hour: int = 6
    backfill_delay_seconds: float = 2.0
    backfill_max_per_run: int = 0
    backfill_check_interval_seconds: int = 600

    class Config:
        env_file = ".env"
        extra = "ignore"


@lru_cache
def get_settings() -> Settings:
    return Settings()
