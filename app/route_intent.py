"""Conservative deterministic parsing of simple travel requests."""
import re

from app.route_template_data import norm

DAY_PATTERN = r"(?P<days>[1-9][0-9]?)\s*(?:день|дня|дней|сутки|суток)"
INTENT = re.compile(r"поездк|маршрут|путешеств|хочу|поехать|съездить|посетить|выходн|дн(?:я|ей|и)|день", re.I)


def variants(city):
    name=norm(city)
    out={name}
    if name=="москва":
        out.update(("москву","москве","moscow"))
    if name.endswith("а"):
        out.update((name[:-1]+"у",name[:-1]+"е"))
    if name.endswith("я"):
        out.update((name[:-1]+"ю",name[:-1]+"е"))
    if name.endswith("ь"):
        out.add(name[:-1]+"и")
    if name.endswith(("г","к","н","р","в","д","л","м","т","с","ч")):
        out.add(name+"е")
    return out


def mentioned_cities(message,cities):
    q=norm(message)
    matches=[]
    for city in cities:
        if any(re.search(r"(?<!\w)"+re.escape(v)+r"(?!\w)",q) for v in variants(city)):
            matches.append(city)
    return matches


def origin_variants(city):
    name=norm(city)
    out=variants(city)
    if name.endswith("а"):
        stem=name[:-1]
        out.add(stem+("и" if stem.endswith(("г","к","х","ж","ч","ш","щ")) else "ы"))
    elif name.endswith("я"):
        out.add(name[:-1]+"и")
    elif name.endswith("ь"):
        out.update((name[:-1]+"и",name[:-1]+"я"))
    elif name.endswith(("г","к","н","р","в","д","л","м","т","с","ч")):
        out.add(name+"а")
    return out


def split_origin(message,cities):
    """Extract only an explicit 'из <city>' clause, preserving ambiguity otherwise."""
    q=norm(message)
    found=[]
    for city in cities:
        for v in origin_variants(city):
            m=re.search(r"(?<!\w)из\s+"+re.escape(v)+r"(?!\w)",q)
            if m:
                found.append((city,m.start(),m.end()))
    if not found:
        return q,None
    longest=max(end-start for _,start,end in found)
    matches={(city,start,end) for city,start,end in found if end-start==longest}
    if len(matches)!=1:
        return q,None
    city,start,end=matches.pop()
    # An additional origin is not a single-city trip.
    if any(a!=start for _,a,_ in found):
        return q,None
    return (q[:start]+" "+q[end:]).strip(),city


def simple_request(message,cities):
    q,origin=split_origin(message,cities)
    q=q.strip(" .!?")
    q=re.sub(r"^(?:привет|здравствуйте|добрый день|добрый вечер)[,! .]+", "",q)
    q=re.sub(r"[,; .]+(?:пожалуйста,?\s+)?(?:составь|построй|собери|предложи)(?:\s+мне)?\s+маршрут$", "",q)
    q=" ".join(q.split()).strip(" ,.!?")
    candidates=mentioned_cities(q,cities)
    if len(candidates)!=1:
        return None
    city=candidates[0]
    if origin==city:
        return None
    name="(?:"+ "|".join(re.escape(v) for v in sorted(variants(city),key=len,reverse=True))+")"
    prefix=r"(?:(?:хочу(?:\s+(?:поехать|съездить|отправиться))?|поездка|путешествие|маршрут|составь(?:\s+мне)?\s+маршрут|план\s+поездки)\s+)?(?:в\s+|по\s+)?"
    connector=r"\s*[,—–-]?\s*(?:(?:поездка|путешествие|маршрут)\s+)?(?:на\s+)?"
    duration=r"(?:"+DAY_PATTERN+r"|(?P<weekend>выходные))"
    match=re.fullmatch(prefix+name+connector+duration,q)
    if not match:
        match=re.fullmatch(prefix+r"(?:на\s+)?"+duration+r"\s+(?:в|по)\s+"+name,q)
    if not match:
        return None
    days=2 if match.group("weekend") else int(match.group("days"))
    if not 1<=days<=60:
        return None
    brief={"destination":city,"days":days}
    if origin:
        brief["origin"]=origin
    return brief


def unknown_simple_request(message):
    """Only uninflected 'City, N days'; other phrasing uses intent extraction."""
    q = message.strip(" .!?")
    m = re.fullmatch(r"(?P<city>[^\W\d_]+(?:[ -][^\W\d_]+){0,4})\s*,\s*(?:поездка\s+)?(?:на\s+)?(?:"
                     + DAY_PATTERN + r"|(?P<weekend>выходные))", q, re.I)
    if not m or INTENT.search(m.group("city")) or re.search(r"\b(?:и|или|из|в|по|без)\b",m.group("city"),re.I):
        return None
    days = 2 if m.group("weekend") else int(m.group("days"))
    return {"destination": m.group("city"), "days": days} if 1<=days<=60 else None
