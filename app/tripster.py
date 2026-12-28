"""Read-only integration with the Tripster Partner API."""

import asyncio
import logging
import re
from collections import OrderedDict
from time import monotonic
from urllib.parse import urlencode, urlsplit, urlunsplit

import httpx

from app.multicity_geo import local_city_country, normalize

_ORIGIN = "https://experience.tripster.ru"
_PAGE_SIZE = 12
_CATEGORIES = {"all": "private,group,tour,ticket", "tours": "private,group,tour", "tickets": "ticket"}
_CACHE = OrderedDict()
_LIMIT = asyncio.Semaphore(6)
logger = logging.getLogger(__name__)


def _page(payload):
    if isinstance(payload, dict) and isinstance(payload.get("count"), int) and isinstance(payload.get("results"), list):
        return payload
    raise ValueError("Unexpected Tripster page")


async def _get(client, method, **params):
    key = (str(client.base_url), method, tuple(sorted(params.items())))
    hit = _CACHE.get(key)
    if hit and hit[0] > monotonic():
        _CACHE.move_to_end(key)
        return hit[1]
    async with _LIMIT:
        response = await client.get(method, params={"format": "json", **params})
        response.raise_for_status()
        result = response.json()
    lifetime = 3600 if method == "cities/" else 180
    _CACHE[key] = (monotonic() + lifetime, result)
    _CACHE.move_to_end(key)
    while len(_CACHE) > 512:
        _CACHE.popitem(last=False)
    return result


def _country_matches(country, provider_country):
    wanted = normalize(country)
    names = [str(provider_country.get(key) or "") for key in ("name_ru", "name_en")]
    if wanted in map(normalize, names):
        return True
    code = local_city_country("?", country)
    return bool(code and any(local_city_country("?", name) == code for name in names if name))


async def _city(client, city, country):
    name_field = "name_ru" if re.search("[а-яё]", city, re.I) else "name_en"
    rows = _page(await _get(client, "cities/", page_size=100, **{name_field: city}))["results"]
    name = normalize(city)
    choices = [row for row in rows if type(row.get("id")) is int
               and name in (normalize(row.get(key) or "") for key in ("name_ru", "name_en", "slug"))
               and (not country or _country_matches(country, row.get("country") or {}))]
    return choices[0] if len(choices) == 1 else None


async def _matching_ids(client, query, city_id):
    rows = await _get(client, "search/site/", query=query, types="experience", limit=60)
    if not isinstance(rows, list):
        raise ValueError("Unexpected Tripster text search response")
    return list(dict.fromkeys(str(row["id"]) for row in rows if row.get("type") == "experience"
                              and type(row.get("id")) is int and (row.get("city") or {}).get("id") == city_id))


def _experience(row, partner, erid):
    item_id = row.get("id")
    if type(item_id) is not int or not row.get("title") or row.get("status") not in (None, "active"):
        return None
    url = urlsplit(str(row.get("url") or "").strip())
    if url.netloc != "experience.tripster.ru" or not url.path.startswith(("/experience/", "/tours/")):
        path = f"/experience/{item_id}/"
    else:
        path = url.path
    params = {"exp_partner": partner, "utm_source": partner, "utm_campaign": "affiliates", "utm_medium": "api"}
    if erid:
        params["erid"] = erid
    photo = next((str(image[key]) for image in row.get("photos") or [] for key in ("medium", "thumbnail")
                  if image.get(key)), "")
    price = row.get("price") or {}
    return {
        "id": item_id,
        "title": str(row["title"]),
        "description": str(row.get("tagline") or ""),
        "type": row.get("type"),
        "duration_hours": row.get("duration"),
        "rating": row.get("rating"),
        "review_count": row.get("review_count"),
        "price_label": str(price.get("value_string") or ""),
        "photo": photo if photo.startswith("https://") else "",
        "url": urlunsplit(("https", "experience.tripster.ru", path, urlencode(params), "")),
    }


async def search_experiences(settings, city, country, start_date, end_date, travelers, children, category, query, page):
    partner = settings.tripster_partner.strip()
    token = settings.tripster_token.get_secret_value().strip()
    erid = settings.tripster_erid.strip()
    advertiser = settings.tripster_advertiser.strip()
    empty = {"items": [], "has_more": False, "advertiser": ""}
    if not token or not re.fullmatch(r"[\w-]+", partner, re.ASCII) or bool(erid) != bool(advertiser):
        return {**empty, "status": "disabled"}
    try:
        async with asyncio.timeout(12), httpx.AsyncClient(
            base_url=f"{_ORIGIN}/api/partners/{partner}/", timeout=5,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        ) as client:
            match = await _city(client, city, country)
            if not match:
                return {**empty, "status": "city_unavailable"}
            params = {"city": match["id"], "type": _CATEGORIES[category], "detailed": "false",
                      "per_page": _PAGE_SIZE, "page": page}
            if start_date:
                params.update(start_date=start_date.isoformat(), end_date=(end_date or start_date).isoformat())
            if travelers:
                params["persons_count"] = travelers
            if children:
                params["children_allowed"] = "true"
            if query:
                ids = await _matching_ids(client, query, match["id"])
                if not ids:
                    return {**empty, "status": "empty"}
                params["ids"] = ",".join(ids)
            data = _page(await _get(client, "search/experiences/", **params))
            items = [item for row in data["results"] if (item := _experience(row, partner, erid))]
            return {"status": "ready" if items else "empty", "items": items,
                    "has_more": bool(data.get("next")), "advertiser": advertiser}
    except httpx.HTTPStatusError as exc:
        logger.warning("Tripster returned HTTP %s", exc.response.status_code)
    except (httpx.RequestError, TimeoutError, ValueError, AttributeError, TypeError, KeyError) as exc:
        logger.warning("Tripster search failed (%s)", type(exc).__name__)
    return {**empty, "status": "error"}
