"""Source-backed regular admission windows. Never assume a holiday override."""

import re
from dataclasses import dataclass
from datetime import date
from html import unescape
from urllib.parse import urlparse


@dataclass(frozen=True)
class Hours:
    code: str
    url: str
    opens: int = 600
    closes: int = 1050
    closed: tuple = ()
    last: int | None = None
    first_mon: bool = False
    public: bool = True
    note: str = ""

    def window(self, dt):
        if dt.weekday() in self.closed or (self.first_mon and dt.weekday() == 0 and dt.day <= 7):
            return None
        if self.code == "Msch" and dt.weekday() in (1, 3):
            return 780, 1260, 1260
        if self.code == "Mrom" and dt.weekday() == 2:
            return 660, 1080, 1020
        if self.code.startswith("W") and (dt.month, dt.day) == (12, 25):
            return None
        if self.code == "Wnga" and (dt.month, dt.day) == (1, 1):
            return None
        return (
            self.opens,
            self.closes,
            self.last if self.last is not None else self.closes,
        )


def norm(s):
    return re.sub(r"[\W_]+", "", s.casefold().replace("ё", "е"))


LOOKUP = {}
RULES = {}
TITLES = {}


def register(code, names, *args, **kw):
    rule = Hours(code, *args, **kw)
    RULES[code] = rule
    TITLES[code] = names.split("|")[0]
    for name in names.split("|"):
        LOOKUP[code[0], norm(name)] = rule


# Conservative intervals contained within the regular hours. Later evening hours omitted.
register(
    "Mtre",
    "Третьяковская галерея|Государственная Третьяковская галерея",
    "https://www.tretyakovgallery.ru/for-visitors/museums/istoricheskoe-zdanie/",
    600,
    1260,
    (0,),
    1200,
)
register(
    "Mpush",
    "Музей имени Пушкина|Государственный музей изобразительных искусств имени А. С. Пушкина",
    "https://www.pushkinmuseum.art/museum/buildings/main/",
    660,
    1200,
    (0,),
    1140,
)
register(
    "Msch",
    "Музей архитектуры имени А. В. Щусева|Государственный музей архитектуры им. А. В. Щусева",
    "https://www.muar.ru/",
    660,
    1200,
    (0,),
)
register(
    "Mhist",
    "Государственный исторический музей|Исторический музей",
    "https://shm.ru/museum/gim/",
    600,
    1080,
    (1,),
    1020,
)
register(
    "M1812",
    "Музей Отечественной войны 1812 года",
    "https://shm.ru/museum/mov/",
    600,
    1080,
    (1,),
    1020,
)
register(
    "Mrom",
    "Палаты бояр Романовых",
    "https://shm.ru/museum/pbr/",
    600,
    1080,
    (1,),
    1020,
    True,
    note="Вход по сеансам. Проверьте наличие билетов на выбранное время.",
)
register(
    "Dsh",
    "Музей Аль-Шиндага|Al Shindagha Museum",
    "https://alshindagha.dubaiculture.gov.ae/Documents/ASM-Brochure-English.pdf",
    600,
    1200,
    (),
    1140,
)
register(
    "Det",
    "Музей Этихад|Etihad Museum|متحف الاتحاد",
    "https://etihadmuseum.dubaiculture.gov.ae/Documents/EMworkshops.pdf",
    600,
    1200,
    (),
    1140,
)
register(
    "Dill",
    "متحف الغموض|Museum of Illusions|Museum of Illusions Dubai",
    "https://museumofillusions.ae/contact-us/",
    600,
    1320,
)
register(
    "Ssq",
    "上海博物馆|Шанхайский музей",
    "https://www.shanghaimuseum.net/mu/frontend/pg/en/service/visit-west",
    540,
    1020,
    (0,),
    900,
)
register(
    "Shist",
    "上海市历史博物馆|上海历史博物馆|Музей истории Шанхая",
    "https://english.shanghai.gov.cn/en-MuseumsGalleries/20231229/9b40ec60928148cc89066195dedd4395.html",
    540,
    1020,
    (0,),
    960,
)
register(
    "Snat",
    "上海自然博物馆",
    "https://www.snhm.org.cn/cgfw/wssp.htm",
    540,
    1020,
    (1,),
    960,
    note="Проверьте наличие билета с утренним временем входа.",
)
register(
    "Ssun",
    "上海孙中山故居纪念馆|Musée de l'ancienne résidence de Sun Yat-Sen|Shanghai Museum of Sun Yat-sen's "
    "Former Residence",
    "https://english.shanghai.gov.cn/en-MuseumsGalleries/20240717/c12d1b709741429ebcada33563c3623f.html",
    540,
    1020,
    (0,),
)
# MoCA is omitted until the current venue can be verified. The tourism board
# lists Monday closure and some directories also report relocation.
# https://www.meet-in-shanghai.net/cn/art-museum/museum-of-contemporary-art-shanghai-430515/
register(
    "Wnga",
    "Национальная галерея искусства|National Gallery of Art",
    "https://www.nga.gov/visit",
    600,
    1020,
)
register("Wnb", "National Building Museum", "https://nbm.org/visit/", 600, 1020, (1, 2))
register(
    "Wnat",
    "National Museum of Natural History|Национальный музей естественной истории (Вашингтон)",
    "https://naturalhistory.si.edu/visit",
)
register("Was", "National Museum of Asian Art", "https://asia.si.edu/visit/")
for code, title in [
    ("Wam", "National Museum of American History"),
    ("Wind", "National Museum of the American Indian"),
    ("Wafr", "National Museum of African Art"),
]:
    register(code, title, "https://www.si.edu/visit/museums")


