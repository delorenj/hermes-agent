"""``hermes recording next``: one chat's next voice note reaches the agent as the original file, before
speech-to-text, and nobody else's does (FLUME-98)."""

import argparse
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from gateway import next_recording
from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run import GatewayRunner
from gateway.session_authority import SessionAuthority, admission_row, initialize_session_authority
from gateway.session_envelope import restore_native
from hermes_cli.subcommands.recording import build_recording_parser
from tests.waiting import async_wait_until

TAKE = b"OggS" + bytes(range(256)) * 8
ALICE, BOB = 111, 222


@pytest.fixture
def stt(monkeypatch):
    calls = []

    def transcribe(path, _model=None, _source=None):
        calls.append(path)
        return {"success": True, "transcript": "spoken words", "provider": "fake"}

    monkeypatch.setattr("speech.transcription.transcriber.transcribe_audio", transcribe)
    return calls


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    return tmp_path / "home"


def _voice_note(message_id, *, chat=ALICE, sender=ALICE, chat_type="private", data=TAKE):
    async def download():
        return bytearray(data)

    async def get_file():
        return SimpleNamespace(file_path="voice/file_1.oga", download_as_bytearray=download)

    return SimpleNamespace(
        message_id=message_id, text=None, caption=None, entities=[], caption_entities=[], message_thread_id=None,
        is_topic_message=False, chat=SimpleNamespace(id=chat, type=chat_type, title="G", full_name="A", is_forum=False),
        from_user=SimpleNamespace(id=sender, full_name="Someone", first_name="Someone", is_bot=False),
        reply_to_message=None, date=datetime.now(UTC), media_group_id=None, sticker=None, photo=None, video=None,
        video_note=None, audio=None, document=None, forum_topic_created=None,
        voice=SimpleNamespace(file_id=f"v{message_id}", file_unique_id=f"uv{message_id}", duration=2,
                              file_size=len(data), get_file=get_file))


def _bytes(path):
    return Path(path).read_bytes()


def _adapter(**extra):
    from plugins.platforms.telegram.adapter import TelegramAdapter
    adapter = TelegramAdapter(PlatformConfig(enabled=True, token="***", extra=extra))
    adapter._bot = SimpleNamespace(id=999, username="hermes_bot")
    adapter._is_callback_user_authorized = lambda *_a, **_k: True
    return adapter


class _Chat:
    """A Telegram chat wired to a real runner: a note goes in through the adapter's own handler, and
    comes out as the text its turn would read, prepared from the committed row."""

    def __init__(self, runner, adapter, authority):
        self.runner, self.adapter, self.authority = runner, adapter, authority

    def key(self, chat=ALICE, sender=ALICE):
        """The key the turn's terminal gets: the session store's, not the adapter's."""
        return self.runner._session_key_for_source(
            self.adapter.build_source(chat_id=str(chat), user_id=str(sender), chat_type="dm"))

    def _rows(self):
        return [admission_row(row) for sid in self.authority.sessions
                for row in self.authority.persistence.admissions.list(session_id=sid, pending_only=False)]

    async def send(self, message_id, **who):
        before = len(self._rows())
        await self.adapter._handle_media_message(
            SimpleNamespace(message=_voice_note(message_id, **who), update_id=message_id), SimpleNamespace())
        await async_wait_until(lambda: len(self._rows()) > before, timeout=10, what="the voice note admitted")
        event = restore_native(self._rows()[-1]["payload"], self.runner)
        text = await self.runner._prepare_inbound_message_text(event=event, source=event.source, history=[])
        return event, text


@pytest_asyncio.fixture
async def chat(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", f"{ALICE},{BOB}")
    monkeypatch.setattr(SessionAuthority, "_schedule", lambda self, ref: None)
    runner = GatewayRunner(GatewayConfig(sessions_dir=tmp_path / "sessions"))
    adapter = _adapter()
    adapter.gateway_runner, runner.adapters = runner, {Platform.TELEGRAM: adapter}
    authority = await initialize_session_authority(runner, profile_id="default", instance_id="next-recording")
    runner._wire_adapter_handlers(adapter)
    monkeypatch.setattr(adapter, "send", AsyncMock())
    yield _Chat(runner, adapter, authority)
    for task in list(adapter._background_tasks):
        task.cancel()
    authority.persistence.close()


@pytest.mark.asyncio
async def test_the_asked_for_note_arrives_whole_and_the_next_is_transcribed(chat, stt):
    next_recording.arm(chat.key(), str(ALICE))

    event, text = await chat.send(1)

    assert stt == []  # asked for the sound: nothing listened to it first
    assert next_recording.NOTE in text and "spoken words" not in text
    assert event.media_urls[0] in text
    assert _bytes(event.media_urls[0]) == TAKE

    _, text = await chat.send(2)

    assert len(stt) == 1 and "spoken words" in text and next_recording.NOTE not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["nothing asked", "another person", "another chat", "lapsed", "withdrawn"])
