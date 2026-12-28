"""Извлечение JSON из ответа LLM. Только stdlib — легко тестировать."""

import json
import re

_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)


def extract_json(text: str) -> dict:
    """Достаёт JSON-объект из ответа модели.

    Справляется с типичными «украшениями»: блоками <think>...</think> у reasoning-моделей,
    обёрткой ```json ... ``` и текстом до/после объекта.

    Raises:
        ValueError: в ответе нет корректного JSON-объекта.
    """
    if not text:
        raise ValueError("empty response")

    cleaned = _THINK_RE.sub("", text).strip()

    candidates = [cleaned]
    candidates += [m.strip() for m in _FENCE_RE.findall(cleaned)]
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start != -1 and end > start:
        candidates.append(cleaned[start : end + 1])

    last_error: Exception | None = None
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except json.JSONDecodeError as exc:
            last_error = exc
            continue
        if isinstance(value, dict):
            return value
        last_error = ValueError("JSON is not an object")

    raise ValueError(f"no valid JSON object in response: {last_error}")
