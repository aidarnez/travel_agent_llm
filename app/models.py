from datetime import date, datetime, time

from sqlalchemy import (
    BigInteger,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    LargeBinary,
    Numeric,
    String,
    Text,
    Time,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    # Способы входа: Telegram и/или подтверждённая почта (хотя бы один из них)
    telegram_id: Mapped[int | None] = mapped_column(BigInteger, unique=True, index=True)
    email: Mapped[str | None] = mapped_column(String(320), unique=True, index=True)
    email_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    first_name: Mapped[str] = mapped_column(String(255), default="")
    last_name: Mapped[str | None] = mapped_column(String(255))
    username: Mapped[str | None] = mapped_column(String(255))
    language_code: Mapped[str | None] = mapped_column(String(16))
    # Свободная структура: бюджет, темп поездок, интересы, ограничения и т.п.
    preferences: Mapped[dict] = mapped_column(JSONB, default=dict, server_default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    trips: Mapped[list["Trip"]] = relationship(
        back_populates="user", cascade="all, delete-orphan", passive_deletes=True
    )


class Trip(Base):
    __tablename__ = "trips"

    route_revision: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(255))
    display_title: Mapped[str | None] = mapped_column(String(255))
    icon: Mapped[str | None] = mapped_column(String(32))
    tags: Mapped[list[str]] = mapped_column(JSONB, default=list, server_default="[]")
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    destination: Mapped[str | None] = mapped_column(String(255))
    start_date: Mapped[date | None] = mapped_column(Date)
    end_date: Mapped[date | None] = mapped_column(Date)
    # draft | planned | active | done
    status: Mapped[str] = mapped_column(String(32), default="draft", server_default="draft")
    # Доп. данные поездки, например {"day_titles": {"1": "Кремль и центр"}}
    meta: Mapped[dict] = mapped_column(JSONB, default=dict, server_default="{}")
    # Checklist edits are independent of itinerary regeneration and route undo.
    packing_state: Mapped[dict] = mapped_column(JSONB, default=dict, server_default="{}", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    user: Mapped[User] = relationship(back_populates="trips")
    items: Mapped[list["TripItem"]] = relationship(
        back_populates="trip",
        cascade="all, delete-orphan",
        passive_deletes=True,  # удаление пунктов делает сама БД (ON DELETE CASCADE)
        order_by=lambda: (TripItem.day, TripItem.position),
    )


class TripItem(Base):
    """Пункт маршрута: место, переезд, проживание, активность или заметка в конкретный день."""

    __tablename__ = "trip_items"

    stop_id: Mapped[str | None] = mapped_column(
        ForeignKey("trip_stops.id", ondelete="SET NULL", name="fk_trip_items_stop_id")
    )
    leg_id: Mapped[str | None] = mapped_column(
        ForeignKey("trip_legs.id", ondelete="SET NULL", name="fk_trip_items_leg_id")
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    trip_id: Mapped[int] = mapped_column(ForeignKey("trips.id", ondelete="CASCADE"), index=True)
    day: Mapped[int] = mapped_column(Integer)  # 1, 2, 3...
    position: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # place | transport | stay | activity | note
    kind: Mapped[str] = mapped_column(String(32), default="place", server_default="place")
    title: Mapped[str] = mapped_column(String(255))
    description: Mapped[str | None] = mapped_column(Text)
    start_time: Mapped[time | None] = mapped_column(Time)
    location_name: Mapped[str | None] = mapped_column(String(255))
    lat: Mapped[float | None] = mapped_column(Float)
    lon: Mapped[float | None] = mapped_column(Float)
    url: Mapped[str | None] = mapped_column(String(1024))
    # Произвольные данные: номер рейса, бронь, цена и т.п.
    data: Mapped[dict] = mapped_column(JSONB, default=dict, server_default="{}")

    trip: Mapped[Trip] = relationship(back_populates="items")


class TripStop(Base):
    __tablename__ = "trip_stops"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    trip_id: Mapped[int] = mapped_column(ForeignKey("trips.id", ondelete="CASCADE"), index=True)
    position: Mapped[int] = mapped_column(Integer)
    days: Mapped[int] = mapped_column(Integer)
    city: Mapped[dict] = mapped_column(JSONB)
    stay: Mapped[dict | None] = mapped_column(JSONB)


class TripLeg(Base):
    __tablename__ = "trip_legs"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    trip_id: Mapped[int] = mapped_column(ForeignKey("trips.id", ondelete="CASCADE"), index=True)
    from_stop_id: Mapped[str | None] = mapped_column(ForeignKey("trip_stops.id", ondelete="CASCADE"))
    to_stop_id: Mapped[str | None] = mapped_column(ForeignKey("trip_stops.id", ondelete="CASCADE"))
    origin: Mapped[dict] = mapped_column(JSONB)
    destination: Mapped[dict] = mapped_column(JSONB)
    travel: Mapped[dict | None] = mapped_column(JSONB)


class ChatMessage(Base):
    """Сообщение диалога с агентом. trip_id — к какой поездке относится диалог (если есть)."""

    __tablename__ = "chat_messages"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    trip_id: Mapped[int | None] = mapped_column(ForeignKey("trips.id", ondelete="CASCADE"), index=True)
    role: Mapped[str] = mapped_column(String(16))  # user | assistant
    content: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class LoginRequest(Base):
    """Вход на сайт через бота: сайт создаёт запрос, человек подтверждает его в Telegram.
    Храним только хеш токена; code — короткий код, который видно и на сайте, и в боте."""

    __tablename__ = "login_requests"

    id: Mapped[int] = mapped_column(primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    code: Mapped[str] = mapped_column(String(8))
    # pending → opened (бот показал запрос) → confirmed | denied → used (сессия выдана)
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    telegram_id: Mapped[int | None] = mapped_column(BigInteger)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    # Если задан — это не вход, а привязка Telegram к уже открытому аккаунту
    link_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    user_agent: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class EmailCode(Base):
    """Одноразовый код на почту: вход/регистрация (purpose=login) или привязка почты (purpose=link)."""

    __tablename__ = "email_codes"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(320), index=True)
    code_hash: Mapped[str] = mapped_column(String(64))
    # pending / accepted / failed. Приём сервером SMTP не гарантирует доставку в ящик.
    delivery_status: Mapped[str] = mapped_column(String(16), server_default="accepted")
    purpose: Mapped[str] = mapped_column(String(16), default="login", server_default="login")
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    used: Mapped[bool] = mapped_column(default=False, server_default="false")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class WebSession(Base):
    """Сессия веб-версии: заголовок «Authorization: session <token>». Храним только хеш токена."""

    __tablename__ = "web_sessions"

    id: Mapped[int] = mapped_column(primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    user_agent: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Favorite(Base):
    """Избранное: места, которые человек отметил ♥ на вкладке «Идеи». Агент видит их и учитывает в поездке."""

    __tablename__ = "favorites"
    __table_args__ = (UniqueConstraint("user_id", "place_key", name="uq_favorites_user_place"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    place_key: Mapped[str] = mapped_column(String(300))  # статья Википедии (или другое устойчивое имя места)
    city: Mapped[str] = mapped_column(String(200), default="")
    title: Mapped[str] = mapped_column(String(300))
    data: Mapped[dict] = mapped_column(JSONB, default=dict)  # фото, описание, координаты, ссылка, категория
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Illustration(Base):
    """Shared, style-versioned city covers and historical vector art."""

    __tablename__ = "illustrations"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(String(12))
    title: Mapped[str] = mapped_column(String(255))
    city: Mapped[str] = mapped_column(String(255), index=True)
    style_version: Mapped[str] = mapped_column(String(64))
    svg: Mapped[str | None] = mapped_column(Text)
    image_data: Mapped[bytes | None] = mapped_column(LargeBinary)
    image_model: Mapped[str | None] = mapped_column(String(100))
    source: Mapped[str | None] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(16), index=True)
    token: Mapped[str | None] = mapped_column(String(32))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retry_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class TripVersion(Base):
    __tablename__ = "trip_versions"

    trip_id: Mapped[int] = mapped_column(ForeignKey("trips.id", ondelete="CASCADE"), primary_key=True)
    number: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    summary: Mapped[str] = mapped_column(Text)
    digest: Mapped[str] = mapped_column(String(64))
    snapshot: Mapped[dict] = mapped_column(JSONB)


class LlmUsageDaily(Base):
    """Суточный агрегат вызовов LLM (история дольше 29 дней JSONL). Без текстов и user_id.

    Пишет scripts/llm_rollup.py (INSERT … ON CONFLICT по uq_llm_usage_daily_key), хранится 400 дней (--prune).
    """

    __tablename__ = "llm_usage_daily"
    __table_args__ = (
        UniqueConstraint("day", "operation", "stage", "route_source", "model", name="uq_llm_usage_daily_key"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    day: Mapped[date] = mapped_column(Date, index=True)
    operation: Mapped[str] = mapped_column(String(40))
    # '' вместо NULL — иначе уникальный ключ не сработает (NULL ≠ NULL)
    stage: Mapped[str] = mapped_column(String(16), default="", server_default="")
    route_source: Mapped[str] = mapped_column(String(20), default="", server_default="")
    model: Mapped[str] = mapped_column(String(100))
    calls: Mapped[int] = mapped_column(Integer)
    errors: Mapped[int] = mapped_column(Integer)
    cancelled: Mapped[int] = mapped_column(Integer)
    input_tokens: Mapped[int] = mapped_column(BigInteger)
    cached_tokens: Mapped[int] = mapped_column(BigInteger)
    output_tokens: Mapped[int] = mapped_column(BigInteger)
    web_search_requests: Mapped[int] = mapped_column(Integer)
    cost_rub: Mapped[float] = mapped_column(Numeric(12, 4))
    cost_unknown_calls: Mapped[int] = mapped_column(Integer)
    latency_p50_ms: Mapped[float | None] = mapped_column(Float)  # не агрегируется дальше — только для показа
    latency_p95_ms: Mapped[float | None] = mapped_column(Float)
    git_shas: Mapped[list] = mapped_column(JSONB, default=list, server_default="[]")


class TripOutcome(Base):
    """Итог поездки для воронки и стоимости маршрута; удаляется вместе с поездкой (ON DELETE CASCADE)."""

    __tablename__ = "trip_outcomes"

    trip_id: Mapped[int] = mapped_column(ForeignKey("trips.id", ondelete="CASCADE"), primary_key=True)
    entry: Mapped[str | None] = mapped_column(String(16))  # chat | prepare
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    first_planned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    route_source: Mapped[str | None] = mapped_column(String(20))
    turns_to_plan: Mapped[int | None] = mapped_column(Integer)
    llm_calls_to_plan: Mapped[int | None] = mapped_column(Integer)
    cost_to_plan_rub: Mapped[float | None] = mapped_column(Numeric(12, 4))
    rebuilds: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    checks: Mapped[dict] = mapped_column(JSONB, default=dict, server_default="{}")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