async def test_every_other_voice_note_is_transcribed(chat, stt, monkeypatch, case):
    if case == "another person":
        next_recording.arm(chat.key(), str(BOB))
    elif case == "another chat":
        next_recording.arm(chat.key(BOB, BOB), str(ALICE))
    elif case != "nothing asked":
        next_recording.arm(chat.key(), str(ALICE), minutes=5)
    if case == "withdrawn":
        assert next_recording.cancel(chat.key(), str(ALICE)) is True
    if case == "lapsed":
        real = time.time
        monkeypatch.setattr(next_recording, "time", SimpleNamespace(time=lambda: real() + 301))

    _, text = await chat.send(1)

    assert len(stt) == 1 and "spoken words" in text and next_recording.NOTE not in text


def _event(**fields):
    source = _adapter().build_source(chat_id=str(ALICE), user_id=str(ALICE), chat_type="dm")
    return MessageEvent(**{"text": "", "source": source, "message_id": "m", **fields})


@pytest.mark.parametrize("fields", [
    {"text": "ready when you are"},
    {"message_type": MessageType.AUDIO, "media_urls": ["/a/song.mp3"], "media_types": ["audio/mpeg"]},
    {"message_type": MessageType.VOICE, "media_urls": []},  # the download failed: there is no file to hand over
    {"message_type": MessageType.VOICE, "media_urls": ["/a/v.ogg"], "media_types": ["audio/ogg"], "internal": True},
], ids=["typed", "audio-file", "no-file", "internal"])
def test_only_a_voice_note_uses_the_request_up(fields):
    next_recording.arm("k", str(ALICE))
    event = _event(**fields)
    assert next_recording.claim(event, "k") is False
    assert next_recording.pending("k", str(ALICE)) is not None
    assert event.text == fields.get("text", "")


def test_a_caption_stays_under_the_note_and_a_broken_request_is_no_request(home):
    voice = {"message_type": MessageType.VOICE, "media_urls": ["/a/v.ogg"], "media_types": ["audio/ogg"]}
    next_recording.arm("k", str(ALICE))
    event = _event(text="take two", **voice)
    assert next_recording.claim(event, "k") is True
    assert event.text == f"{next_recording.NOTE}\n\ntake two" and event.message_type == MessageType.AUDIO

    next_recording.arm("k", str(ALICE))
    (request,) = (home / "state" / "next-recordings").iterdir()
    assert request.stat().st_mode & 0o777 == 0o600
    request.write_text("{")
    assert next_recording.claim(_event(**voice), "k") is False


@pytest.mark.asyncio
async def test_a_group_wake_word_check_never_listens_to_the_asked_for_note(tmp_path, stt):
    from gateway.platforms.helpers import spoken_mention_clips
    adapter = _adapter()
    source = adapter.build_source(chat_id="-100", user_id=str(ALICE), chat_type="group")
    clip = tmp_path / "gate.ogg"
    clip.write_bytes(TAKE)
    next_recording.arm(adapter._source_session_key(source), str(ALICE))

    clips = await spoken_mention_clips([str(clip)], [re.compile("hermes")], adapter=adapter, source=source)

    assert clips == [str(clip)] and stt == []
    assert next_recording.pending_for_source(adapter, source)  # the message that follows still claims it


@pytest.mark.asyncio
async def test_the_recording_answers_an_open_question_with_its_path(chat, stt):
    event = _event(message_type=MessageType.VOICE, media_urls=["/a/v.ogg"], media_types=["audio/ogg"])
    next_recording.arm("k", str(ALICE))
    next_recording.claim(event, "k")
    answer = await chat.runner._prepare_clarify_reply_text(event)
    assert "/a/v.ogg" in answer and next_recording.NOTE in answer and stt == []


def _run(*argv):
    parser = argparse.ArgumentParser()
    build_recording_parser(parser.add_subparsers())
    args = parser.parse_args(["recording", *argv])
    return args.func(args)


def test_the_command_asks_for_the_chat_it_runs_in(monkeypatch, capsys):
    monkeypatch.setenv("HERMES_SESSION_KEY", "agent:main:telegram:dm:111")
    monkeypatch.setenv("HERMES_SESSION_PLATFORM", "telegram")
    monkeypatch.setenv("HERMES_SESSION_USER_ID", "route")
    monkeypatch.setenv("HERMES_SESSION_ACTOR_ID", str(ALICE))  # a shared group's turn: its author, not its route

    assert _run("next", "--minutes", "30") == 0
    left = next_recording.pending("agent:main:telegram:dm:111", str(ALICE)) - time.time()
    assert 29 * 60 < left <= 30 * 60
    assert next_recording.pending("agent:main:telegram:dm:111", "route") is None
    assert _run("status") == 0 and "Waiting" in capsys.readouterr().out
    assert _run("cancel") == 0 and _run("cancel") == 0
    assert "Nothing to withdraw" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        _run("next", "--minutes", "61")


def test_the_command_refuses_a_terminal_that_belongs_to_no_chat(monkeypatch, capsys, home):
    for name in ("KEY", "USER_ID", "ACTOR_ID", "PLATFORM", "SOURCE"):
        monkeypatch.delenv(f"HERMES_SESSION_{name}", raising=False)
    assert _run("next") == 2
    assert "belongs to no chat" in capsys.readouterr().err
    assert not (home / "state" / "next-recordings").exists()
