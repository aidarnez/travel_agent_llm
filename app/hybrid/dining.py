"""Short, factual dining cards from the chosen venue, without extra network calls."""

import hashlib
import re
from urllib.parse import quote, unquote, urlsplit

from .geo import metres
from .labels import street

CUISINES = {
    "italian": "итальянская кухня",
    "russian": "русская кухня",
    "georgian": "грузинская кухня",
    "chinese": "китайская кухня",
    "japanese": "японская кухня",
    "asian": "азиатская кухня",
    "american": "американская кухня",
    "european": "европейская кухня",
    "french": "французская кухня",
    "turkish": "турецкая кухня",
    "indian": "индийская кухня",
    "arab": "арабская кухня",
    "lebanese": "ливанская кухня",
    "mexican": "мексиканская кухня",
    "international": "международная кухня",
    "local": "местная кухня",
    "mediterranean": "средиземноморская кухня",
    "seafood": "морепродукты",
    "sushi": "суши",
    "burger": "бургеры",
    "pizza": "пицца",
    "pasta": "паста",
    "coffee_shop": "кофе",
    "coffee": "кофе",
    "breakfast": "завтраки",
    "pancake": "блины",
    "bakery": "выпечка",
    "cake": "десерты",
    "pastry": "выпечка",
    "tea": "чай",
    "steak_house": "стейки",
}


def add_metadata(p, tags):
    p["amenity"] = tags.get("amenity", "restaurant")
    p["summary"] = tags.get("description:ru")
    p["features"] = [
        label
        for key, label in (
            ("outdoor_seating", "Есть столики на улице."),
            ("diet:vegetarian", "Есть вегетарианские блюда."),
            ("diet:vegan", "Есть веганские блюда."),
            ("breakfast", "Подают завтраки."),
        )
        if tags.get(key) == "yes"
    ]
    article = tags.get("wikipedia", "")
    if re.fullmatch(r"[a-z-]+:.+", article):
        lang, title = article.split(":", 1)
        p["wiki_url"] = f"https://{lang}.wikipedia.org/wiki/" + quote(
            title.replace(" ", "_"), safe=""
        )
    # Only Commons files from this exact object. Never request an arbitrary OSM URL.
    value = tags.get("wikimedia_commons", "")
    file = value[5:] if value.startswith("File:") else ""
    image = tags.get("image", "")
    if not file and image.startswith("https://upload.wikimedia.org/wikipedia/commons/"):
        file = unquote(urlsplit(image).path.rsplit("/", 1)[-1])
    if not re.fullmatch(r"[^/\\#?]{1,240}\.(?:jpe?g|png|webp)", file, re.I):
        return
    media = tags.get("media_credit")
    if media:
        p["photo_credit"] = media
    file = file.strip().replace(" ", "_")
    digest = hashlib.md5(file.encode(), usedforsecurity=False).hexdigest()
    key = quote(file, safe="")
    p.update(
        photo=(media or {}).get("thumb")
        or f"https://upload.wikimedia.org/wikipedia/commons/thumb/{digest[0]}/{digest[:2]}/{key}/500px-{key}",
        photo_source="https://commons.wikimedia.org/wiki/File:" + key,
    )


def lunch_penalty(p):
    if p["role"] not in ("meal", "dinner") or p["source"] == "pause":
        return 0
    food = (p.get("venue") or {}).get("cuisine") or ""
    dessert = re.search(
        r"coffee|bakery|ice_cream|pastry|кондитер|морожен|кофе|булочн|пекар",
        food + " " + p["title"],
        re.I,
    )
    if dessert and not re.search(
        "pizza|burger|international|russian|italian|pasta|asian|georgian|soup",
        food,
        re.I,
    ):
        return 5
    return 1.4 if p.get("amenity") == "cafe" and not food else 0


def describe(route, day=None):
    for p in route:
        if p["role"] not in ("meal", "breakfast", "dinner") or p["source"] == "pause":
            continue
        venue = p.get("venue") or {}
        cuisine = [
            CUISINES[k]
            for k in re.split("[;,]", (venue.get("cuisine") or "").lower())
            if k in CUISINES
        ]
        kind = "Кафе" if p.get("amenity") == "cafe" else "Ресторан"
        first = kind + (
            " · " + ", ".join(dict.fromkeys(cuisine[:2])) if cuisine else ""
        )
        if p.get("district"):
            first += " в районе " + street(p["district"][:60])
        text = " ".join(str(p.get("summary") or "").split())
        if len(text) > 160:
            text = text[:157].rsplit(" ", 1)[0] + "…"
        summary = text or first + "."
        features = p.get("features", [])
        if features and not text:
            summary += " " + features[0]
        windows = venue.get("windows", {}).get(day)
        if windows and not text:

            def clock(t):
                return f"{t // 60:02}:{t % 60:02}"

            span = next(
                (
                    (a, z)
                    for a, z in windows
                    if a <= p.get("start", -1) and p.get("end", 1441) <= z
                ),
                None,
            )
            if span:
                summary += " По данным OSM, " + (
                    "открыто круглосуточно."
                    if span == (0, 1440)
                    else f"открыто с {clock(span[0])} до {clock(span[1])}."
                )
        elif not text and p.get("coordinates"):
            nearby = [
                q
                for q in route
                if q["role"] in ("museum", "walk") and q.get("coordinates")
            ]
            if nearby:
                q = min(
                    nearby, key=lambda x: metres(p["coordinates"], x["coordinates"])
                )
                distance = metres(p["coordinates"], q["coordinates"])
                if distance <= 1800:
                    label = (
                        "Менее 50 м"
                        if distance < 50
                        else f"Около {round(distance / 10) * 10} м"
                    )
                    summary += (
                        f" {label} по прямой до места «{street(q['title'][:80])}»."
                    )
        p["summary"] = summary
        note = ""
        if p.get("unverified"):
            note = "Проверьте часы работы перед визитом."
        elif venue.get("reservation") == "required":
            note = "Нужна предварительная бронь."
        elif p["role"] == "breakfast" and "Подают завтраки." not in features:
            note = "Уточните утреннее меню."
        p.update(why=" ".join(filter(None, [summary, note])), tip_source="logistics")
