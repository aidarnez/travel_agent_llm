"""Реальные места для идей: Википедия (фото, описание, координаты) и OpenStreetMap (адрес, координаты).

Бесплатно и без ключей. Ограничения:
- Nominatim (OSM) разрешает не больше 1 запроса в секунду и требует понятный User-Agent —
  запросы к нему идут строго по одному с паузой;
- найденное кешируется в памяти и сохраняется в самой идее (meta.ideas[].place), повторно не ищем.
"""

import asyncio
import logging
import math
import re
import time

import httpx

from app.config import get_settings

logger = logging.getLogger(__name__)

WIKI_API = "https://{lang}.wikipedia.org/w/api.php"

# Идеи-занятия, у которых нет одной точки на карте
_SKIP_CATEGORIES = {"activity", "nightlife", "shopping"}
_STOP = {"улица", "улице", "парк", "музей", "мечеть", "храм", "собор", "площадь", "набережная", "прогулка",
         "посетить", "попробовать", "ужин", "обед", "завтрак", "вечер", "экскурсия", "город", "центр", "центре"}
_WORD = re.compile(r"[a-zа-яё0-9]+", re.IGNORECASE)

_cache: dict[tuple, dict | None] = {}
_city_cache: dict[str, tuple[float, float] | None] = {}
_osm_lock = asyncio.Lock()
_osm_last = 0.0
_client: httpx.AsyncClient | None = None


def _http() -> httpx.AsyncClient:
    global _client
    if _client is None:
        s = get_settings()
        _client = httpx.AsyncClient(timeout=s.places_timeout_seconds, headers={"User-Agent": s.places_user_agent})
    return _client


def _stems(text: str, city: str = "") -> set[str]:
    city_stem = (city or "").lower()[:5]
    out = set()
    for w in _WORD.findall((text or "").lower()):
        if len(w) < 4 or w in _STOP:
            continue
        stem = w[:5]
        if city_stem and stem == city_stem:
            continue
        out.add(stem)
    return out


def _same_place(idea_title: str, found_name: str, city: str) -> bool:
    """Найденное совпадает с идеей хотя бы по одному значимому слову (без названия города и общих слов)."""
    return bool(_stems(idea_title, city) & _stems(found_name, city))


def _km(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(h))


async def _osm(params: dict) -> list[dict]:
    """Запрос к Nominatim не чаще раза в секунду."""
    global _osm_last
    async with _osm_lock:
        wait = 1.1 - (time.monotonic() - _osm_last)
        if wait > 0:
            await asyncio.sleep(wait)
        try:
            r = await _http().get(get_settings().osm_nominatim_url,
                                  params={"format": "jsonv2", "accept-language": "ru", **params})
            r.raise_for_status()
            return r.json()
        except Exception as exc:  # сеть, лимиты, неожиданный ответ — просто без места
            logger.warning("nominatim failed: %s", exc)
            return []
        finally:
            _osm_last = time.monotonic()


async def city_center(city: str) -> tuple[float, float] | None:
    key = city.lower().strip()
    if key not in _city_cache:
        rows = await _osm({"q": city, "limit": 1, "featuretype": "city"}) or await _osm({"q": city, "limit": 1})
        _city_cache[key] = (float(rows[0]["lat"]), float(rows[0]["lon"])) if rows else None
    return _city_cache[key]


async def _wiki(title: str, city: str, center: tuple[float, float] | None) -> dict | None:
    s = get_settings()
    params = {
        "action": "query", "format": "json", "formatversion": 2, "generator": "search",
        "gsrsearch": f"{title} {city}", "gsrlimit": 3, "gsrnamespace": 0,
        "prop": "pageimages|coordinates|extracts|info", "piprop": "thumbnail", "pithumbsize": 640,
        "exintro": 1, "explaintext": 1, "exsentences": 2, "exlimit": 3, "inprop": "url", "colimit": 3,
    }
    try:
        r = await _http().get(WIKI_API.format(lang=s.places_wiki_lang), params=params)
        r.raise_for_status()
        pages = (r.json().get("query") or {}).get("pages") or []
    except Exception as exc:
        logger.warning("wikipedia failed for %r: %s", title, exc)
        return None
    for page in sorted(pages, key=lambda p: p.get("index", 99)):
        coords = (page.get("coordinates") or [None])[0]
        if not coords or not _same_place(title, page.get("title", ""), city):
            continue
        point = (float(coords["lat"]), float(coords["lon"]))
        if center and _km(center, point) > s.places_radius_km:
            continue
        return {
            "name": page.get("title"),
            "lat": point[0], "lon": point[1],
            "photo": (page.get("thumbnail") or {}).get("source"),
            "summary": (page.get("extract") or "").strip()[:400] or None,
            "wiki_url": page.get("fullurl"),
            "source": "wikipedia",
        }
    return None


