#!/usr/bin/env python3
"""Build a review CSV from OpenStreetMap or a city guide on Wikivoyage."""

import argparse
import csv
import hashlib
import json
import re
import sys
from datetime import date
from html.parser import HTMLParser
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.error import HTTPError
from urllib.parse import quote, unquote, urlencode, urlsplit
from urllib.request import Request, urlopen


NOMINATIM = "https://nominatim.openstreetmap.org/search"
OVERPASS = "https://overpass-api.de/api/interpreter"
OVERPASS_FALLBACK = "https://overpass.private.coffee/api/interpreter"
VOYAGE = "https://ru.wikivoyage.org"
OSM_LICENSE = "https://www.openstreetmap.org/copyright"
COMMONS_API = "https://commons.wikimedia.org/w/api.php"
WIKIDATA_API = "https://www.wikidata.org/w/api.php"
USER_AGENT = "ITMO-Travel-Agent-POI/1.0 (https://itmo.ru/; city research CLI)"
ROOT = Path(__file__).resolve().parent

# Earlier rules win when an element has several matching tags.
RULES = (
    ("tourism", "museum|gallery", "Музей", 10),
    ("amenity", "planetarium", "Планетарий", 10),
    ("tourism", "viewpoint", "Смотровая площадка", 7),
    ("tourism", "zoo|aquarium", "Парк и сад", 10),
    ("tourism", "theme_park", "Спорт и отдых", 7),
    ("amenity", "theatre|arts_centre", "Театр и культура", 8),
    ("historic", "castle|fort|city_gate|citywalls", "Архитектура", 10),
    ("amenity", "place_of_worship", "Храм", 6),
    ("building", "cathedral", "Храм", 9),
    ("historic", "memorial|monument", "Памятник", 5),
    ("leisure", "garden|park|nature_reserve", "Парк и сад", 5),
    ("place", "square", "Улица и площадь", 6),
    ("highway", "pedestrian", "Улица и площадь", 5),
    ("natural", "peak|rock|beach|cave_entrance", "Природа", 5),
    ("place", "island", "Природа", 5),
    ("leisure", "stadium", "Спорт и отдых", 5),
    ("historic", "building|manor|ruins|archaeological_site", "Архитектура", 5),
    ("tourism", "attraction", "Требует уточнения", 4),
)
PHOTO_FIELDS = (
    "photo_path", "photo_title", "photo_author", "photo_license", "photo_license_url",
    "photo_source_url", "photo_verified_on", "photo_credit",
)
CATALOG_FIELDS = (
    "wiki_id", "city", "rank", "name", "category", "latitude", "longitude",
    "description", "source_url", "coordinates_source_url",
) + PHOTO_FIELDS
PHOTO_MIMES = {"image/jpeg": ".jpg", "image/png": ".png"}
MAX_PHOTO_BYTES = 12 * 1024 * 1024


def get_json(endpoint, params, timeout):
    url = endpoint + "?" + urlencode(params)
    req = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urlopen(req, timeout=timeout) as response:
        return json.load(response)


def normalize(value):
    return " ".join(re.findall(r"\w+", value.casefold().replace("ё", "е")))


def city_names(item):
    names = {normalize(item.get("name", ""))}
    names.update(
        normalize(name) for tag, name in item.get("namedetails", {}).items()
        if tag.partition(":")[0] in {"name", "short_name", "official_name"}
    )
    return names


