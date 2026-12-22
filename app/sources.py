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


def gtin14(code) -> str:
    c = (code or "").strip()
    return c.zfill(14) if c.isdigit() and len(c) <= 14 else c


def has_check_digit(code: str) -> bool:
    """Whether the last digit of a GTIN-14 is the check digit of the others."""
    return sum(int(d) * (3 if i % 2 == 0 else 1) for i, d in enumerate(code)) % 10 == 0


def is_internal(code: str) -> bool:
    """Whether a code from gtin14() is one a shop gave its own goods: outside that shop it means something else."""
    if not code.isdigit():
        return True
    if len(code) != 14:
        return False
    if code.startswith("000000"):  # EAN-8
        return code[6] == "2"
    return code[1] == "2" or code[1:3] in ("02", "04")


def retail_code(raw) -> Optional[str]:
    """The GTIN-14 of an EAN-8, UPC-A or EAN-13 that means the same product in every shop. None for any other code."""
    digits = str(raw or "").strip()
    code = gtin14(digits)
    if len(digits) not in (8, 12, 13) or not (digits.isascii() and digits.isdigit()) or not digits.strip("0"):
        return None
    return code if has_check_digit(code) and not is_internal(code) else None


def weighed_code(code: str) -> Optional[str]:
    """The zakaz code of what a Novus scale label from gtin14() is stuck on. Its digits 8 to 12 are the weight."""
    if len(code) == 14 and code.startswith("028") and code.isdigit() and has_check_digit(code):
        return f"novus0{code[1:8]}000000"
    return None


@dataclass
class Found:
    """What a source with several stores knows about one product: all of it, or at least its name."""

    product: Optional[dict] = None
    known: Optional[dict] = None
    asked: int = 0
    failed: int = 0


async def drop(tasks) -> None:
    """Cancels what nobody waits for any more."""
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
