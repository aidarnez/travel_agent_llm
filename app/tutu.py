"""Клиент MCP-сервера Туту (https://mcp.tutu.ru/mcp) — поиск отелей.

Минимальная реализация MCP поверх streamable HTTP (JSON-RPC 2.0): initialize → tools/call.
Без SDK — только httpx (он уже есть как зависимость openai).
"""

import asyncio
import hashlib
import itertools
import json
import logging
import re
from datetime import date

import httpx

from app.config import get_settings

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = "2025-06-18"


class TutuError(RuntimeError):
    pass


class TutuMCP:
    def __init__(self) -> None:
        self._session_id: str | None = None
        self._ids = itertools.count(1)
        self._lock = asyncio.Lock()
        self._init_failures = 0
        self._request_slots = asyncio.Semaphore(6)
        self._client: httpx.AsyncClient | None = None

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            s = get_settings()
            self._client = httpx.AsyncClient(timeout=s.tutu_timeout_seconds)
        return self._client

    def _headers(self) -> dict:
        h = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": PROTOCOL_VERSION,
            **get_settings().tutu_mcp_headers,
        }
        if self._session_id:
            h["Mcp-Session-Id"] = self._session_id
        return h

    @staticmethod
    def _parse(response: httpx.Response, request_id: int | None) -> dict | None:
        ctype = response.headers.get("content-type", "")
        if "text/event-stream" in ctype:
            # SSE: ищем сообщение-ответ с нашим id
            for line in response.text.splitlines():
                if not line.startswith("data:"):
                    continue
                try:
                    msg = json.loads(line[5:].strip())
                except json.JSONDecodeError:
                    continue
                if request_id is None or msg.get("id") == request_id:
                    return msg
            return None
        if not response.content:
            return None
        return response.json()

    async def _rpc(self, method: str, params: dict | None = None, notify: bool = False) -> dict | None:
        payload: dict = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        request_id = None
        if not notify:
            request_id = next(self._ids)
            payload["id"] = request_id
        response = await self._http().post(get_settings().tutu_mcp_url, json=payload, headers=self._headers())
        if response.status_code in (401, 403):
            raise TutuError(f"Туту отклонил авторизацию ({response.status_code}): проверьте TUTU_MCP_HEADERS")
        if response.status_code == 404 and method == "tools/call":
            raise _SessionExpired()
        response.raise_for_status()
        if method == "initialize" and (sid := response.headers.get("mcp-session-id")):
            self._session_id = sid
        if notify:
            return None
        msg = self._parse(response, request_id)
        if msg is None:
            raise TutuError(f"пустой ответ на {method}")
        if "error" in msg:
            raise TutuError(f"{method}: {msg['error'].get('message', msg['error'])}")
        return msg.get("result") or {}

    async def _ensure_session(self) -> None:
        if self._session_id is not None:
            return
        await self._rpc(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "remanso-backend", "version": "0.1"},
            },
        )
        await self._rpc("notifications/initialized", notify=True)
        if self._session_id is None:
            self._session_id = ""  # сервер без сессий — тоже нормально

    async def call_tool(self, name: str, arguments: dict) -> dict:
        for attempt in range(2):
            # A session must be initialized only once. MCP JSON-RPC IDs allow
            # hotel, rail and air calls to proceed independently afterwards.
            # Waiters share a failed handshake too. A new request can retry immediately.
            observed = self._init_failures
            async with self._lock:
                if self._session_id is None and observed != self._init_failures:
                    raise TutuError("нет связи с Туту")
                try:
                    await self._ensure_session()
                except httpx.HTTPError as exc:
                    self._init_failures += 1
                    self._session_id = None
                    raise TutuError(f"нет связи с Туту: {exc}") from exc
                except (TutuError, ValueError):
                    self._init_failures += 1
                    self._session_id = None
                    raise
                session_id = self._session_id
            try:
                async with self._request_slots:
                    result = await self._rpc("tools/call", {"name": name, "arguments": arguments})
                break
            except _SessionExpired:
                async with self._lock:
                    if self._session_id == session_id:
                        self._session_id = None
                if attempt:
                    raise TutuError("сессия MCP истекла") from None
            except httpx.HTTPError as exc:
                raise TutuError(f"нет связи с Туту: {exc}") from exc

        if result.get("isError"):
            text = " ".join(c.get("text", "") for c in result.get("content", []))
            raise TutuError(text or f"{name} вернул ошибку")
        if isinstance(result.get("structuredContent"), dict):
            return result["structuredContent"]
        for item in result.get("content", []):
            if item.get("type") == "text":
                try:
                    return json.loads(item["text"])
                except json.JSONDecodeError:
                    continue
        raise TutuError(f"не удалось разобрать ответ {name}")


