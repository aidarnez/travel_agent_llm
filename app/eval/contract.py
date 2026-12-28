"""Контракт report.json (eval_run/2): валидатор JSON Schema без внешних зависимостей.

Схема — `app/eval/report.schema.json` (draft 2020-12). Поддерживается подмножество, которого хватает
для отчёта: `type`, `enum`, `required`, `properties`, `additionalProperties` (bool или схема), `items`,
`minItems`/`maxItems`, `oneOf` и локальные `$ref` вида `#/$defs/<имя>`. Аннотации (`$schema`, `$id`,
`title`, `description`, `$comment`, `$defs`) пропускаются; любое другое ключевое слово — ошибка схемы
(`SchemaError`), чтобы неподдержанное ограничение не «проходило» молча.

Пример::

    from app.eval.contract import validate_report
    errors = validate_report(report)        # [] — отчёт соответствует контракту
    # ["$.metrics: missing required 'G1_pass_rate'", ...]
"""
from __future__ import annotations

import json
from collections.abc import Mapping
from functools import cache
from pathlib import Path
from typing import Any

SCHEMA_PATH = Path(__file__).with_name("report.schema.json")
MAX_ERRORS = 50

_ANNOTATIONS = frozenset({"$schema", "$id", "title", "description", "$comment", "$defs"})
_KEYWORDS = frozenset({"type", "enum", "required", "properties", "additionalProperties", "items", "minItems",
                       "maxItems", "oneOf", "$ref"}) | _ANNOTATIONS


class SchemaError(ValueError):
    """Схема использует то, что валидатор не поддерживает (или битый $ref)."""


def _is_type(value: Any, name: str) -> bool:
    if name == "object":
        return isinstance(value, Mapping)
    if name == "array":
        return isinstance(value, list | tuple)
    if name == "string":
        return isinstance(value, str)
    if name == "boolean":
        return isinstance(value, bool)
    if name == "null":
        return value is None
    if name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if name == "number":
        return isinstance(value, int | float) and not isinstance(value, bool)
    raise SchemaError(f"unsupported type {name!r}")


def _resolve(ref: str, root: Mapping[str, Any]) -> Mapping[str, Any]:
    if not ref.startswith("#/"):
        raise SchemaError(f"only local $ref are supported: {ref!r}")
    node: Any = root
    for part in ref[2:].split("/"):
        if not isinstance(node, Mapping) or part not in node:
            raise SchemaError(f"unresolved $ref {ref!r}")
        node = node[part]
    return node


def _check_object(value: Mapping, schema: Mapping[str, Any], path: str, root: Mapping[str, Any]) -> list[str]:
    errors = [f"{path}: missing required {key!r}" for key in schema.get("required", ()) if key not in value]
    props = schema.get("properties") or {}
    extra = schema.get("additionalProperties", True)
    for key, item in value.items():
        if key in props:
            errors += _validate(item, props[key], f"{path}.{key}", root)
        elif extra is False:
            errors.append(f"{path}: unexpected key {key!r}")
        elif isinstance(extra, Mapping):
            errors += _validate(item, extra, f"{path}.{key}", root)
    return errors


def _check_array(value: list | tuple, schema: Mapping[str, Any], path: str, root: Mapping[str, Any]) -> list[str]:
    errors = []
    if "minItems" in schema and len(value) < schema["minItems"]:
        errors.append(f"{path}: expected at least {schema['minItems']} items, got {len(value)}")
    if "maxItems" in schema and len(value) > schema["maxItems"]:
        errors.append(f"{path}: expected at most {schema['maxItems']} items, got {len(value)}")
    if isinstance(schema.get("items"), Mapping):
        for i, item in enumerate(value):
            errors += _validate(item, schema["items"], f"{path}[{i}]", root)
    return errors


def _validate(value: Any, schema: Mapping[str, Any], path: str, root: Mapping[str, Any]) -> list[str]:
    unknown = set(schema) - _KEYWORDS
    if unknown:
        raise SchemaError(f"{path}: unsupported keywords {sorted(unknown)}")
    if "$ref" in schema:
        return _validate(value, _resolve(schema["$ref"], root), path, root)
    if "oneOf" in schema:
        matched = sum(1 for sub in schema["oneOf"] if not _validate(value, sub, path, root))
        if matched != 1:
            return [f"{path}: must match exactly one of oneOf ({matched} matched): {_short(value)}"]
    if "enum" in schema and value not in schema["enum"]:
        return [f"{path}: {_short(value)} not in {schema['enum']}"]
    if "type" in schema:
        types = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(_is_type(value, t) for t in types):
            return [f"{path}: expected {'|'.join(types)}, got {type(value).__name__}"]
    if isinstance(value, Mapping):
        return _check_object(value, schema, path, root)
    if isinstance(value, list | tuple):
        return _check_array(value, schema, path, root)
    return []


def _short(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= 60 else text[:57] + "..."


@cache
def load_schema(path: Path = SCHEMA_PATH) -> dict:
    """JSON Schema отчёта (кэшируется на процесс)."""
    return json.loads(Path(path).read_text(encoding="utf-8"))


def validate(value: Any, schema: Mapping[str, Any]) -> list[str]:
    """Ошибки `value` по `schema` в виде «$.путь: что не так»; пусто — валидно.

    Raises:
        SchemaError: схема использует неподдержанное ключевое слово или нелокальный $ref.
    """
    return _validate(value, schema, "$", schema)[:MAX_ERRORS]


def validate_report(report: Any, schema: Mapping[str, Any] | None = None) -> list[str]:
    """Ошибки контракта report.json eval_run/2 (по `report.schema.json`); пусто — отчёт валиден."""
    return validate(report, load_schema() if schema is None else schema)
