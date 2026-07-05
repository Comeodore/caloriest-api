import json
import logging
import re
from typing import Optional

import httpx

from app.config import BASE_URL, AUTOCOMPLETE_PATH, DETAIL_PREFIX, USER_AGENT

logger = logging.getLogger(__name__)
LDJSON_RE = re.compile(r'application/ld\+json[^>]*>(.*?)</script>', re.S)
NUM_RE = re.compile(r"[-\d]+[.,]?\d*")


def _num(text: str) -> Optional[float]:
    m = NUM_RE.search(text)
    if not m:
        return None
    try:
        return float(m.group().replace(",", "."))
    except ValueError:
        return None


def parse_detail(html: str) -> Optional[dict]:
    m = LDJSON_RE.search(html)
    if not m:
        return None
    try:
        data = json.loads(m.group(1))
    except Exception:
        return None
    out = {"name": data.get("name"), "kcal": None, "protein": None, "fat": None, "carbs": None}
    for kw in data.get("keywords", []):
        if ":" not in kw:
            continue
        label, val = kw.split(":", 1)
        label = label.strip().lower()
        if label.startswith("енерг"):
            out["kcal"] = _num(val)
        elif label.startswith("білк"):
            out["protein"] = _num(val)
        elif label.startswith("жир"):
            out["fat"] = _num(val)
        elif label.startswith("вуглевод"):
            out["carbs"] = _num(val)
    return out


class TKClient:
    def __init__(self, timeout: float):
        self._client = httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT}, timeout=timeout, follow_redirects=True
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def autocomplete(self, query: str, page: int = 0) -> list:
        try:
            r = await self._client.get(
                BASE_URL + AUTOCOMPLETE_PATH,
                params={"query": query, "page": page, "format": "json"},
            )
            if r.status_code == 200:
                data = r.json()
                return data if isinstance(data, list) else []
            logger.warning(f"⚠️ autocomplete '{query}' status {r.status_code}")
            return []
        except Exception as e:
            logger.warning(f"⚠️ autocomplete '{query}' error: {e}")
            return []

    async def fetch_detail(self, slug: str) -> Optional[dict]:
        try:
            r = await self._client.get(BASE_URL + DETAIL_PREFIX + slug)
            if r.status_code == 200:
                return parse_detail(r.text)
            logger.warning(f"⚠️ detail '{slug}' status {r.status_code}")
            return None
        except Exception as e:
            logger.warning(f"⚠️ detail '{slug}' error: {e}")
            return None
