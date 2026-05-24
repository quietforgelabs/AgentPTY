import errno
import os
import pty
import re
import select
import subprocess
import time
from dataclasses import dataclass
from typing import Optional, Sequence

from .hooks import HookEvent, HookEventStore


ANSI_PATTERN = re.compile(r"\x1b(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
OSC_PATTERN = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
TURN_STATUS_PATTERN = re.compile(
    r"\((?P<seconds>\d+)s\s*·\s*↓\s*(?P<tokens>[\d,]+)\s*tokens?\)"
)
CLAUDE_ANSWER_MARKER = "⏺"
CLAUDE_STATUS_PREFIXES = ("✳", "✶", "✻", "✽", "✢")


@dataclass(frozen=True)
class PtyRunResult:
    text: str
    raw: bytes
    event: Optional[HookEvent]
    returncode: Optional[int]


@dataclass(frozen=True)
class TurnMetadata:
    duration_seconds: Optional[int] = None
    output_tokens: Optional[int] = None


def clean_pty_output(raw: str) -> str:
    without_terminal_sequences = _strip_terminal_sequences(raw)
    normalized = without_terminal_sequences.replace("\r\n", "\n").replace("\r", "\n")
    claude_answer = _extract_claude_answer(normalized)
    if claude_answer is not None:
        return claude_answer
    return normalized


def extract_turn_metadata(raw: str) -> TurnMetadata:
    without_terminal_sequences = _strip_terminal_sequences(raw)
    matches = list(TURN_STATUS_PATTERN.finditer(without_terminal_sequences))
    if not matches:
        return TurnMetadata()

    match = matches[-1]
    tokens = int(match.group("tokens").replace(",", ""))
    return TurnMetadata(
        duration_seconds=int(match.group("seconds")),
        output_tokens=tokens,
    )


def _strip_terminal_sequences(raw: str) -> str:
    without_osc = OSC_PATTERN.sub("", raw)
    return ANSI_PATTERN.sub("", without_osc)


def _extract_claude_answer(text: str) -> Optional[str]:
    blocks = []
    current = []
    collecting = False

    for line in text.splitlines():
        marker_index = line.find(CLAUDE_ANSWER_MARKER)
        if marker_index != -1:
            if current:
                blocks.append(_format_answer_block(current))
                current = []

            collecting = True
            answer_line = line[marker_index + len(CLAUDE_ANSWER_MARKER) :].strip()
            if answer_line:
                current.append(answer_line)
            continue

        if not collecting:
            continue

        if _is_claude_answer_boundary(line):
            if current:
                blocks.append(_format_answer_block(current))
                current = []
            collecting = False
            continue

        current.append(line.rstrip())

    if current:
        blocks.append(_format_answer_block(current))

    cleaned_blocks = [block for block in blocks if block]
    if not cleaned_blocks:
        return None

    return "\n\n".join(cleaned_blocks)


def _is_claude_answer_boundary(line: str) -> bool:
    stripped = line.strip()
    if not stripped:
        return False

    if TURN_STATUS_PATTERN.search(stripped):
        return True

    if stripped.startswith(("❯", "⏵")):
        return True

    if stripped.startswith(CLAUDE_STATUS_PREFIXES):
        return True

    if len(stripped) > 3 and set(stripped) <= {"─"}:
        return True

    lowered = stripped.lower()
    return (
        "bypass permissions" in lowered
        or "esc to interrupt" in lowered
        or "/effort" in stripped
    )


def _format_answer_block(lines: Sequence[str]) -> str:
    trimmed = [line.rstrip() for line in lines]
    while trimmed and not trimmed[0].strip():
        trimmed.pop(0)
    while trimmed and not trimmed[-1].strip():
        trimmed.pop()
    return "\n".join(trimmed)


def run_command_until_hook(
    command: Sequence[str],
    *,
    session_id: str,
    events: HookEventStore,
    timeout: float = 30,
    encoding: str = "utf-8",
) -> PtyRunResult:
    master_fd, slave_fd = pty.openpty()
    process = subprocess.Popen(
        list(command),
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        close_fds=True,
    )
    os.close(slave_fd)

    chunks = []
    deadline = time.monotonic() + timeout

    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"timed out waiting for hook for session {session_id!r}")

            readable, _, _ = select.select([master_fd], [], [], min(0.05, remaining))
            if readable:
                try:
                    chunk = os.read(master_fd, 4096)
                except OSError as error:
                    if error.errno == errno.EIO:
                        break
                    raise

                if not chunk:
                    break
                chunks.append(chunk)

            event = events.wait(session_id, timeout=0)
            if event is not None:
                raw = b"".join(chunks)
                return PtyRunResult(
                    text=clean_pty_output(raw.decode(encoding, errors="replace")),
                    raw=raw,
                    event=event,
                    returncode=process.poll(),
                )

            if process.poll() is not None:
                raw = _drain_available(master_fd, chunks)
                return PtyRunResult(
                    text=clean_pty_output(raw.decode(encoding, errors="replace")),
                    raw=raw,
                    event=None,
                    returncode=process.returncode,
                )
    finally:
        _terminate_if_running(process)
        os.close(master_fd)

    raw = b"".join(chunks)
    return PtyRunResult(
        text=clean_pty_output(raw.decode(encoding, errors="replace")),
        raw=raw,
        event=None,
        returncode=process.poll(),
    )


def _drain_available(master_fd: int, chunks: list) -> bytes:
    while True:
        readable, _, _ = select.select([master_fd], [], [], 0)
        if not readable:
            return b"".join(chunks)

        try:
            chunk = os.read(master_fd, 4096)
        except OSError as error:
            if error.errno == errno.EIO:
                return b"".join(chunks)
            raise

        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)


def _terminate_if_running(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return

    process.terminate()
    try:
        process.wait(timeout=1)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=1)