def museum(city, title):
    return LOOKUP.get((city, norm(title)))


def fits(rule, day, start, end, blocks):
    dt = date.fromisoformat(day)
    w = rule.window(dt)
    if not w or (rule.code, day) in blocks:
        return False
    return w[0] <= start <= w[2] and start < end <= w[1]


def verified_closure(html, day):
    """Fail closed on evidence: a model citation alone is never a calendar override."""
    d = date.fromisoformat(day)
    text = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", " ", html, flags=re.S | re.I)
    text = " ".join(unescape(re.sub("<[^>]+>", " ", text)).lower().split())
    ru = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()[d.month - 1]
    en = "january february march april may june july august september october november december".split()[d.month - 1]
    numeric = re.escape(d.strftime("%d.%m.%Y"))
    stamp = (
        rf"(?<!\d)(?:{day}|{numeric}|0?{d.day} {ru} {d.year}|{en} 0?{d.day},? {d.year}|"
        rf"{d.year}年{d.month}月{d.day}日)(?!\d)"
    )
    for sentence in re.split(r"[!?。;]|\.\s", text):
        if len(sentence) > 220 or not re.search(stamp, sentence):
            continue
        if re.search(
            r"не закр|открыт|\bnot\b|\bopen\b|except|кроме|除外|不闭馆|正常开放",
            sentence,
        ):
            continue
        if re.search(
            r"музей (?:будет )?закрыт|закрыт для посещения|museum (?:will be |is )?closed|closed (?:on|for)|闭馆",
            sentence,
        ):
            return True
    return False


def web_blocks(answer, allowed, dates, fetch, rejected):
    blocks = {}
    for line in answer["content"].splitlines():
        m = re.fullmatch(r"\s*(\w+)\|(\d{4}-\d{2}-\d{2})\|CLOSED\|\[(\d+)\]\s*", line)
        if not m:
            continue
        code, day, n = m.groups()
        if code not in allowed or day not in dates or not 1 <= int(n) <= len(answer["citations"]):
            continue
        url = answer["citations"][int(n) - 1]
        expected = urlparse(RULES[code].url).hostname.removeprefix("www.")
        host = (urlparse(url).hostname or "").removeprefix("www.")
        if not RULES[code].public or host != expected:
            rejected.append([code, day, "source"])
            continue
        # Fetch only the configured museum page, never a URL supplied by a model.
        if verified_closure(fetch(RULES[code].url), day):
            blocks[code, day] = url
        else:
            rejected.append([code, day, "no dated notice"])
    return blocks
