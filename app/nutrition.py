import logging
import math
import re
from typing import Optional, Tuple

logger = logging.getLogger(__name__)

ATWATER_TOLERANCE = 0.25
ABSOLUTE_SLACK_KCAL = 15.0
KJ_PER_KCAL = 4.184
MAX_KCAL = 900.0
MAX_MACROS_G = 101.5  # in 100 g of a product, when each of the three is rounded up to a whole gram

ALCOHOL_KCAL = 7.0
ALCOHOL_DENSITY = 0.789

# The Atwater factor, and the EU 1169/2011 tolerance in g for contents below 10 g in 100 g.
_MACRO_RULES = {
    "protein": (4.0, 2.0),
    "fat": (9.0, 1.5),
    "carbs": (4.0, 2.0),
}

# The strongest drink of each kind, in % vol. The first match counts, so the words for any drink stand last.
_ALCOHOL_NAMES = (
    (60.0, re.compile(
        r"\b(горілка|водка|коньяк|бренді|бренди|віскі|виски|лікер|ликер|ром|джин|текіла|текила|настоянка|настойка"
        r"|vodka|cognac|brandy|whisky|whiskey|liqueur|rum|gin|tequila)\b", re.IGNORECASE)),
    (22.0, re.compile(
        r"\b(вино|шампанське|шампанское|просекко|вермут|wine|champagne|prosecco|vermouth|аперитив\w*)\b", re.IGNORECASE)),
    (14.0, re.compile(r"\b(пиво|сидр|слабоалкогольн\w*|beer|lager|cider)\b", re.IGNORECASE)),
    (60.0, re.compile(r"\b(алкогольн|спиртн)", re.IGNORECASE)),
)
_NOT_ALCOHOL = re.compile(
    r"безалкогольн|без алкоголю|без алкоголя|non[- ]?alcoholic|alcohol[- ]?free|\b0[.,]0\b|оцет|уксус|vinegar",
    re.IGNORECASE,
)
_STRENGTH = re.compile(r"(\d+(?:[.,]\d+)?)\s*%\s*(?:об|vol|alc)\b", re.IGNORECASE)


def alcohol_grams(percent_vol: float) -> float:
    return percent_vol * ALCOHOL_DENSITY


def alcohol_limit(name: Optional[str]) -> float:
    name = name or ""
    strength = _STRENGTH.search(name)
    if strength:
        return alcohol_grams(float(strength.group(1).replace(",", ".")))
    if _NOT_ALCOHOL.search(name):
        return 0.0
    for percent_vol, names in _ALCOHOL_NAMES:
        if names.search(name):
            return alcohol_grams(percent_vol)
    return 0.0


def atwater_kcal(protein: float, fat: float, carbs: float) -> float:
    return 4.0 * protein + 9.0 * fat + 4.0 * carbs


def _between(kcal: float, low: float, high: float, slack: float = ABSOLUTE_SLACK_KCAL) -> bool:
    return low - max(ATWATER_TOLERANCE * low, slack) <= kcal <= high + max(ATWATER_TOLERANCE * high, slack)


def fit_in_100_g(*macros: Optional[float]) -> bool:
    return sum(grams or 0.0 for grams in macros) <= MAX_MACROS_G


def macros_consistent(
    kcal: float,
    protein: float,
    fat: float,
    carbs: float,
    alcohol: float = 0.0,
    alcohol_up_to: float = 0.0,
) -> Tuple[bool, float]:
    """`alcohol` is a known content in g, `alcohol_up_to` a possible one."""
    expected = atwater_kcal(protein, fat, carbs) + ALCOHOL_KCAL * alcohol
    ok = fit_in_100_g(protein, fat, carbs) and _between(kcal, expected, expected + ALCOHOL_KCAL * alcohol_up_to)
    return ok, round(expected, 1)


def usable_label(per100: dict, name: Optional[str]) -> dict:
    """Fibre and sweeteners are declared as carbohydrates and have less than 4 kcal/g, so carbohydrates set only the upper
    bound. Energy that fits only as kJ was printed in the wrong field and is converted: that needs all three macros and a
    close match, or a drink whose name hides its alcohol would pass as kJ."""
    kcal = per100.get("kcal")
    if kcal is None:
        return per100
    protein, fat, carbs = (per100.get(key) for key in _MACRO_RULES)
    low = atwater_kcal(protein or 0.0, fat or 0.0, 0.0)
    possible = fit_in_100_g(protein, fat, carbs)
    if None in (protein, fat, carbs):
        if possible and kcal <= MAX_KCAL and _between(kcal, low, math.inf):
            return per100
    elif possible:
        full = atwater_kcal(protein, fat, carbs)
        high = full + ALCOHOL_KCAL * alcohol_limit(name)
        if _between(kcal, low, high):
            return per100
        if _between(kcal / KJ_PER_KCAL, full, high, slack=0.0):
            return {**per100, "kcal": round(kcal / KJ_PER_KCAL, 1)}
    logger.warning(f"⚠️ label numbers do not add up: '{name}' kcal={kcal} macros={protein}/{fat}/{carbs}")
    return dict.fromkeys(per100)


def resolve_zero_macro(per100: dict, alcohol: float = 0.0) -> None:
    """A label often leaves out the one macro that the product has none of. It is filled with 0, in place, only when the energy
    leaves less room for it than the EU tolerance: a larger rest is a real content, which must not be invented."""
    kcal = per100.get("kcal")
    if kcal is None:
        return
    missing = [key for key in _MACRO_RULES if per100.get(key) is None]
    if len(missing) != 1:
        return

    key = missing[0]
    factor, band = _MACRO_RULES[key]
    accounted = sum(_MACRO_RULES[other][0] * per100[other] for other in _MACRO_RULES if other != key)
    if (kcal - accounted - ALCOHOL_KCAL * alcohol) / factor > band:
        return
    per100[key] = 0.0
