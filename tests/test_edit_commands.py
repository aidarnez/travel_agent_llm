import pytest

from app.edit_commands import direct_edit


def item(i, title, **data):
    return dict(id=i, kind="place", title=title, data=dict(duration_min=60, **data))


DAYS = {1: [item(1, "Сад", hybrid_role="walk"), item(2, "Музей"),
            item(3, "Встреча", hybrid_role="event"), item(4, "Кафе", meal="dinner")],
        2: [item(5, "Сад", hybrid_role="walk"), item(6, "Парк", hybrid_role="walk")]}


@pytest.mark.parametrize("message,expected", [
    ("Удали последнее место", dict(action="remove", item_id=2)),
    ("Убери первое место", dict(action="remove", item_id=1)),
    ("Добавь 20 минут к прогулке", dict(action="duration", item_id=1, minutes=80)),
    ("Увеличь время посещения «Сад» на 20 минут, пожалуйста.", dict(action="duration", item_id=1, minutes=80)),
    ("Сократи время посещения «Музей» на четверть часа.", dict(action="duration", item_id=2, minutes=45)),
    ("Поставь начало посещения «Сад» на 9:05.", dict(action="time", item_id=1, time="09:05")),
    ("Перенеси «Сад» на второй день поездки.", dict(action="move", item_id=1, day=2)),
    ("Перенеси Музей на 2-й день", dict(action="move", item_id=2, day=2)),
])
def test_single_operation(message, expected):
    assert direct_edit(message, DAYS, 1)["operations"] == [expected]


def test_ambiguous_target_and_compound_commands():
    assert direct_edit("Удали последнее место", DAYS, None)["operations"] == []
    assert direct_edit("Добавь 15 минут к прогулке", DAYS, 2)["operations"] == []
    assert direct_edit("Удали Сад", DAYS, None)["operations"] == []
    assert direct_edit("Удали Сад и Музей", DAYS, 1) is None
    assert direct_edit("А если продлить Сад на 15 минут?", DAYS, 1) is None
    assert direct_edit("Сократи посещение «Сад» на 15 минут и добавь эти 15 минут к «Музей».", DAYS, 1) is None
