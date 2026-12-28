"""Conservative rules for explicit requests. The guide's guesses are never hard limits."""

import re

_NUM = r"(?:[0-9]{1,2}|одного|одной|один|одна|двух|две|два|тр[её]х|три|четыр[её]х|четыре)"
_WORDS = {
    "одного": 1,
    "одной": 1,
    "один": 1,
    "одна": 1,
    "двух": 2,
    "две": 2,
    "два": 2,
    "трех": 3,
    "три": 3,
    "четырех": 4,
    "четыре": 4,
}


def limits(brief):
    text = " ".join(str(brief.get(k) or "") for k in ("notes", "request")).casefold().replace("ё", "е")
    rules = {}
    for word, key in [
        (r"музе\w*", "museum"),
        (r"(?:посещени|локаци|останов|мест)\w*", "visits"),
        (r"прогул\w*", "walk"),
    ]:
        for m in re.finditer(
            rf"\b(?:до|максимум|не больше|не более)\s+({_NUM})\s+{word}\s+(?:в день|за день|ежедневно)\b",
            text,
        ):
            number = m[1]
            rules[key] = int(number) if number.isdigit() else _WORDS[number]
    if re.search(
        r"\b(?:без музеев|никаких музеев|не (?:хочу|хотим) (?:ходить в |посещать )?музе(?:и|ев)|"
        r"исключи(?:ть)? музеи)\b",
        text,
    ):
        rules["museum"] = 0
    if re.search(
        r"\b(?:музе\w*\s*(?:[—–-]\s*)?(?:только|строго|исключительно) (?:утром|до (?:полудня|"
        r"12(?::00)?))|только утром (?:в )?музеи)\b",
        text,
    ):
        rules["morning"] = True
    if re.search(
        r"\b(?:без|никаких|исключи(?:ть)?)\s+(?:[\w -]+ и )?(?:торговых центров|тц|моллов)\b",
        text,
    ):
        rules["no_mall"] = True
    if re.search(r"\b(?:без|никаких|исключи(?:ть)?)\s+небоскреб", text):
        rules["no_towers"] = True
    if re.search(r"\b(?:вечерн\w* прогулк\w*|прогулк\w* вечером)\b", text):
        rules["evening_walk"] = True
    if m := re.search(
        rf"\b(?:на день достаточно|достаточно|не больше|не более)\s+({_NUM})\s+(?:мест|места|посещений|остановок)\b",
        text,
    ):
        if "в день" in text or "на день" in text or brief.get("days") == 1:
            rules["visits"] = int(m[1]) if m[1].isdigit() else _WORDS[m[1]]
    if re.search(r"\b(?:без ужина|ужин не нужен|не планируй ужин)\b", text):
        rules["no_dinner"] = True
    return rules


def permits(p, rules):
    if p["role"] not in ("walk", "museum"):
        return True
    if rules.get(p["role"]) == 0:
        return False
    name = (p["title"] + " " + str(p.get("label") or "")).casefold()
    if rules.get("no_mall") and re.search(
        r"\b(тц|трц|гум|цум|молл|mall|shopping cent(?:er|re)|торгов(?:ый|ого) центр\w*)\b", name
    ):
        return False
    if rules.get("no_towers") and re.search("небоскр|skyscraper|бурдж-халифа|burj khalifa|москва-сити", name):
        return False
    return True


def duration_floor(p):
    if p["role"] == "walk" and re.search(
        r"зоопарк|зоосад|\bzoo\b|океанариум|аквапарк|aquarium",
        p["title"] + " " + str(p.get("label") or ""),
        re.I,
    ):
        return 120
    return 0
