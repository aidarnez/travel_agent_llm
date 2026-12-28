import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from app.chat_consultation import answer_question, fast_intent, place_limit, verified_cards


class ChatConsultationTests(unittest.IsolatedAsyncioTestCase):
    def test_questions_do_not_rebuild_route(self):
        for question in ("Что посмотреть в Казани?", "Расскажи о Кремле", "Найди ресторан",
                         "Как доехать до аэропорта?"):
            self.assertIs(fast_intent(question, "planned"), False)
        for command in ("Добавь музей", "Перестрой маршрут", "Подбери билеты"):
            self.assertIs(fast_intent(command, "planned"), True)
        self.assertIsNone(fast_intent("Казань, 3 дня", "discovery"))

    async def test_only_independently_located_places_with_coordinates(self):
        url = "https://example.org/museum"
        rows = {"places": [
            {"title":"Музей", "city":"Казань", "url":url},
            {"title":"Выдуманное место", "city":"Казань", "url":url},
            {"title":"Другое место", "city":"Казань", "url":"https://unknown.example"},
        ]}
        sources = {url:{"title":"Музей", "snippet":"Музей находится в Казани"}}
        with patch("app.chat_consultation.find_place",
                   new=AsyncMock(side_effect=[{"name":"Музей","lat":55.8,"lon":49.1,"photo":None},None,None])):
            cards = await verified_cards(rows, sources, "Казань")
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]["title"], "Музей")
        self.assertTrue(cards[0]["id"].startswith("chat:"))
        self.assertEqual(cards[0]["url"], url)

    async def test_unverified_coordinates_are_not_cards(self):
        url = "https://example.org/museum"
        with patch("app.chat_consultation.find_place", new=AsyncMock(return_value=None)):
            self.assertEqual(await verified_cards({"places":[{"title":"Музей","url":url}]},
                                                    {url:{"title":"Музей","snippet":""}}, "Казань"), [])

    async def test_url_only_annotations_do_not_discard_real_places(self):
        rows={"places":[{"title":"Кремль","city":"Казань","url":"https://unknown.example",
                         "description":"Непроверенный текст"}]}
        place={"name":"Казанский Кремль","lat":55.8,"lon":49.1,"summary":"Исторический комплекс","map_url":"https://yandex.ru/maps/?pt=49.1,55.8"}
        with patch("app.chat_consultation.find_place",new=AsyncMock(return_value=place)):
            cards=await verified_cards(rows,{},"Казань")
        self.assertEqual(len(cards),1)
        self.assertEqual(cards[0]["url"],place["map_url"])
        self.assertEqual(cards[0]["description"],place["summary"])

    def test_food_discovery_bypasses_planning_at_every_stage(self):
        for stage in ("discovery","ideas","transport","lodging","planned"):
            for request in ("Подбери мне ресторан", "Хочу найти несколько ресторанов", "Посоветуй кафе рядом с отелем",
                            "Где поесть?", "Мне нужен ресторан в центре", "Найди ресторан"):
                self.assertIs(fast_intent(request,stage),False,(request,stage))
            for request in ("Добавь ресторан в маршрут","Найди и добавь ресторан","Подбери мне билеты","Найди отель",
                            "Составь маршрут с ресторанами"):
                self.assertIs(fast_intent(request,stage),True,(request,stage))
        self.assertEqual(place_limit("Найди ресторан"),1)
        self.assertEqual(place_limit("Найди 3 ресторана"),3)
        self.assertEqual(place_limit("Найди пару ресторанов"),2)

    async def test_simple_restaurant_goes_directly_to_web_search(self):
        trip=SimpleNamespace(destination="Казань",meta={"stage":"transport"},items=[])
        found=[{"name":"DUO","lat":55.8,"lon":49.1},
               {"name":"MIO","lat":55.9,"lon":49.2}]
        raw={"reply":"Вот подходящие места", "places":[{"title":"DUO","city":"Казань"},{"title":"MIO","city":"Казань"}]}
        client=MagicMock()
        response=MagicMock()
        response.json.return_value={"choices":[{"message":{"content":json.dumps(raw)}}]}
        client.post=AsyncMock(return_value=response)
        manager=MagicMock()
        manager.__aenter__=AsyncMock(return_value=client)
        manager.__aexit__=AsyncMock(return_value=None)
        settings=SimpleNamespace(polza_api_key="test",places_web_search_enabled=True,llm_base_url="https://example.test",
                                 places_web_search_model="qwen/test",chat_web_search_model="openai/gpt-6.1-sol")
        with patch("app.chat_consultation.get_settings",return_value=settings), \
             patch("app.chat_consultation.httpx.AsyncClient",return_value=manager), \
             patch("app.chat_consultation.find_place",new=AsyncMock(side_effect=found)) as verify, \
             patch("app.chat_consultation.complete_json",new=AsyncMock()) as llm:
            answer,cards=await answer_question(trip,[],"Найди 2 ресторана")
        client.post.assert_awaited_once()
        body=client.post.await_args.kwargs["json"]
        self.assertEqual(body["model"],"openai/gpt-6.1-sol")
        # gpt-6.1-sol отклоняет effort=none (400), поэтому по умолчанию minimal
        self.assertEqual(body["reasoning"], {"effort": "minimal"})
        self.assertEqual(body["plugins"][0]["id"],"web")
        self.assertIn("Казань",body["plugins"][0]["search_prompt"])
        self.assertEqual(verify.await_count,2)
        llm.assert_not_awaited()
        self.assertEqual([c["title"] for c in cards],["DUO","MIO"])
        self.assertTrue(all(c["category"]=="food" for c in cards))
        self.assertNotIn("билет",answer.output.reply)

    async def test_food_named_lookup_uses_exact_short_name_and_type(self):
        from app.places import _food_place
        rows=[{"name":"DUO","type":"hotel","lat":"55","lon":"49"},
              {"name":"DUO","type":"restaurant","lat":"55.8","lon":"49.1","display_name":"DUO, Казань"}]
        with patch("app.places._osm",new=AsyncMock(return_value=rows)):
            result=await _food_place("Ресторан DUO","Казань")
        self.assertEqual(result["lat"],55.8)

    async def test_web_unavailable_does_not_invent_restaurant_recommendations(self):
        trip=SimpleNamespace(destination="Казань",meta={"stage":"lodging"},items=[])
        with patch("app.chat_consultation.get_settings",
                   return_value=SimpleNamespace(polza_api_key=None,places_web_search_enabled=False)), \
             patch("app.chat_consultation.complete_json",new=AsyncMock()) as llm, \
             patch("app.chat_consultation.find_place",new=AsyncMock()) as verify:
            answer,cards=await answer_question(trip,[],"Подбери два ресторана с видом")
        self.assertEqual(cards,[])
        llm.assert_not_awaited()
        verify.assert_not_awaited()
        self.assertIn("Веб-поиск сейчас недоступен",answer.output.reply)

    async def test_empty_chat_web_search_reasoning_omits_parameter(self):
        """Пустая настройка — reasoning не передаём вовсе (для моделей без поддержки effort)."""
        trip=SimpleNamespace(destination="Казань",meta={"stage":"transport"},items=[])
        raw={"reply":"Вот места", "places":[]}
        client=MagicMock()
        response=MagicMock()
        response.json.return_value={"choices":[{"message":{"content":json.dumps(raw)}}]}
        client.post=AsyncMock(return_value=response)
        manager=MagicMock()
        manager.__aenter__=AsyncMock(return_value=client)
        manager.__aexit__=AsyncMock(return_value=None)
        settings=SimpleNamespace(polza_api_key="test",places_web_search_enabled=True,
                                 llm_base_url="https://example.test",places_web_search_model="qwen/test",
                                 chat_web_search_model="openai/gpt-6.1-sol",chat_web_search_reasoning="")
        with patch("app.chat_consultation.get_settings",return_value=settings), \
             patch("app.chat_consultation.httpx.AsyncClient",return_value=manager), \
             patch("app.chat_consultation.find_place",new=AsyncMock(return_value=None)), \
             patch("app.chat_consultation.complete_json",new=AsyncMock()):
            await answer_question(trip,[],"Найди 2 ресторана")
        body=client.post.await_args.kwargs["json"]
        self.assertNotIn("reasoning",body)

    async def test_saved_cards_reload_trip_before_serialization(self):
        from app.routers import chat as chat_router
        original=SimpleNamespace(id=42,meta={"stage":"planned"})
        refreshed=SimpleNamespace(id=42,meta={"stage":"planned"})
        cards=[{"id":"chat:1","title":"DUO","lat":55.8,"lon":49.1}]
        session=MagicMock()
        session.flush=AsyncMock()
        session.commit=AsyncMock()
        order=[]
        async def reload(session_arg,trip_id):
            self.assertEqual(trip_id,42)
            self.assertEqual(original.meta["chat_place_cards"]["7"],cards)
            order.append("reload")
            return refreshed
        async def present(session_arg, trip):
            self.assertIs(trip,refreshed)
            order.append("serialize")
            return None
        async def commit():
            order.append("commit")
        session.commit.side_effect=commit
        with (
            patch.object(chat_router, "_lock_active_chat_trip", new=AsyncMock()),
            patch.object(chat_router, "ChatMessage", side_effect=[SimpleNamespace(), SimpleNamespace(id=7)]),
            patch.object(chat_router.versions, "reload_trip", new=AsyncMock(side_effect=reload)),
            patch.object(chat_router, "present_trip", new=AsyncMock(side_effect=present)),
        ):
            reply=await chat_router._save_consultation(session,original,1,"Найди ресторан","Нашёл",cards)
        self.assertEqual(order,["reload","serialize","commit"])
        self.assertEqual(reply.places,cards)

    async def test_reply_cannot_be_saved_after_trip_deletion(self):
        from fastapi import HTTPException

        from app.routers import chat as chat_router

        session = MagicMock()
        session.scalar = AsyncMock(return_value=None)
        with self.assertRaises(HTTPException) as error:
            await chat_router._save_consultation(
                session, SimpleNamespace(id=42), 1, "Найди ресторан", "Нашёл", [],
            )
        self.assertEqual(error.exception.status_code, 404)
        session.add.assert_not_called()
        session.commit.assert_not_called()
