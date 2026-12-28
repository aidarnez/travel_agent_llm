"""Ответы Telegram-бота. Без зависимостей от FastAPI — чистые функции, легко тестировать.

Бот отвечает прямо в ответе на вебхук (https://core.telegram.org/bots/api#making-requests-when-getting-updates),
поэтому серверу не нужно самому обращаться к api.telegram.org.
"""


def _open_app_markup(webapp_url: str, label: str = "Спланировать поездку") -> dict:
    return {"inline_keyboard": [[{"text": label, "web_app": {"url": webapp_url}}]]}


def welcome_text(first_name: str | None) -> str:
    hello = f"Привет, {first_name}!" if first_name else "Привет!"
    return (
        f"{hello} Я Remanso — ваша тихая гавань в планировании путешествий.\n\n"
        "Напишите, куда и когда хочется поехать, а я соберу спокойный маршрут по дням: "
        "что посмотреть, где поесть и как всё успеть без спешки. "
        "Маршрут можно поправить в любой момент — просто попросите.\n\n"
        "Нажмите кнопку ниже, чтобы начать."
    )


FALLBACK_TEXT = (
    "Я планирую поездки в приложении — там удобнее смотреть маршрут по дням и карту. "
    "Откройте его кнопкой ниже и напишите, куда хотите поехать."
)

HELP_TEXT = (
    "Как пользоваться Remanso:\n"
    "1. Откройте приложение кнопкой ниже или кнопкой меню слева от поля ввода.\n"
    "2. Напишите, куда и на сколько дней хотите поехать и что вам интересно.\n"
    "3. Получите маршрут по дням и поправьте его сообщением, например «сделай второй день спокойнее»."
)


def handle_update(update: dict, webapp_url: str) -> dict:
    """Возвращает тело ответа на вебхук: метод Bot API для вызова или пустой объект."""
    message = update.get("message") or {}
    chat = message.get("chat") or {}
    # Отвечаем только в личных чатах и только на текстовые сообщения
    if chat.get("type") != "private" or "text" not in message:
        return {}

    text = message["text"].strip()
    command = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
    first_name = (message.get("from") or {}).get("first_name")

    if command == "/start":
        reply = welcome_text(first_name)
    elif command == "/help":
        reply = HELP_TEXT
    else:
        reply = FALLBACK_TEXT

    return {
        "method": "sendMessage",
        "chat_id": chat["id"],
        "text": reply,
        "reply_markup": _open_app_markup(webapp_url),
    }
