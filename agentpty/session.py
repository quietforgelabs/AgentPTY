import errno
import os
import pty
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Dict, Optional, Sequence

from .hooks import HookEvent, HookEventStore
from .pty_runner import clean_pty_output, extract_turn_metadata


ASK_TIMEOUT_ENV = "AGENTPTY_ASK_TIMEOUT"
STARTUP_OUTPUT_TIMEOUT_ENV = "AGENTPTY_STARTUP_OUTPUT_TIMEOUT"
PRE_SEND_DRAIN_TIMEOUT_ENV = "AGENTPTY_PRE_SEND_DRAIN_TIMEOUT"
POST_HOOK_DRAIN_TIMEOUT_ENV = "AGENTPTY_POST_HOOK_DRAIN_TIMEOUT"
SUBMIT_DELAY_ENV = "AGENTPTY_SUBMIT_DELAY"
AUTO_TRUST_WORKSPACE_ENV = "AGENTPTY_AUTO_TRUST_WORKSPACE"
DEFAULT_ASK_TIMEOUT = 120.0
DEFAULT_STARTUP_OUTPUT_TIMEOUT = 2.0
DEFAULT_PRE_SEND_DRAIN_TIMEOUT = 0.75
DEFAULT_POST_HOOK_DRAIN_TIMEOUT = 0.5
DEFAULT_SUBMIT_DELAY = 0.05
OUTPUT_QUIET_PERIOD = 0.15
TERMINAL_HOOK_KINDS = {"stop", "stop_failure"}
TRUST_WORKSPACE_MARKERS = (
    "Quick safety check",
    "Yes, I trust this folder",
    "Enter to confirm",
)
TURN_STATUS_IDLE = "idle"
TURN_STATUS_RUNNING = "running"
TURN_STATUS_COMPLETED = "completed"
TURN_STATUS_TIMEOUT = "timeout"
TURN_STATUS_FAILED = "failed"
TURN_STATUS_NEEDS_RECOVERY = "needs_recovery"


class SessionBusyError(RuntimeError):
    pass


class SessionNeedsRecoveryError(RuntimeError):
    pass


@dataclass(frozen=True)
class InteractiveTurnResult:
    text: str
    raw: bytes
    event: Optional[HookEvent]
    returncode: Optional[int]
    duration_seconds: Optional[int] = None
    output_tokens: Optional[int] = None
    prompt_submitted: bool = False


@dataclass(frozen=True)
class SessionDebugSnapshot:
    raw_tail: str
    cleaned_tail: str
    buffer_bytes: int
    returncode: Optional[int]
    busy: bool = False
    needs_recovery: bool = False
    last_turn_status: str = TURN_STATUS_IDLE
    last_error: Optional[str] = None


