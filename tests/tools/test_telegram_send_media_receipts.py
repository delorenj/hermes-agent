"""``hermes send --json`` says what Telegram confirmed for each file (``media_receipts``): a voice
note that lands as an audio file, in the wrong topic or without an answer must not pass for a voice
bubble. The kind is read from Telegram's answer, so the stub bot answers like the Bot API does."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

CHAT = "123"


class BadRequest(Exception):
    """python-telegram-bot's ``BadRequest`` (matched by class name when PTB is absent)."""


class TimedOut(Exception):
    """python-telegram-bot's ``TimedOut``: the request left, the reply never came."""


def _message(message_id: int, kind: str | None = None, *, thread: int | None = None, **also):
    """A PTB ``Message``: every media field exists, only what Telegram posted is filled in."""
    media = {**dict.fromkeys(("voice", "video_note", "audio", "animation", "video", "sticker", "document")), "photo": (),
             **also, **({kind: object()} if kind else {})}
    return SimpleNamespace(message_id=message_id, chat=SimpleNamespace(id=int(CHAT)), message_thread_id=thread,
                           from_user=SimpleNamespace(id=42), **media)


@pytest.fixture
def telegram(monkeypatch: pytest.MonkeyPatch, tmp_path):
    for var in ("TELEGRAM_PROXY", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy",
                "HERMES_TELEGRAM_NOTIFICATIONS"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr("gateway.run._gateway_runner_ref", lambda: None)
    monkeypatch.setattr("gateway.platforms.base._detect_macos_system_proxy", lambda: None)
    bot = MagicMock()
    bot.token = "42:stub"
    bot.send_message = AsyncMock(return_value=_message(7))
    for number, kind in enumerate(("voice", "audio", "photo", "video", "document"), start=11):
        setattr(bot, f"send_{kind}", AsyncMock(return_value=_message(number, kind)))
    constants = SimpleNamespace(ParseMode=SimpleNamespace(MARKDOWN_V2="MarkdownV2", HTML="HTML"))
    monkeypatch.setitem(sys.modules, "telegram", SimpleNamespace(
        Bot=MagicMock(return_value=bot), MessageEntity=lambda **kw: SimpleNamespace(**kw),
        InputMediaPhoto=lambda **kw: SimpleNamespace(**kw), constants=constants))
    monkeypatch.setitem(sys.modules, "telegram.constants", constants)

    def file(name: str) -> str:
        path = tmp_path / name
        path.write_bytes(b"\x00" * 64)
        return str(path)

    def send(*media, message="", thread_id=None) -> dict:
        from gateway.config import Platform, PlatformConfig
        from gateway.outbound.send import _send_to_platform
        return asyncio.run(_send_to_platform(Platform.TELEGRAM, PlatformConfig(enabled=True, token="tok"), CHAT, message,
                                             media_files=list(media), thread_id=thread_id))
    from plugins.platforms.telegram.telegram_voice_forbidden import forget_voice_forbidden
    yield SimpleNamespace(bot=bot, file=file, send=send, home=tmp_path)
    forget_voice_forbidden()  # a refusal is remembered per bot and chat for the life of the process


def test_a_voice_bubble_is_confirmed_by_telegrams_own_answer(telegram) -> None:
    voice = telegram.file("line.ogg")
    telegram.bot.send_voice.return_value = _message(11, "voice", thread=9)
    result = telegram.send((voice, True), message="Here it is", thread_id="9")
    assert result["success"] and result["message_id"] == "11"
    assert result["media_receipts"] == [{"file": voice, "status": "sent", "kind": "voice", "message_id": "11",
                                         "chat_id": CHAT, "thread_id": "9", "bot_id": "42"}]


def test_a_refused_voice_note_reports_the_audio_file_it_became(telegram, monkeypatch) -> None:
    voice, mp3 = telegram.file("line.ogg"), telegram.file("line.mp3")
    telegram.bot.send_voice.side_effect = BadRequest("Voice_messages_forbidden")
    monkeypatch.setattr("plugins.platforms.telegram.telegram_voice_forbidden.transcode_to_mp3_async",
                        AsyncMock(return_value=mp3))
    result = telegram.send((voice, True))
    assert result["success"]
    (receipt,) = result["media_receipts"]
    assert (receipt["file"], receipt["status"], receipt["kind"], receipt["message_id"]) == (voice, "sent", "audio", "12")


def test_a_voice_upload_telegram_files_as_something_else_is_named_so(telegram) -> None:
    voice = telegram.file("line.ogg")
    telegram.bot.send_voice.return_value = _message(11, "document")
    assert telegram.send((voice, True))["media_receipts"][0]["kind"] == "document"


def test_a_lost_answer_is_unknown_and_names_no_message(telegram) -> None:
    voice = telegram.file("line.ogg")
    telegram.bot.send_voice.side_effect = TimedOut("Timed out")
    result = telegram.send((voice, True))
    assert result["success"] and "message_id" not in result  # unchanged: never an invitation to resend
    assert result["media_receipts"] == [{"file": voice, "status": "unknown"}]


def test_a_lost_answer_after_the_text_does_not_borrow_the_texts_message(telegram) -> None:
    voice = telegram.file("line.ogg")
    telegram.bot.send_voice.side_effect = TimedOut("Timed out")
    result = telegram.send((voice, True), message="Here it is")
    assert result["message_id"] == "7"  # the text bubble
    assert result["media_receipts"] == [{"file": voice, "status": "unknown"}]


def test_a_refused_file_and_a_missing_file_are_failed(telegram) -> None:
    refused, missing = telegram.file("line.ogg"), str(telegram.home / "gone.ogg")
    telegram.bot.send_voice.side_effect = BadRequest("file is too big")
    result = telegram.send((refused, True), (missing, True))
    assert result["error"] and not result.get("success")
    assert result["media_receipts"] == [{"file": refused, "status": "failed"}, {"file": missing, "status": "failed"}]


def test_a_dropped_topic_shows_in_the_receipt(telegram) -> None:
    voice = telegram.file("line.ogg")
    telegram.bot.send_voice.side_effect = [BadRequest("Message thread not found"), _message(11, "voice")]
    result = telegram.send((voice, True), thread_id="9")
    (receipt,) = result["media_receipts"]
    assert receipt["kind"] == "voice" and "thread_id" not in receipt


def test_every_file_gets_its_own_record_in_order(telegram) -> None:
    gif = telegram.file("a.gif")
    telegram.bot.send_photo.return_value = _message(13, "animation", document=object())  # Telegram fills in both
    files = [gif, telegram.file("b.mp4"), telegram.file("c.pdf"), telegram.file("d.mp3")]
    receipts = telegram.send(*((path, False) for path in files))["media_receipts"]
    assert [(r["file"], r["kind"], r["message_id"]) for r in receipts] == list(
        zip(files, ("animation", "video", "document", "audio"), ("13", "14", "15", "12")))


def test_text_alone_has_no_receipts(telegram) -> None:
    assert "media_receipts" not in telegram.send(message="hello")


@pytest.mark.parametrize(("raw", "success", "expected"), [
    (None, True, [("a", "sent", "photo"), ("b", "sent", "photo")]),
    ({"ambiguous": True}, True, [("a", "unknown", None), ("b", "unknown", None)]),
    ({"failed": [("a", "file not found")]}, True, [("a", "failed", None), ("b", "sent", "photo")]),
    ({"refused": ["b"]}, True, [("a", "sent", "photo")]),  # b is sent on its own and recorded there
    (None, False, [("a", "failed", None), ("b", "failed", None)]),
])
def test_an_album_names_no_message_and_guesses_nothing(raw, success, expected) -> None:
    from plugins.platforms.telegram.telegram_media_receipts import album_receipts
    receipts = album_receipts(["a", "b"], SimpleNamespace(raw_response=raw, success=success))
    assert [(r["file"], r["status"], r.get("kind")) for r in receipts] == expected
    assert not any("message_id" in r for r in receipts)


def test_the_documented_command_prints_the_receipt(telegram, monkeypatch, capsys) -> None:
    """``hermes send --json --to telegram:<chat>:<topic> "[[audio_as_voice]] MEDIA:<file>"``, credentials from the home."""
    from hermes_cli import send_cmd
    voice = telegram.file("line.ogg")
    (telegram.home / ".env").write_text("TELEGRAM_BOT_TOKEN=42:stub\n", encoding="utf-8")
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    telegram.bot.send_voice.return_value = _message(11, "voice", thread=9)
    with pytest.raises(SystemExit) as done:
        send_cmd.cmd_send(argparse.Namespace(to=f"telegram:{CHAT}:9", message=f"[[audio_as_voice]] MEDIA:{voice}", json=True))
    printed = capsys.readouterr().out
    assert done.value.code == 0
    (receipt,) = json.loads(printed)["media_receipts"]
    assert (receipt["status"], receipt["kind"], receipt["chat_id"], receipt["thread_id"]) == ("sent", "voice", CHAT, "9")
    assert "42:stub" not in printed
