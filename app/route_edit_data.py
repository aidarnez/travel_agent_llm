"""Atomic, deterministic edits of an existing sightseeing itinerary."""

from copy import deepcopy
from datetime import time

from app.route_template_data import (
    DAY_END,
    DAY_START,
    LUNCH_END,
    LUNCH_START,
    MAX_STOPS,
    distance,
    norm,
    safe_url,
    time_string,
    travel_estimate,
    valid_coords,
    visit_minutes,
)


class EditError(ValueError):
    pass


def _integer(value, minimum, maximum):
    if type(value) is not int or not minimum <= value <= maximum:
        raise EditError("Уточни номер дня или длительность.")
    return value


def _drop_placeholder(rows):
    # Drop only our generated empty-day placeholder; arbitrary notes remain protected.
    rows[:] = [
        r
        for r in rows
        if not (
            r["kind"] == "note"
            and r["title"] == "Свободное время"
            and r.get("description") == "День для отдыха или дополнительных мест по твоему выбору."
        )
    ]


def _reschedule(rows):
    _drop_placeholder(rows)
    if len(rows) > MAX_STOPS:
        raise EditError("В этот день слишком много мест. Выбери другой день.")
    end, previous = DAY_START, None
    for row in rows:
        if row["kind"] not in ("place", "activity") or row["data"].get("category") == "move":
            raise EditError("В этом дне есть переезд, проживание или заметка. Уточни изменение отдельно.")
        if not valid_coords(row):
            raise EditError("Не могу надёжно пересчитать время: у одного из мест нет координат.")
        duration = row["data"].get("duration_min")
        if type(duration) is not int or not 15 <= duration <= 540:
            duration = visit_minutes(row)
        travel, km = travel_estimate(previous, row)
        start = end + travel
        if end <= LUNCH_START and start > LUNCH_START:
            start += LUNCH_END - LUNCH_START
        if start < LUNCH_END and start + duration > LUNCH_START:
            start = LUNCH_END
        if start + duration > DAY_END or travel > 90:
            raise EditError("Все места не помещаются в этот день с учётом дороги и обеда. Выбери другой день.")
        if row["data"].get("locked") and row["start_time"]:
            fixed = row["start_time"].split(":")
            fixed_start = int(fixed[0]) * 60 + int(fixed[1])
            if fixed_start < start or fixed_start + duration > DAY_END:
                raise EditError("Изменение конфликтует со временем закреплённого места.")
            start = fixed_start
        row["start_time"] = time_string(start)
        row["data"].update(duration_min=duration, estimated_travel_min=travel, estimated_distance_km=km)
        end, previous = start + duration, row


def _new_place(row):
    category = str(row.get("category") or "").casefold()
    kind = (
        "cafe"
        if category in ("cafe", "кофейня", "кафе")
        else "restaurant"
        if category in ("restaurant", "ресторан", "food")
        else "sight"
    )
    return dict(
        id=None,
        kind="place",
        title=row["title"][:255],
        location_name=row["title"][:255],
        description=row.get("description"),
        lat=float(row["lat"]),
        lon=float(row["lon"]),
        url=safe_url(row.get("url")),
        start_time=None,
        data={
            "attraction_id": str(row["id"]),
            "category": kind,
            "address": row.get("address"),
            "place_type": row.get("category"),
            "duration_min": visit_minutes(row),
            **{k: safe_url(row[k]) for k in ("wiki_url", "photo", "photo_source") if row.get(k)},
        },
    )


def same_place(visit, candidate):
    """Distinct branches can share a name. A stable provider ID takes precedence."""
    existing_id = (visit.get("data") or {}).get("attraction_id")
    if existing_id and str(existing_id) == str(candidate.get("id")):
        return True
    if norm(visit["title"]) != norm(candidate["title"]):
        return False
    return not (valid_coords(visit) and valid_coords(candidate)) or distance(visit, candidate) < 0.12


def _find_candidate(name, candidates):
    if not isinstance(name, str) or not 2 <= len(name.strip()) <= 255:
        raise EditError("Какое место нужно добавить?")
    matches = [r for r in candidates if norm(r["title"]) == norm(name) or norm(r.get("lookup_name")) == norm(name)]
    if not matches:
        matches = [r for r in candidates if norm(name) in norm(r["title"])]
    if len(matches) != 1:
        raise EditError("Не удалось однозначно найти это место в каталоге города. Уточни его название.")
    return matches[0]


