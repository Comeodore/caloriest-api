import hashlib
import logging
import re
import time
from pathlib import Path
from typing import Optional

import httpx

logger = logging.getLogger(__name__)

USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko)"
MISSING_TTL_SECONDS = 6 * 3600
FAILURE_TTL_SECONDS = 10 * 60
_SAFE = re.compile(r"[^A-Za-z0-9._-]")

MEDIA_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}


def _ext_for(url: str, content_type: Optional[str]) -> str:
    ct = (content_type or "").split(";")[0].strip().lower()
    for ext, mt in MEDIA_TYPES.items():
        if mt == ct and ext != ".jpeg":
            return ext
    path = url.split("?", 1)[0].lower()
    for ext in MEDIA_TYPES:
        if path.endswith(ext):
            return ".jpg" if ext == ".jpeg" else ext
    return ".jpg"


def _servable(url: str) -> str:
    """Silpo stopped serving 800x800, the size that rows stored before December 2026 point at."""
    return url.replace("//images.silpo.ua/products/800x800/", "//images.silpo.ua/products/600x600/", 1)


class ImageStore:
    def __init__(self, cache_dir: str, timeout: float):
        self._dir = Path(cache_dir)
        self._negative: dict[str, float] = {}
        self._client = httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT, "Accept": "image/*"},
            timeout=timeout,
            follow_redirects=True,
        )

    def prepare(self) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        logger.info(f"🖼️ image cache ready at {self._dir}")

    async def close(self) -> None:
        await self._client.aclose()

    def _key(self, slug: str) -> str:
        key = _SAFE.sub("_", slug)
        # Every Cyrillic letter becomes the same character, so such slugs need more to stay apart.
        return key if slug.isascii() else f"{key[:64]}-{hashlib.sha256(slug.encode()).hexdigest()[:16]}"

    def cached_path(self, slug: str) -> Optional[Path]:
        key = self._key(slug)
        for ext in MEDIA_TYPES:
            p = self._dir / f"{key}{ext}"
            if p.exists():
                return p
        return None

    def _remember_failure(self, slug: str, ttl: int) -> None:
        self._negative[slug] = time.time() + ttl

    def _negative_hit(self, slug: str) -> bool:
        until = self._negative.get(slug)
        if until is None:
            return False
        if until < time.time():
            self._negative.pop(slug, None)
            return False
        return True

    async def get_or_fetch(self, slug: str, upstream_url: str) -> Optional[Path]:
        cached = self.cached_path(slug)
        if cached:
            return cached
        if self._negative_hit(slug):
            return None
        try:
            r = await self._client.get(_servable(upstream_url))
        except Exception as e:
            logger.warning(f"⚠️ image fetch {slug} error: {e}")
            self._remember_failure(slug, FAILURE_TTL_SECONDS)
            return None
        if r.status_code != 200 or not r.content:
            logger.info(f"🖼️ image fetch {slug} upstream status {r.status_code}")
            self._remember_failure(slug, MISSING_TTL_SECONDS if r.status_code in (404, 410) else FAILURE_TTL_SECONDS)
            return None
        ext = _ext_for(upstream_url, r.headers.get("content-type"))
        path = self._dir / f"{self._key(slug)}{ext}"
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_bytes(r.content)
        tmp.replace(path)
        logger.info(f"🖼️ image cached {slug} ({len(r.content)} bytes)")
        return path


JPEG_MAGIC = b"\xff\xd8\xff"


class RecipeImageStore:
    def __init__(self, storage_dir: str):
        self._dir = Path(storage_dir)

    def prepare(self) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        logger.info(f"📷 recipe-image store ready at {self._dir}")

    def path_for(self, image_id: str) -> Path:
        return self._dir / f"{image_id}.jpg"

    def write(self, image_id: str, data: bytes) -> Path:
        path = self.path_for(image_id)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(path)
        return path

    def delete(self, image_id: str) -> None:
        self.path_for(image_id).unlink(missing_ok=True)