class _SessionExpired(Exception):
    pass


tutu = TutuMCP()


# --- Отели ---


def hotel_photos(values) -> list[str]:
    """Only real image URLs supplied by Tutu (never placeholders)."""
    return list(
        dict.fromkeys(
            url
            for url in (values if isinstance(values, list) else [])
            if isinstance(url, str) and url.startswith(("https://", "http://"))
        )
    )[:24]


def _hotel_time(value):
    if isinstance(value, str) and re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d)?", value):
        return value[:5]
    return None


def normalize_hotel(row: dict, stay: dict) -> dict:
    """Компактная карточка отеля для БД, интерфейса и LLM."""
    offer = row.get("best_offer") or {}
    price = (offer.get("price") or {}).get("amount")
    loc = row.get("location") or {}
    photos = hotel_photos(row.get("photos"))
    reviews = row.get("review_summary") or {}
    return {
        "id": str(row.get("hotel_id") or row.get("hotel_geo_id") or ""),
        "name": row.get("name"),
        "stars": row.get("stars"),
        "rating": row.get("rating", reviews.get("rating")),
        "review_count": row.get("review_count", reviews.get("review_count")),
        "address": row.get("address"),
        "check_in_time": _hotel_time(row.get("check_in_time")),
        "check_in_latest": _hotel_time(row.get("check_in_latest")),
        "check_out_time": _hotel_time(row.get("check_out_time")),
        "luggage_storage": row.get("luggage_storage") if isinstance(row.get("luggage_storage"), bool) else None,
        "district": loc.get("district") or row.get("district"),
        "lat": loc.get("lat"),
        "lon": loc.get("lng"),
        "photo": photos[0] if photos else None,
        "photos": photos,
        "room_size_sqm": offer.get("room_size_sqm"),
        "room_name": offer.get("room_name"),
        "price_total": price,
        "currency": (offer.get("price") or {}).get("currency", "RUB"),
        "nights": stay.get("nights"),
        "breakfast": offer.get("breakfast_included"),
        "meal_name": offer.get("meal_name"),
        "free_cancellation": offer.get("free_cancellation"),
        "url": offer.get("checkout_url") or row.get("checkout_url"),
        "checkout_ref": row.get("checkout_ref"),
    }


async def search_hotels(args: dict) -> dict:
    """Поиск отелей. args — аргументы от LLM (см. HOTEL_TOOL в agent.py)."""
    call = {
        "city_name": args["city"],
        "check_in": args["check_in"],
        "check_out": args["check_out"],
        "adults": max(1, min(int(args.get("adults") or 2), 6)),
        "page_size": 12 if args.get("expanded") or args.get("include_rates") else 8,
    }
    if isinstance(args.get("page"), int) and 1 < args["page"] <= 3:
        call["page"] = args["page"]
    for key, target in (
        ("price_max_per_night", "price_max"),
        ("stars", "stars"),
        ("breakfast_included", "breakfast_included"),
        ("free_cancellation", "free_cancellation"),
        ("min_rating", "min_rating"),
        ("hotel_types", "hotel_types"),
        ("hotel_amenities", "hotel_amenities"),
        ("room_amenities", "room_amenities"),
        ("meals", "meals"),
    ):
        if args.get(key) not in (None, [], ""):
            call[target] = args[key]

    data = await tutu.call_tool("search_hotels", call)
    stay = data.get("stay") or {"check_in": call["check_in"], "check_out": call["check_out"]}
    if args.get("expanded") or args.get("include_rates"):
        stay = {**stay, "check_in": call["check_in"], "check_out": call["check_out"]}
        if stay.get("nights") is None:
            stay["nights"] = (date.fromisoformat(call["check_out"]) - date.fromisoformat(call["check_in"])).days
    hotels = [normalize_hotel(row, stay) for row in data.get("hotels") or []]
    hotels = [h for h in hotels if h["id"] and h["name"]]
    errors = []
    if args.get("include_rates"):
        semaphore = asyncio.Semaphore(4)

        async def load_rates(hotel):
            async with semaphore:
                try:
                    details = await fetch_hotel_details(
                        hotel["id"], call["check_in"], call["check_out"], call["adults"], include_checkout=True
                    )
                    return hotel_rate_items(hotel, details, stay, call["adults"])
                except (TutuError, ValueError) as exc:
                    errors.append(str(exc))
                    return [hotel]

        hotels = [rate for group in await asyncio.gather(*(load_rates(hotel) for hotel in hotels)) for rate in group]
    if args.get("landmark") and hotels:
        from app.places import find_place
        from app.route_template_data import distance, valid_coords

        try:
            landmark = await asyncio.wait_for(find_place(args["landmark"], "sight", args["city"]), 5)
        except TimeoutError:
            landmark = None
        if landmark and valid_coords(landmark):
            for hotel in hotels:
                if valid_coords(hotel):
                    hotel["distance_to_landmark_km"] = round(distance(hotel, landmark), 2)
    return {
        "city": ((data.get("meta") or {}).get("resolved_geo") or {}).get("name") or args["city"],
        "check_in": stay.get("check_in"),
        "check_out": stay.get("check_out"),
        "nights": stay.get("nights"),
        "adults": call["adults"],
        "hotels": hotels,
        "errors": errors or None,
    }


