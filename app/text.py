import re
import unicodedata

_PKG = re.compile(r"\d+[.,]?\d*\s*(мл|ml|л|l|г|g|гр|кг|kg|шт|мг|mg)\b", re.IGNORECASE)
_PACK = re.compile(
    r"(?:\d+\s*[xх×*]\s*)?\d+(?:[.,]\d+)?\s*(мл|ml|л|l|гр|г|g|кг|kg|шт|мг|mg)\b\.?(?:\s*[xх×*]\s*\d+)?",
    re.IGNORECASE,
)
_KEEP = re.compile(r"[^\w.\s]", re.UNICODE)


def _fold(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c)).casefold()


def dedup_key(name, brand) -> str:
    core = strip_brand_from_name(name, brand) or (name or "")
    s = _fold(f"{brand or ''} {core}")
    s = _PKG.sub(" ", s)
    s = s.replace(",", ".")
    s = _KEEP.sub(" ", s)
    tokens = [t.strip(".") for t in s.split()]
    tokens = [t for t in tokens if len(t) >= 2]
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
    brand_tokens = {_fold(t) for t in re.split(r"\s+", brand.strip()) if t}
    if not brand_tokens:
        return name
    parts = [p for p in re.split(r"\s+", name.strip()) if p]
    folded = [_fold(p.strip(" -–—·,.")) for p in parts]
    if not brand_tokens.issubset(set(folded)):
        return name
    kept = [p for p, f in zip(parts, folded) if f not in brand_tokens]
    stripped = re.sub(r"\s+", " ", " ".join(kept)).strip(" -–—·,.")
    return stripped if len(stripped) >= 3 else name