class InteractivePtySession:
    def __init__(
        self,
        command: Sequence[str],
        *,
        session_id: str,
        events: HookEventStore,
        encoding: str = "utf-8",
        env: Optional[Dict[str, str]] = None,
    ) -> None:
        self.session_id = session_id
        self.events = events
        self.encoding = encoding
        self._master_fd, slave_fd = pty.openpty()
        self._process = subprocess.Popen(
            list(command),
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            close_fds=True,
            env=env,
        )
        os.close(slave_fd)

        self._buffer = bytearray()
        self._buffer_condition = threading.Condition()
        self._closed = False
        self._ask_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._needs_recovery = False
        self._last_turn_status = TURN_STATUS_IDLE
        self._last_error: Optional[str] = None
        self._auto_trust_attempted = False
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

    def ask(self, message: str, *, timeout: Optional[float] = None) -> InteractiveTurnResult:
        if not self._ask_lock.acquire(blocking=False):
            raise SessionBusyError(f"session is busy: {self.session_id}")

        try:
            if self._needs_recovery:
                error_message = (
                    f"session needs recovery after a timed out turn: {self.session_id}"
                )
                self._set_turn_status(TURN_STATUS_NEEDS_RECOVERY, error_message)
                raise SessionNeedsRecoveryError(error_message)

            self._set_turn_status(TURN_STATUS_RUNNING, None)
            if not self.is_alive():
                error_message = "interactive PTY process is not running"
                self._set_turn_status(TURN_STATUS_FAILED, error_message)
                raise RuntimeError(error_message)

            effective_timeout = _resolve_ask_timeout(timeout)
            self._wait_for_initial_output_if_needed(_resolve_startup_output_timeout())
            self._wait_for_quiet_output(
                OUTPUT_QUIET_PERIOD,
                max_wait=_resolve_pre_send_drain_timeout(),
            )
            if self._maybe_auto_trust_workspace():
                self._wait_for_quiet_output(
                    OUTPUT_QUIET_PERIOD,
                    max_wait=_resolve_pre_send_drain_timeout(),
                )
            self.events.clear(self.session_id)

            with self._buffer_condition:
                start = len(self._buffer)

            self._submit_message(message)
            event = self.events.wait(
                self.session_id,
                timeout=effective_timeout,
                kinds=TERMINAL_HOOK_KINDS,
            )
            if event is None:
                error_message = (
                    f"timed out waiting for hook for session {self.session_id!r}"
                )
                self._mark_needs_recovery(error_message)
                raise TimeoutError(error_message)

            self._wait_for_quiet_output(
                OUTPUT_QUIET_PERIOD,
                max_wait=_resolve_post_hook_drain_timeout(),
            )
            prompt_submit_event = self.events.wait(
                self.session_id,
                timeout=0,
                kinds={"prompt_submit"},
            )

            with self._buffer_condition:
                raw = bytes(self._buffer[start:])

            raw_text = raw.decode(self.encoding, errors="replace")
            text = clean_pty_output(raw_text)
            text = _remove_input_echo(text, message)
            metadata = extract_turn_metadata(raw_text)
            result = InteractiveTurnResult(
                text=text,
                raw=raw,
                event=event,
                returncode=self._process.poll(),
                duration_seconds=metadata.duration_seconds,
                output_tokens=metadata.output_tokens,
                prompt_submitted=prompt_submit_event is not None,
            )
            self._set_turn_status(TURN_STATUS_COMPLETED, None)
            return result
        except TimeoutError:
            raise
        except SessionNeedsRecoveryError:
            raise
        except Exception as error:
            self._set_turn_status(TURN_STATUS_FAILED, str(error))
            raise
        finally:
            self._ask_lock.release()

    def is_alive(self) -> bool:
        return self._process.poll() is None

    def returncode(self) -> Optional[int]:
        return self._process.poll()

    def _submit_message(self, message: str) -> None:
        message_text = _strip_trailing_submit(message)
        if message_text:
            os.write(self._master_fd, message_text.encode(self.encoding))
            time.sleep(_resolve_submit_delay())
        os.write(self._master_fd, b"\r")

    def _maybe_auto_trust_workspace(self) -> bool:
        if self._auto_trust_attempted or not _env_flag_enabled(AUTO_TRUST_WORKSPACE_ENV):
            return False

        self._auto_trust_attempted = True
        with self._buffer_condition:
            screen = bytes(self._buffer).decode(self.encoding, errors="replace")

        if all(marker in screen for marker in TRUST_WORKSPACE_MARKERS):
            os.write(self._master_fd, b"\r")
            return True

        return False

    def _set_turn_status(self, status: str, error: Optional[str]) -> None:
        with self._state_lock:
            self._last_turn_status = status
            self._last_error = error

    def _mark_needs_recovery(self, error: str) -> None:
        with self._state_lock:
            self._needs_recovery = True
            self._last_turn_status = TURN_STATUS_TIMEOUT
            self._last_error = error

    def debug_snapshot(self, *, tail_bytes: int = 12000) -> SessionDebugSnapshot:
        with self._buffer_condition:
            raw = bytes(self._buffer[-tail_bytes:])
            buffer_bytes = len(self._buffer)

        with self._state_lock:
            needs_recovery = self._needs_recovery
            last_turn_status = self._last_turn_status
            last_error = self._last_error

        raw_tail = raw.decode(self.encoding, errors="replace")
        return SessionDebugSnapshot(
            raw_tail=raw_tail,
            cleaned_tail=clean_pty_output(raw_tail),
            buffer_bytes=buffer_bytes,
            returncode=self._process.poll(),
            busy=self._ask_lock.locked(),
            needs_recovery=needs_recovery,
            last_turn_status=last_turn_status,
            last_error=last_error,
        )

    def close(self) -> None:
        if self._closed:
            return

        self._closed = True
        if self.is_alive():
            self._process.terminate()
            try:
                self._process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                self._process.kill()
                self._process.wait(timeout=1)

        try:
            os.close(self._master_fd)
        except OSError:
            pass

        self._reader.join(timeout=1)

    def _read_loop(self) -> None:
        while not self._closed:
            try:
                chunk = os.read(self._master_fd, 4096)
            except OSError as error:
                if error.errno == errno.EIO:
                    return
                if self._closed:
                    return
                raise

            if not chunk:
                return

            with self._buffer_condition:
                self._buffer.extend(chunk)
                self._buffer_condition.notify_all()

    def _wait_for_quiet_output(
        self,
        quiet_period: float,
        *,
        max_wait: Optional[float] = None,
    ) -> None:
        quiet_deadline = time.monotonic() + quiet_period
        max_deadline = None if max_wait is None else time.monotonic() + max_wait
        with self._buffer_condition:
            observed_length = len(self._buffer)
            while True:
                now = time.monotonic()
                quiet_remaining = quiet_deadline - now
                if quiet_remaining <= 0:
                    return

                wait_timeout = quiet_remaining
                if max_deadline is not None:
                    max_remaining = max_deadline - now
                    if max_remaining <= 0:
                        return
                    wait_timeout = min(wait_timeout, max_remaining)

                self._buffer_condition.wait(wait_timeout)
                current_length = len(self._buffer)
                if current_length != observed_length:
                    observed_length = current_length
                    quiet_deadline = time.monotonic() + quiet_period

    def _wait_for_initial_output_if_needed(self, timeout: float) -> None:
        with self._buffer_condition:
            if self._buffer:
                return

            deadline = time.monotonic() + timeout
            while not self._buffer:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                self._buffer_condition.wait(remaining)


