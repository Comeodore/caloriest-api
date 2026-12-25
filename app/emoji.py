"""The small picture of a product or a recipe: one emoji of a closed list, or none.

One instruction serves both, because a salad is a salad whether it was bought or cooked. The model answers in a form whose
`emoji` can only be an entry of EMOJI or null, and the answer is checked against the list here once more: anything else
is a failure, not an answer. Every answer is kept in the table emoji_picks under a hash of its question, so the same thing gets the same picture in every account and
is asked once, and the table holds no word that a user typed. Raise PROMPT_VERSION with any change of INSTRUCTION, of
EMOJI or of what a question says: the answers kept for another version count as not kept.
"""
import hashlib
import json
import re
from typing import Iterable, NamedTuple, Optional, Tuple

from app.text import fold, strip_brand_from_name, strip_pack_size

PROMPT_VERSION = 1

# Unicode's Food & Drink without the dishware, and six of other groups that stand for foods without a picture. All of
# Emoji 15.0 or older and none a joined sequence, so iOS 17.0 draws every one.
EMOJI = tuple("""
🍇 🍈 🍉 🍊 🍋 🍌 🍍 🥭 🍎 🍏 🍐 🍑 🍒 🍓 🫐 🥝 🍅 🫒 🥥
🥑 🍆 🥔 🥕 🌽 🌶️ 🫑 🥒 🥬 🥦 🧄 🧅 🍄 🥜 🫘 🌰 🫚 🫛
🍞 🥐 🥖 🫓 🥨 🥯 🥞 🧇 🧀 🍖 🍗 🥩 🥓 🍔 🍟 🍕 🌭 🥪 🌮 🌯 🫔 🥙 🧆 🥚 🍳 🥘 🍲 🫕 🥣 🥗 🍿 🧈 🧂 🥫
🍱 🍘 🍙 🍚 🍛 🍜 🍝 🍠 🍢 🍣 🍤 🍥 🍡 🥟
🦀 🦞 🦐 🦑 🦪
🍦 🍧 🍨 🍩 🍪 🎂 🍰 🧁 🥧 🍫 🍬 🍭 🍮 🍯
🥛 ☕ 🫖 🍵 🍶 🍾 🍷 🍸 🍹 🍺 🥂 🥃 🥤 🧋 🧃 🧉 🧊
🫙 🐟 💧 🌿 🌻 🌾
""".split())

INSTRUCTION = """You choose the small picture that stands next to a food in the list of a calorie diary: one
emoji from the allowed list. The user has to recognise the row at a glance, so show the food as
it is eaten or as it stands on the shelf. Names are in Ukrainian, Russian or English.

The question is a product (a name, sometimes a brand) or a home recipe (a name and its main
ingredients with their share of the weight).

Decide in this order and stop at the first rule that applies:
1. Form. When the name says what kind of dish or product it is, show that kind: soup, salad,
   wrap, sandwich, burger, pizza, pasta, dumplings, pancakes, skewers, pan dish, porridge, cake,
   cookie, chocolate bar, candy, ice cream, bread, cheese, sauce, drink. The form wins over what
   it is made of and over the brand: a chicken burrito is a wrap, a Caesar salad is a salad,
   Oreo cookies are cookies.
2. Main food. Otherwise show the food it mainly is. For a recipe that is the ingredient with the
   largest share that is not water, oil, sauce or seasoning. For a product it is the food the
   name is about.
3. Nearest relative. When the list has no picture of it, take the closest one of the same family
   that looks alike: cauliflower as broccoli, zucchini as cucumber, turkey as a poultry leg.

A flavour, filling, topping, sauce, marinade or cuisine named inside a dish never decides
("in teriyaki sauce", "with honey", "strawberry"). It decides only when the product itself is
that sauce, honey or fruit.

Conventions of this app for foods that have no picture of their own:
- sauce, ketchup, mustard, mayonnaise, vinegar, dressing, marinade: 🥫; soy, teriyaki and unagi
  sauce: 🍶; pesto and fresh herbs: 🌿
- sunflower oil: 🌻; olive oil and any other vegetable oil: 🫒
- yogurt, kefir, sour cream, cream: 🥛; every cheese, cottage cheese too: 🧀
- cooked grains, porridge and breakfast cereal: 🥣; rice: 🍚; flour, starch, dry grain: 🌾
- potato chips and other crisps: 🍟; crispbread, crackers, dry bread rings: 🍘
- minced meat and cutlets take the picture of their meat: poultry 🍗, other meat 🥩
- sausages: 🌭; ham, bacon and cold cuts: 🥓
- sugar and sweeteners: 🍬
- stir-fry, casserole, lasagna, pilaf and other pan or oven dishes of several foods: 🥘
- water: 💧; soft drinks: 🥤; juice: 🧃

Answer null when the name does not say what the food is ("New product", "Test 2") or it is not
food or drink. A missing picture is better than a wrong one.

Examples, each a question and its answer:

Recipe: Рол у лаваші з куркою
Ingredients by weight: 58% Куряче стегно; 29% Лаваш тонкий; 8% Соус часниковий
{"what": "chicken wrap", "emoji": "🌯"}

Recipe: Кабачки на грилі з м'ятою
Ingredients by weight: 92% Кабачок; 5% Олія соняшникова; 3% М'ята
{"what": "grilled zucchini", "emoji": "🥒"}

Recipe: Тефтелі в томаті
Ingredients by weight: 64% Фарш індичий; 20% Томати у власному соку; 11% Рис
{"what": "turkey meatballs", "emoji": "🍗"}

Product: Йогурт полуничний
{"what": "yogurt", "emoji": "🥛"}

Product: Чипси зі смаком сметани і зелені
Brand: Хрум
{"what": "potato chips", "emoji": "🍟"}

Product: Test 2
{"what": "unknown", "emoji": null}"""

