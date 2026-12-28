import json
from pathlib import Path
from urllib.parse import quote

from app.config import get_settings

PHOTO_KEYS = json.loads(Path(__file__).with_suffix(".json").read_text(encoding="utf-8"))
# The previous catalog's licensed photos, matched by destination, title and coordinates.
PHOTO_FALLBACKS = json.loads(Path(__file__).with_name("attraction_photo_fallbacks.json").read_text(encoding="utf-8"))


def attraction_photo_url(place_id, photo_path=None):
    base = get_settings().attraction_photo_base_url.rstrip("/")
    key = photo_path or PHOTO_KEYS.get(str(place_id))
    if not key or not key.startswith("photos/") or any(part in {"", ".", ".."} for part in key.split("/")):
        return None
    return f"{base}/{quote(key, safe='/')}" if base else None


def attraction_photo_fallback(place_id, title):
    match = PHOTO_FALLBACKS.get(str(place_id))
    if not match or match["title"] != title:
        return None, None
    return attraction_photo_url(match["id"]), match["credit"]
