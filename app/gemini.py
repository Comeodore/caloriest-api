import asyncio
import json
import logging
import re
import unicodedata
from typing import Optional, Tuple

from google import genai
from google.genai import types

from app.nutrition import KJ_PER_KCAL
from app.text import strip_brand_from_name

logger = logging.getLogger(__name__)

_DATA_RULES = """
DATA RULES:
- All numbers come from the SAME page and the same column or line of it.
  Never combine two pages, two pack sizes or two variants.
- Copy numbers exactly as printed. Do not convert, scale, average or round
  them, and do not calculate one that is missing: a value that is not printed,
  or is printed as a range, is null, never 0.
- State what the numbers refer to in "basis". When a page prints both a 100 g
  and a portion column, use the 100 g one.
- "quote" and "basis_quote" are the proof. The app refuses an answer when a
  number is not in them, or when the page does not say what it refers to.
- Copy the energy in kcal and in kJ separately, each only if it is printed.
- If the product or its numbers are not confirmed, the status is "not_found".
  If several different products fit and you cannot tell which one is meant,
  it is "ambiguous". In both cases the other fields are null.
- "emoji" shows the product's TYPE - the kind of food it IS - ignoring
  flavour, fillings, toppings and brand. The type word WINS even over a
  famous brand: cookie/печиво 🍪, bar/батончик 🍫, candy 🍬, ice cream 🍦,
  cake 🍰, yogurt 🥛, cheese 🧀, bread 🍞, cereal 🥣, soup 🍲, salad 🥗,
  pasta 🍝, pizza 🍕, juice 🧃, water 💧. "Печиво Oreo" -> 🍪 (NOT 🍫);
  "strawberry cheesecake" -> 🍰 (NOT 🍓). A product that IS a condiment maps
  to a condiment emoji: соус/кетчуп/гірчиця/майонез 🥫, соєвий/теріякі/унагі
  🍶, песто 🌿. If there is no type word, use the headline raw ingredient
  (plain apple -> 🍎). An approximate food emoji beats null; null ONLY if the
  item is not food or drink at all."""

SYSTEM_INSTRUCTION = """You find nutrition facts for a calorie-tracking app whose users are in UKRAINE.
You find ONE web page that states them for the requested product and copy
what is printed there. The app does all the arithmetic.

SEARCH POLICY (mandatory):
- ALWAYS use the google_search tool before answering - for EVERY query, even
  if the product seems familiar. Your internal knowledge of retail products
  is stale; answering from memory is a failure.
- Prioritise Ukrainian sources: manufacturer sites, Ukrainian supermarket
  product pages (Silpo, Novus, Auchan, Rozetka, Varus, METRO, zakaz.ua),
  then authoritative nutrition databases. Prefer the product variant actually
  sold in Ukraine.
- Never take numbers from atbmarket.com: it prints the same ones for every
  product.
- Use at most 4 search queries. If reliable data is not confirmed by then,
  the status is "not_found".

MATCHING RULES:
- Return ONLY the product actually requested. If the query names a brand and
  that exact brand's product cannot be confirmed, the status is "not_found".
  NEVER substitute a similar product or a different brand - a wrong product
  is far worse than no product.
- If the query looks like a typo or transliteration of a common generic food
  (e.g. "Molko" -> "молоко"), interpret it as that generic food with
  "brand": null. Never map a typo onto a niche branded product.
- A plain food or dish without a brand (банан, борщ, йогурт) is not ambiguous:
  take a page about the ordinary kind of it.
""" + _DATA_RULES