# The model writes the fields in this order, so the emoji follows from what it said the food is. `what` is not kept.
FIELDS = {
    "what": {"type": "string", "description": "What it is, in one to three English words"},
    # Null beside the list and not in it: an enum is documented for strings and numbers only.
    "emoji": {"anyOf": [{"type": "string", "enum": list(EMOJI)}, {"type": "null"}]},
}

LONGEST_NAME = 100  # characters of a name that a question takes; a longer name says nothing more
LONGEST_PART = 50  # of a brand, and of the name of an ingredient
MOST_INGREDIENTS = 6
_VARIATION = "\ufe0f"
_LISTED = {emoji.replace(_VARIATION, ""): emoji for emoji in EMOJI}
_MARKS = re.compile("[®™©]")


class Question(NamedTuple):
    key: str  # its answer is kept under this: letter case, spaces, ®, the pack size and a brand in the name change nothing
    text: str  # what the model reads


def _plain(text: Optional[str]) -> str:
    return " ".join(_MARKS.sub(" ", text or "").split())


def _name(name: Optional[str], brand: Optional[str], longest: int) -> str:
    """A name as the model reads it: without the brand, which has a line of its own, and without the size of the pack."""
    return strip_pack_size(strip_brand_from_name(_plain(name), _plain(brand)))[:longest]


def _key(kind: str, *parts: str) -> str:
    folded = "\n".join([kind, *(" ".join(fold(part).split()) for part in parts)])
    return hashlib.sha256(folded.encode()).hexdigest()


def product_question(name: Optional[str], brand: Optional[str] = None) -> Question:
    name, brand = _name(name, brand, LONGEST_NAME), _plain(brand)[:LONGEST_PART]
    return Question(_key("product", name, brand), f"Product: {name}" + (f"\nBrand: {brand}" if brand else ""))


def recipe_question(name: Optional[str], ingredients: Iterable[Tuple[str, Optional[str], float, float]]) -> Question:
    """`ingredients` is every (name, brand, grams, kcal in 100 g) of the recipe. The question lists the heaviest that have
    calories, so no water and no salt, each with its share of the weight of all of them. The share stands before the
    name, which may end in a percent of its own. The key has the names without the shares, in one order: the same dish
    with other grams, in another account, is the same question."""
    ingredients = list(ingredients)
    total = sum(grams for _, _, grams, _ in ingredients)
    listed = sorted((part for part in ingredients if part[3] > 0), key=lambda part: -part[2])[:MOST_INGREDIENTS]
    listed = [(_name(part, brand, LONGEST_PART), grams) for part, brand, grams, _ in listed]
    name = _plain(name)[:LONGEST_NAME]
    text = f"Recipe: {name}"
    if listed:
        text += "\nIngredients by weight: " + "; ".join(f"{round(100 * grams / total)}% {part}" for part, grams in listed)
    return Question(_key("recipe", name, *sorted((part for part, _ in listed), key=fold)), text)


def read_pick(text: str) -> Optional[str]:
    """The emoji out of the model's answer, as the list writes it, or None when the model said null: nothing fits, which
    is an answer too. Anything else is out of form, also an emoji that is not of the list or has text around it: a
    failure, which raises ValueError and of which nothing is kept."""
    data = json.loads(text)
    if isinstance(data, dict) and "emoji" in data:
        emoji = data["emoji"]
        if emoji is None:
            return None
        if isinstance(emoji, str) and (listed := _LISTED.get(emoji.replace(_VARIATION, ""))):
            return listed
    raise ValueError("an emoji answer out of form")


class Picker:
    """The one place that chooses an emoji. `db` keeps the answers (app/db.py), `gemini` gives them (app/gemini.py)."""

    def __init__(self, db, gemini):
        self.db = db
        self.gemini = gemini

    @property
    def enabled(self) -> bool:
        return self.gemini.enabled

    async def kept(self, question: Question) -> Tuple[bool, Optional[str]]:
        """Whether the question has an answer of this prompt, and the answer: an emoji or, as firmly, none."""
        row = await self.db.get_emoji_pick(question.key)
        if not row or row["prompt_version"] != PROMPT_VERSION:
            return False, None
        return True, row["emoji"]

    async def ask(self, question: Question) -> Optional[str]:
        """Asks the model and keeps what it said, also when that is "none". A failure raises and keeps nothing."""
        emoji = read_pick(await self.gemini.emoji_answer(question.text))
        await self.db.set_emoji_pick(question.key, emoji, PROMPT_VERSION)
        return emoji

    async def pick(self, question: Question) -> Optional[str]:
        known, emoji = await self.kept(question)
        return emoji if known else await self.ask(question)
