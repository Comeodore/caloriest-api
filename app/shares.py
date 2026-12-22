"""The body of a shared recipe, as the app writes it: see RecipeShareEnvelope in the app."""
import json
import math
import re
from typing import Any

from pydantic import BaseModel

MAX_DISHES = 15
MAX_DEPTH = 16  # the app needs 6

# Wide on purpose: they stop nonsense, and the app that opens the share applies its own tighter ones.
MAX_PER_100G = {"k": 100_000, "p": 10_000, "f": 10_000, "c": 10_000}
MAX_INGREDIENT_G = 100_000
MAX_WHOLE_DISH = 10_000_000  # its weight, energy and macros
MAX_DISH_PER_100G = MAX_WHOLE_DISH * 100  # the whole dish over a cooked weight, which the app lets be 1 g

_UNSTORABLE = re.compile("[\0\ud800-\udfff]")  # Postgres refuses them in jsonb


class RecipeShare(BaseModel):
    v: int
    d: list


def _finite(text: str) -> float:
    number = float(text)
    if not math.isfinite(number):
        raise ValueError("not a finite number")
    return number


def _storable(value: Any, depth: int = 1) -> bool:
    if isinstance(value, str):
        return not _UNSTORABLE.search(value)
    if isinstance(value, (dict, list)):
        children = [*value, *value.values()] if isinstance(value, dict) else value
        return depth <= MAX_DEPTH and all(_storable(child, depth + 1) for child in children)
    return True


def _within(record: Any, limits: dict) -> bool:
    """Whether the numbers of the record are numbers within their limits. What is missing or null is left to the app."""
    return record is None or isinstance(record, dict) and all(
        value is None or type(value) in (int, float) and abs(value) <= limits[key]
        for key, value in record.items() if key in limits
    )


def _ingredient_ok(ingredient: Any) -> bool:
    return (
        isinstance(ingredient, dict)
        and _within(ingredient, {"g": MAX_INGREDIENT_G})
        and _within(ingredient.get("p"), MAX_PER_100G)
    )


def _dish_ok(dish: Any) -> bool:
    if not isinstance(dish, dict):
        return False
    ingredients = dish.get("ing")
    return (
        _within(dish, {"raw": MAX_WHOLE_DISH, "ck": MAX_WHOLE_DISH})
        and _within(dish.get("t"), dict.fromkeys(MAX_PER_100G, MAX_WHOLE_DISH))
        and _within(dish.get("p"), dict.fromkeys(MAX_PER_100G, MAX_DISH_PER_100G))
        and (ingredients is None or isinstance(ingredients, list) and all(map(_ingredient_ok, ingredients)))
    )


def parse_share(body: bytes) -> RecipeShare:
    """Raises ValueError for a body that no app could open."""
    try:
        data = json.loads(body, parse_float=_finite, parse_constant=_finite)
    except RecursionError:
        raise ValueError("nested too deep") from None
    share = RecipeShare.model_validate(data)
    if share.v == 1 and not (1 <= len(share.d) <= MAX_DISHES and _storable(share.d) and all(map(_dish_ok, share.d))):
        raise ValueError("not a list of recipes")
    return share