def _amenity_text(amenities) -> str:
    return " ".join(
        " ".join(str(x[field]) for field in ("name", "label", "title", "code") if x.get(field))
        if isinstance(x, dict)
        else str(x)
        for x in (amenities or [])
    ).casefold()


def _fact(text, positive, negative=""):
    if negative and re.search(negative, text):
        return False
    return True if re.search(positive, text) else None


def normalize_hotel_details(data: dict, *, include_checkout=False) -> dict:
    """Public hotel gallery and room categories with actual stay-total rates."""
    hotel = data.get("hotel") or data
    reviews = hotel.get("review_summary") or data.get("review_summary") or {}
    rooms = []
    for room in data.get("rooms") or hotel.get("rooms") or []:
        rates = []
        for rate in room.get("rates") or []:
            price = rate.get("price") or {}
            meal = rate.get("meal") or {}
            meal_name = meal.get("name") or rate.get("meal_name")
            breakfast = rate.get("breakfast_included")
            if not isinstance(breakfast, bool):
                breakfast = _fact(
                    str(meal_name or "").casefold(), r"завтрак|breakfast", r"без питания|без завтрака|no meal|room only"
                )
            item = {
                "price_total": price.get("amount"),
                "currency": price.get("currency") or "RUB",
                "meal_name": meal_name,
                "breakfast": breakfast,
                "free_cancellation": rate.get("free_cancellation"),
                "free_cancellation_until": rate.get("free_cancellation_until"),
                "pay_at_hotel": rate.get("pay_at_hotel"),
                "pay_online": rate.get("pay_online"),
            }
            if include_checkout:
                item["offer_pack_hash"] = rate.get("offerpack_hash") or rate.get("offer_pack_hash")
                item["checkout_ref"] = rate.get("checkout_ref")
            rates.append(item)
        room_amenities = _amenity_text(room.get("room_amenities") or room.get("amenities"))
        room_text = " ".join(
            (str(room.get("room_name") or ""), str(room.get("room_description") or ""), room_amenities)
        ).casefold()
        rooms.append(
            {
                "name": room.get("room_name"),
                "description": room.get("room_description"),
                "photos": hotel_photos(room.get("photos")),
                "bed_summary": room.get("bed_summary"),
                "size_sqm": room.get("room_size_sqm"),
                "max_occupancy": room.get("max_occupancy"),
                "rates": rates,
                "private_bath": _fact(
                    room_text,
                    r"(?:собственн|индивидуальн)\w*\s+(?:ванн|сануз|душ)|\bprivate[_ ]bath",
                    r"общ\w*\s+(?:ванн|сануз|душ)|\bshared[_ ]bath",
                ),
                "private_room": _fact(
                    room_text,
                    r"отдельн\w*\s+(?:комнат|номер)|\bprivate[_ ]room|(?:одноместн|двухместн|"
                    r"тр[её]хместн)\w*\s+номер|апартаменты целиком",
                    r"койко.место|кровать в общ|общ\w*\s+номер|\bdormitory\b",
                ),
                "kitchen": _fact(room_amenities, r"кухн|kitchen"),
                "air_conditioning": _fact(room_amenities, r"кондиционер|air.condition"),
            }
        )
    amenities = _amenity_text(hotel.get("hotel_amenities") or hotel.get("amenities"))
    return {
        "photos": hotel_photos(hotel.get("photos") or data.get("photos")),
        "check_in_time": _hotel_time(hotel.get("check_in_time")),
        "check_in_latest": _hotel_time(hotel.get("check_in_latest")),
        "check_out_time": _hotel_time(hotel.get("check_out_time")),
        "luggage_storage": (
            hotel["luggage_storage"]
            if isinstance(hotel.get("luggage_storage"), bool)
            else _fact(amenities, r"хранени[ея] багажа|luggage.storage", r"нет хранени[яе] багажа|no luggage.storage")
        ),
        "address": hotel.get("address"),
        "rating": reviews.get("rating", hotel.get("rating")),
        "review_count": reviews.get("review_count", hotel.get("review_count")),
        "rooms": rooms,
        "parking": _fact(amenities, r"парковк|parking", r"нет парков"),
        "pets": _fact(amenities, r"питомц|pets", r"питомц\w*\s+запрещ|no pets"),
        "no_inventory": any(
            n.get("kind") == "no_room_offers_for_dates" for n in (data.get("notices") or hotel.get("notices") or [])
        ),
    }


