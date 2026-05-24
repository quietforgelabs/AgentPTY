import os
import shlex
import threading
import uuid
from typing import Any, Dict, Optional, Sequence

from .hooks import HookEvent, HookEventStore
from .session import InteractivePtySession, InteractiveTurnResult


COMMAND_ENV = "AGENTPTY_COMMAND"
SESSION_ID_ENV = "AGENTPTY_SESSION_ID"
DEFAULT_COMMAND = ("claude",)


class SessionManager:
    def __init__(
        self,
        *,
        events: Optional[HookEventStore] = None,
        default_command: Optional[Sequence[str]] = None,
    ) -> None:
        self.events = events or HookEventStore()
        self.default_command = tuple(default_command or _command_from_env())
        self._sessions: Dict[str, InteractivePtySession] = {}
        self._lock = threading.RLock()

    def create_session(
        self,
        *,
        session_id: Optional[str] = None,
        command: Optional[Sequence[str]] = None,
    ) -> InteractivePtySession:
        normalized_session_id = session_id or uuid.uuid4().hex
        normalized_command = tuple(command or self.default_command)

        with self._lock:
            if normalized_session_id in self._sessions:
                raise ValueError(f"session already exists: {normalized_session_id}")

            session = InteractivePtySession(
                normalized_command,
                session_id=normalized_session_id,
                events=self.events,
                env=_child_env(normalized_session_id),
            )
            self._sessions[normalized_session_id] = session
            return session

    def get_or_create_session(
        self,
        *,
        session_id: Optional[str] = None,
        command: Optional[Sequence[str]] = None,
    ) -> InteractivePtySession:
        if session_id is None:
            return self.create_session(command=command)

        with self._lock:
            session = self._sessions.get(session_id)
            if session is not None:
                if command is not None:
                    raise ValueError(
                        f"session already exists: {session_id}; command cannot be changed"
                    )
                return session

        return self.create_session(session_id=session_id, command=command)

    def list_sessions(self) -> Sequence[InteractivePtySession]:
        with self._lock:
            return tuple(self._sessions.values())

    def get_session(self, session_id: str) -> InteractivePtySession:
        with self._lock:
            try:
                return self._sessions[session_id]
            except KeyError:
                raise KeyError(f"session not found: {session_id}") from None

    def ask(
        self,
        session_id: str,
        message: str,
        timeout: Optional[float] = None,
    ) -> InteractiveTurnResult:
        return self.get_session(session_id).ask(message, timeout=timeout)

    def ask_or_create(
        self,
        *,
        session_id: Optional[str],
        message: str,
        timeout: Optional[float] = None,
        command: Optional[Sequence[str]] = None,
    ) -> tuple:
        session = self.get_or_create_session(session_id=session_id, command=command)
        return session.session_id, session.ask(message, timeout=timeout)

    def close_session(self, session_id: str) -> Optional[InteractivePtySession]:
        with self._lock:
            session = self._sessions.pop(session_id, None)

        if session is not None:
            session.close()

        return session

    def publish_hook(
        self,
        session_id: str,
        kind: str,
        payload: Dict[str, Any],
    ) -> HookEvent:
        return self.events.publish(session_id, kind, payload)

    def recent_hooks(self, session_id: str) -> Sequence[HookEvent]:
        return self.events.recent(session_id)

    def close_all(self) -> None:
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()

        for session in sessions:
            session.close()


def _command_from_env() -> Sequence[str]:
    configured = os.environ.get(COMMAND_ENV)
    if configured:
        return tuple(shlex.split(configured))
    return DEFAULT_COMMAND


def _child_env(session_id: str) -> Dict[str, str]:
    env = os.environ.copy()
    env[SESSION_ID_ENV] = session_id
    return env
