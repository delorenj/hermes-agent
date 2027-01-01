"""``hermes recording`` — ask for the next voice note in this chat as the original file.

Run by a skill from a messaging chat's terminal; the gateway tells the child process which chat and
which person the turn belongs to, so the command takes neither as an argument and cannot reach
another conversation. What happens to the recording is in :mod:`gateway.next_recording`.
"""

from __future__ import annotations

import argparse
import sys
import time


def _clock(expires: float) -> str:
    return time.strftime("%H:%M", time.localtime(expires))


def cmd_recording(args: argparse.Namespace) -> int:
    from gateway import next_recording
    from gateway.session_context import get_session_env, session_is_messaging_surface

    session_key = get_session_env("HERMES_SESSION_KEY", "")
    sender = get_session_env("HERMES_SESSION_ACTOR_ID", "") or get_session_env("HERMES_SESSION_USER_ID", "")
    if not session_key or not sender or not session_is_messaging_surface():
        print("hermes recording works from inside a messaging chat (Telegram, WhatsApp, ...): it asks for "
              "the next voice note of the person who sent this turn. This terminal belongs to no chat.",
              file=sys.stderr)
        return 2

    if args.recording_command == "cancel":
        withdrawn = next_recording.cancel(session_key, sender)
        print("Withdrawn. Voice notes here are transcribed as usual." if withdrawn
              else "Nothing to withdraw: no recording was asked for here.")
        return 0
    if args.recording_command == "status":
        expires = next_recording.pending(session_key, sender)
        print(f"Waiting for the next voice note, until {_clock(expires)}." if expires
              else "No recording asked for. Voice notes here are transcribed as usual.")
        return 0

    expires = next_recording.arm(session_key, sender, args.minutes)
    print(f"The next voice note from this person in this chat arrives as the original file, not transcribed "
          f"(until {_clock(expires)}).\n"
          "Ask for the recording now and end the turn. The file's path comes with the message that carries it.")
    return 0


def _minutes(value: str) -> int:
    from gateway.next_recording import MAX_MINUTES
    try:
        minutes = int(value)
    except ValueError:
        minutes = 0
    if not 1 <= minutes <= MAX_MINUTES:
        raise argparse.ArgumentTypeError(f"give whole minutes from 1 to {MAX_MINUTES}")
    return minutes


def build_recording_parser(subparsers) -> None:
    """Attach the ``recording`` subcommand to ``subparsers``."""
    from gateway.next_recording import DEFAULT_MINUTES, MAX_MINUTES

    parser = subparsers.add_parser(
        "recording", help="Ask for the next voice note in this chat as the original file",
        description="For skills that need the sound itself. Speech-to-text stays on for every other "
            "message: only one voice note, from the person who sent this turn, in this chat, is handed "
            "over as the original file.")
    commands = parser.add_subparsers(dest="recording_command", required=True)
    ask = commands.add_parser("next", help="Ask for the next voice note")
    ask.add_argument("--minutes", type=_minutes, default=DEFAULT_MINUTES,
                     help=f"How long the request stands (default {DEFAULT_MINUTES}, at most {MAX_MINUTES})")
    commands.add_parser("status", help="Is a recording still being waited for?")
    commands.add_parser("cancel", help="Withdraw the request")
    parser.set_defaults(func=cmd_recording)
