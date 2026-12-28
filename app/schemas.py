from datetime import date, datetime, time
from typing import Annotated, Literal

import emoji
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

TripStatus = Literal["draft", "planned", "active", "done"]
ItemKind = Literal["place", "transport", "stay", "activity", "note"]


class ORMModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# --- Users ---

class UserOut(ORMModel):
    id: int
    telegram_id: int | None
    email: str | None = None
    first_name: str
    last_name: str | None
    username: str | None
    language_code: str | None
    preferences: dict
    created_at: datetime


class PreferencesUpdate(BaseModel):
    preferences: dict


# --- Trip items ---

class TripItemBase(BaseModel):
    day: int = Field(ge=1)
    position: int = 0
    kind: ItemKind = "place"
    title: str = Field(min_length=1, max_length=255)
    description: str | None = None
    start_time: time | None = None
    location_name: str | None = None
    lat: float | None = None
    lon: float | None = None
    url: str | None = None
    data: dict = Field(default_factory=dict)


class TripItemCreate(TripItemBase):
    pass


class TripItemUpdate(BaseModel):
    day: int | None = Field(default=None, ge=1)
    position: int | None = None
    kind: ItemKind | None = None
    title: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = None
    start_time: time | None = None
    location_name: str | None = None
    lat: float | None = None
    lon: float | None = None
    url: str | None = None
    data: dict | None = None


class TripItemOut(TripItemBase, ORMModel):
    id: int


# --- Trips ---

class TripBase(BaseModel):
    title: str = Field(min_length=1, max_length=255)
    destination: str | None = None
    start_date: date | None = None
    end_date: date | None = None
    status: TripStatus = "draft"


class TripCreate(TripBase):
    pass


class TripUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=255)
    destination: str | None = None
    start_date: date | None = None
    end_date: date | None = None
    status: TripStatus | None = None


TripTag = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]


class TripAppearance(ORMModel):
    display_title: str | None = None
    icon: str | None = None
    tags: list[str] = Field(default_factory=list)


class TripAppearanceUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)] | None = None
    icon: str | None = Field(default=None, max_length=32)
    tags: list[TripTag] = Field(default_factory=list, max_length=20)

    @field_validator("tags")
    @classmethod
    def normalize_tags(cls, tags: list[str]) -> list[str]:
        unique = {}
        for tag in tags:
            if "\x00" in tag:
                raise ValueError("Недопустимый символ в теге")
            unique.setdefault(tag.casefold(), tag)
        return list(unique.values())

    @field_validator("display_title")
    @classmethod
    def reject_null_character(cls, value: str | None) -> str | None:
        if value is not None and "\x00" in value:
            raise ValueError("Недопустимый символ в названии")
        return value

    @field_validator("icon")
    @classmethod
    def validate_emoji(cls, value: str | None) -> str | None:
        if value is not None and not emoji.is_emoji(value):
            raise ValueError("Выберите один эмодзи")
        return value


PackingId = Annotated[str, Field(min_length=1, max_length=80, pattern=r"^[a-z0-9_-]+$")]


class PackingCustom(BaseModel):
    id: PackingId
    name: str = Field(min_length=1, max_length=120)


class PackingState(BaseModel):
    checked: list[PackingId] = Field(default_factory=list, max_length=250)
    removed: list[PackingId] = Field(default_factory=list, max_length=250)
    custom: list[PackingCustom] = Field(default_factory=list, max_length=150)


class TripSummary(TripBase, TripAppearance):
    id: int
    route_revision: int = 0
    automatic_icon: str | None = None
    country_codes: list[str] = Field(default_factory=list)
    days: int = 1
    pax: int = 1
    stage: str = "discovery"
    manual_plan: bool = False
    point_count: int = 0


class TripOut(TripBase, TripAppearance):
    id: int
    route_revision: int = 0
    automatic_icon: str | None = None
    country_codes: list[str] | None = None
    meta: dict = Field(default_factory=dict)
    packing_state: PackingState = Field(default_factory=PackingState)
    created_at: datetime
    updated_at: datetime


class TripDetail(TripOut):
    items: list[TripItemOut] = []