def resolve_city(city, region, country, cache_dir):
    params = {
        "q": ", ".join(value for value in (city, region) if value),
        "format": "jsonv2", "limit": 10, "addressdetails": 1, "namedetails": 1,
        "accept-language": "ru",
    }
    if country:
        params["countrycodes"] = country
    key = hashlib.sha256(urlencode(params).encode()).hexdigest()[:20]
    path = cache_dir / (key + ".json")
    if path.exists():
        results = json.loads(path.read_text(encoding="utf-8"))
    else:
        results = get_json(NOMINATIM, params, 20)
        cache_dir.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(results, ensure_ascii=False), encoding="utf-8")
    eligible = [
        item for item in results
        if item["addresstype"] in {"city", "town", "municipality", "village"}
        and (not region or normalize(region) in normalize(item["display_name"]))
    ]
    city_name = normalize(city)
    matches = [item for item in eligible if city_name in city_names(item)]
    if not matches:
        matches = [
            item for item in eligible
            if any(re.sub(r"^(?:городской округ|город|большой|greater) ", "", name) == city_name
                   for name in city_names(item))
        ]
    if not country:
        matches = [item for item in matches if item.get("address", {}).get("country_code") == "ru"] or matches
    matches = [item for item in matches if item["osm_type"] == "relation"] or matches
    if len(matches) != 1:
        options = "\n".join(
            f"  {item['osm_id']} · {item['display_name']}" for item in results
            if item["osm_type"] == "relation"
        )
        raise ValueError(
            "Граница города неоднозначна или не найдена. "
            "Укажите --region либо --relation с ID границы из OpenStreetMap."
            + ("\nНайденные отношения:\n" + options if options else "")
        )
    match = matches[0]
    print(f"Граница: {match['display_name']} ({match['osm_id']})", file=sys.stderr)
    south, north, west, east = map(float, match.get("boundingbox", (0, 0, 0, 0)))
    bbox = (south, west, north, east) if 0 < north - south <= 1 and 0 < east - west <= 2 else None
    relation = int(match["osm_id"]) if match["osm_type"] == "relation" else None
    if not relation and not bbox:
        raise ValueError("Для найденного города не удалось определить границы в OpenStreetMap.")
    return relation, bbox


def fetch_objects(endpoint, relation, bbox=None):
    extent = "area.city" if relation else ",".join(f"{coordinate:.6f}" for coordinate in bbox)
    area = f" rel({relation}); map_to_area->.city;" if relation else ""
    filters = "\n".join(
        f'  nwr({extent})["{tag}"~"^({values})$"]["name"];'
        for tag, values, _, _ in RULES
    )
    query = (
        f"[out:json][timeout:20];{area}\n"
        f"(\n{filters}\n);\nout tags center;"
    )
    data = get_json(endpoint, {"data": query}, 25)
    if data.get("remark"):
        raise RuntimeError(f"Overpass вернул неполный результат: {data['remark']}")
    return data["elements"]


def fetch_city_objects(endpoint, relation, bbox):
    items = fetch_objects(endpoint, relation) if relation else []
    if not items and bbox:
        print("Overpass не нашёл объектов внутри границы. Проверяется прямоугольник города.", file=sys.stderr)
        items = fetch_objects(endpoint, None, bbox)
    if not items:
        raise RuntimeError("Overpass не вернул объектов для этого города.")
    return items


def wiki_url(tags):
    wiki = tags.get("wikipedia:ru", tags.get("wikipedia", ""))
    language, sep, title = wiki.partition(":")
    if not sep and tags.get("wikipedia:ru"):
        language, title = "ru", wiki
    if re.fullmatch(r"[a-z][a-z-]{1,14}", language) and title:
        return "https://" + language + ".wikipedia.org/wiki/" + quote(title.replace(" ", "_"))
    return ""


def commons_url(tags):
    commons = tags.get("wikimedia_commons", "")
    if commons.startswith(("File:", "Category:")):
        return "https://commons.wikimedia.org/wiki/" + quote(commons.replace(" ", "_"), safe=":")
    return ""