async def fetch_hotel_details(
    hotel_id: str, check_in: str, check_out: str, adults: int, *, include_checkout=False
) -> dict:
    data = await tutu.call_tool(
        "get_offer_details",
        {
            "product_type": "hotels",
            "offer_id": hotel_id,
            "check_in": check_in,
            "check_out": check_out,
            "adults": adults,
            "view": "compact",
        },
    )
    return normalize_hotel_details(data, include_checkout=include_checkout)


def hotel_rate_items(hotel, details, stay, adults):
    result = []
    photos = hotel_photos([*(hotel.get("photos") or []), *(details.get("photos") or [])])
    hotel = {**hotel, "photos": photos, "photo": next(iter(photos), hotel.get("photo"))}
    for field in ("check_in_time", "check_in_latest", "check_out_time", "luggage_storage"):
        if details.get(field) is not None:
            hotel[field] = details[field]
    for index, room in enumerate(details["rooms"]):
        for rate in room["rates"]:
            if not isinstance(rate["price_total"], (int, float)) or rate["price_total"] <= 0:
                continue
            ref = rate.get("checkout_ref")
            token = rate.get("offer_pack_hash")
            if not ref and token:
                ref = {
                    "product_type": "hotels",
                    "offer_pack_hash": token,
                    "hotel_geo_id": hotel["id"],
                    "check_in": stay["check_in"],
                    "check_out": stay["check_out"],
                    "adults": adults,
                }
            signature = json.dumps(
                [
                    hotel["id"],
                    index,
                    token,
                    rate["price_total"],
                    rate["currency"],
                    rate["meal_name"],
                    rate["free_cancellation"],
                    rate["free_cancellation_until"],
                    rate["pay_at_hotel"],
                    rate["pay_online"],
                ],
                ensure_ascii=False,
            )
            rate_id = hashlib.sha256(signature.encode()).hexdigest()[:24]
            result.append(
                {
                    **hotel,
                    **{
                        key: rate[key]
                        for key in ("price_total", "currency", "breakfast", "meal_name", "free_cancellation")
                    },
                    **{
                        key: room[key]
                        for key in ("private_bath", "private_room", "kitchen", "air_conditioning", "bed_summary")
                    },
                    "parking": details.get("parking"),
                    "pets": details.get("pets"),
                    "hotel_id": hotel["id"],
                    "id": f"{hotel['id']}:{rate_id}",
                    "room_name": room["name"],
                    "room_size_sqm": room["size_sqm"],
                    "checkout_ref": ref,
                    "rate_verified": True,
                    "url": hotel["url"] if ref else None,
                }
            )
    return result or ([] if details.get("no_inventory") else [hotel])


async def checkout_link(hotel: dict) -> str | None:
    """Ссылка на страницу отеля в Туту с датами и гостями (официальный deeplink)."""
    ref = hotel.get("checkout_ref")
    if not ref:
        return hotel.get("url")
    try:
        args = {k: v for k, v in ref.items() if v is not None}
        data = await tutu.call_tool("create_checkout_link", args)
        return data.get("checkout_url") or hotel.get("url")
    except TutuError as exc:
        logger.warning("create_checkout_link failed: %s", exc)
        return hotel.get("url")


