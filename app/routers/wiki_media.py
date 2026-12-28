"""Authenticated image fallback; never proxy arbitrary hosts."""
import httpx
from fastapi import APIRouter, HTTPException, Query, Response

from app.deps import CurrentUser
from app.wiki_media import fetch_wiki_image, safe_wiki_image

router=APIRouter(prefix="/media",tags=["media"])


@router.get("/wiki-image")
async def wiki_image(user:CurrentUser,url:str=Query(max_length=2048)):
    if not safe_wiki_image(url):
        raise HTTPException(400,"Invalid Wikimedia image")
    try:
        result=await fetch_wiki_image(url)
    except (httpx.HTTPError,TimeoutError,ValueError):
        result=None
    if not result:
        raise HTTPException(502,"Wikimedia image unavailable")
    data,kind=result
    return Response(data,media_type=kind,
                    headers={"Cache-Control":"private, max-age=86400","X-Content-Type-Options":"nosniff"})


@router.get("/wiki-pages")
async def wiki_pages(user:CurrentUser,lang:str=Query(pattern=r"^[a-z-]{2,15}$"),
                     pageids:str|None=Query(default=None,max_length=1800),
                     titles:str|None=Query(default=None,max_length=1800)):
    import asyncio

    from app.config import get_settings
    if bool(pageids)==bool(titles):
        raise HTTPException(400,"Choose pageids or titles")
    value=pageids or titles
    if len(value.split("|"))>50 or (pageids and not all(p.isdecimal() for p in pageids.split("|"))):
        raise HTTPException(400,"Invalid page list")
    params={"action":"query","format":"json","formatversion":2,"prop":"pageimages",
            "piprop":"thumbnail|name|original","pilicense":"free","pithumbsize":500,"pilimit":50,
            "pageids" if pageids else "titles":value}
    try:
        async with asyncio.timeout(6):
            async with httpx.AsyncClient(timeout=5,headers={"User-Agent":get_settings().places_user_agent}) as client:
                response=await client.get(f"https://{lang}.wikipedia.org/w/api.php",params=params)
                response.raise_for_status()
                data=response.json()
            if data.get("error"):
                raise ValueError("Wikipedia API error")
            return data
    except (httpx.HTTPError,TimeoutError,ValueError):
        raise HTTPException(502,"Wikipedia metadata unavailable") from None
