import re
import unicodedata


def _fold(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c)).casefold()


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