# --- Билеты: самолёты и поезда ---

SEAT_LABELS = {
    "SEDENTARY": "сидячий",
    "RESERVED_SEAT": "плацкарт",
    "COMPARTMENT": "купе",
    "LUX": "СВ",
    "SOFT": "мягкий",
    "SHARED": "общий",
}


def _amount(price: dict | None) -> float | None:
    return (price or {}).get("amount")


def normalize_avia(offer: dict, passengers: int, variant: dict | None = None) -> dict:
    legs = offer.get("legs") or []
    leg = legs[0] if legs else {}
    segments = leg.get("segments") or []
    variants = offer.get("variants") or []
    cheapest = variant or (min(variants, key=lambda v: _amount(v.get("price")) or 1e12) if variants else {})
    cond = cheapest.get("conditions") or {}
    bag = cond.get("baggage") or {}
    baggage = None
    if bag:
        baggage = f"багаж {bag['kg']} кг" if bag.get("kg") else ("багаж включён" if bag.get("pieces") else "без багажа")
    rating = offer.get("review_summary") or {}
    price = (variant or {}).get("price") or offer.get("price") or {}
    token = (variant or {}).get("offer_hash")
    offer_id = str(offer.get("offer_id") or "")
    ref = offer.get("checkout_ref")
    if token and ref:
        ref = {**ref, "offer_hash": token}
    route = [
        {
            "from": leg.get("from"),
            "to": leg.get("to"),
            "departure_at": leg.get("departure_at"),
            "arrival_at": leg.get("arrival_at"),
            "transfers": max(0, len(leg.get("segments") or []) - 1),
            "duration_min": leg.get("duration_min"),
            "bags": bool(bag.get("kg") or bag.get("pieces")) if bag else None,
            "refundable": cond.get("refundable"),
            "mode": "avia",
            "carrier": ", ".join(offer.get("carriers") or []),
            "number": ", ".join(s.get("voyage_no", "") for s in leg.get("segments") or [] if s.get("voyage_no")),
        }
        for leg in legs
    ]
    return {
        "id": offer_id + ":" + hashlib.sha256(str(token).encode()).hexdigest()[:16] if token and offer_id else offer_id,
        "mode": "avia",
        "carrier": ", ".join(offer.get("carriers") or []),
        "number": ", ".join(s.get("voyage_no", "") for s in segments if s.get("voyage_no")),
        "from": leg.get("from"),
        "to": leg.get("to"),
        "departure_at": offer.get("departure_at") or leg.get("departure_at"),
        "arrival_at": offer.get("arrival_at") or leg.get("arrival_at"),
        "duration_min": offer.get("duration_min"),
        "transfers": max(0, (offer.get("segments_count") or len(segments) or 1) - 1),
        # Авиацены Туту уже за всех пассажиров
        "price_total": _amount(price),
        "currency": price.get("currency") or "RUB",
        "passengers": passengers,
        "details": ", ".join(
            x
            for x in [
                cond.get("fare_family") and f"тариф «{cond['fare_family']}»",
                baggage,
                "возвратный" if cond.get("refundable") else None,
            ]
            if x
        )
        or None,
        "rating": rating.get("rating"),
        "url": offer.get("search_results_url"),
        "checkout_ref": ref,
        "legs": route,
        "bags": bool(bag.get("kg") or bag.get("pieces")) if bag else None,
        "refundable": cond.get("refundable"),
        "price_estimate": False,
    }


