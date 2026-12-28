"""Scope shared by trip forms, direct API writes and chat."""
import re

from babel import Locale
from fastapi import HTTPException

from app.multicity_geo import _local_search

CITY_HINT = "Для одной поездки выберите один город. Город отправления укажите в поле «Откуда»."
_COUNTRIES = {name.casefold() for lang in ("ru", "en")
              for key, name in Locale.parse(lang).territories.items() if len(key) == 2}
_CITY_STATES = {"москва", "санкт-петербург", "севастополь", "дубай", "сингапур",
                "гонконг", "макао", "монако", "ватикан", "люксембург",
                "singapore", "monaco", "luxembourg", "hong kong", "macao", "vatican city"}
_SEPARATOR = re.compile(r"→|⇒|->|[;/]|\s+[–—-]\s+|\s+(?:и|затем|потом)\s+", re.I)


def outside_city(destination, country=None, region=None):
    value = str(destination or "").casefold().strip()
    if not value or value in _CITY_STATES:
        return False
    if value in _COUNTRIES or value in {"рф", "оаэ", "сша", "карелия", "камчатка", "дагестан", "тоскана", "сицилия"}:
        return True
    if any(value == str(part or "").casefold().strip() for part in (country, region)):
        return True
    if "," in value:
        # Allow a city qualified with its country or administrative region.
        qualifier = value.split(",", 1)[1].strip()
        if qualifier not in _COUNTRIES and qualifier not in {str(part or "").casefold().strip()
                                                            for part in (country, region)}:
            return True
    return bool(_SEPARATOR.search(value))


def validate_city(destination, country=None, region=None):
    if outside_city(destination, country, region):
        raise HTTPException(422, CITY_HINT)


def multi_stop_request(message):
    """Only intercept route instructions. Comparing cities and asking about tickets is fine."""
    text = re.sub(r"^(?:Контекст: маршрут, день \d+\. |Место: .+?\. )", "", message.strip())
    if re.match(r"^(?:как|что|где|когда|сравни|какой|куда|сколько|найди билеты|билеты|рейс|поезд\b)\b", text, re.I):
        return False
    if re.search(r"\b(?:несколько|нескольким|нескольких|два|три|двум|трём|трем|\d+)\s+город(?:а|ов|ам|ах)\b"
                 r"|\bдобавь(?:те)?\s+(?:ещ[её]\s+)?(?:(?:один|второй|третий)\s+)?город\b", text, re.I):
        return True
    if re.search(r"→|⇒|->", text):
        return True

    # Distinguish cities from an ordinary request such as "Добавь Кремль и музей".
    text = re.sub(r"\s+на\s+(?:\d+|один|два|три|четыре)\s+(?:день|дня|дней|ночи)$", "",
                  text.rstrip(" .!"), flags=re.I)
    addition = re.fullmatch(r"(?:пожалуйста,?\s+)?добавь(?:те)?\s+([\w-]+(?: [\w-]+){0,2})", text, re.I)
    if addition:
        return _known_city(addition[1])
    parts = re.split(r"\s*,\s*|\s+(?:и|потом|затем|–|—|-)\s+", text, flags=re.I)
    if len(parts) < 2:
        return False
    first = re.sub(r"^.*?\b(?:маршрут|поездку|путешествие|едем|хочу|посетить)\s*[: ]\s*", "", parts[0], flags=re.I)
    return _known_city(first) and _known_city(parts[1])


def _known_city(text):
    name = re.sub(r"^(?:в|по|через)\s+", "", text.strip(), flags=re.I)
    return len(name) <= 100 and any(not item["country_suggestion"] for item in _local_search(name))


def visible_trip(trip):
    """Keep previously saved multi-stop data intact outside the MVP."""
    brief = (trip.meta or {}).get("brief") or {}
    return not trip.route_revision and len(brief.get("regional_hubs") or []) <= 1
