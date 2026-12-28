import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from app.osm_routes import _hybrid_places
from app.route_template_data import assemble_data
from app.wiki_routes import merge_places, normalize_wiki

CENTER={"lat":48.2,"lon":16.3}
BOX=(48.1,16.2,48.3,16.4)
PAGE={"pageid":123,"title":"Музей искусства","ns":0,"coordinates":[{"lat":48.2,"lon":16.3,"globe":"earth"}],
      "extract":"Музей искусства в центре города.","thumbnail":{"source":"https://upload.wikimedia.org/wikipedia/commons/a/a1/example.jpg"},"pageimage":"example.jpg"}

class WikiTests(unittest.IsolatedAsyncioTestCase):
    def test_filter_metadata(self):
        rows=normalize_wiki([PAGE,dict(PAGE,pageid=124,title="Вокзал"),
                             dict(PAGE,pageid=125,title="Музей",coordinates=[{"lat":49,"lon":16.3}]),
                             dict(PAGE,pageid=126,pageprops={"disambiguation":""})],"ru",CENTER,BOX)
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]["id"],"wiki_ru_123")
        self.assertIn("File:example.jpg",rows[0]["photo_source"])
        plan=assemble_data(rows,1,city="Вена")
        self.assertEqual(plan["days"][0]["items"][0]["photo"],rows[0]["photo"])
        self.assertEqual(plan["days"][0]["items"][0]["wiki_url"],rows[0]["wiki_url"])

    def test_thumbnail_host_and_original_fallback(self):
        thumb="https://thumb.wikimedia.org/wikipedia/commons/thumb/a/a1/example.jpg/500px-example.jpg"
        original=PAGE["thumbnail"]["source"]
        for url,expected in [(thumb+"?utm_source=ru.wikipedia.org&utm_campaign=api&utm_content=thumbnail",thumb),("https://evil.test/a.jpg",original)]:
            page=dict(PAGE,thumbnail={"source":url},original={"source":original+"?utm_content=original"})
            row=normalize_wiki([page],"ru",CENTER,BOX)[0]
            self.assertEqual(row["photo"],expected)

    def test_merge(self):
        wiki=normalize_wiki([PAGE],"ru",CENTER,BOX)[0]
        osm=dict(id="osm_node_1",title=wiki["title"],lat=48.2,lon=16.3,category="Музей",visit_minutes=120,url="https://www.openstreetmap.org/node/1")
        for groups in (([wiki],[osm]),([osm],[wiki])):
            rows=merge_places(*groups)
            self.assertEqual(len(rows),1)
            self.assertEqual(rows[0]["id"],"osm_node_1")
            self.assertEqual(rows[0]["photo"],wiki["photo"])

    async def test_wiki_fast_cancels_slow_osm(self):
        rows=[dict(id=f"wiki_ru_{i}",title=f"Музей {i}",lat=48.2,lon=16.3+i/10000,
                   wiki_url=f"https://ru.wikipedia.org/?curid={i}") for i in range(8)]
        stopped=asyncio.Event()
        async def slow(*args):
            try:
                await asyncio.sleep(60)
            finally:
                stopped.set()
        with patch("app.osm_routes._overpass",side_effect=slow), \
             patch("app.osm_routes.wiki_places",new=AsyncMock(return_value=rows)):
            result=await asyncio.wait_for(_hybrid_places(None,None,BOX,CENTER,2),timeout=1)
            self.assertEqual(len(result),8)
            self.assertTrue(stopped.is_set())

    async def test_partial_wiki_survives_osm_error(self):
        rows=normalize_wiki([PAGE],"ru",CENTER,BOX)
        with patch("app.osm_routes._overpass",new=AsyncMock(side_effect=RuntimeError("offline"))), \
             patch("app.osm_routes.wiki_places",new=AsyncMock(return_value=rows)):
            self.assertEqual(await _hybrid_places(None,None,BOX,CENTER,3),rows)

    def test_popular_places_rank_before_nearest(self):
        famous=dict(PAGE,pageid=1,title="Бранденбургские ворота",index=1,
                    coordinates=[{"lat":48.203,"lon":16.3}])
        minor=dict(PAGE,pageid=2,title="Мемориал",index=49)
        rows=normalize_wiki([minor,famous],"ru",CENTER,BOX,popular=True)
        self.assertEqual(rows[0]["title"],famous["title"])
        self.assertGreater(rows[0]["quality_score"],rows[1]["quality_score"])
        plan=assemble_data(list(reversed(rows)),1,city="Берлин")
        self.assertEqual(plan["days"][0]["items"][0]["title"],famous["title"])

    def test_cross_language_dedup(self):
        ru=normalize_wiki([dict(PAGE,pageprops={"wikibase_item":"Q123"})],"ru",CENTER,BOX)[0]
        en=normalize_wiki([dict(PAGE,title="Art Museum",pageprops={"wikibase_item":"Q123"})],"en",CENTER,BOX)[0]
        self.assertEqual(len(merge_places([ru],[en])),1)
