from typing import Optional, Tuple

ATWATER_TOLERANCE = 0.25
ABSOLUTE_SLACK_KCAL = 15.0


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
