"""One chat's next voice note, handed over as the original file instead of a transcript.

Some skills need the sound itself: cloning a voice, checking a recording, judging a performance.
Speech-to-text is on for the whole gateway and runs before the agent sees anything, and turning it
off would change every other conversation. So a skill asks for one recording, from inside the chat
it is working in, with ``hermes recording next``. The next voice note the same person sends in the
same chat then reaches the agent like an attached audio file: same bytes, no transcript, its path in
the message. Only that one. Everything else is transcribed as before.

A request is one small file under ``<hermes root>/state/next-recordings/``, named by a hash of the
chat and the person, holding only the time it expires. The command runs in a child process of any
profile while the gateway reads it in another, so the store is the root's, not a profile's. Claiming
a request deletes its file, which is what makes it good for exactly one recording.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from hermes_constants import get_default_hermes_root
from utils.files import atomic_json_write

if TYPE_CHECKING:
    from gateway.platforms.event import MessageEvent

logger = logging.getLogger(__name__)

DEFAULT_MINUTES = 10
MAX_MINUTES = 60

NOTE = ('[This is the recording asked for with "hermes recording next": the original file as it was sent. '
        "It was not transcribed.]")


def _folder() -> Path:
    return get_default_hermes_root() / "state" / "next-recordings"


def _request_path(session_key: str, sender: str) -> Path:
    return _folder() / (hashlib.sha256(f"{session_key}\0{sender}".encode()).hexdigest() + ".json")


def _expires_at(path: Path) -> float:
    """When the request at *path* lapses; 0 when there is none or it cannot be read, so a broken
    file means the voice note is transcribed as usual."""
    try:
        return float(json.loads(path.read_text(encoding="utf-8"))["expires_at"])
    except (OSError, ValueError, KeyError, TypeError):
        return 0.0


def arm(session_key: str, sender: str, minutes: float = DEFAULT_MINUTES) -> float:
    """Ask for *sender*'s next voice note in this chat; returns when the request lapses. Asking
    again replaces the earlier request, and lapsed requests from any chat are swept."""
    now = time.time()
    folder = _folder()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    for old in folder.glob("*.json"):
        if _expires_at(old) <= now:
            old.unlink(missing_ok=True)
    expires = now + min(max(minutes, 1), MAX_MINUTES) * 60
    atomic_json_write(_request_path(session_key, sender), {"expires_at": expires}, mode=0o600)
    return expires


def cancel(session_key: str, sender: str) -> bool:
    """Withdraw the request; False when there was none."""
    try:
        _request_path(session_key, sender).unlink()
    except FileNotFoundError:
        return False
    return True


def pending(session_key: str, sender: Optional[str]) -> Optional[float]:
    """When the open request for this chat and person lapses, or None."""
    if not session_key or not sender:
        return None
    expires = _expires_at(_request_path(session_key, str(sender)))
    return expires if expires > time.time() else None


def pending_for_source(adapter: Any, source: Any) -> bool:
    """:func:`pending` for a gate that runs before the message has a session key."""
    sender = getattr(source, "user_id", None)
    if adapter is None or not sender or not _folder().is_dir():
        return False
    return pending(adapter._source_session_key(source), sender) is not None


def claim(event: MessageEvent, session_key: str) -> bool:
    """Hand *event* over untranscribed when it is the voice note this chat asked for. A claimed note
    becomes an audio attachment, the one kind of sound no turn path transcribes; True when claimed."""
    from gateway.platforms.event import MessageType
    from gateway.run import _event_media_is_stt_input
    if event.internal or event.message_type != MessageType.VOICE:
        return False
    if not any(_event_media_is_stt_input(event, i) for i in range(len(event.media_urls or []))):
        return False
    sender = event.sender_id()
    if pending(session_key, sender) is None or not cancel(session_key, str(sender)):
        return False  # lapsed, or another note of the same burst took it first
    event.message_type = MessageType.AUDIO
    event.text = f"{NOTE}\n\n{event.text}" if event.text else NOTE
    logger.info("Voice note %s handed over untranscribed: this chat asked for the recording", event.message_id)
    return True
