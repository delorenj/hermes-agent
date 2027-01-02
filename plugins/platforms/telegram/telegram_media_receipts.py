"""What Telegram confirmed for each file of a standalone send (``hermes send --json``, the
``send_message`` tool, standalone cron delivery): the result's ``media_receipts`` list.

A voice note can land as an audio file (the recipient refuses voice messages), outside its topic, or
without an answer, and the send still succeeds. So the kind, chat, topic and bot come from the Message
Telegram returned, never from the request, and a caller that needs a voice bubble checks for
``status == "sent"`` and ``kind == "voice"``."""

from __future__ import annotations

# ``animation`` before ``document``: Telegram fills in both for a GIF.
_KINDS = ("voice", "video_note", "audio", "animation", "video", "photo", "sticker", "document")


def sent_receipt(path: str, message) -> dict:
    """The record of a file Telegram answered for; a field it did not name is left out."""
    named = {
        "kind": next((kind for kind in _KINDS if getattr(message, kind, None)), None),
        "message_id": getattr(message, "message_id", None),
        "chat_id": getattr(getattr(message, "chat", None), "id", None),
        "thread_id": getattr(message, "message_thread_id", None),
        "bot_id": getattr(getattr(message, "from_user", None), "id", None),
    }
    return {"file": path, "status": "sent", **{key: str(value) for key, value in named.items() if value is not None}}


def unsent_receipt(path: str, *, maybe: bool = False) -> dict:
    """A file with no answer: ``unknown`` when Telegram may have it anyway, else ``failed``."""
    return {"file": path, "status": "unknown" if maybe else "failed"}


def album_receipts(paths: list[str], result) -> list[dict]:
    """One record per photo the album sender kept (a refused one is handed back and gets its own).
    Telegram answers for the album as a whole, so these name no message; after one lost answer it is
    not known which photos landed, so every photo that did not fail is ``unknown``."""
    detail = result.raw_response or {}
    failed, refused = {path for path, _ in detail.get("failed", ())}, set(detail.get("refused", ()))
    landed = {"status": "unknown"} if detail.get("ambiguous") else {"status": "sent", "kind": "photo"}
    return [unsent_receipt(path) if path in failed or not result.success else {"file": path, **landed}
            for path in paths if path not in refused]
