"""Bounded Wikimedia image retrieval for browser fallback."""
import asyncio
import re
import time
from collections import OrderedDict
from urllib.parse import parse_qsl, urlsplit, urlunsplit

import httpx

from app.config import get_settings

_MAX_BYTES=8*1024*1024
_CACHE_BYTES=32*1024*1024
_cache=OrderedDict()
_cache_size=0
_lock=asyncio.Semaphore(3)
_TYPES={"image/jpeg","image/png","image/webp","image/gif","image/avif"}


def safe_wiki_image(url):
    try:
        u=urlsplit(url)
        if (u.scheme!="https" or u.netloc not in {"upload.wikimedia.org","thumb.wikimedia.org"} or u.fragment
                or not u.path.startswith("/wikipedia/") or len(url)>2048 or "\\" in u.path):
            return None
        if any(key not in {"utm_source","utm_campaign","utm_content"}
               for key,_ in parse_qsl(u.query,keep_blank_values=True)):
            return None
        if not re.search(r"\.(?:jpe?g|png|webp|gif|avif)$",u.path,re.I):
            return None
        # Wikimedia now rejects arbitrary hotlink thumbnail sizes. Use a supported step.
        path=re.sub(r"(?<=/)640px-", "500px-",u.path) if "/thumb/" in u.path else u.path
        return urlunsplit(("https",u.netloc,path,"",""))
    except (TypeError,ValueError):
        return None


async def fetch_wiki_image(url):
    global _cache_size
    url=safe_wiki_image(url)
    if not url:
        return None
    now=time.monotonic()
    hit=_cache.get(url)
    if hit and hit[0]>now:
        _cache.move_to_end(url)
        return hit[1],hit[2]
    async with asyncio.timeout(8):
        async with _lock:
            hit=_cache.get(url)
            if hit and hit[0]>time.monotonic():
                return hit[1],hit[2]
            async with httpx.AsyncClient(timeout=5,follow_redirects=False,
                                         headers={"User-Agent":get_settings().places_user_agent}) as client:
                async with client.stream("GET",url) as response:
                    response.raise_for_status()
                    kind=response.headers.get("content-type","").split(";")[0].lower()
                    if kind not in _TYPES:
                        return None
                    if int(response.headers.get("content-length","0"))>_MAX_BYTES:
                        return None
                    body=bytearray()
                    async for chunk in response.aiter_bytes():
                        body.extend(chunk)
                        if len(body)>_MAX_BYTES:
                            return None
            if not body:
                return None
            data=bytes(body)
            if url in _cache:
                _cache_size-=len(_cache.pop(url)[1])
            while _cache and _cache_size+len(data)>_CACHE_BYTES:
                _cache_size-=len(_cache.popitem(last=False)[1][1])
            _cache[url]=(time.monotonic()+86400,data,kind)
            _cache_size+=len(data)
            return data,kind