def _strip_trailing_submit(message: str) -> str:
    if message.endswith("\r"):
        return message[:-1]
    return message


def _resolve_ask_timeout(timeout: Optional[float]) -> float:
    if timeout is not None:
        return float(timeout)

    configured = os.environ.get(ASK_TIMEOUT_ENV)
    if configured is None or configured == "":
        return DEFAULT_ASK_TIMEOUT

    return float(configured)


def _resolve_startup_output_timeout() -> float:
    configured = os.environ.get(STARTUP_OUTPUT_TIMEOUT_ENV)
    if configured is None or configured == "":
        return DEFAULT_STARTUP_OUTPUT_TIMEOUT

    return float(configured)


def _resolve_pre_send_drain_timeout() -> float:
    configured = os.environ.get(PRE_SEND_DRAIN_TIMEOUT_ENV)
    if configured is None or configured == "":
        return DEFAULT_PRE_SEND_DRAIN_TIMEOUT

    return float(configured)


def _resolve_post_hook_drain_timeout() -> float:
    configured = os.environ.get(POST_HOOK_DRAIN_TIMEOUT_ENV)
    if configured is None or configured == "":
        return DEFAULT_POST_HOOK_DRAIN_TIMEOUT

    return float(configured)


def _resolve_submit_delay() -> float:
    configured = os.environ.get(SUBMIT_DELAY_ENV)
    if configured is None or configured == "":
        return DEFAULT_SUBMIT_DELAY

    return float(configured)


def _env_flag_enabled(name: str) -> bool:
    value = os.environ.get(name, "")
    return value.lower() in {"1", "true", "yes", "on"}


def _remove_input_echo(text: str, message: str) -> str:
    normalized_message = message.rstrip("\n")
    lines = text.splitlines(keepends=True)
    if lines and lines[0].rstrip("\n") == normalized_message:
        return "".join(lines[1:])
    return text
