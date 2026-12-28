"""Facts and concise responses derived from saved schedules and tool outcomes."""

import re

from app.route_edit_data import EditError
from app.route_template_data import norm


class PlacementError(EditError):
    def __init__(self, message, code="schedule_conflict"):
        super().__init__(message)
        self.code = code


def clock(minute):
    return f"{minute // 60:02d}:{minute % 60:02d}"


def day_question(message):
    text = norm(message).strip(" .?!")
    if re.match(r"(?:а )?(?:насколько|как|какая|какой|много ли|не слишком ли)", text) and re.search(
        r"насыщ|нагруз|плотн|утом|напряж|посещений|тяжел", text
    ):
        return "load"
    if re.match(r"(?:а )?(?:где|какой|сколько)", text) and re.search(
        r"сам\w* длин\w* (?:переезд|переход)|дольше всего.*дорог", text
    ):
        return "longest"
    if re.match(r"(?:а )?(?:когда|где|сколько|есть ли|будет ли)", text) and re.search(
        r"отдох|отдых|свободн\w* времен|перерыв", text
    ):
        return "rest"
    return None


def minutes(events):
    intervals = sorted(
        (e["start"], e["end"])
        for e in events
        if type(e.get("start")) is int and type(e.get("end")) is int and e["end"] > e["start"]
    )
    total, end = 0, -1
    for start, finish in intervals:
        total += max(0, finish - max(start, end))
        end = max(end, finish)
    return total


def day_facts(day):
    events = day.get("events", [])
    visits = [e for e in events if e.get("visit_id") is not None]
    transfers = [e for e in events if e.get("kind") == "transfer"]
    rests = [e for e in events if e.get("kind") in ("free_time", "rest")]
    timed = [e for e in events if type(e.get("start")) is int and type(e.get("end")) is int]
    longest = max((e for e in transfers if e in timed), key=lambda e: e["end"] - e["start"], default=None)
    return dict(
        day=day["day"],
        visits=len(visits),
        visit_minutes=minutes(visits),
        travel_minutes=minutes(transfers) if transfers else None,
        rest_minutes=minutes(rests),
        rests=[dict(start=e["start"], end=e["end"]) for e in rests if e in timed],
        longest_transfer=(
            dict(
                title=longest.get("title", "Переезд"),
                start=longest["start"],
                end=longest["end"],
                minutes=longest["end"] - longest["start"],
            )
            if longest
            else None
        ),
        start=min((e["start"] for e in timed), default=None),
        end=max((e["end"] for e in timed), default=None),
        unscheduled=len(day.get("unscheduled", [])),
    )


def day_answer(schedule, message):
    kind = day_question(message)
    if not kind:
        return None
    days = (schedule or {}).get("days", [])
    if not days:
        return "Сохранённого расписания для оценки пока нет. Сначала составьте план дня."
    lines = []
    for day in days[:14]:
        f = day_facts(day)
        prefix = f"День {f['day']}. "
        if kind == "rest":
            detail = ", ".join(f"{clock(r['start'])}–{clock(r['end'])}" for r in f["rests"])
            lines.append(
                prefix
                + (
                    f"Перерывы: {detail}; всего {f['rest_minutes']} мин."
                    if detail
                    else "Явные перерывы на отдых в расписании не выделены."
                )
            )
        elif kind == "longest":
            leg = f["longest_transfer"]
            lines.append(
                prefix
                + (
                    f"Самый длинный переезд: {leg['title']}, около {leg['minutes']} мин "
                    f"({clock(leg['start'])}–{clock(leg['end'])})."
                    if leg
                    else "Переезды пока не рассчитаны."
                )
            )
        else:
            travel = f["travel_minutes"]
            load = (
                "насыщенный"
                if f["visits"] >= 6 or f["visit_minutes"] >= 360 or (travel or 0) >= 120
                else "умеренный"
                if f["visits"] >= 3 or f["visit_minutes"] >= 180
                else "лёгкий"
            )
            road = f"около {travel} мин на дорогу" if travel is not None else "дорога ещё не рассчитана"
            lines.append(
                prefix + f"По сохранённому плану день {load}: посещений — {f['visits']}, "
                f"на них {f['visit_minutes']} мин; {road}; перерывов — {f['rest_minutes']} мин."
            )
            if f["start"] is not None:
                lines.append(f"События с {clock(f['start'])} до {clock(f['end'])}.")
        if f["unscheduled"]:
            lines.append(f"Ещё {f['unscheduled']} посещений без назначенного времени; оценка неполная.")
    lines.append("Время дороги ориентировочное." if kind != "rest" else "Указаны только сохранённые перерывы.")
    return "\n".join(lines)