def apply_edits(original, operations, candidates=(), *, server_schedule=False):
    """Return new days and a summary; originals are never modified, even on failure."""
    if not isinstance(operations, list) or not 1 <= len(operations) <= 8:
        raise EditError("Уточни, что именно нужно изменить в маршруте.")
    days = deepcopy(original)
    candidates = [r for r in candidates if valid_coords(r) and r.get("title") and r.get("id")]
    touched, summary = set(), []

    def locate(item_id):
        if type(item_id) is int:
            for day, rows in days.items():
                for i, row in enumerate(rows):
                    if row["id"] == item_id:
                        return day, i, row
        raise EditError("Не удалось однозначно определить место в маршруте. Уточни название и день.")

    def best_day(row):
        choices = []
        if server_schedule:
            return min(days, key=lambda day: (len(days[day]), day))
        for day, rows in days.items():
            try:
                trial = deepcopy(rows) + [deepcopy(row)]
                _reschedule(trial)
            except EditError:
                continue
            km = min((distance(row, x) for x in rows if valid_coords(x)), default=0)
            choices.append((km, len(rows), day))
        if not choices:
            raise EditError("Не нашёл свободного времени для этого места. Укажи другой день.")
        return min(choices)[2]

    for op_index, op in enumerate(operations):
        if not isinstance(op, dict):
            raise EditError("Не удалось распознать изменение.")
        action = op.get("action")
        if action in ("remove", "replace", "move", "duration", "time", "lock_day", "unlock_day", "unlock_time"):
            day, i, row = locate(op.get("item_id"))
            if row["kind"] not in ("place", "activity") or row["data"].get("category") == "move":
                raise EditError("Это не обычная достопримечательность. Уточни изменение отдельно.")
            data = row["data"]
            if data.get("confirmed_interval") and action not in ("lock_day",):
                raise EditError("Подтверждённую экскурсию можно изменить в бронировании.")
            pinned = data.get("locked_day", data.get("locked"))
            if (pinned and (action in ("remove", "replace") or action == "move" and op.get("day") != day)) or (
                data.get("locked") and not server_schedule
            ):
                raise EditError("Место закреплено. Сначала снимите закрепление в редакторе.")
            touched.add(day)
            if action == "replace":
                candidate = _find_candidate(op.get("name"), candidates)
                if any(same_place(x, candidate) for rows in days.values() for x in rows):
                    raise EditError("Это место уже есть в маршруте.")
                replacement = _new_place(candidate)
                if server_schedule:
                    replacement["edit_index"] = op_index
                # Keep the time chosen by the traveler, not the old venue metadata.
                for key in ("locked_time", "preferred_time", "slot_start", "check_in_side"):
                    if key in data:
                        replacement["data"][key] = data[key]
                days[day][i] = replacement
                summary.append(f"Заменил «{row['title']}» на «{replacement['title']}» в день {day}.")
            elif action == "remove":
                days[day].pop(i)
                summary.append(f"Убрал «{row['title']}» из дня {day}.")
            elif action in ("time", "unlock_time"):
                if row["data"].get("confirmed_interval"):
                    raise EditError("Время подтверждённой экскурсии меняется в бронировании.")
                value = op.get("time") if action == "time" else None
                try:
                    valid = isinstance(value, str) and len(value) == 5 and time.fromisoformat(value).tzinfo is None
                except ValueError:
                    valid = False
                if action == "time" and not valid:
                    raise EditError("Укажите точное местное время в формате ЧЧ:ММ.")
                row["data"]["locked_time"] = value
                if valid:
                    row["start_time"] = value
                    data.update(pending_placement=False, slot_start=None, check_in_side=None)
                summary.append(f"Обновил закрепление времени для «{row['title']}».")
            elif action in ("lock_day", "unlock_day"):
                row["data"]["locked_day"] = row["data"]["locked"] = action == "lock_day"
                summary.append(f"Обновил закрепление дня для «{row['title']}».")
            elif action == "duration":
                minutes = _integer(op.get("minutes"), 15, 540)
                row["data"]["duration_min"] = minutes
                summary.append(f"Изменил время посещения «{row['title']}» на {minutes} мин.")
            else:
                target = _integer(op.get("day"), 1, len(days))
                before = op.get("before_id")
                if before == row["id"]:
                    raise EditError("Уточни порядок посещения мест.")
                if before is not None:
                    bday, _, _ = locate(before)
                    if bday != target:
                        raise EditError("Указанное место находится в другом дне.")
                days[day].pop(i)
                data.update(pending_placement=False, slot_start=None, check_in_side=None)
                index = (
                    next((j for j, x in enumerate(days[target]) if x["id"] == before), len(days[target]))
                    if before is not None
                    else len(days[target])
                )
                days[target].insert(index, row)
                touched.add(target)
                summary.append(f"Перенёс «{row['title']}» в день {target}.")
        elif action == "add":
            candidate = _find_candidate(op.get("name"), candidates)
            if any(same_place(x, candidate) for rows in days.values() for x in rows):
                raise EditError("Это место уже есть в маршруте.")
            row = _new_place(candidate)
            if server_schedule:
                row["edit_index"] = op_index
            target = best_day(row) if op.get("day") is None else _integer(op["day"], 1, len(days))
            before = op.get("before_id")
            after = op.get("after_id")
            if after is not None:
                aday, pos, _ = locate(after)
                if aday != target:
                    raise EditError("Указанный ориентир находится в другом дне.")
                if before is not None and (pos + 1 >= len(days[target]) or days[target][pos + 1]["id"] != before):
                    raise EditError("Порядок мест изменился. Повторите проверку посещения.")
                days[target].insert(pos + 1, row)
            elif before is not None:
                bday, pos, _ = locate(before)
                if bday != target:
                    raise EditError("Указанное место находится в другом дне.")
                days[target].insert(pos, row)
            else:
                days[target].append(row)
            touched.add(target)
            summary.append(f"Добавил «{row['title']}» в день {target}.")
        elif action == "resize":
            count = _integer(op.get("days"), 1, 60)
            old = len(days)
            if count < old:
                removed = [x for d, rows in days.items() if d > count for x in rows]
                if server_schedule and any(x["kind"] in ("place", "activity") for x in removed):
                    raise EditError("Сначала перенесите места из удаляемых дней.")
                if any(x["data"].get("locked") or x["data"].get("manual") for x in removed):
                    raise EditError("Сначала перенесите вручную добавленные и закреплённые места из удаляемых дней.")
                if any(
                    x["kind"] not in ("place", "activity", "note") or x["data"].get("category") == "move"
                    for x in removed
                ):
                    raise EditError("В удаляемых днях есть транспорт или проживание. Сначала уточни эти бронирования.")
                for d in range(count + 1, old + 1):
                    del days[d]
                summary.append(
                    f"Сократил маршрут до {count} дн.; убрал дни {count + 1}–{old} ({len(removed)} пунктов)."
                )
            elif count > old:
                for d in range(old + 1, count + 1):
                    days[d] = []
                    available = (
                        []
                        if server_schedule
                        else [
                            r for r in candidates if not any(same_place(x, r) for rows in days.values() for x in rows)
                        ]
                    )
                    # Start at a ranked unused highlight; subsequent stops stay nearby.
                    while available and len(days[d]) < 4:
                        if days[d]:
                            available.sort(key=lambda r: distance(days[d][-1], r))
                        picked = None
                        for r in available:
                            trial = deepcopy(days[d]) + [_new_place(r)]
                            try:
                                _reschedule(trial)
                            except EditError:
                                continue
                            days[d] = trial
                            picked = r
                            break
                        if picked is None:
                            break
                        available.remove(picked)
                    touched.add(d)
                summary.append(f"Увеличил маршрут до {count} дн. Дни без доступных мест оставил свободными.")
            else:
                raise EditError("Маршрут уже рассчитан на это количество дней.")
        else:
            raise EditError("Такое изменение пока не поддерживается быстрым редактором.")
    for day in touched:
        if day in days:
            if server_schedule:
                _drop_placeholder(days[day])
            else:
                _reschedule(days[day])
    return days, touched, summary
