"""Regression: even cached legacy web clients cannot start paid generation."""
import importlib.util
import types
import unittest
from pathlib import Path
from typing import Annotated
from unittest.mock import patch

from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app.config import Settings


def forbidden(*args, **kwargs):
    raise AssertionError("Legacy resolve must not access the cache or start generation")


class DisabledIllustrationsTests(unittest.TestCase):
    def test_generation_disabled_by_default(self):
        self.assertFalse(Settings.model_fields["illustrations_enabled"].default)

    def test_old_client_resolve_never_schedules_generation(self):
        # Use the real API route and validation, but no DB, user session or LLM.
        deps = types.ModuleType("app.deps")
        deps.CurrentUser = Annotated[object, Depends(lambda: object())]
        deps.SessionDep = Annotated[object, Depends(forbidden)]
        models = types.ModuleType("app.models")
        models.Illustration = object
        sqlalchemy = types.ModuleType("sqlalchemy")
        sqlalchemy.select = forbidden
        worker = types.ModuleType("app.illustrations")
        worker.resolve_art = worker.run_jobs = forbidden
        path = Path(__file__).resolve().parents[1] / "app" / "routers" / "illustrations.py"
        spec = importlib.util.spec_from_file_location("test_legacy_illustration_router", path)
        module = importlib.util.module_from_spec(spec)
        with patch.dict("sys.modules", {
            "app.deps": deps, "app.models": models,
            "sqlalchemy": sqlalchemy, "app.illustrations": worker,
        }), patch.dict("os.environ", {"ILLUSTRATIONS_ENABLED": "true"}):
            self.assertTrue(Settings(_env_file=None).illustrations_enabled)
            spec.loader.exec_module(module)
            app = FastAPI()
            app.include_router(module.router)
            response = TestClient(app).post("/illustrations/resolve", json={"items": [
                {"kind": "city", "city": "Москва", "title": "Москва"},
                {"kind": "place", "city": "Москва", "title": "Кремль"},
            ]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [
            {"status": "deferred", "path": None},
            {"status": "deferred", "path": None},
        ])
