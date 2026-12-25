"""Exercise the async Telegram SDK request payload without any network sends."""

from unittest.mock import AsyncMock

import pytest
from telebot import asyncio_helper

from bot_module.telegram_notifier import TelegramNotifier, _escape_markdown_v2


def _error(description):
    return asyncio_helper.ApiTelegramException(
        "sendMessage", None, {"error_code": 400, "description": description}
    )


def _reply():
    return {
        "message_id": 1,
        "date": 1,
        "chat": {"id": 123, "type": "private"},
        "text": "fixture",
    }


def test_critical_alert_escapes_exchange_text_and_closes_label_entities():
    notifier = object.__new__(TelegramNotifier)
    error = r"RISEx [wallet]_status: invalid path C:\logs\ [*] `! This is a quarantine."
    action = r"Retry [proof] with \ and *"
    text = notifier._format_bot_error_message(
        {
            "error_description": error,
            "module_function": "controller.close_position",
            "action_taken": action,
            "api_key_name": "fixture",
            "timestamp": 1,
        }
    )
    assert f"📝 *Message:* {_escape_markdown_v2(error)}" in text
    assert f"❗ *Action:* {_escape_markdown_v2(action)}" in text
    assert _escape_markdown_v2("\\") == "\\\\"


@pytest.mark.asyncio
async def test_entity_error_retries_once_with_no_parse_mode_on_wire(monkeypatch):
    request = AsyncMock(
        side_effect=[
            _error("Bad Request: can't parse entities: Can't find end of entity"),
            _reply(),
        ]
    )
    monkeypatch.setattr(asyncio_helper, "_process_request", request)
    notifier = TelegramNotifier("123:offline_fixture", chat_id="123")
    message = "Exchange quarantine: *unterminated entity"
    await notifier._send_message_async_with_retries(message, chat_id="456")

    assert request.await_count == 2
    sent = [call.kwargs["params"] for call in request.await_args_list]
    assert sent[0]["parse_mode"] == "MarkdownV2"
    assert "parse_mode" not in sent[1]  # Must not inherit the bot's default.
    assert [params["chat_id"] for params in sent] == ["456", "456"]
    assert [params["text"] for params in sent] == [message, message]


@pytest.mark.asyncio
async def test_formatted_notification_success_is_not_resent(monkeypatch):
    request = AsyncMock(return_value=_reply())
    monkeypatch.setattr(asyncio_helper, "_process_request", request)
    notifier = TelegramNotifier("123:offline_fixture", chat_id="123")
    await notifier._send_message_async_with_retries("*Position closed*")
    assert request.await_count == 1
    assert request.await_args.kwargs["params"]["parse_mode"] == "MarkdownV2"


@pytest.mark.asyncio
async def test_non_entity_400_does_not_trigger_plain_text_send(monkeypatch):
    request = AsyncMock(side_effect=_error("Bad Request: chat not found"))
    monkeypatch.setattr(asyncio_helper, "_process_request", request)
    notifier = TelegramNotifier("123:offline_fixture", chat_id="123")
    # Test the error handling of one attempt without sleeping through the
    # existing backoff policy.
    with pytest.raises(asyncio_helper.ApiTelegramException):
        await notifier._send_message_async_with_retries.__wrapped__(notifier, "fixture")
    assert request.await_count == 1


@pytest.mark.asyncio
async def test_chat_connection_test_message_uses_plain_fallback(monkeypatch):
    request = AsyncMock(
        side_effect=[_error("Bad Request: can't parse entities"), _reply()]
    )
    monkeypatch.setattr(asyncio_helper, "_process_request", request)
    notifier = TelegramNotifier("123:offline_fixture")
    await notifier.send_test_message("123")
    assert request.await_count == 2
    sent = [call.kwargs["params"] for call in request.await_args_list]
    assert sent[0]["parse_mode"] == "MarkdownV2"
    assert "parse_mode" not in sent[1]
    assert "Test notification" in sent[1]["text"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "severity,heading",
    [
        ("warning", "⚠️ *Account verification warning*"),
        ("info", "✅ *Exchange connection recovered*"),
        ("critical", "🆘 *Critical bot error\\!*"),
    ],
)
async def test_explicit_notification_severity_preserves_queue_and_critical_default(
    severity, heading
):
    notifier = object.__new__(TelegramNotifier)
    notifier._add_to_queue = AsyncMock()
    kwargs = {} if severity == "critical" else {"severity": severity}
    await notifier.bot_error("safe fixture", api_key_name="fixture", **kwargs)
    kind, data = notifier._add_to_queue.await_args.args
    assert kind == "BOT_ERROR"
    assert notifier._format_bot_error_message(data).startswith(heading)
    assert data["severity"] == severity
