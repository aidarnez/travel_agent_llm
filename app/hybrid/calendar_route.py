import re
from datetime import date, timedelta

from .museum_hours import RULES


def dates(b):
    if not b.get("start_date"):
        return [f"day-{j + 1}" for j in range(b["days"])]
    return [(date.fromisoformat(b["start_date"]) + timedelta(days=j)).isoformat() for j in range(b["days"])]


def safe_tip(p, text):
    """Keep model copy separate from admission, price and access data."""
    if not text or re.search(
        r"закры|откры|час[аыов]|выходно|расписан|режим|график|понедель|вторник|среду|четверг|пятниц|"
        r"суббот|воскресен|платн|бесплат|\d+:\d+|перенеси|замените|свободный вход",
        text,
        re.I,
    ):
        return ""
    if re.search(r"закат|рассвет|кормите|голуб|на крыш|к крыше|к стеклянной крыше", text, re.I):
        return ""
    if p["role"] == "walk" and re.search(
        r"интерьер|внутр|зал[а-я]*\b|вход|билет|экспозици|выставк|верхним галереям",
        text,
        re.I,
    ):
        return ""
    if p["role"] in ("meal", "dinner") and re.search(
        r"прогул|фасад|музей|осмотр|вечер|на вынос|рынок|отел|прогуля|булочн|купите|торт|закаж|"
        r"попробу|съешь|отведа|вкусит|дегуст",
        text,
        re.I,
    ):
        return ""
    return text.strip()


def practical_info(p):
    if p["role"] in ("meal", "dinner"):
        address = p.get("address", "").strip()
        return (
            ("Адрес для сверки брони — " + address)
            if address
            else "Перед поездкой уточните обеденное меню и наличие свободных столиков."
        )
    if p["role"] == "walk":
        return "Запланирован осмотр снаружи, без посещения интерьеров."
    rule = RULES.get(p.get("rule"))
    if not rule:
        return "Перед визитом уточните часы музея, в расписании использованы данные OpenStreetMap."
    return rule.note or "Отведите на коллекцию два часа, оставив время на вход."


def publication_check(stats):
    """Do not publish exhibit claims without evidence in the venue data."""
    proposals = {i["id"] for i in stats["changes"] if i["action"] == "rewrite"}
    removed = []
    for d in stats["days"]:
        for p in d["route"]:
            tip = p["why"]
            if p.get("tip_source") == "logistics":
                continue
            if p["role"] == "museum":
                suspect = re.search(
                    r'[«“"]|портрет|картин[ауые]|скульптур[ау]|инсталляци|экспонат в|в зале|зеркал|скелет|макет',
                    tip,
                    re.I,
                )
            elif p["role"] == "walk":
                suspect = p["id"] in proposals and re.search(r"мемориал|бюст|доск[ау]|стату[яю]|скульптур", tip, re.I)
            else:
                suspect = re.search(r"обязател|по адресу\.?$", tip, re.I)
            if suspect:
                removed.append(
                    dict(
                        id=p["id"],
                        title=p["title"],
                        reason="Нет подтверждения в данных места",
                    )
                )
                p.update(why=practical_info(p), tip_source="logistics")
    stats["withheld"] = removed


class PinConflict(ValueError):
    """No publishable route can satisfy the selected venues."""
