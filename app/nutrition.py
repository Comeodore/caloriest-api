from typing import List, Optional, Tuple

ATWATER_TOLERANCE = 0.25
ABSOLUTE_SLACK_KCAL = 15.0

# Atwater factor and the EU 1169/2011 tolerance below 10 g/100 g, per macronutrient.
# A label whose own energy leaves less room than its tolerance for a nutrient is
# declaring zero of it. Fat carries the tighter 1.5 g band and the 9 kcal factor.
_MACRO_RULES = {
    "protein": (4.0, 2.0),
    "fat": (9.0, 1.5),
    "carbs": (4.0, 2.0),
}


def atwater_kcal(protein: float, fat: float, carbs: float) -> float:
    return 4.0 * protein + 9.0 * fat + 4.0 * carbs


def macros_consistent(
    kcal: Optional[float],
    protein: Optional[float],
    fat: Optional[float],
    carbs: Optional[float],
    tolerance: float = ATWATER_TOLERANCE,
) -> Tuple[bool, Optional[float]]:
    if kcal is None or protein is None or fat is None or carbs is None:
        return True, None
    expected = atwater_kcal(protein, fat, carbs)
    allowed = max(tolerance * expected, ABSOLUTE_SLACK_KCAL)
    return abs(kcal - expected) <= allowed, round(expected, 1)


def resolve_zero_macro(per100: dict) -> List[str]:
    """Read a macronutrient line the label omitted, when its own energy leaves no room for it.

    Retail labels routinely print energy plus two of the three macros and drop the third —
    carbohydrate on meat and cheese, protein on oils and sugar, fat on drinks. Solving the
    Atwater identity for the missing term gives the residual; inside that nutrient's EU
    tolerance band the residual is indistinguishable from zero, so the omission means "none
    of it", not "unknown". A residual above the band is a real content we must not invent,
    so it stays missing. Two or more missing values leave the identity underdetermined and
    are never filled.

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
    if (kcal - accounted) / factor > band:
        return []
    per100[key] = 0.0
    return [key]