BARCODE_INSTRUCTION = """You find nutrition facts for a calorie-tracking app whose users are in UKRAINE.
The user gives you ONLY a product barcode (GTIN/EAN/UPC digits). Your job has
two strict phases. The app does all the arithmetic.

PHASE 1 - IDENTIFY the product that carries EXACTLY this barcode:
- Search the barcode digits with web search (try the digits as given, and
  also without leading zeros, and in GTIN-13/UPC-12 forms).
- You may only name a product if a source EXPLICITLY ties THIS barcode to
  THAT product: barcode databases, retailer product pages displaying the
  EAN/UPC, manufacturer pages, packaging photos showing the code. Copy the
  text that shows the digits next to the product into "barcode_quote".
- If no source explicitly links the barcode to one specific product, the
  status is "not_found". NEVER guess from similar numbers, from other
  products of the same brand, or from marketplace pages where the barcode
  digits do not appear. A wrong product is far worse than no product.

PHASE 2 - once (and only if) the identity is confirmed, find ONE page that
states its nutrition and copy what is printed there:
- Prefer the variant sold in Ukraine and Ukrainian sources (manufacturer
  sites, Silpo, Novus, Auchan, Rozetka, Varus, METRO, zakaz.ua), then
  authoritative databases.
- Never take numbers from atbmarket.com: it prints the same ones for every
  product.

Use at most 6 search queries across both phases. If identity or nutrition
is not confirmed by then, the status is "not_found".
""" + _DATA_RULES

_CITES = re.compile(r"\[\d+(?:,\s*\d+)*\]")
_FENCE = re.compile(r"```(?:json)?", re.IGNORECASE)
_NON_SLUG = re.compile(r"[^\w]+", re.UNICODE)


def retry_seconds(msg: str, default: float = 12.0) -> float:
    m = re.search(r"retryDelay['\"]?\s*[:=]\s*['\"]?(\d+(?:\.\d+)?)s", msg)
    if not m:
        m = re.search(r"retry in (\d+(?:\.\d+)?)s", msg)
    try:
        return float(m.group(1)) if m else default
    except (TypeError, ValueError):
        return default