class VoyageListings(HTMLParser):
    """Read named Kartographer listings in the sights and activities groups."""

    def __init__(self):
        super().__init__()
        self.depth = 0
        self.card = None
        self.name_depth = 0
        self.listings = []

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        classes = (attrs.get("class") or "").split()
        if self.card is None:
            if tag == "div" and "vcard" in classes and attrs.get("data-group") in {"see", "do"}:
                self.card = {"group": attrs["data-group"], "name": ""}
                self.depth = 1
            return
        if tag == "div":
            self.depth += 1
        if tag == "span":
            if self.name_depth or "listing-name" in classes:
                self.name_depth += 1
            if attrs.get("id"):
                self.card.setdefault("anchor", attrs["id"])
        if tag == "a" and "mw-kartographer-autostyled" in classes and {"data-lat", "data-lon"} <= attrs.keys():
            self.card.setdefault("point", (attrs["data-lat"], attrs["data-lon"]))
        if tag == "a":
            href = attrs.get("href") or ""
            if re.fullmatch(r"https://www\.wikidata\.org/wiki/Q[1-9][0-9]*", href):
                self.card.setdefault("wikidata_url", href)
        if attrs.get("title") == "Важная достопримечательность":
            self.card["highlight"] = True

    def handle_data(self, data):
        if self.name_depth:
            self.card["name"] += data

    def handle_endtag(self, tag):
        if tag == "span" and self.name_depth:
            self.name_depth -= 1
        if tag == "div" and self.card is not None:
            self.depth -= 1
            if not self.depth:
                self.listings.append(self.card)
                self.card = None
                self.name_depth = 0


def voyage_article(page):
    result = get_json(VOYAGE + "/w/api.php", {
        "action": "parse", "page": page, "prop": "text",
        "redirects": 1, "format": "json", "formatversion": 2,
    }, 20)
    if "parse" not in result:
        raise ValueError(f"В Викигиде нет доступной страницы «{page}».")
    return result["parse"]


def voyage_listings(article):
    parser = VoyageListings()
    parser.feed(article["text"])
    source = VOYAGE + "/wiki/" + quote(article["title"].replace(" ", "_"))
    labels = (
        (r"\b(?:музе\w*|галере\w*)", "Музей"),
        (r"^здание\b", "Архитектура"),
        (r"\b(?:собор|кирх\w*|храм|мечеть|монастыр\w*|церков\w*)", "Храм"),
        (r"\b(?:форт|ворота|башн\w*|замок|пассаж)", "Архитектура"),
        (r"\b(?:парк|сад|зоопарк|сквер)", "Парк и сад"),
        (r"\b(?:театр|филармони\w*)", "Театр и культура"),
        (r"\b(?:памятник|мемориал|монумент)", "Памятник"),
    )
    for item in parser.listings:
        name = item["name"].strip()
        if not name or "point" not in item:
            continue
        group = item["group"]
        category = next((label for pattern, label in labels if re.search(pattern, name, re.I)), "")
        if group == "do" and not category:
            continue
        lat, lon = map(float, item["point"])
        anchor = "#" + quote(item["anchor"]) if item.get("anchor") else ""
        yield {
            "name": name, "category": category or "Требует уточнения",
            "latitude": f"{lat:.6f}", "longitude": f"{lon:.6f}",
            "score": 8 + 14 * bool(item.get("highlight")) + 3 * bool(category),
            "source_url": source + anchor,
            "website": "", "wikidata_url": item.get("wikidata_url", ""),
            "wikipedia_url": "",
            "commons_url": "",
        }


def voyage_rows(page):
    article = voyage_article(page)
    main_rows = list(voyage_listings(article))
    if main_rows:
        yield from main_rows
        return
    prefix = article["title"] + "/"
    data = get_json(VOYAGE + "/w/api.php", {
        "action": "query", "list": "allpages", "apprefix": prefix,
        "apnamespace": 0, "aplimit": 25, "format": "json",
    }, 20)
    for district in data.get("query", {}).get("allpages", []):
        title = district["title"]
        if "/" not in title[len(prefix):]:
            yield from voyage_listings(voyage_article(title))