def recovery(code, number=None):
    option = f"вариант {number}" if number else "вариант N"
    if code == "after_dinner":
        return "Можно выбрать обеденный перерыв или явно попросить кофе после ужина."
    if code == "slot_missing":
        return "Укажите другой день для поиска: «А на второй день?»; время перерыва можно задать в расписании."
    return (
        "Можно поискать ближе: «Поближе», или проверить более короткое посещение: "
        f"«Проверь {option} на 30 минут». Длительность автоматически не сокращаю."
    )


def comparison(rows):
    lines, scores = [], []
    for row in rows:
        label = f"{row['number']}. «{row['title']}»: "
        if not row["feasible"]:
            lines.append(label + row.get("reason", "Размещение не подтверждено."))
            continue
        shifts = len(row["shifted"])
        detail = f"помещается в {row['start']}–{row['end']}; "
        detail += "остальные посещения без сдвигов" if not shifts else "сдвинутся: " + ", ".join(row["shifted"])
        travel = row.get("travel_minutes")
        if travel is not None:
            detail += f"; дорога за день — около {travel} мин"
        distance = row.get("distance_m")
        if distance is not None:
            detail += f"; {distance} м по прямой от ориентира"
        lines.append(label + detail + ".")
        scores.append(
            (
                (
                    shifts,
                    travel if travel is not None else float("inf"),
                    distance if distance is not None else float("inf"),
                ),
                row,
            )
        )
    scores.sort(key=lambda pair: pair[0])
    selected = None
    if scores and (len(scores) == 1 or scores[0][0] < scores[1][0]):
        best = scores[0][1]
        selected = best["number"]
        if len(scores) == 1:
            why = (
                "это единственный вариант с подтверждённым размещением"
                if len(rows) > 1
                else "размещение подтверждено расчётом"
            )
        else:
            runner = scores[1][1]
            if len(best["shifted"]) < len(runner["shifted"]):
                why = f"сдвигов посещений меньше, чем у варианта {runner['number']}"
            elif (
                best.get("travel_minutes") is not None
                and runner.get("travel_minutes") is not None
                and best["travel_minutes"] != runner["travel_minutes"]
            ):
                delta = runner["travel_minutes"] - best["travel_minutes"]
                why = f"дороги примерно на {delta} мин меньше, чем у варианта {runner['number']}"
            else:
                why = (
                    f"ближе к ориентиру, чем вариант {runner['number']}, при равной совместимости с расписанием"
                    if best.get("travel_minutes") == runner.get("travel_minutes")
                    and best.get("distance_m") is not None
                    and runner.get("distance_m") is not None
                    and best["distance_m"] < runner["distance_m"]
                    else "для него есть полный расчёт; для остальных не хватает данных для точного сравнения"
                )
        lines.append(f"Удобнее вариант {selected} — «{best['title']}»: {why}.")
    elif scores:
        lines.append("По расчёту нет однозначно лучшего варианта. Для добавления укажите номер.")
    else:
        code = rows[0].get("code", "schedule_conflict") if rows else "schedule_conflict"
        number = rows[0]["number"] if len(rows) == 1 else None
        lines.append("Ни один вариант пока не подтверждён для добавления. " + recovery(code, number))
    lines.append("Это предварительный расчёт: дорога ориентировочная, часы работы не проверены. Маршрут не изменён.")
    return "\n".join(lines), selected


def change_receipt(trip, before, row, *, replaced=None, slot=None):
    events = next(
        (d.get("events", []) for d in (trip.meta.get("schedule") or {}).get("days", []) if d["day"] == row.day), []
    )
    event = next((e for e in events if e.get("visit_id") == row.id), None)
    action = f"Заменил «{replaced.title}» на «{row.title}»" if replaced else f"Добавил «{row.title}»"
    timing = f"{clock(event['start'])}–{clock(event['end'])}" if event else row.start_time.strftime("%H:%M")
    text = f"{action} в день {row.day}, {timing}."
    if slot and not replaced:
        text += f" Внутри перерыва {clock(slot['start'])}–{clock(slot['end'])}."
    old = {r["id"]: r for r in before["items"] if r["day"] == row.day and r["id"] != getattr(replaced, "id", None)}
    shifts = []
    for other in trip.items:
        if other.id not in old:
            continue
        was = (old[other.id].get("start_time") or "")[:5]
        now = other.start_time.strftime("%H:%M") if other.start_time else ""
        if was != now:
            shifts.append(f"«{other.title}»: {was or 'без времени'} → {now or 'без времени'}")
    text += " Сдвиги: " + "; ".join(shifts) + "." if shifts else " Время остальных посещений этого дня не изменилось."
    return text