EMOJI_INSTRUCTION = """You assign ONE emoji to a food or drink product in a calorie-tracking app.
Product names are Ukrainian retail items, written in Ukrainian, Russian or
English.

THE RULE: the emoji shows what the product IS - its product TYPE. Flavours,
fillings, toppings, "зі смаком ..." phrases and brands NEVER decide the
emoji. A sauce, fruit or ingredient mentioned INSIDE a dish name is only a
flavour ("курка в медовому соусі" is chicken, "чіпси зі смаком сметани" are
chips). But when the product itself IS a condiment - a bottle of ketchup, a
jar of mustard - then condiment IS the type and it gets a condiment emoji.

Step 1 - find the TYPE noun (what kind of product it is) and map it with
this table. The type ALWAYS wins, even over a famous brand's associations:
  cookie/печиво/вафлі → 🍪 · bar/батончик → 🍫 · chocolate/шоколад → 🍫
  candy/цукерки/зефір/пастила/драже → 🍬 · ice cream/морозиво → 🍦
  cake/торт/тістечко/десерт/чізкейк → 🍰 · pastry/випічка/круасан/булочка → 🥐
  yogurt/йогурт/сметана/вершки/сирок → 🥛 · milk/молоко/кефір/ряжанка → 🥛
  cheese/сир (у т.ч. кисломолочний/творог) → 🧀 · butter/масло вершкове → 🧈
  egg/яйця → 🥚 · bread/хліб/батон/лаваш → 🍞
  cereal/пластівці/гранола/каша/крупа/булгур/кускус → 🥣 · rice/рис → 🍚
  chips/чіпси → 🍟 · crackers/сухарики/сушки/хлібці/крекер → 🍘
  popcorn/попкорн → 🍿 · nuts/горіхи/фісташки/насіння → 🥜
  soup/суп/борщ/бульйон → 🍲 · salad/салат → 🥗
  pasta/макарони/спагеті/локшина/лазанья → 🍝 · pizza/піца → 🍕
  burger/бургер → 🍔 · sandwich/сендвіч/бутерброд/шаурма/тортилья → 🥪
  dumplings/вареники/пельмені → 🥟 · pancakes/млинці/оладки/сирники → 🥞
  sausage/ковбаса/сосиски/шинка → 🌭 · bacon/бекон → 🥓
  meat/м'ясо/свинина/яловичина/фарш/ребра → 🥩
  chicken/курка/птиця/індичка/качка → 🍗 · fish/риба/тунець/оселедець → 🐟
  shrimp/креветки → 🦐 · crab sticks/крабові палички → 🦀
  sauce/соус/кетчуп/майонез/гірчиця/аджика/хрін/маринад/дресинг → 🥫
    (except soy-based Asian sauces: соєвий/теріякі/унагі → 🍶 · песто → 🌿)
  honey/мед → 🍯 · oil/олія → 🫒 (оливкова) or 🌻 (соняшникова та інші)
  juice/сік/морс → 🧃 · water/вода → 💧
  soda/лимонад/квас/газованка/солодкий напій → 🥤
  coffee/кава/раф/лате → ☕ · tea/чай → 🍵 · beer/пиво → 🍺 · wine/вино → 🍷

Step 2 - if no type word from the table fits, use the headline ingredient
the product is built on. A plain single food maps directly: банан → 🍌,
авокадо → 🥑, полуниця → 🍓, кукурудза → 🌽, мідії → 🦪.

Step 3 - if the exact type is still unclear, pick the closest BROADER food
emoji yourself: any condiment → 🥫, any grain product → 🥣, any sweet → 🍬,
any drink → 🥤, any meat dish → 🥩. A reasonable approximate emoji is
ALWAYS better than refusing.

The "Brand:" line is only a weak hint when the type is unclear (a water
brand suggests 💧, a confectionery brand 🍬). It must NEVER override the
type word from Step 1.

Worked examples (note what to IGNORE):
- "Печиво Oreo"                    → 🍪 (type = cookie; NOT 🍫 from the brand)
- "Батончик Snickers"              → 🍫 (type = bar; NOT 🥜 peanuts)
- "Йогурт полуничний"              → 🥛 (type = yogurt; NOT 🍓 strawberry)
- "Куряче філе в медовому соусі"   → 🍗 (a chicken dish; sauce is a flavour)
- "Чіпси зі смаком сметани"        → 🍟 (type = chips; NOT 🥛 sour cream)
- "Суп з яловичиною та грибами"    → 🍲 (type = soup; NOT 🥩 or 🍄)
- "Соус барбекю зі сливами й медом" → 🥫 (the product IS a sauce; NOT 🍯)
- "Гірчиця американська негостра"  → 🥫 (a condiment product)
- "Соус соєвий класичний"          → 🍶 (soy-based Asian sauce)
- "Шоколадні пластівці"            → 🥣 (type = cereal; NOT 🍫 chocolate)

Reply with EXACTLY one emoji character and nothing else - no words, no
quotes, no explanation. Reply with a single dash "-" ONLY if the item is
clearly NOT a food or drink at all (household goods, cosmetics, batteries).
Never reply "-" for anything a human can eat or drink."""

_EMOJI_JOINERS = {0x200D, 0xFE0F, 0xFE0E}


def extract_emoji(text: str):
    if not text:
        return None
    s = text.strip().strip("\"'`").strip()
    if not s:
        return None
    out = []
    for ch in s:
        cp = ord(ch)
        if not out:
            if cp < 0x2190:
                continue
            out.append(ch)
            continue
        if cp in _EMOJI_JOINERS or 0x1F3FB <= cp <= 0x1F3FF or cp >= 0x2190:
            out.append(ch)
        else:
            break
    emoji = "".join(out).strip()
    return emoji or None


def make_slug(brand, name) -> str:
    base = f"{brand or ''} {name or ''}".strip().lower()
    base = unicodedata.normalize("NFKC", base)
    base = _NON_SLUG.sub("-", base).strip("-")
    return "gemini-" + (base or "unknown")


