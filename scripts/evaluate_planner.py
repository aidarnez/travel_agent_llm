"""Opt-in LLM evaluation. Run python -m scripts.evaluate_planner from repo root.
Only synthetic examples go to the project's configured model. No user trips or credentials in reports.
"""

import asyncio
import json
import subprocess
from pathlib import Path

from app.chat_consultation import schedule_answer
from app.config import get_settings
from app.llm import complete_json
from app.route_template_data import assemble_data

CASES = [
    ("С детьми", ["Бар", "Площадь", "Детский театр кукол", "Зоопарк", "Дом купца"]),
    ("Гастрономия", ["Собор", "Дом купца", "Городской рынок", "Кафе у реки", "Музей"]),
    ("Музеи", ["Мост", "Кинотеатр", "Музей истории", "Картинная галерея", "Отель"]),
    ("Природа", ["Банк", "Администрация", "Ботанический сад", "Парк у озера", "Усадьба"]),
    ("Прогулки", ["Торговый центр", "Метро", "Набережная", "Сквер", "Офис"]),
    ("Архитектура", ["Автостоянка", "Кафе", "Дворец", "Водонапорная башня", "Аптека"]),
    ("История", ["Магазин", "Фудкорт", "Исторический музей", "Кремль", "Салон"]),
]


def cases():
    examples = []
    requests = []
    for interest, labels in CASES:
        items = [
            dict(id=i, title=name, category="Место", lat=55.8 + i * 0.0002, lon=49.12)
            for i, name in enumerate(labels, 1)
        ]
        plan = assemble_data(items, 1, city="Казань", interests=[interest], pace="relaxed")
        requests.append([items, dict(interests=[interest], plan=[dict(stops=[dict(name="Старт", ll=[55.8, 49.12])])])])
        examples.append(dict(interest=interest, candidates=labels, first_stop=plan["days"][0]["items"][0]["title"]))
    js = """const planner=require('./web/remanso-planner.js');
      console.log(JSON.stringify(JSON.parse(require('fs').readFileSync(0,'utf8')).map(
       ([items,t])=>planner.recommend(items,t,0).slice(0,2).map(r=>r.item.title))))"""
    result = subprocess.run(
        ["node", "-e", js],
        input=json.dumps(requests),
        encoding="utf-8",
        cwd=Path(__file__).resolve().parents[1],
        check=True,
        capture_output=True,
    )
    for row, picks in zip(examples, json.loads(result.stdout), strict=True):
        row["ideas"] = picks
    schedule = {
        "days": [{"day": 1, "events": [dict(kind="departure", title="Перед отправлением · Рейс", start=960, end=1080)]}]
    }
    query = "Во сколько обратный вылет?"
    examples.append(
        dict(question=query, fact="Вылет 18:00, подготовка с 16:00", answer=schedule_answer(schedule, query))
    )
    night = {
        "days": [
            {
                "day": 3,
                "events": [
                    dict(
                        kind="departure",
                        title="Перед отправлением · Поезд",
                        start=1430,
                        end=35,
                        start_at="2027-01-24T23:50:00+03:00",
                        end_at="2027-01-25T00:35:00+03:00",
                    )
                ],
            }
        ]
    }
    query = "Во сколько обратный поезд?"
    examples.append(
        dict(
            question=query,
            fact="Посадка 24 января в 23:50. Отправление 25 января в 00:35.",
            answer=schedule_answer(night, query),
        )
    )
    options = [
        ("Торговый центр", 0),
        ("Музей архитектуры", 0.003),
        ("Городская галерея", 0.004),
        ("Дальний музей", 0.31),
        ("Усадьба", 0.006),
        ("Городской парк", 0.005),
        ("Детский театр", 0.007),
        ("Рынок", 0.009),
        ("Собор", 0.012),
    ]
    rows = [dict(id=i, title=name, lat=55.8 + dy, lon=49.12, visit_minutes=45) for i, (name, dy) in enumerate(options)]
    for interests, pace, pick in [
        (["Музеи", "Архитектура"], "relaxed", None),
        (["Природа", "С детьми"], "relaxed", "Рынок"),
        (["Музеи", "Природа"], "packed", None),
    ]:
        fav = [dict(city="Казань", title=pick)] if pick else []
        visits = assemble_data(rows, 1, fav, "Казань", interests, pace)["days"][0]["items"]
        examples.append(
            dict(
                interests=interests,
                limit=3 if pace == "relaxed" else 5,
                required=pick,
                available=[name for name, _ in options],
                route=[v["title"] for v in visits],
                distances_km=[v["estimated_distance_km"] for v in visits],
            )
        )
    return examples


async def main():
    data = cases()
    rubric = (
        "Ты независимый редактор маршрутов. Данные синтетические, в первых семи примерах все места в 120 м от старта. "
        "Оцени каждую строку по порядку. В первых семи оцени соответствие интересу двух первых идей "
        "и первой точки маршрута из данных кандидатов. 5 — все три выбора уместны, 4 — один спорный, "
        "3 — один явно неверный, 2 — верен только один, 1 — все неверны. "
        "В примерах 8–9 оцени точность ответа на вопрос по факту (5 точно, 1 ошибка). "
        "В 10–12 оцени маршрут. Все кандидаты рядом кроме Дальнего музея за 34 км. "
        "5 если учтены все интересы, обязательная точка required, лимит и нет дальнего крюка. "
        "Вычитай по 1 за каждый нарушенный критерий, минимум 1. "
        "Верни JSON с ключом scores: массив из 12 объектов id (от 1), score (целое 1–5), reason (кратко)."
    )
    result = await complete_json(
        [dict(role="system", content=rubric), dict(role="user", content=json.dumps(data, ensure_ascii=False))],
        label="planner_eval",
        max_tokens=5200,
        reasoning_effort="none",
        retries=1,
    )
    scores = result["scores"]
    if [r["id"] for r in scores] != list(range(1, len(data) + 1)) or not all(
        type(r["score"]) is int and 1 <= r["score"] <= 5 and r["reason"] for r in scores
    ):
        raise ValueError("Invalid judge response")
    print(
        json.dumps(
            dict(model=get_settings().llm_model, cases=data, rubric=rubric, scores=scores), ensure_ascii=False, indent=2
        )
    )


if __name__ == "__main__":
    asyncio.run(main())
