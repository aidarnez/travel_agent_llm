import unittest

from app.wiki_media import safe_wiki_image


class WikiMediaTests(unittest.TestCase):
    def test_standard_thumbnail(self):
        url="https://upload.wikimedia.org/wikipedia/commons/thumb/a/ab/Test.jpg/640px-Test.jpg"
        self.assertEqual(safe_wiki_image(url),url.replace("640px-","500px-"))
        original="https://upload.wikimedia.org/wikipedia/commons/a/ab/Test.jpg"
        self.assertEqual(safe_wiki_image(original),original)
    def test_wikipedia_api_thumbnail(self):
        url="https://thumb.wikimedia.org/wikipedia/commons/thumb/6/6f/Tashkent_Spaso-Preobrazhensky_Cathedral_military.jpg/500px-Tashkent_Spaso-Preobrazhensky_Cathedral_military.jpg"
        tracking="?utm_source=ru.wikipedia.org&utm_campaign=api&utm_content=thumbnail"
        self.assertEqual(safe_wiki_image(url+tracking),url)
        self.assertIsNone(safe_wiki_image(url+"?utm_source=ru&redirect=evil"))
    def test_host_and_type_restrictions(self):
        for url in [
            "http://upload.wikimedia.org/wikipedia/commons/a.jpg",
            "https://upload.wikimedia.org.evil.test/wikipedia/a.jpg",
            "https://upload.wikimedia.org@evil.test/wikipedia/a.jpg",
            "https://upload.wikimedia.org:443/wikipedia/a.jpg",
            "https://upload.wikimedia.org/wikipedia/a.svg",
            "https://upload.wikimedia.org/wikipedia/a.jpg?x=1",
            "https://upload.wikimedia.org/other/a.jpg",
            "http://127.0.0.1/test.jpg",
        ]:
            self.assertIsNone(safe_wiki_image(url))
