from functools import lru_cache

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Postgres
    postgres_user: str = "remanso"
    postgres_password: str = "remanso"
    postgres_db: str = "remanso"
    postgres_host: str = "db"
    postgres_port: int = 5432

    attraction_photo_base_url: str = "https://11f242bf-f07f-457a-981f-f9eba4caebde.selstorage.ru"

    # Telegram
    telegram_bot_token: str = ""
    init_data_max_age_seconds: int = 86400
    # Секрет вебхука бота (любая длинная случайная строка, тот же — в setWebhook secret_token)
    telegram_webhook_secret: str = ""
    # Адрес Mini App, который открывает кнопка в сообщениях бота
    webapp_url: str = "https://remanso.ru"
    # Имя бота без @ — для ссылки входа на сайт t.me/<имя>?start=login_...
    telegram_bot_username: str = ""
    # Вход на сайт через бота: сколько живёт ссылка и сессия
    login_request_ttl_seconds: int = 600
    web_session_days: int = 90

    # Почта для кодов входа (SMTP ящика на домене, например no-reply@remanso.ru).
    # Порт 465/1127 — SSL, 587 — STARTTLS. На Selectel стандартные порты закрыты —
    # используем их почтовый сервис: smtp.mail.selcloud.ru:1127. Пусто — письма не уходят.
    smtp_host: str = ""
    smtp_port: int = 465
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = "Remanso <no-reply@remanso.ru>"
    email_code_ttl_seconds: int = 600
    # Если заданы — письма уходят через Cloudflare Worker (/mail), а он шлёт их по SMTP Рег.ру.
    # Нужно на Selectel, где SMTP-порты закрыты. Ключ = секрет RELAY_KEY в Worker.
    mail_relay_url: str = ""
    mail_relay_key: str = ""

    # LLM (polza.ai, OpenAI-совместимый API)
    polza_api_key: str = ""
    llm_base_url: str = "https://polza.ai/api/v1"
    llm_model: str = "qwen/qwen3.8-flash"
    llm_temperature: float = 0.4
    llm_timeout_seconds: float = 120
    # Сколько последних сообщений диалога отправлять модели (на знакомстве и в идеях — меньше, быстрее)
    chat_history_limit: int = 20
    chat_history_limit_dialog: int = 10
    # Размышления модели (reasoning.effort в polza.ai): none | minimal | low | medium | high.
    # В диалоге выключаем — ответ быстрее; на сборке плана и подборе отелей — немного думаем
    llm_reasoning_chat: str = "none"
    llm_reasoning_plan: str = "low"
    # Этапы поиска билетов и отелей: выбор из готового списка, размышления обычно не нужны
    llm_reasoning_search: str = "none"
    # Ограничение длины ответа в диалоге (защищает от долгих ответов); 0 — без ограничения
    llm_max_tokens_chat: int = 1500
    # Выбор провайдера polza.ai: сортировка latency | throughput | price, запасной провайдер при сбое
    llm_provider_sort: str = "latency"
    llm_provider_ignore: list[str] = []
    # Учёт стоимости LLM (app/llm_obs.py). Пусто → $PERF_LOG_DIR/llm_prices.json (scripts/llm_prices.py)
    llm_prices_path: str = ""
    # Ручные цены в ₽ за 1 млн токенов, важнее файла: {"qwen/qwen3.8-flash": {"input_per_m": 10, "output_per_m": 40}}
    llm_price_overrides: dict[str, dict[str, float]] = {}
    # Коммит сборки (GIT_SHA из docker-compose) — попадает в каждый llm_call_completed
    git_sha: str = "unknown"
    # Модель LLM-судьи для golden-набора. Нарочно не llm_model: судья = кандидат — это самооценка
    # (G2 завышается). gpt-6.1-sol уже используется в проде для веб-поиска чата (chat_web_search_model),
    # так что доступна в polza и не добавляет нового провайдера.
    judge_model: str = "openai/gpt-6.1-sol"
    # gpt-6.1-sol не позволяет выключить размышления (effort=none → HTTP 400), minimal — самый дешёвый
    judge_reasoning_effort: str = "minimal"
    # Сколько дней хранить llm_usage_daily в Postgres (scripts/llm_rollup.py --prune); trip_outcomes живёт с поездкой
    llm_retention_days: int = 400
    # Алерты scripts/llm_alerts.py: POST {"text": …}. Telegram: https://api.telegram.org/bot<токен>/sendMessage?chat_id=<id>
    # Пусто — dry-run (алерты только в stdout). URL содержит секрет — только в .env, не в коде.
    alert_webhook_url: str = ""
    # Дневной лимит расходов на LLM, ₽: порог C12 (прогноз месяца > 120% от лимита × 30). 0 — порог выключен
    daily_cost_limit_rub: float = 0
    # Переопределения порогов app/eval/thresholds.py: файл JSON и/или JSON в env (env важнее)
    llm_thresholds_path: str = ""
    llm_thresholds: dict[str, dict] = {}

    # Read legacy .env values for compatibility. No API route starts generation.
    illustrations_enabled: bool = False

    # Туту MCP (поиск отелей). Заголовки авторизации — JSON, например {"Authorization": "Bearer ..."}
    tutu_enabled: bool = True
    tutu_mcp_url: str = "https://mcp.tutu.ru/mcp"
    tutu_mcp_headers: dict[str, str] = {}
    tutu_timeout_seconds: float = 30

    tripster_partner: str = ""
    tripster_token: SecretStr = SecretStr("")
    tripster_erid: str = ""
    tripster_advertiser: str = ""

    # Реальные места для идей: Википедия + OpenStreetMap (Nominatim), без ключей
    places_enabled: bool = True
    # Paid fallback only for named itinerary POIs still missing coordinates.
    places_web_search_enabled: bool = True
    places_web_search_model: str = "qwen/qwen3.8-flash"
    # Separate model for user-facing chat web search, independent of route geocoding.
    chat_web_search_model: str = "openai/gpt-6.1-sol"
    # One retry via a web plugin for native providers that return no verifiable sources.
    chat_web_search_fallback_model: str = "openai/gpt-6.1-sol"
    # gpt-6.1-sol отклоняет reasoning.effort=none (HTTP 400 BAD_REQUEST), поэтому минимальный, а не none.
    # Пусто — параметр reasoning не передаём вовсе.
    chat_web_search_reasoning: str = "minimal"
    # Таймаут веб-поиска в чате: gpt-6.1-sol с плагином Google отвечает дольше 14 с (был ReadTimeout)
    chat_web_search_timeout_seconds: float = 40
    places_web_search_max_items: int = 12  # new unique place groups per map session / bulk request
    multicity_enabled: bool = False
    osm_routes_enabled: bool = True
    osm_nominatim_url: str = "https://nominatim.openstreetmap.org/search"
    osm_overpass_url: str = "https://overpass-api.de/api/interpreter"
    osm_overpass_fallback_urls: list[str] = ["https://maps.mail.ru/osm/tools/overpass/api/interpreter", "https://overpass.private.coffee/api/interpreter"]
    places_wiki_lang: str = "ru"
    places_radius_km: float = 80  # дальше от центра города — не считаем найденным
    places_timeout_seconds: float = 8
    # Nominatim требует понятный User-Agent с контактом
    places_user_agent: str = "Remanso/1.0 (https://remanso.ru; support@remanso.ru)"

    # Откуда разрешены запросы из браузера (фронтенд Mini App)
    cors_origins: list[str] = ["https://remanso.ru", "https://www.remanso.ru"]

    @property
    def database_url(self) -> str:
        return (
            f"postgresql+asyncpg://{self.postgres_user}:{self.postgres_password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()
