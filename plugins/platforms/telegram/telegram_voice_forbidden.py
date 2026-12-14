"""Voice notes to a recipient who refuses them: resend as a playable audio file.

A Telegram user can restrict who may send them voice messages (Settings -> Privacy and Security ->
Voice Messages). A bot is never a contact, so every ``sendVoice`` to that user fails with
``Bad Request: VOICE_MESSAGES_FORBIDDEN``, while ``sendAudio`` (an MP3 with a play button) is not a
voice message and still delivers. Without this, every auto-TTS reply and every ``[[audio_as_voice]]``
MEDIA file to such a user ended as "Couldn't deliver the audio attachment."

The refusal is remembered per (bot, chat) for a while, so later sends go straight to ``sendAudio``
instead of paying a doomed upload first. It expires, so a user who lifts the restriction gets voice
bubbles again without a gateway restart.
"""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time
from typing import Optional

logger = logging.getLogger(__name__)

VOICE_FORBIDDEN_MARKER = "voice_messages_forbidden"
# How long a refusal is trusted before a voice bubble is tried again (privacy settings rarely change).
FORBIDDEN_TTL_SECONDS = 6 * 3600
VOICE_REPLY_TITLE = "Voice reply"

_lock = threading.Lock()
_forbidden: dict[tuple[str, str], float] = {}


def is_voice_forbidden_error(error: BaseException) -> bool:
    """True for Telegram's refusal of a voice note by the recipient's privacy settings."""
    return VOICE_FORBIDDEN_MARKER in str(error).lower().replace(" ", "_")


def bot_key_of(bot: object) -> str:
    """The bot's numeric id (the token's prefix, so no get_me is needed): privacy exceptions are per bot.
    Never the token itself."""
    token = str(getattr(bot, "token", "") or "")
    return token.split(":", 1)[0] if ":" in token else str(id(bot))


def _key(bot_key: object, chat_id: object) -> tuple[str, str]:
    return str(bot_key or ""), str(chat_id)


def remember_voice_forbidden(bot_key: object, chat_id: object, *, now: Optional[float] = None) -> None:
    with _lock:
        _forbidden[_key(bot_key, chat_id)] = (time.monotonic() if now is None else now) + FORBIDDEN_TTL_SECONDS


def voice_known_forbidden(bot_key: object, chat_id: object, *, now: Optional[float] = None) -> bool:
    key = _key(bot_key, chat_id)
    with _lock:
        expires = _forbidden.get(key)
        if expires is None:
            return False
        if (time.monotonic() if now is None else now) >= expires:
            _forbidden.pop(key, None)
            return False
        return True


def forget_voice_forbidden() -> None:
    """Test seam: drop every remembered refusal."""
    with _lock:
        _forbidden.clear()


async def transcode_to_mp3_async(path: str) -> Optional[str]:
    """``transcode_to_mp3`` off the loop. A send cancelled mid-transcode cannot stop the ffmpeg thread,
    so the MP3 it still produces is deleted when it lands instead of leaking into the temp dir."""
    import asyncio

    task = asyncio.ensure_future(asyncio.to_thread(transcode_to_mp3, path))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        def _discard(done) -> None:
            if not done.cancelled() and done.exception() is None and done.result():
                with contextlib.suppress(OSError):
                    os.unlink(done.result())
        task.add_done_callback(_discard)
        raise


def transcode_to_mp3(path: str, *, title: str = VOICE_REPLY_TITLE, timeout: int = 60) -> Optional[str]:
    """Best-effort ffmpeg transcode to a tagged MP3 that ``sendAudio`` accepts: a NEW temp file the
    caller deletes, or None when ffmpeg is missing or fails. Blocking: run it in ``asyncio.to_thread``."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        logger.warning("[Telegram] ffmpeg not found: cannot turn a refused voice note into an audio file")
        return None
    fd, mp3_path = tempfile.mkstemp(prefix="voice_as_audio_", suffix=".mp3")
    os.close(fd)
    try:
        result = subprocess.run(
            [ffmpeg, "-v", "error", "-y", "-i", str(path), "-vn", "-ac", "1",
             "-codec:a", "libmp3lame", "-q:a", "4", "-metadata", f"title={title}", "-f", "mp3", mp3_path],
            capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL, check=False)
        if result.returncode == 0 and os.path.getsize(mp3_path) > 0:
            return mp3_path
        logger.warning("[Telegram] ffmpeg MP3 transcode of %s failed (returncode=%s): %s",
                       os.path.basename(str(path)), result.returncode,
                       (result.stderr or b"").decode("utf-8", errors="replace")[:300])
    except Exception:
        logger.warning("[Telegram] MP3 transcode failed for %s", os.path.basename(str(path)), exc_info=True)
    with contextlib.suppress(OSError):
        os.unlink(mp3_path)
    return None
