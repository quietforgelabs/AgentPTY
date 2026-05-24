import json
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Sequence, Set


DEFAULT_HOOK_HISTORY_LIMIT = 20


@dataclass(frozen=True)
class HookEvent:
    session_id: str
    kind: str
    payload: Dict[str, Any]
    received_at: float


class HookEventStore:
    def __init__(self, *, history_limit: int = DEFAULT_HOOK_HISTORY_LIMIT) -> None:
        self._condition = threading.Condition()
        self._events: Dict[str, List[HookEvent]] = {}
        self._history: Dict[str, List[HookEvent]] = {}
        self._history_limit = max(1, int(history_limit))

    def publish(self, session_id: str, kind: str, payload: Dict[str, Any]) -> HookEvent:
        normalized_session_id = session_id or "unknown"
        event = HookEvent(
            session_id=normalized_session_id,
            kind=kind,
            payload=dict(payload),
            received_at=time.time(),
        )

        with self._condition:
            self._events.setdefault(normalized_session_id, []).append(event)
            history = self._history.setdefault(normalized_session_id, [])
            history.append(event)
            if len(history) > self._history_limit:
                del history[:-self._history_limit]
            self._condition.notify_all()

        return event

    def wait(
        self,
        session_id: str,
        timeout: Optional[float] = None,
        *,
        kinds: Optional[Set[str]] = None,
    ) -> Optional[HookEvent]:
        normalized_session_id = session_id or "unknown"
        deadline = None if timeout is None else time.monotonic() + timeout

        with self._condition:
            while True:
                event = self._pop_first_matching(normalized_session_id, kinds)
                if event is not None:
                    return event

                if timeout == 0:
                    return None

                wait_timeout = None
                if deadline is not None:
                    wait_timeout = deadline - time.monotonic()
                    if wait_timeout <= 0:
                        return None

                self._condition.wait(wait_timeout)

    def clear(self, session_id: str) -> int:
        normalized_session_id = session_id or "unknown"
        with self._condition:
            events = self._events.pop(normalized_session_id, [])
        return len(events)

    def recent(self, session_id: str, *, limit: Optional[int] = None) -> Sequence[HookEvent]:
        normalized_session_id = session_id or "unknown"
        with self._condition:
            events = tuple(self._history.get(normalized_session_id, ()))

        if limit is None:
            return events

        normalized_limit = max(0, int(limit))
        if normalized_limit == 0:
            return ()
        return events[-normalized_limit:]

    def _pop_first_matching(
        self,
        session_id: str,
        kinds: Optional[Set[str]],
    ) -> Optional[HookEvent]:
        events = self._events.get(session_id)
        if not events:
            return None

        if kinds is None:
            return events.pop(0)

        for index, event in enumerate(events):
            if event.kind in kinds:
                return events.pop(index)

        return None


def start_hook_server(
    *,
    store: HookEventStore,
    host: str = "127.0.0.1",
    port: int = 0,
) -> ThreadingHTTPServer:
    class HookRequestHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            kind = _kind_from_path(self.path)
            if kind is None:
                self.send_response(404)
                self.end_headers()
                return

            try:
                content_length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(content_length)
                payload = json.loads(body.decode("utf-8") or "{}")
            except (TypeError, ValueError, json.JSONDecodeError):
                self.send_response(400)
                self.end_headers()
                return

            if not isinstance(payload, dict):
                self.send_response(400)
                self.end_headers()
                return

            session_id = str(payload.get("session_id") or "unknown")
            store.publish(session_id, kind, payload)
            self.send_response(204)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = ThreadingHTTPServer((host, port), HookRequestHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    setattr(server, "thread", thread)
    thread.start()
    return server


def _kind_from_path(path: str) -> Optional[str]:
    if path == "/hooks/claude-stop":
        return "stop"
    if path == "/hooks/claude-stop-failure":
        return "stop_failure"
    if path == "/hooks/claude-prompt-submit":
        return "prompt_submit"
    return None
