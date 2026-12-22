"""What the food sources share."""
import asyncio
from dataclasses import dataclass
from typing import Optional

import httpx


class SourceUnavailable(Exception):
    """The source did not answer. "Not found" is an answer."""


async def get_json(client: httpx.AsyncClient, path: str, timeout: float, params: Optional[dict] = None) -> Optional[dict]:
    """The JSON object a source answered with, None for 404. Everything else is SourceUnavailable."""
    try:
        async with asyncio.timeout(timeout):
            r = await client.get(path, params=params)
    except (httpx.HTTPError, TimeoutError) as e:
        raise SourceUnavailable(type(e).__name__) from e
    if r.status_code == 404:
        return None
    if r.status_code != 200:
        raise SourceUnavailable(f"status {r.status_code}")
    try:
        data = r.json()
    except ValueError as e:
        raise SourceUnavailable("not JSON") from e
    if not isinstance(data, dict):
        raise SourceUnavailable("not a JSON object")
    return data


@dataclass
class Found:
    """What a source with several stores knows about one product."""

    product: Optional[dict] = None
    asked: int = 0
    failed: int = 0


async def drop(tasks) -> None:
    """Cancels what nobody waits for any more."""
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