def candidate(item):
    tags = item.get("tags", {})
    name = (tags.get("name:ru") or tags.get("name", "")).strip()
    point = item.get("center", item)
    if not name or "lat" not in point or "lon" not in point:
        return None
    if (
        tags.get("public_transport") or tags.get("railway") in {"station", "halt", "tram_stop"}
        or tags.get("highway") not in {None, "pedestrian"} or tags.get("access") in {"private", "no"}
        or any(tags.get(key) == "yes" for key in ("abandoned", "disused", "demolished"))
    ):
        return None
    ref = tags.get("wikidata", "")
    wikidata = ref if re.fullmatch(r"Q[1-9][0-9]*", ref) else ""
    wikipedia = wiki_url(tags)
    if (
        tags.get("highway") == "pedestrian"
        or tags.get("natural")
        or tags.get("place") == "island"
        or tags.get("leisure") == "stadium"
    ) and not (wikipedia or wikidata or tags.get("tourism") or tags.get("heritage")):
        return None
    for tag, values, category, score in RULES:
        if tags.get(tag) in values.split("|"):
            break
    else:
        return None
    if tags.get("memorial") in {"plaque", "stolperstein"}:
        return None
    if category == "Театр и культура" and re.match(r"^музей\b", name, re.I):
        category = "Музей"
    if tags.get("building") == "cathedral":
        score += 4
    score += 7 * bool(wikipedia) + 3 * bool(wikidata) + 2 * bool(tags.get("heritage"))
    score += 2 * bool(tags.get("wikimedia_commons"))
    website = tags.get("website") or tags.get("contact:website", "")
    year_match = re.fullmatch(r"([12]\d{3})(?:-\d{2}(?:-\d{2})?)?", tags.get("start_date", ""))
    return {
        "name": name, "category": category,
        "latitude": f"{point['lat']:.6f}", "longitude": f"{point['lon']:.6f}",
        "score": score,
        "source_url": f"https://www.openstreetmap.org/{item['type']}/{item['id']}",
        "website": website if website.startswith(("https://", "http://")) else "",
        "start_year": year_match[1] if year_match else "",
        "wikidata_url": f"https://www.wikidata.org/wiki/{wikidata}" if wikidata else "",
        "wikipedia_url": wikipedia, "commons_url": commons_url(tags),
    }


def points_are_near(first, second):
    return (
        abs(float(first["latitude"]) - float(second["latitude"])) <= 0.001
        and abs(float(first["longitude"]) - float(second["longitude"])) <= 0.002
    )


def merge_sources(osm_rows, guide_rows):
    osm_by_name = {}
    for row in osm_rows:
        osm_by_name.setdefault(normalize(row["name"]), []).append(row)
    for guide in guide_rows:
        candidates = osm_by_name.get(normalize(guide["name"]), [])
        match = next((row for row in candidates if points_are_near(row, guide)), None)
        if match is None:
            yield guide
            continue
        match["guide_url"] = guide["source_url"]
        match["wikidata_url"] = match["wikidata_url"] or guide["wikidata_url"]
        match["score"] += 10
    yield from osm_rows


def ranked_rows(rows):
    rows = sorted(rows, key=lambda row: (-row["score"], normalize(row["name"]), row["source_url"]))
    known = set()
    names_at_location = {}
    for row in rows:
        identifiers = {row[key] for key in ("wikidata_url", "wikipedia_url") if row[key]}
        name = normalize(row["name"])
        nearby = any(points_are_near(row, prior) for prior in names_at_location.get(name, []))
        if not nearby and not (identifiers & known):
            yield row
        known.update(identifiers)
        names_at_location.setdefault(name, []).append(row)


