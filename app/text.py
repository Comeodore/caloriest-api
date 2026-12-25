import re
import unicodedata

_PACK = re.compile(
    r"(?:\d+\s*[xх×*]\s*)?\d+(?:[.,]\d+)?\s*(мл|ml|л|l|гр|г|g|кг|kg|шт|мг|mg)\b\.?(?:\s*[xх×*]\s*\d+)?",
    re.IGNORECASE,
)
_KEEP = re.compile(r"[^\w.\s]", re.UNICODE)
_DECIMAL = re.compile(r"\d+\.\d+")


def fold(s: str) -> str:
    """Without accents and the difference of letter case: for comparing, never for showing."""
    return "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c)).casefold()


def _key_token(token: str) -> str:
    token = token.strip(".")
    return token.rstrip("0").rstrip(".") if _DECIMAL.fullmatch(token) else token


def dedup_key(name, brand) -> str:
    core = strip_brand_from_name(name, brand) or (name or "")
    s = fold(f"{brand or ''} {core}")
    s = _PACK.sub(" ", s)
    s = s.replace(",", ".")
    s = _KEEP.sub(" ", s)
    tokens = [_key_token(t) for t in s.split()]
    # A lone letter is noise, a lone digit is the fat content: 5% and 9% are different products.
    tokens = [t for t in tokens if len(t) >= 2 or t.isdigit()]
    return " ".join(sorted(set(tokens)))


def strip_pack_size(name):
    if not name:
        return name
    stripped = _PACK.sub(" ", name)
    stripped = re.sub(r"\s+", " ", stripped).strip(" -–—·,.")
    return stripped if len(stripped) >= 3 else name


def strip_brand_from_name(name, brand):
    if not name or not brand:
        return name
    brand_tokens = {fold(t) for t in re.split(r"\s+", brand.strip()) if t}
    if not brand_tokens:
        return name
    parts = [p for p in re.split(r"\s+", name.strip()) if p]
    folded = [fold(p.strip(" -–—·,.")) for p in parts]
    if not brand_tokens.issubset(set(folded)):
        return name
    kept = [p for p, f in zip(parts, folded) if f not in brand_tokens]
    stripped = re.sub(r"\s+", " ", " ".join(kept)).strip(" -–—·,.")
    return stripped if len(stripped) >= 3 else name