def normalize_rail(offer: dict, passengers: int) -> dict:
    legs = offer.get("legs") or []
    leg = legs[0] if legs else {}
    segments = leg.get("segments") or []
    seat_cats = ((offer.get("fares") or {}).get("seat_categories")) or {}
    classes = ", ".join(
        f"{SEAT_LABELS.get(k, k.lower())} от {int(v.get('price_from') or 0):,} ₽".replace(",", " ")
        for k, v in sorted(seat_cats.items(), key=lambda kv: kv[1].get("price_from") or 0)
    )
    per_seat = _amount(offer.get("price"))
    # Ж/д цены Туту — за одно место; price_party — уже на всех
    total = _amount(offer.get("price_party")) or (per_seat * passengers if per_seat else None)
    rating = offer.get("review_summary") or {}
    brand = next(
        ((s.get("vehicle_meta") or {}).get("name") for s in segments if (s.get("vehicle_meta") or {}).get("name")), None
    )
    return {
        "id": str(offer.get("offer_id") or ""),
        "mode": "rail",
        "carrier": ", ".join(offer.get("carriers") or []),
        "number": ", ".join(s.get("voyage_no", "") for s in segments if s.get("voyage_no"))
        + (f" «{brand}»" if brand else ""),
        "from": leg.get("from"),
        "to": leg.get("to"),
        "departure_at": offer.get("departure_at") or leg.get("departure_at"),
        "arrival_at": offer.get("arrival_at") or leg.get("arrival_at"),
        "duration_min": offer.get("duration_min"),
        "transfers": max(0, (offer.get("segments_count") or len(segments) or 1) - 1),
        "price_total": total,
        "currency": (offer.get("price_party") or offer.get("price") or {}).get("currency") or "RUB",
        "passengers": passengers,
        "details": classes or None,
        "rating": rating.get("rating"),
        "url": offer.get("search_results_url"),
        "checkout_ref": offer.get("checkout_ref"),
        "price_estimate": True,
        "refundable": (offer.get("conditions") or {}).get("refundable"),
    }


async def search_tickets(args: dict) -> dict:
    """Поиск билетов туда или обратно. mode: avia | rail | both."""
    mode = (args.get("mode") or "both").lower()
    passengers = max(1, min(int(args.get("passengers") or 1), 6))
    sort = {"price": "price_asc", "duration": "duration_asc", "departure": "departure_asc"}.get(
        args.get("sort") or "price", "price_asc"
    )
    base = {
        "origin": args["origin"],
        "destination": args["destination"],
        "departure_date": args["date"],
        "sort": sort,
        "page_size": 28 if args.get("include_fares") else 6,
    }
    if args.get("price_max"):
        base["price_max"] = args["price_max"]
    if args.get("direct_only"):
        base["direct_only"] = True

    async def avia():
        options = {
            "return_date": args.get("return_date"),
            "carriers": [args["airline"]] if args.get("airline") else None,
            "service_class": args.get("service_class"),
        }
        data = await tutu.call_tool(
            "search_avia", {**base, "adults": passengers, **{k: v for k, v in options.items() if v}}
        )
        rows = []
        for offer in data.get("offers") or []:
            variants = (
                [v for v in offer.get("variants") or [] if v.get("offer_hash")] if args.get("include_fares") else []
            )
            rows.extend(normalize_avia(offer, passengers, v) for v in (variants or [None]))
        return rows

    async def rail():
        options = {"seat_categories": [args["seat_category"]]} if args.get("seat_category") else {}
        data = await tutu.call_tool("search_rail", {**base, "passengers": passengers, **options})
        return [normalize_rail(o, passengers) for o in data.get("offers") or []]

    async def extra(tool, kind, party):
        data = await tutu.call_tool(tool, {**base, **party})
        rows = []
        for offer in data.get("offers") or []:
            item = normalize_avia(offer, passengers)
            rows.append(
                {
                    **item,
                    "mode": kind,
                    "url": offer.get("checkout_url") or item["url"],
                    "schedule_only": item["price_total"] is None
                    and not (offer.get("checkout_ref") or offer.get("checkout_url")),
                }
            )
        return rows

    jobs = []
    if mode in ("avia", "both", "all"):
        jobs.append(avia())
    if mode in ("rail", "both", "all"):
        jobs.append(rail())
    if mode in ("bus", "all"):
        jobs.append(extra("search_bus", "bus", {"adults": passengers}))
    if mode == "all" and args.get("local_rail"):
        jobs.append(extra("search_etrain", "etrain", {}))
    results = await asyncio.gather(*jobs, return_exceptions=True)
    items, errors = [], []
    for res in results:
        if isinstance(res, Exception):
            errors.append(str(res))
        else:
            items += res
    if not items and errors:
        raise TutuError("; ".join(errors))
    return {
        "direction": "return" if args.get("direction") == "return" else "outbound",
        "origin": args["origin"],
        "destination": args["destination"],
        "date": args["date"],
        "passengers": passengers,
        "items": [i for i in items if i["id"]],
        "errors": errors or None,
    }