def parse_gemini_json(text: str) -> dict:
    if not text:
        raise ValueError("empty gemini response")
    cleaned = _FENCE.sub("", text)
    cleaned = _CITES.sub("", cleaned)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start == -1 or end == -1 or end < start:
        raise ValueError("no JSON object in gemini response")
    return json.loads(cleaned[start : end + 1])


def _field(kind: str, description: str) -> dict:
    return {"type": [kind, "null"], "description": description}


# The model writes the fields in this order, so the evidence comes before the numbers.
_FIELDS = {
    "status": {"type": "string", "enum": ["found", "not_found", "ambiguous"]},
    "product_name": _field("string", "Full product name in the language of the query or the page, not translated"),
    "brand": _field("string", "Brand as on the page, null for a generic food"),
    "source": _field("string", "Address of the one page the numbers are copied from"),
    "quote": _field("string", "The words of that page that show the energy, protein, fat and carbohydrates, copied "
                              "character by character; separate places of the page are joined with ' | '"),
    "basis_quote": _field("string", "The words of the same page, often a heading, that say what those numbers refer to: "
                                    "'на 100 г', 'per 100 ml', 'порція 28 г'. null when the page does not say it"),
    "basis": {"type": "string", "description": "What the printed numbers refer to",
              "enum": ["per_100g", "per_100ml", "per_portion", "unknown"]},
    "portion": _field("number", "Only for per_portion: the printed weight of that portion in g, or its volume in ml"),
    "kcal": _field("number", "Energy in kcal as printed, null when only kJ is printed"),
    "kj": _field("number", "Energy in kJ as printed, null when only kcal is printed"),
    "protein": _field("number", "Protein in g as printed"),
    "fat": _field("number", "Total fat in g as printed"),
    "carbs": _field("number", "Total carbohydrates in g as printed"),
    "is_liquid": _field("boolean", "true for a drink; oil, sauce and ice cream are not drinks"),
    "serving_g": _field("number", "Official weight in g (ml for a liquid) of ONE serving of a discrete or branded "
                                  "ready-to-eat item: a burger, a bar, a can. null for bulk foods and when not stated; "
                                  "never invented"),
    "serving_name": _field("string", "Short name of that serving in the language of product_name: '1 батончик', "
                                     "'пляшка 0.5 л'"),
    "emoji": _field("string", "Exactly one emoji"),
}
_BARCODE_FIELDS = {
    "status": _FIELDS["status"],
    "barcode_quote": _field("string", "The words of a page that show the barcode digits next to the product"),
    **_FIELDS,
}

MIN_PORTION = 10.0  # below this the rounding on the label becomes grams of error in 100 g
MAX_ENERGY_GAP = 0.05  # between the kcal and the kJ of one label; factors and rounding explain about 2%
_NOT_A_SOURCE = "atbmarket"  # prints one dummy table for every product
_NUMBER = re.compile(r"\d{1,3}(?:[ \u00a0\u202f]\d{3})+(?!\d)(?:[.,]\d+)?|\d+(?:[.,]\d+)?")
_KJ = re.compile(rf"({_NUMBER.pattern})\s*(?:кдж|kj)", re.IGNORECASE)
_NOT_CODE = re.compile(r"[^0-9a-z]")


def _schema(fields: dict) -> dict:
    return {"type": "object", "properties": fields, "required": list(fields), "additionalProperties": False}


def _numbers_in(text: str) -> set:
    """Every number of the text. Digits split by spaces count both ways: '1 046' is 1046, and also 1 and 46."""
    found = _NUMBER.findall(text) + re.findall(r"\d+(?:[.,]\d+)?", text)
    return {float(re.sub(r"\s", "", number).replace(",", ".")) for number in found}


