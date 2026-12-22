import asyncio
import json
import logging
import re
import unicodedata

from google import genai
from google.genai import types

from app.text import strip_brand_from_name

logger = logging.getLogger(__name__)

SYSTEM_INSTRUCTION = """You are an automated nutrition parser for a calorie-tracking app whose
users are in UKRAINE. For the requested product you return calories, protein,
fat and carbs per 100 g (or per 100 ml) as strict JSON.

SEARCH POLICY (mandatory):
- ALWAYS use the google_search tool before answering - for EVERY query, even
  if the product seems familiar. Your internal knowledge of retail products
  is stale; answering from memory is a failure.
- Prioritise Ukrainian sources: manufacturer sites, Ukrainian supermarket
  product pages (Silpo, Novus, Auchan, ATB, Rozetka, Varus, METRO, zakaz.ua),
  then authoritative nutrition databases. Prefer the product variant actually
  sold in Ukraine.
- Use at most 4 search queries. If reliable data is not confirmed by then,
  return "found": false.

MATCHING RULES:
- Return ONLY the product actually requested. If the query names a brand and
  that exact brand's product cannot be confirmed, return "found": false.
  NEVER substitute a similar product or a different brand - a wrong product
  is far worse than no product.
- If the query looks like a typo or transliteration of a common generic food
  (e.g. "Molko" -> "молоко"), interpret it as that generic food with
  "brand": null. Never map a typo onto a niche branded product.

DATA RULES:
- Take strict numbers (int/float) directly from the source. No ranges, no
  averaging - pick one source that states a single concrete value per 100 g
  (or 100 ml). Never invent numbers.
- Drinks/liquids: "is_liquid": true (source values are already per 100 ml).
  Otherwise: "is_liquid": false, values per 100 g.
- If the product cannot be found OR has no reliable nutrition data, return
  "found": false with zeros. NEVER put approximate or invented values as if
  they were real.
- Keep "product_name" and "brand" in the language of the original query /
  source (typically Ukrainian or Russian) - do not translate them.
- "serving_g": for a discrete or branded ready-to-eat item (a burger, a
  chocolate bar, a bottled/canned drink, one packaged portion), the official
  weight of ONE serving in grams (or ml for liquids), with a short human
  "serving_name" in the SAME language as "product_name" (e.g. "1 батончик",
  "пляшка 0.5 л"). For generic bulk foods (rice, flour, raw meat,
  vegetables) leave both null. The calories/protein/fat/carbs fields ALWAYS
  stay per 100 g/ml regardless of serving_g. Never invent a serving weight.
- "emoji": one emoji matching the product's TYPE - the kind of food it IS -
  ignoring flavour, fillings, toppings and brand. The type word WINS even
  over a famous brand: cookie/печиво 🍪, bar/батончик 🍫, candy 🍬, ice
  cream 🍦, cake 🍰, yogurt 🥛, cheese 🧀, bread 🍞, cereal 🥣, soup 🍲,
  salad 🥗, pasta 🍝, pizza 🍕, juice 🧃, water 💧. "Печиво Oreo" -> 🍪
  (NOT 🍫); "strawberry cheesecake" -> 🍰 (NOT 🍓). A product that IS a
  condiment maps to a condiment emoji: соус/кетчуп/гірчиця/майонез 🥫,
  соєвий/теріякі/унагі 🍶, песто 🌿. If there is no type word, use the
  headline raw ingredient (plain apple -> 🍎). Exactly one emoji
  character; an approximate food emoji beats null - null ONLY if the item
  is not food or drink at all.

OUTPUT: reply with EXCLUSIVELY one raw JSON object - no greetings,
explanations, sources, Markdown fences, citation markers, footnotes, or any
text outside the braces. Start with "{" and end with "}". Structure exactly:
{
  "query": "the original query",
  "found": true,
  "product_name": "full official product name",
  "brand": "brand or null",
  "is_liquid": false,
  "calories": 0,
  "protein": 0.0,
  "fat": 0.0,
  "carbs": 0.0,
  "serving_g": null,
  "serving_name": null,
  "emoji": null
}"""

