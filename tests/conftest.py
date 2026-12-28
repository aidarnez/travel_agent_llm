"""Изоляция глобального состояния между тестами (весь набор идёт одним процессом `pytest -q`).

- PERF_LOG_DIR → временный каталог сессии: события perf/llm_obs не пишутся в /app/logs хоста, а
  `app.perf._dir` (вычисляется при импорте) указывает туда же;
- перед и после каждого теста сбрасываются процессные кэши: `get_settings()` (lru_cache),
  `llm_obs.runtime_fingerprint()`, кэш прайса LLM, кэши prefetch/places/osm — тест, поменявший
  окружение или настройки, не влияет на следующий.

Подмена модулей через `patch.dict(sys.modules)` должна патчить и атрибут пакета `app` (`from app import perf`
читает атрибут пакета) — см. tests/test_web_place_geocoding.py::ApiTests.setUp.
"""
import os
import shutil
import tempfile
from pathlib import Path

import pytest

# До импорта app.*: app.perf читает PERF_LOG_DIR при импорте.
_PERF_DIR = Path(tempfile.mkdtemp(prefix="pytest-perf-"))
os.environ["PERF_LOG_DIR"] = str(_PERF_DIR)


def _reset_caches() -> None:
    from app import llm_obs, osm_routes, places, prefetch
    from app.config import get_settings

    get_settings.cache_clear()
    llm_obs.runtime_fingerprint.cache_clear()
    llm_obs._prices_cache.clear()
    prefetch._cache.clear()
    places._cache.clear()
    places._city_cache.clear()
    osm_routes._endpoint_cooldown.clear()


def _dispose_app_engine() -> None:
    """Гибридный планировщик ходит в SessionLocal (app.db.engine); пул соединений привязан к
    event loop. pytest переиспользует процесс между тестами с разными asyncio.run — закрываем пул,
    чтобы следующий тест открыл соединения в своём loop."""
    import asyncio

    from app.db import engine

    try:
        asyncio.run(engine.dispose())
    except RuntimeError:   # уже внутри работающего loop — закроет сам тест
        pass


@pytest.fixture(autouse=True)
def _isolate_global_state(monkeypatch):
    from app import perf

    monkeypatch.setenv("PERF_LOG_DIR", str(_PERF_DIR))
    monkeypatch.setattr(perf, "_dir", _PERF_DIR)
    monkeypatch.setattr(perf, "_last_day", None)
    _reset_caches()
    _dispose_app_engine()
    yield
    _reset_caches()
    _dispose_app_engine()


def pytest_sessionfinish(session, exitstatus):
    shutil.rmtree(_PERF_DIR, ignore_errors=True)
