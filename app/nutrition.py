import logging
import math
import re
from typing import List, Optional, Tuple

logger = logging.getLogger(__name__)

ATWATER_TOLERANCE = 0.25
ABSOLUTE_SLACK_KCAL = 15.0
KJ_PER_KCAL = 4.184
MAX_KCAL = 900.0
MAX_MACROS_G = 101.5  # in 100 g of a product, when each of the three is rounded up to a whole gram

ALCOHOL_KCAL = 7.0
ALCOHOL_DENSITY = 0.789

# Atwater factor and the EU 1169/2011 tolerance below 10 g/100 g, per macronutrient.
# A label whose own energy leaves less room than its tolerance for a nutrient is
# declaring zero of it. Fat carries the tighter 1.5 g band and the 9 kcal factor.
_MACRO_RULES = {
    "protein": (4.0, 2.0),
    "fat": (9.0, 1.5),
    "carbs": (4.0, 2.0),
}

# The strongest drink of each kind, in % vol: how much alcohol a name alone can stand for.
_ALCOHOL_NAMES = (
    (60.0, re.compile(
        r"\b(горілка|водка|коньяк|бренді|бренди|віскі|виски|лікер|ликер|ром|джин|текіла|текила|настоянка|настойка"
        r"|vodka|cognac|brandy|whisky|whiskey|liqueur|rum|gin|tequila)\b", re.IGNORECASE)),
    (22.0, re.compile(
        r"\b(вино|шампанське|шампанское|просекко|вермут|wine|champagne|prosecco|vermouth|аперитив\w*)\b", re.IGNORECASE)),
    (14.0, re.compile(r"\b(пиво|сидр|слабоалкогольн\w*|beer|lager|cider)\b", re.IGNORECASE)),
    (60.0, re.compile(r"\b(алкогольн|спиртн)", re.IGNORECASE)),  # any drink, when nothing above says which
)
_NOT_ALCOHOL = re.compile(
    r"безалкогольн|без алкоголю|без алкоголя|non[- ]?alcoholic|alcohol[- ]?free|\b0[.,]0\b|оцет|уксус|vinegar",
    re.IGNORECASE,
)
_STRENGTH = re.compile(r"(\d+(?:[.,]\d+)?)\s*%\s*(?:об|vol|alc)\b", re.IGNORECASE)


def alcohol_grams(percent_vol: float) -> float:
    return percent_vol * ALCOHOL_DENSITY


def alcohol_limit(name: Optional[str]) -> float:
    """The most alcohol, in g per 100 ml, that a product with this name can hold. 0 when it is not a drink with alcohol."""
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
    kcal: Optional[float],
    protein: Optional[float],
    fat: Optional[float],
    carbs: Optional[float],
    alcohol: float = 0.0,
    alcohol_up_to: float = 0.0,
) -> Tuple[bool, Optional[float]]:
    """Whether the macros fit in 100 g and the energy is theirs. `alcohol` is a known content in g, `alcohol_up_to` a
    possible one."""
    if kcal is None or protein is None or fat is None or carbs is None:
        return True, None
    expected = atwater_kcal(protein, fat, carbs) + ALCOHOL_KCAL * alcohol
    ok = fit_in_100_g(protein, fat, carbs) and _between(kcal, expected, expected + ALCOHOL_KCAL * alcohol_up_to)
    return ok, round(expected, 1)


def usable_label(per100: dict, name: Optional[str]) -> dict:
    """The numbers of a shop label if they are physically possible, otherwise the same keys without values.

    Fibre and sweeteners are declared within the carbohydrates and carry less than 4 kcal/g, so carbohydrates only set
    the upper bound here. Energy that fits as kilojoules alone was printed in the wrong field and is converted. That
    needs all three macros and a close match, or else a drink whose name hides its alcohol would pass as kilojoules.
    """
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


def resolve_zero_macro(per100: dict, alcohol: float = 0.0) -> List[str]:
    """Read a macronutrient line the label omitted, when its own energy leaves no room for it.

    Retail labels routinely print energy plus two of the three macros and drop the third —
    carbohydrate on meat and cheese, protein on oils and sugar, fat on drinks. Solving the
    Atwater identity for the missing term gives the residual; inside that nutrient's EU
    tolerance band the residual is indistinguishable from zero, so the omission means "none
    of it", not "unknown". A residual above the band is a real content we must not invent,
    so it stays missing. Two or more missing values leave the identity underdetermined and
    are never filled. `alcohol` is a known content in g, whose energy is not a macronutrient's.

    Mutates per100 in place. Returns the names of the values that were filled in.
    """
    kcal = per100.get("kcal")
    if kcal is None:
        return []
    missing = [key for key in _MACRO_RULES if per100.get(key) is None]
    if len(missing) != 1:
        return []

    key = missing[0]
    factor, band = _MACRO_RULES[key]
    accounted = sum(_MACRO_RULES[other][0] * per100[other] for other in _MACRO_RULES if other != key)
    if (kcal - accounted - ALCOHOL_KCAL * alcohol) / factor > band:
        return []
    per100[key] = 0.0
    return [key]
