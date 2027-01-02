"""Configured global context, with ordered fallback for derived editions."""
import hashlib
import logging
import re
from pathlib import Path

logger = logging.getLogger(__name__)
_MARKER = re.compile(r"^<!-- source-sha256: (.+) ([0-9a-f]{64}) -->$")


def build_global_instructions(entries, context_length=None):
    from agent.safe_worker_policy import safe_worker_enabled
    from tools.context import host_feature_enabled
    from agent import prompt_builder as pb

    if safe_worker_enabled() or not host_feature_enabled("context_files"):
        return ""
    if not isinstance(entries, list):
        logger.warning("Invalid global_instruction_files: expected a list")
        return ""
    sections = []
    for entry in entries:
        candidates = entry if isinstance(entry, list) else [entry]
        selected = False
        for candidate in candidates:
            if not isinstance(candidate, str) or not candidate.strip():
                continue
            path = Path(candidate).expanduser()
            content = pb._read_context_file(path)
            if not content:
                continue
            first = content.splitlines()[0]
            marker = _MARKER.fullmatch(first)
            if first.startswith("<!-- source-sha256:"):
                if not marker:
                    continue
                try:
                    digest = hashlib.sha256(Path(marker.group(1)).expanduser().read_bytes()).hexdigest()
                except OSError:
                    continue
                if digest != marker.group(2):
                    continue
            body = pb._scan_context_content(content, str(path), user_authored=True)
            sections.append(pb._truncate_content(body, str(path), context_length=context_length, read_path=str(path)))
            selected = True
            break
        if not selected:
            logger.warning("No usable global instruction file for configured entry %r", entry)
    return "# Global Instructions\n\n" + "\n\n".join(sections) if sections else ""