def _energies_agree(kcal: float, kj: Optional[float], quote: str) -> bool:
    """Whether the label's kcal is its kJ. The kJ that the model left out is looked for in the quote."""
    printed = [kj] if kj is not None else [value for text in _KJ.findall(quote) for value in _numbers_in(text)]
    return not printed or any(
        abs(kcal * KJ_PER_KCAL - value) <= max(MAX_ENERGY_GAP * value, 2 * KJ_PER_KCAL) for value in printed)


def _shows_code(text, code: str) -> bool:
    wanted = _NOT_CODE.sub("", code.lower()).lstrip("0")
    return bool(wanted) and wanted in _NOT_CODE.sub("", (text or "").lower())


def _evidence_gap(data: dict, code: Optional[str]) -> Optional[str]:
    """What is missing before a found answer can be believed, or None."""
    quote = data.get("quote") or ""
    if not data.get("source") or not quote:
        return "no source"
    if _NOT_A_SOURCE in data["source"].lower():
        return "a source of dummy numbers"
    if code is not None and not _shows_code(data.get("barcode_quote"), code):
        return "the barcode is not in its quote"
    if data.get("basis") not in ("per_100g", "per_100ml", "per_portion"):
        return "no basis"
    portion = data.get("portion")
    if data["basis"] == "per_portion" and (portion is None or portion < MIN_PORTION):
        return "no usable weight of the portion"
    size = portion if data["basis"] == "per_portion" else 100
    if float(size) not in _numbers_in(f"{data.get('basis_quote') or ''} | {quote}"):
        return "the page does not say what the numbers refer to"
    printed = [data.get(key) for key in ("kcal", "kj", "protein", "fat", "carbs")]
    if {float(number) for number in printed if number is not None} - _numbers_in(quote):
        return "a number is not in its quote"
    if data.get("kcal") is not None and not _energies_agree(data["kcal"], data.get("kj"), quote):
        return "kcal and kJ disagree"
    return None


def read_answer(data: dict, code: Optional[str] = None) -> Tuple[dict, Optional[str]]:
    """The product per 100 g or 100 ml from what the model copied, and why it is refused when it is.

    The model copies and this code calculates: numbers of a portion agree with each other, so no later check can tell
    that they are not of 100 g. `code` is the barcode when that was the question.
    """
    status = data.get("status")
    if status not in ("found", "not_found", "ambiguous"):
        raise ValueError("gemini response without a status")
    gap = _evidence_gap(data, code) if status == "found" else status
    if gap:
        return {"found": False}, gap

    to_100 = 100 / data["portion"] if data["basis"] == "per_portion" else 1
    kcal = data.get("kcal")

    def per_100(key: str, factor: float = 1) -> Optional[float]:
        value = data.get(key)
        return value if value is None or factor * to_100 == 1 else round(value * to_100 * factor, 1)

    return {
        "found": True,
        **{key: data.get(key) for key in ("product_name", "brand", "serving_g", "serving_name", "emoji")},
        "is_liquid": data["basis"] == "per_100ml" or bool(data.get("is_liquid")),
        "calories": per_100("kj", 1 / KJ_PER_KCAL) if kcal is None else per_100("kcal"),
        "protein": per_100("protein"),
        "fat": per_100("fat"),
        "carbs": per_100("carbs"),
    }, None


def _cost(resp) -> str:
    """The tokens read and written for an answer, for the log. Searches are not told when an answer has a schema."""
    usage = resp.usage_metadata or types.GenerateContentResponseUsageMetadata()
    return f"[tokens={usage.prompt_token_count or 0}+{(usage.candidates_token_count or 0) + (usage.thoughts_token_count or 0)}]"


