"""Translate display fields, preserving unmodified identifiers and source names for routing."""

import json
import re
import sqlite3
from contextlib import closing
from functools import lru_cache

from text_unidecode import unidecode

from .venue_import import DB

LOCAL = re.compile(r"[\u0600-\u06ff\u3400-\u9fff]")
NAMES = {
    "متحف الغموض": "Музей иллюзий",
    "مطعم الخيمة التراثي": "Al Khayma Heritage Restaurant",
    "برجيل العرب": "Arabian Fish House",
    "上海自然博物馆": "Шанхайский музей естественной истории",
    "全融博物馆 银行博物馆": "Музей банковского дела",
    "上海幻觉艺术博物馆": "Музей иллюзий Шанхая",
    "太平桥公园": "Парк Тайпинцяо",
    "延中广场公园": "Парк Яньчжун",
    "淮海公园": "Парк Хуайхай",
    "复兴公园": "Парк Фусин",
    "丽园公园": "Парк Лиюань",
    "人民公园": "Народный парк",
    "黄浦公园": "Парк Хуанпу",
    "古城公园": "Парк Гучэн",
    "静安公园": "Парк Цзинъань",
    "滨江公园": "Парк Биньцзян",
    "舒蔡记": "Shu Cai Ji",
    "清真傳統特色點心": "Традиционные халяльные закуски",
    "贯贯吉餐厅": "Ресторан Guan Guan Ji",
    "慧缘素食坊": "Huiyuan Vegetarian Restaurant",
    "鲜得来": "Xian De Lai",
    "Jin Dao Hun Tun 劲道馄饨": "Jin Dao Hun Tun",
    "大壶春": "Da Hu Chun",
    "VIVANT   法餐厅": "Vivant",
    "Musée de l'ancienne résidence de Sun Yat-Sen": "Дом-музей Сунь Ятсена",
}
STREETS = {
    "شارع السيف": "Al Seef Street",
    "شارع الشيخ صباح الأحمد الجابر الصباح": "Sheikh Sabah Al Ahmad Al Jaber Al Sabah Street",
    "شارع 34": "34th Street",
    "普安路": "Pu’an Road",
    "思南路": "Sinan Road",
    "马当路": "Madang Road",
    "北京西路": "West Beijing Road",
    "浙江中路": "Middle Zhejiang Road",
    "复兴中路": "Middle Fuxing Road",
    "自忠路": "Zizhong Road",
    "淮海东路": "East Huaihai Road",
    "虎丘路": "Huqiu Road",
    "九江路": "Jiujiang Road",
}


@lru_cache(maxsize=2048)
def best_name(city, uid, raw):
    if raw in NAMES:
        return NAMES[raw]
    if not LOCAL.search(raw):
        return raw
    if DB.exists():
        with closing(sqlite3.connect(DB.as_uri() + "?mode=ro", uri=True)) as con:
            row = con.execute(
                "SELECT info FROM venues WHERE city=? AND uid=?", (city, uid)
            ).fetchone()
        if row:
            tags = json.loads(row[0])
            for field in ("name:ru", "name:en"):
                s = tags.get(field, "").strip()
                if (
                    s
                    and not LOCAL.search(s)
                    and s.lower() not in ("еда", "музей", "ресторан")
                ):
                    return s
    return " ".join(unidecode(raw).split()) or "Место на карте"


def street(raw):
    for old, new in STREETS.items():
        if raw == old or raw.startswith(old + " "):
            return new + raw[len(old) :]
    return " ".join(unidecode(raw).split()) if LOCAL.search(raw) else raw


class Labels:
    def __init__(self, city):
        self.city = city
        self.aliases = {}

    def display(self, e):
        if self.city not in ("D", "S"):
            return e
        for col in e.get("cols", []):
            for p in col:
                src = p.get("original", p["title"])
                label = best_name(self.city, p["id"], src)
                if label != src:
                    self.aliases[src] = label
                    p.update(original=src, title=label)
                addr = p.get("originalAddress", p.get("address", ""))
                if addr and LOCAL.search(addr):
                    p.update(originalAddress=addr, address=street(addr))
                    p["note"] = p.get("note", "").replace(addr, p["address"])
        if "pins" in e:
            e["pins"] = {
                uid: best_name(self.city, uid, name) for uid, name in e["pins"].items()
            }
        if "title" in e:
            e["title"] = self.aliases.get(e["title"], e["title"])
        for item in e.get("decisions", []):
            for key in ("title", "replacement"):
                if key in item:
                    item[key] = self.aliases.get(item[key], item[key])
        return e