async def _nominatim(title: str, city: str, center: tuple[float, float] | None) -> dict | None:
    s = get_settings()
    params = {"q": f"{title}, {city}", "limit": 3, "addressdetails": 0}
    if center:
        d = s.places_radius_km / 111
        params |= {"viewbox": f"{center[1] - d * 2},{center[0] + d},{center[1] + d * 2},{center[0] - d}", "bounded": 1}
    for row in await _osm(params):
        name = row.get("name") or row.get("display_name", "").split(",")[0]
        if not _same_place(title, name, city):
            continue
        parts = [p.strip() for p in row.get("display_name", "").split(",")]
        return {
            "name": name,
            "lat": float(row["lat"]), "lon": float(row["lon"]),
            "address": ", ".join(parts[1:4]) if len(parts) > 1 else None,
            "source": "osm",
        }
    return None


_FOOD_TYPES = {"restaurant", "cafe", "fast_food", "bar", "pub", "biergarten", "food_court", "ice_cream", "bakery"}
_FOOD_WORDS = {"ресторан", "кафе", "бар", "кофейня", "restaurant", "cafe", "bar", "coffee", "bistro", "бистро"}

def _food_name(value):
    return " ".join(w for w in re.findall(r"[^\W_]+", str(value or "").casefold(), re.UNICODE) if w not in _FOOD_WORDS)

async def _food_place(title, city):
    # Restaurants rarely have useful Wikipedia pages; search their exact names
    # directly, using the existing rate-limited OSM client.
    rows=await _osm({"q":f"{title}, {city}", "limit":5, "addressdetails":1, "namedetails":1})
    key=_food_name(title)
    if not key:
        return None
    for row in rows:
        if row.get("type") not in _FOOD_TYPES:
            continue
        name=row.get("name") or row.get("display_name","").split(",")[0]
        aliases=[name,*((row.get("namedetails") or {}).values())]
        if not any(_food_name(alias)==key for alias in aliases):
            continue
        parts=[p.strip() for p in row.get("display_name","").split(",")]
        return {"name":name,"lat":float(row["lat"]),"lon":float(row["lon"]),
                "address":", ".join(parts[1:4]) or None,"source":"osm"}
    return None

async def find_place(title: str, category: str, city: str, *, fast_food: bool = False) -> dict | None:
    """Реальное место для идеи или None, если уверенно найти не удалось."""
    if not title or not city or category in _SKIP_CATEGORIES:
        return None
    key = (city.lower().strip(), title.lower().strip(), category, fast_food)
    if key in _cache:
        return _cache[key]
    if category == "food" and fast_food:
        place = await _food_place(title, city)
    else:
        center = await city_center(city)
        place = await _wiki(title, city, center) or await _nominatim(title, city, center)
    if place:
        place["map_url"] = f"https://yandex.ru/maps/?pt={place['lon']:.6f},{place['lat']:.6f}&z=16&l=map"
    _cache[key] = place
    return place


async def enrich_ideas(ideas: list[dict], city: str, limit: int = 12) -> list[dict]:
    """Добавляет place к идеям, которые ещё не проверяли. Википедию спрашиваем параллельно,
    OSM — по одному (лимит Nominatim)."""
    todo = [i for i in ideas if not i.get("place_checked")][:limit]
    if not todo or not city:
        return ideas
    center = await city_center(city)  # один раз до параллельных поисков
    places = await asyncio.gather(*(find_place(i.get("title", ""), i.get("category", ""), city) for i in todo),
                                  return_exceptions=True)
    for idea, place in zip(todo, places, strict=False):
        idea["place"] = place if isinstance(place, dict) else None
        idea["place_checked"] = True
        # Mark only city-verified API coordinates for reuse in the itinerary.
        if isinstance(place, dict) and center:
            try:
                if _km(center, (float(place["lat"]), float(place["lon"]))) <= get_settings().places_radius_km:
                    idea["place_city"] = city
            except (KeyError, TypeError, ValueError):
                pass
    return ideas
