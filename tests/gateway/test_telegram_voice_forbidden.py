"""A recipient who restricts voice messages (Telegram Privacy -> Voice Messages) refuses every bot's
``sendVoice`` with VOICE_MESSAGES_FORBIDDEN. The voice reply must still arrive, as a playable MP3 via
``sendAudio``, instead of "Couldn't deliver the audio attachment."; later sends skip the doomed upload."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram.error import BadRequest

from gateway.config import PlatformConfig
from plugins.platforms.telegram import telegram_voice_forbidden as vf
import plugins.platforms.telegram.adapter as telegram_adapter
from plugins.platforms.telegram.adapter import TelegramAdapter

MP3_BYTES = b"ID3fake-mp3"


@pytest.fixture(autouse=True)
def _no_ffmpeg_needed(monkeypatch, tmp_path):
    """ffmpeg/ffprobe are stubbed: the transcode writes a stand-in MP3 the test can recognise."""
    vf.forget_voice_forbidden()
    made = []

    def fake_transcode(path, **_kw):
        out = tmp_path / f"voice_as_audio_{len(made)}.mp3"
        out.write_bytes(MP3_BYTES)
        made.append(out)
        return str(out)
    monkeypatch.setattr(vf, "transcode_to_mp3", fake_transcode)
    monkeypatch.setattr(telegram_adapter, "_probe_voice_duration_seconds", lambda _p: 1)
    monkeypatch.setattr(telegram_adapter, "audio_player_fields", lambda _p: {})
    yield
    vf.forget_voice_forbidden()


def _ogg(tmp_path):
    path = tmp_path / "tts_reply.ogg"
    path.write_bytes(b"OggS fake opus")
    return path


def _adapter():
    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="***"))
    adapter._bot = MagicMock()
    adapter._bot.token = "4242:secret"
    adapter._bot.send_voice = AsyncMock(side_effect=BadRequest("Voice_messages_forbidden"))
    uploads = []

    async def _send_audio(**kw):
        uploads.append(kw["audio"].read()[:3])
        return MagicMock(message_id=99)
    adapter._bot.send_audio = AsyncMock(side_effect=_send_audio)
    return adapter, uploads


def test_classifier_matches_ptb_and_raw_bot_api_texts():
    assert vf.is_voice_forbidden_error(BadRequest("Voice_messages_forbidden"))
    assert vf.is_voice_forbidden_error(Exception("Bad Request: VOICE_MESSAGES_FORBIDDEN"))
    assert not vf.is_voice_forbidden_error(BadRequest("Chat not found"))


def test_bot_key_is_the_token_prefix_never_the_secret():
    assert vf.bot_key_of(MagicMock(token="4242:secret")) == "4242"


def test_refusal_expires():
    vf.remember_voice_forbidden("b", "c", now=0.0)
    assert vf.voice_known_forbidden("b", "c", now=1.0)
    assert not vf.voice_known_forbidden("b", "other", now=1.0)
    assert not vf.voice_known_forbidden("other-bot", "c", now=1.0)
    assert not vf.voice_known_forbidden("b", "c", now=vf.FORBIDDEN_TTL_SECONDS + 1)


@pytest.mark.asyncio
async def test_forbidden_voice_note_is_delivered_as_an_mp3_audio_file(tmp_path):
    adapter, uploads = _adapter()

    result = await adapter.send_voice("123", str(_ogg(tmp_path)), is_voice=True)

    assert result.success is True and result.message_id == "99"
    assert adapter._bot.send_voice.await_count == 1
    assert adapter._bot.send_audio.await_count == 1
    assert uploads[0] == MP3_BYTES[:3]  # the MP3, not the refused Ogg
    assert not list(tmp_path.glob("voice_as_audio_*"))  # the temp MP3 is cleaned up


@pytest.mark.asyncio
async def test_a_remembered_refusal_skips_the_doomed_voice_upload(tmp_path):
    adapter, _ = _adapter()
    ogg = str(_ogg(tmp_path))
    await adapter.send_voice("123", ogg)
    await adapter.send_voice("123", ogg)
    assert adapter._bot.send_voice.await_count == 1  # second reply went straight to sendAudio
    assert adapter._bot.send_audio.await_count == 2

    adapter._bot.send_voice = AsyncMock(return_value=MagicMock(message_id=5))
    other = await adapter.send_voice("456", ogg)  # another chat still gets a voice bubble
    assert other.success is True and adapter._bot.send_voice.await_count == 1


@pytest.mark.asyncio
async def test_other_voice_errors_do_not_become_audio_files(tmp_path):
    adapter, _ = _adapter()
    adapter._bot.send_voice = AsyncMock(side_effect=BadRequest("Chat not found"))
    adapter._notify_media_delivery_failure = AsyncMock()

    result = await adapter.send_voice("123", str(_ogg(tmp_path)))

    assert result.success is False
    adapter._bot.send_audio.assert_not_awaited()
    assert not vf.voice_known_forbidden("4242", "123")


@pytest.mark.asyncio
async def test_standalone_sender_also_falls_back_to_audio(tmp_path):
    from plugins.platforms.telegram import standalone
    import plugins.platforms.telegram.adapter as _a  # standalone probes duration through the adapter

    bot = MagicMock()
    bot.token = "777:secret"
    bot.send_voice = AsyncMock(side_effect=BadRequest("Voice_messages_forbidden"))
    bot.send_audio = AsyncMock(return_value=MagicMock(message_id=3))

    msg = await standalone._telegram_send_one_media(
        bot, 123, str(_ogg(tmp_path)), True, caption=None, parse_mode=None, has_html=False,
        thread_kwargs={}, force_document=False)

    assert msg.message_id == 3
    assert bot.send_voice.await_count == 1 and bot.send_audio.await_count == 1
    assert vf.voice_known_forbidden("777", 123)


@pytest.mark.asyncio
async def test_cancelled_transcode_leaves_no_mp3_behind(tmp_path, monkeypatch):
    import asyncio
    import threading

    release = threading.Event()
    out = tmp_path / "late.mp3"

    def slow_transcode(path, **_kw):
        release.wait(5)
        out.write_bytes(MP3_BYTES)
        return str(out)
    monkeypatch.setattr(vf, "transcode_to_mp3", slow_transcode)
    task = asyncio.ensure_future(vf.transcode_to_mp3_async("in.ogg"))
    await asyncio.sleep(0.05)
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    for _ in range(100):
        await asyncio.sleep(0.01)
        if not out.exists():
            break
    assert not out.exists()
