"""Dishes with the numbers that the restaurant's own site prints for a portion: Gemini finds other tables with other numbers.
A question has to name the dish and nothing else, "Біг Тейсті дабл" is still one for Gemini."""

import re
import unicodedata
from typing import NamedTuple, Optional

from app.gemini import make_slug


class Dish(NamedTuple):
    name: str
    needs: str  # words that have to be in the question
    may: str  # words that change nothing
    portion_g: float
    kcal: float
    protein: float
    fat: float
    carbs: float
    serving_name: str
    own_name: bool = False  # nobody else has such a dish, so the question need not name the restaurant


_BRAND = "McDonald's"
# Typed in from the pages of the dishes at https://www.mcdonalds.com/ua/uk-ua.html, to compare with them twice a year.
_DISHES = (
    Dish("Картопля Фрі велика", "фрі велика", "картопля", 120, 434, 5.2, 21, 54, "велика порція"),
    Dish("Картопля Фрі середня", "фрі", "картопля середня", 90, 330, 4, 16, 41, "середня порція"),
    Dish("Картопля Фрі маленька", "фрі маленька", "картопля", 60, 231, 2.8, 11, 29, "маленька порція"),
    Dish("Картопляні діпи", "діпи", "картопля", 150, 232, 3.3, 5.7, 40.1, "1 порція"),
    Dish("Кетчуп", "кетчуп", "соус", 28, 29, 0.4, 0, 6.7, "1 порція"),
    # The only Big Tasty on sale in Ukraine, so the name without "Сингл" means it too.
    Dish("Біг Тейсті Сингл", "біг тейсті", "сингл бургер", 245, 625, 27, 40, 38, "1 бургер", own_name=True),
    Dish("Чікен МакНагетс, 6 шт.", "нагетс", "чікен 6 шт", 100, 265, 17, 13, 20, "6 шт."),
)
_ALWAYS_MAY = "1 порція"

_RESTAURANT = re.compile(r"\bмак ?дон+ал(?:ь?д)[сз]?\b|\bmc ?donalds?\b|\bмак\b|\bмак(?=наг)|\bmc(?=nug)")
_SAME = {
    other: word
    for word, others in {
        "фрі": "фри fries",
        "картопля": "картопляні картошка картофель картофельные",
        "велика": "большая large",
        "середня": "средняя medium",
        "маленька": "мала маленькая small",
        "діпи": "дипы дипи",
        "кетчуп": "кечуп ketchup",
        "біг": "биг big",
        "тейсті": "тейсти tasty",
        "сингл": "single",
        "бургер": "burger",
        "нагетс": "нагетси нагетсы наггетс наггетси наггетсы nuggets",
        "чікен": "чикен chicken",
        "порція": "порция",
        "шт": "штук",
    }.items()
    for other in others.split()
}


def find_dish(question: str) -> Optional[dict]:
    text = re.sub(r"['’ʼ`]", "", unicodedata.normalize("NFKC", question).casefold())
    text, named = _RESTAURANT.subn(" ", text)
    asked = {_SAME.get(word, word) for word in re.findall(r"\w+", text)}
    for dish in _DISHES:
        needs = set(dish.needs.split())
        if (named or dish.own_name) and needs <= asked <= needs | set(f"{dish.may} {_ALWAYS_MAY}".split()):
            return _row(dish)
    return None


def _row(dish: Dish) -> dict:
    return {
        "slug": make_slug(_BRAND, dish.name),
        "name": dish.name,
        "brand": _BRAND,
        **{key: round(getattr(dish, key) * 100 / dish.portion_g, 1) for key in ("kcal", "protein", "fat", "carbs")},
        "is_liquid": False,
        "source": "gemini",  # only a product of gemini is sent with its serving
        "default_serving_g": dish.portion_g,
        "serving_name": dish.serving_name,
    }