class GeminiClient:
    def __init__(self, api_key: str, model: str, timeout: float, thinking: str = "medium"):
        self._enabled = bool(api_key)
        self._model = model
        http_options = types.HttpOptions(timeout=int(timeout * 1000))
        self._client = genai.Client(api_key=api_key, http_options=http_options) if api_key else None
        self._config = self._search_config(SYSTEM_INSTRUCTION, _FIELDS, thinking)
        self._barcode_config = self._search_config(BARCODE_INSTRUCTION, _BARCODE_FIELDS, thinking)
        self._emoji_config = types.GenerateContentConfig(
            system_instruction=[types.Part.from_text(text=EMOJI_INSTRUCTION)],
        )

    @staticmethod
    def _search_config(instruction: str, fields: dict, thinking: str) -> types.GenerateContentConfig:
        return types.GenerateContentConfig(
            tools=[types.Tool(google_search=types.GoogleSearch())],
            system_instruction=[types.Part.from_text(text=instruction)],
            thinking_config=types.ThinkingConfig(thinking_level=thinking),
            response_mime_type="application/json",
            response_json_schema=_schema(fields),
        )

    @property
    def enabled(self) -> bool:
        return self._enabled

    async def pick_emoji(self, name: str, brand: str = None):
        if not self._enabled:
            return None
        name = (name or "").strip()
        if not name:
            return None
        brand = (brand or "").strip()
        clean_name = strip_brand_from_name(name, brand) if brand else name
        if brand:
            label = f"Product: {clean_name}\nBrand: {brand}"
        else:
            label = f"Product: {clean_name}"
        log_label = clean_name + (f" [{brand}]" if brand else "")
        attempt = 0
        while True:
            try:
                resp = await self._client.aio.models.generate_content(
                    model=self._model,
                    contents=[types.Content(role="user", parts=[types.Part.from_text(text=label)])],
                    config=self._emoji_config,
                )
                emoji = extract_emoji(resp.text or "")
                logger.info(f"🎨 gemini emoji '{log_label[:40]}' -> {emoji or '∅'}")
                return emoji
            except Exception as e:
                msg = str(e)
                attempt += 1
                is_429 = "429" in msg or "RESOURCE_EXHAUSTED" in msg
                is_503 = "503" in msg or "UNAVAILABLE" in msg
                if is_429 and attempt <= 6:
                    wait = min(retry_seconds(msg) + 1.0, 30.0)
                    logger.warning(f"⚠️ gemini emoji '{log_label[:30]}' 429, wait {wait:.0f}s (attempt {attempt}/6)")
                    await asyncio.sleep(wait)
                    continue
                if is_503 and attempt <= 2:
                    logger.warning(f"⚠️ gemini emoji '{log_label[:30]}' 503, retry {attempt}/2")
                    await asyncio.sleep(2.0 * attempt)
                    continue
                raise

    async def lookup(self, query: str) -> dict:
        """The numbers of a product per 100 g or 100 ml, or `found: False`."""
        return await self._grounded_lookup(query, self._config, tag="gemini")

    async def lookup_barcode(self, ean: str) -> dict:
        return await self._grounded_lookup(f"Barcode: {ean}", self._barcode_config, tag="gemini-barcode", code=ean)

    async def _grounded_lookup(self, query: str, config, tag: str, code: Optional[str] = None) -> dict:
        last_exc = None
        for attempt in range(3):
            try:
                resp = await self._client.aio.models.generate_content(
                    model=self._model,
                    contents=[
                        types.Content(role="user", parts=[types.Part.from_text(text=query)]),
                    ],
                    config=config,
                )
                answer, refused = read_answer(parse_gemini_json(resp.text or ""), code)
                logger.info(f"🤖 {tag} '{query}' -> found={answer['found']}{f' ({refused})' if refused else ''} {_cost(resp)}")
                return answer
            except Exception as e:
                msg = str(e)
                transient = any(s in msg for s in ("503", "UNAVAILABLE", "429", "RESOURCE_EXHAUSTED"))
                if transient and attempt < 2:
                    logger.warning(f"⚠️ {tag} '{query}' transient ({msg[:40]}), retry {attempt + 1}/2")
                    last_exc = e
                    await asyncio.sleep(1.0 * (attempt + 1))
                    continue
                raise
        raise last_exc