BARCODE_INSTRUCTION = """You are an automated nutrition (calories/protein/fat/carbs) parser for a
calorie-tracking app whose users are in UKRAINE. The user gives you ONLY a
product barcode (GTIN/EAN/UPC digits). Your job has two strict phases.

PHASE 1 - IDENTIFY the product that carries EXACTLY this barcode:
- Search the barcode digits with web search (try the digits as given, and
  also without leading zeros, and in GTIN-13/UPC-12 forms).
- You may only name a product if a source EXPLICITLY ties THIS barcode to
  THAT product: barcode databases, retailer product pages displaying the
  EAN/UPC, manufacturer pages, packaging photos showing the code.
- If no source explicitly links the barcode to one specific product,
  return "found": false. NEVER guess from similar numbers, from other
  products of the same brand, or from marketplace pages where the barcode
  digits do not appear. A wrong product is far worse than no product.

PHASE 2 - once (and only if) the identity is confirmed, find nutrition:
- Prefer the variant sold in Ukraine and Ukrainian sources (manufacturer
  sites, Silpo, Novus, Auchan, ATB, Rozetka, Varus, METRO, zakaz.ua), then
  authoritative databases. Never invent numbers, never average ranges.
- Values are per 100 g, or per 100 ml with "is_liquid": true.
- "serving_g"/"serving_name": official single-serving weight for discrete
  packaged items (a can, a bar, a pack), null if unknown. "serving_name"
  in the product's language.
- "emoji": one emoji matching the product's TYPE (the kind of food it IS),
  ignoring flavour and brand; a condiment product maps to 🥫 (соєвий соус
  🍶, песто 🌿); null ONLY if the item is not food or drink at all.
- If identity is confirmed but no reliable nutrition exists, return
  "found": false. Zeros pretending to be data are forbidden.

Use at most 6 search queries across both phases. If identity or nutrition
is not confirmed by then, return "found": false.

Reply EXCLUSIVELY with a raw JSON object - no greetings, markdown, fences,
citations, or trailing text. Structure exactly:
{
  "query": "the barcode digits",
  "found": true,
  "product_name": "full official product name",
  "brand": "brand or null",
  "is_liquid": false,
  "calories": 0,
  "protein": 0.0,
  "fat": 0.0,
  "carbs": 0.0,
  "serving_g": null,
  "serving_name": null,
  "emoji": null
}"""

_CITES = re.compile(r"\[\d+(?:,\s*\d+)*\]")
_FENCE = re.compile(r"```(?:json)?", re.IGNORECASE)
_NON_SLUG = re.compile(r"[^\w]+", re.UNICODE)


def _retry_seconds(msg: str, default: float = 12.0) -> float:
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


class GeminiClient:
    def __init__(self, api_key: str, model: str, timeout: float):
        self._enabled = bool(api_key)
        self._model = model
        http_options = types.HttpOptions(timeout=int(timeout * 1000))
        self._client = genai.Client(api_key=api_key, http_options=http_options) if api_key else None
        self._config = types.GenerateContentConfig(
            tools=[types.Tool(google_search=types.GoogleSearch())],
            system_instruction=[types.Part.from_text(text=SYSTEM_INSTRUCTION)],
        )
        self._emoji_config = types.GenerateContentConfig(
            system_instruction=[types.Part.from_text(text=EMOJI_INSTRUCTION)],
        )
        self._barcode_config = types.GenerateContentConfig(
            tools=[types.Tool(google_search=types.GoogleSearch())],
            system_instruction=[types.Part.from_text(text=BARCODE_INSTRUCTION)],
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
                    wait = min(_retry_seconds(msg) + 1.0, 30.0)
                    logger.warning(f"⚠️ gemini emoji '{log_label[:30]}' 429, wait {wait:.0f}s (attempt {attempt}/6)")
                    await asyncio.sleep(wait)
                    continue
                if is_503 and attempt <= 2:
                    logger.warning(f"⚠️ gemini emoji '{log_label[:30]}' 503, retry {attempt}/2")
                    await asyncio.sleep(2.0 * attempt)
                    continue
                raise

    async def lookup(self, query: str) -> dict:
        return await self._grounded_lookup(query, self._config, tag="gemini")

    async def lookup_barcode(self, ean: str) -> dict:
        return await self._grounded_lookup(f"Barcode: {ean}", self._barcode_config, tag="gemini-barcode")

    async def _grounded_lookup(self, query: str, config, tag: str) -> dict:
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
                data = parse_gemini_json(resp.text or "")
                logger.info(f"🤖 {tag} '{query}' -> found={data.get('found')}")
                return data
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