class MetadataText(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.parts = []
        self.feed(html)
        self.close()

    def handle_data(self, data):
        self.parts.append(data)


def commons_images(**selector):
    data = get_json(COMMONS_API, {
        "action": "query", "format": "json", "formatversion": 2, "redirects": 1,
        "maxlag": 5, "prop": "imageinfo", "iiprop": "url|size|mime|thumbmime|extmetadata",
        "iiurlwidth": 960, "iiextmetadatalanguage": "en",
        "iiextmetadatafilter": (
            "Artist|Attribution|LicenseShortName|LicenseUrl|ImageDescription|"
            "Restrictions|DeletionReason|Assessments"
        ),
        **selector,
    }, 25)
    if data.get("error"):
        raise RuntimeError(data["error"]["info"])
    return data.get("query", {}).get("pages", [])


def wikidata_media(claims):
    for claim in sorted(claims, key=lambda item: item.get("rank") != "preferred"):
        if claim.get("rank") != "deprecated":
            value = claim.get("mainsnak", {}).get("datavalue", {}).get("value")
            if isinstance(value, str):
                yield value


def photo_groups(row, city, claims):
    commons = urlsplit(row["commons_url"])
    linked = ""
    if commons.hostname == "commons.wikimedia.org" and commons.path.startswith("/wiki/"):
        linked = unquote(commons.path[len("/wiki/"):]).replace("_", " ")
    if linked.startswith("File:"):
        yield commons_images(titles=linked), True

    titles = ["File:" + value for value in wikidata_media(claims.get("P18", []))]
    if titles:
        yield commons_images(titles="|".join(dict.fromkeys(titles[:6]))), True

    category = linked if linked.startswith("Category:") else ""
    if not category:
        value = next(wikidata_media(claims.get("P373", [])), "")
        if value:
            category = "Category:" + value
    if category:
        yield commons_images(
            generator="categorymembers", gcmtitle=category, gcmtype="file", gcmlimit=8,
        ), True

    terms = [re.sub(r'["\\\s]+', " ", term).strip() for term in (row["name"], city)]
    if all(terms):
        search = " ".join(f'"{term}"' for term in terms)
        yield commons_images(
            generator="search", gsrnamespace=6, gsrlimit=8,
            gsrsearch=f"{search} filetype:bitmap",
        ), False


def photo_option(page, row, linked):
    title = page.get("title", "")
    if not title.startswith("File:") or not page.get("imageinfo"):
        return None
    title = title[len("File:"):]
    if re.search(r"\b(?:flag|coat of arms|logo|locator map|флаг|герб|логотип)\b", title, re.I):
        return None
    info = page["imageinfo"][0]
    if info.get("mime") not in PHOTO_MIMES:
        return None
    metadata = info.get("extmetadata", {})

    def value(key):
        return metadata.get(key, {}).get("value", "")

    def plain(key):
        return " ".join(" ".join(MetadataText(value(key)).parts).split())

    license_name = plain("LicenseShortName")
    license_url = plain("LicenseUrl")
    if license_url.startswith("//"):
        license_url = "https:" + license_url
    license_link = urlsplit(license_url)
    cc_path = re.fullmatch(
        r"/(licenses/(by|by-sa)/(1\.0|2\.[05]|3\.0|4\.0)|publicdomain/(zero)/1\.0)"
        r"(?:/(?:deed(?:\.[\w-]+)?|legalcode))?/?",
        license_link.path,
    )
    # Generic public-domain notices can depend on jurisdiction. Allow explicit CC0 only.
    cc_match = re.fullmatch(r"CC (BY(?:-SA)?) ([1-4]\.[05])", license_name)
    if license_link.scheme not in {"http", "https"} or license_link.netloc != "creativecommons.org" or not cc_path:
        return None
    if cc_match:
        if (cc_match[1].lower(), cc_match[2]) != (cc_path[2], cc_path[3]):
            return None
    elif not (license_name in {"CC0", "CC0 1.0"} and cc_path[4] == "zero"):
        return None
    author = plain("Artist")
    if not author or author.casefold() in {"unknown", "unknown author", "anonymous", "неизвестен"}:
        return None
    if any(value(key) for key in ("Restrictions", "DeletionReason")):
        return None

    url = info.get("thumburl", "")
    width, height = info.get("thumbwidth", 0), info.get("thumbheight", 0)
    mime = info.get("thumbmime") or info.get("mime")
    if min(width, height) < 500 or max(width, height) < 900:
        if info.get("size", MAX_PHOTO_BYTES + 1) > MAX_PHOTO_BYTES:
            return None
        url, mime = info.get("url", ""), info.get("mime")
        width, height = info.get("width", 0), info.get("height", 0)
    if mime not in PHOTO_MIMES or min(width, height) < 500 or max(width, height) < 900:
        return None
    image_link = urlsplit(url)
    if image_link.scheme != "https" or image_link.netloc not in {"upload.wikimedia.org", "thumb.wikimedia.org"}:
        return None

    name = " " + normalize(row["name"]) + " "
    in_title = name in " " + normalize(title) + " "
    if not linked and not in_title and name not in " " + normalize(plain("ImageDescription")) + " ":
        return None
    source = "https://commons.wikimedia.org/wiki/File:" + quote(title.replace(" ", "_"), safe="")
    license_url = "https://creativecommons.org/" + cc_path[1] + "/"
    credit = f'{title} · {plain("Attribution") or author} · {license_name} · {license_url} · {source}'
    if url != info.get("url"):
        credit += " · Размер изображения уменьшен"
    fields = {
        "photo_title": title, "photo_author": author, "photo_license": license_name,
        "photo_license_url": license_url, "photo_source_url": source,
        "photo_verified_on": date.today().isoformat(), "photo_credit": credit,
    }
    is_detail = bool(re.search(r"\b(?:interior|detail|stained glass|интерьер|фрагмент|витраж)\b", title, re.I))
    score = (not is_detail, in_title, bool(value("Assessments")), min(width, height))
    return score, url, mime, fields


def download_photo(url, mime, path):
    request = Request(url, headers={"User-Agent": USER_AGENT, "Accept": mime})
    with urlopen(request, timeout=25) as response:
        if response.headers.get_content_type() != mime:
            return False
        content = response.read(MAX_PHOTO_BYTES + 1)
    marker = b"\xff\xd8\xff" if mime == "image/jpeg" else b"\x89PNG\r\n\x1a\n"
    if not content.startswith(marker) or not 1024 <= len(content) <= MAX_PHOTO_BYTES:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temporary = Path(f.name)
        try:
            f.write(content)
            f.flush()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
    return True


def add_media(rows, city, label, output_dir):
    folder = re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_") or "city"
    city_hash = hashlib.sha256(label.encode()).hexdigest()[:10]
    used = set()
    for row in rows:
        row_key = "|".join(row[key] for key in ("name", "latitude", "longitude", "source_url"))
        identifier = "place_" + hashlib.sha256(row_key.encode()).hexdigest()[:16]
        try:
            qid = row["wikidata_url"].rsplit("/", 1)[-1]
            entity = {}
            if qid:
                data = get_json(WIKIDATA_API, {
                    "action": "wbgetentities", "ids": qid, "props": "claims|descriptions",
                    "languages": "ru", "format": "json",
                }, 20)
                entity = data.get("entities", {}).get(qid, {})
                description = entity.get("descriptions", {}).get("ru", {}).get("value", "").strip()
                if description and normalize(description) != normalize(row["name"]):
                    row["description"] = description[0].upper() + description[1:].rstrip(".") + "."

            found = False
            for pages, linked in photo_groups(row, city, entity.get("claims", {})):
                options = [option for page in pages if (option := photo_option(page, row, linked))]
                for _, url, mime, fields in sorted(options, key=lambda option: option[0], reverse=True):
                    source = fields["photo_source_url"]
                    if source in used:
                        continue
                    path = Path("photos", f"{folder}_{city_hash}", identifier + PHOTO_MIMES[mime])
                    try:
                        saved = download_photo(url, mime, output_dir / path)
                    except HTTPError as error:
                        if error.code not in {403, 404}:
                            raise
                        continue
                    if saved:
                        row.update(fields, photo_path=path.as_posix())
                        used.add(source)
                        found = True
                        break
                if found:
                    break
        except (OSError, RuntimeError, ValueError) as error:
            print(f"Подбор фото прерван на «{row['name']}»: {error}", file=sys.stderr)
            break
    return len(used)


def save_csv(path, rows, city):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", newline="", delete=False) as f:
        temporary = Path(f.name)
        try:
            writer = csv.DictWriter(f, CATALOG_FIELDS)
            writer.writeheader()
            for rank, row in enumerate(rows, 1):
                category = row["category"]
                place_type = category if category not in {"Требует уточнения", "Улица и площадь", "Природа"} else "Достопримечательность"
                description = row.get("description") or f"{place_type}. Город: {city}."
                if row.get("start_year"):
                    description += f" Датировка по OpenStreetMap: {row['start_year']} г."
                card = {key: row.get(key, "") for key in CATALOG_FIELDS}
                card.update(
                    city=city,
                    rank=rank,
                    wiki_id=row["wikidata_url"].rsplit("/", 1)[-1],
                    description=description,
                    source_url=row["website"] or row["wikipedia_url"] or row.get("guide_url") or row["source_url"],
                    coordinates_source_url=row["source_url"],
                )
                # Spreadsheet applications may evaluate strings from external data.
                for key in ("city", "name", "description", "photo_title", "photo_author", "photo_credit"):
                    if card[key].lstrip().startswith(("=", "+", "-", "@")):
                        card[key] = "'" + card[key]
                writer.writerow(card)
            f.flush()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description="Собрать CSV кандидатов в достопримечательности.")
    parser.add_argument("city", help="название города как в OpenStreetMap")
    parser.add_argument("--region", help="регион для одноимённых городов")
    parser.add_argument("--country", help="двухбуквенный код для уточнения страны")
    parser.add_argument("--relation", type=int, help="ID отношения городской границы вместо поиска")
    parser.add_argument("--overpass", help="URL API Overpass")
    parser.add_argument("--source", choices=("auto", "osm", "wikivoyage"), default="auto",
                        help="источник: OpenStreetMap, Викигид или автоматический выбор")
    parser.add_argument("--voyage-page", help="точное название статьи Викигида вместо имени города")
    parser.add_argument("--limit", type=int, default=60, help="сколько строк вывести, 0 — все")
    parser.add_argument("--output-dir", type=Path, default=ROOT / "candidates")
    args = parser.parse_args()
    city = args.city.strip()
    if not city or args.limit < 0 or args.relation is not None and args.relation <= 0:
        parser.error("Укажите название города, неотрицательный лимит и положительный ID границы.")
    if args.country and not re.fullmatch(r"[a-z]{2}", args.country):
        parser.error("--country должен содержать две строчные латинские буквы.")
    try:
        osm_rows = []
        guide_rows = []
        if args.source != "wikivoyage":
            try:
                relation, bbox = (args.relation, None) if args.relation else resolve_city(
                    city, args.region, args.country, args.output_dir / ".cache" / "nominatim"
                )
                try:
                    items = fetch_city_objects(args.overpass or OVERPASS, relation, bbox)
                except (OSError, RuntimeError):
                    if args.overpass:
                        raise
                    items = fetch_city_objects(OVERPASS_FALLBACK, relation, bbox)
                osm_rows = [row for item in items if (row := candidate(item))]
                if not osm_rows:
                    raise RuntimeError("Overpass не вернул кандидатов в этой границе.")
            except (OSError, RuntimeError) as error:
                if args.source == "osm" or ((args.region or args.relation) and not args.voyage_page):
                    raise
                print(f"OpenStreetMap недоступен ({error}). Используется Викигид.", file=sys.stderr)
        if args.source == "wikivoyage" or (
            args.source == "auto" and (args.voyage_page or not (args.region or args.relation))
        ):
            try:
                guide_rows = list(voyage_rows(args.voyage_page or city))
            except (OSError, ValueError) as error:
                if not osm_rows:
                    raise
                print(f"Викигид недоступен ({error}). Используется OpenStreetMap.", file=sys.stderr)
        rows = list(ranked_rows(merge_sources(osm_rows, guide_rows)))
        if not rows:
            raise ValueError("Кандидатов нет. Проверьте название страницы Викигида и наличие геометок.")
        selected = rows[:args.limit] if args.limit else rows
        label = re.sub(r'[^\w .-]', '_', city).strip(" .") or "city"
        if args.region:
            region_label = re.sub(r'[^\w .-]', '_', args.region).strip(" .")
            if region_label:
                label += f" ({region_label})"
        path = args.output_dir / f"{label}.csv"
        photo_count = add_media(selected, city, label, args.output_dir)
        print(f"Фото с атрибуцией: {photo_count} из {len(selected)}", file=sys.stderr)
        save_csv(path, selected, city)
    except (OSError, RuntimeError, ValueError, KeyError) as error:
        parser.exit(1, f"Ошибка сбора: {error}\n")
    print(f"{len(selected)} из {len(rows)} кандидатов → {path}")
    if osm_rows:
        print(f"Данные © OpenStreetMap contributors, ODbL · {OSM_LICENSE}")
    if guide_rows:
        print("Источник: Викигид, авторы страницы · CC BY-SA 4.0")


if __name__ == "__main__":
    main()
