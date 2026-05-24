import sys
import threading
import time
import unittest
from unittest.mock import patch

from agentpty.hooks import HookEventStore
from agentpty.session import (
    InteractivePtySession,
    SessionBusyError,
    SessionNeedsRecoveryError,
)


MOCK_INTERACTIVE_COMMAND = [
    sys.executable,
    "-u",
    "-c",
    (
        "import sys\n"
        "print('ready', flush=True)\n"
        "turn = 0\n"
        "for line in sys.stdin:\n"
        "    turn += 1\n"
        "    print(f'response-{turn}:{line.strip()}', flush=True)\n"
    ),
]

RAW_ENTER_COMMAND = [
    sys.executable,
    "-u",
    "-c",
    (
        "import sys, termios, tty\n"
        "tty.setraw(sys.stdin.fileno())\n"
        "data = bytearray()\n"
        "while True:\n"
        "    char = sys.stdin.buffer.read(1)\n"
        "    if char == b'\\r':\n"
        "        break\n"
        "    data.extend(char)\n"
        "print('raw-response:' + data.decode(), flush=True)\n"
    ),
]

STARTUP_BANNER_COMMAND = [
    sys.executable,
    "-u",
    "-c",
    (
        "import sys, time\n"
        "print('startup-banner', flush=True)\n"
        "time.sleep(0.1)\n"
        "for line in sys.stdin:\n"
        "    print('answer:' + line.strip(), flush=True)\n"
    ),
]

DELAYED_STARTUP_BANNER_COMMAND = [
    sys.executable,
    "-u",
    "-c",
    (
        "import sys, time\n"
        "time.sleep(0.35)\n"
        "print('delayed-startup-banner', flush=True)\n"
        "for line in sys.stdin:\n"
        "    print('answer:' + line.strip(), flush=True)\n"
    ),
]

SLOW_RESPONSE_COMMAND = [
    sys.executable,
    "-u",
    "-c",
    (
        "import sys, time\n"
        "print('ready', flush=True)\n"
        "for line in sys.stdin:\n"
        "    time.sleep(0.2)\n"
        "    print('slow-answer:' + line.strip(), flush=True)\n"
    ),
]

CLAUDE_STATUS_COMMAND = [
    sys.executable,
    "-u",
    "-c",
    (
        "import sys\n"
        "print('ready', flush=True)\n"
        "for line in sys.stdin:\n"
        "    print('⏺answer:' + line.strip(), flush=True)\n"
        "    print('◌Meandering… (3s · ↓1 tokens)', flush=True)\n"
    ),
]

CONTINUOUS_STARTUP_OUTPUT_COMMAND = [
    sys.executable,
    "-u",
    "-c",
    (
        "import sys, threading, time\n"
        "print('ready', flush=True)\n"
        "def render():\n"
        "    while True:\n"
        "        print('startup spinner', flush=True)\n"
        "        time.sleep(0.05)\n"
        "threading.Thread(target=render, daemon=True).start()\n"
        "for line in sys.stdin:\n"
        "    print('⏺submitted:' + line.strip(), flush=True)\n"
        "    print('◌Meandering… (1s · ↓1 tokens)', flush=True)\n"
    ),
]

TRUST_WORKSPACE_COMMAND = [
    sys.executable,
    "-u",
    "-c",
    (
        "import sys, tty\n"
        "tty.setraw(sys.stdin.fileno())\n"
        "print('Quick safety check: Is this a project you created or one you trust?', flush=True)\n"
        "print('1. Yes, I trust this folder', flush=True)\n"
        "print('Enter to confirm · Esc to cancel', flush=True)\n"
        "first = sys.stdin.buffer.read(1)\n"
        "if first == b'\\r':\n"
        "    print('workspace trusted', flush=True)\n"
        "data = bytearray()\n"
        "while True:\n"
        "    char = sys.stdin.buffer.read(1)\n"
        "    if char == b'\\r':\n"
        "        print('⏺trusted-response:' + data.decode(), flush=True)\n"
        "        print('◌Meandering… (1s · ↓1 tokens)', flush=True)\n"
        "        data.clear()\n"
        "        continue\n"
        "    data.extend(char)\n"
    ),
]


class InteractivePtySessionTests(unittest.TestCase):
    def test_ask_reuses_process_and_returns_only_current_turn_output(self):
        store = HookEventStore()
        session = InteractivePtySession(
            MOCK_INTERACTIVE_COMMAND,
            session_id="session-live",
            events=store,
        )

        try:
            self._publish_stop_after(store, "session-live", 0.2)
            first = session.ask("first", timeout=2)

            self._publish_stop_after(store, "session-live", 0.2)
            second = session.ask("second", timeout=2)

            self.assertIsNone(first.returncode)
            self.assertIsNone(second.returncode)
            self.assertIn("response-1:first", first.text)
            self.assertIn("response-2:second", second.text)
            self.assertNotIn("response-1:first", second.text)
            self.assertTrue(session.is_alive())
        finally:
            session.close()

    def test_ask_removes_single_line_input_echo(self):
        store = HookEventStore()
        session = InteractivePtySession(
            MOCK_INTERACTIVE_COMMAND,
            session_id="session-echo",
            events=store,
        )

        try:
            self._publish_stop_after(store, "session-echo", 0.2)
            result = session.ask("echo me", timeout=2)

            self.assertNotIn("echo me", result.text.splitlines())
            self.assertIn("response-1:echo me", result.text)
        finally:
            session.close()

    def test_ask_raises_timeout_when_stop_hook_does_not_arrive(self):
        store = HookEventStore()
        session = InteractivePtySession(
            MOCK_INTERACTIVE_COMMAND,
            session_id="session-timeout",
            events=store,
        )

        try:
            with self.assertRaises(TimeoutError):
                session.ask("no hook", timeout=0.1)
        finally:
            session.close()

    def test_ask_rejects_concurrent_turn_on_same_session(self):
        store = HookEventStore()
        session = InteractivePtySession(
            SLOW_RESPONSE_COMMAND,
            session_id="session-busy",
            events=store,
        )
        result_holder = {}

        def ask_first() -> None:
            result_holder["result"] = session.ask("first", timeout=2)

        try:
            ask_thread = threading.Thread(target=ask_first)
            ask_thread.start()
            time.sleep(0.1)

            with self.assertRaises(SessionBusyError):
                session.ask("second", timeout=0.1)

            snapshot = session.debug_snapshot()
            self.assertTrue(snapshot.busy)
            self.assertEqual(snapshot.last_turn_status, "running")

            self._publish_stop_after(store, "session-busy", 0.2)
            ask_thread.join(timeout=3)

            self.assertIn("result", result_holder)
            self.assertIn("slow-answer:first", result_holder["result"].text)
        finally:
            session.close()

    def test_timeout_marks_session_as_needing_recovery(self):
        store = HookEventStore()
        session = InteractivePtySession(
            MOCK_INTERACTIVE_COMMAND,
            session_id="session-timeout-recovery",
            events=store,
        )

        try:
            with self.assertRaises(TimeoutError):
                session.ask("no hook", timeout=0.05)

            snapshot = session.debug_snapshot()
            self.assertFalse(snapshot.busy)
            self.assertTrue(snapshot.needs_recovery)
            self.assertEqual(snapshot.last_turn_status, "timeout")
            self.assertIn("timed out waiting for hook", snapshot.last_error)
        finally:
            session.close()

    def test_recovery_required_session_rejects_later_ask(self):
        store = HookEventStore()
        session = InteractivePtySession(
            MOCK_INTERACTIVE_COMMAND,
            session_id="session-needs-recovery",
            events=store,
        )

        try:
            with self.assertRaises(TimeoutError):
                session.ask("no hook", timeout=0.05)

            with self.assertRaises(SessionNeedsRecoveryError):
                session.ask("next turn", timeout=0.1)

            snapshot = session.debug_snapshot()
            self.assertTrue(snapshot.needs_recovery)
            self.assertEqual(snapshot.last_turn_status, "needs_recovery")
        finally:
            session.close()

    def test_ask_uses_env_default_timeout_when_timeout_is_omitted(self):
        store = HookEventStore()
        session = InteractivePtySession(
            MOCK_INTERACTIVE_COMMAND,
            session_id="session-env-timeout",
            events=store,
        )

        try:
            with patch.dict("os.environ", {"AGENTPTY_ASK_TIMEOUT": "0.01"}):
                self._publish_stop_after(store, "session-env-timeout", 0.5)
                with self.assertRaises(TimeoutError):
                    session.ask("uses env timeout")
        finally:
            session.close()

    def test_ask_timeout_parameter_overrides_env_default(self):
        store = HookEventStore()
        session = InteractivePtySession(
            MOCK_INTERACTIVE_COMMAND,
            session_id="session-override-timeout",
            events=store,
        )

        try:
            with patch.dict("os.environ", {"AGENTPTY_ASK_TIMEOUT": "0.05"}):
                self._publish_stop_after(store, "session-override-timeout", 0.2)
                result = session.ask("explicit timeout wins", timeout=1)

            self.assertIn("response-1:explicit timeout wins", result.text)
        finally:
            session.close()

    def test_ask_submits_enter_as_carriage_return_for_raw_tui(self):
        store = HookEventStore()
        session = InteractivePtySession(
            RAW_ENTER_COMMAND,
            session_id="session-raw-enter",
            events=store,
        )

        try:
            with patch.dict("os.environ", {"AGENTPTY_STARTUP_OUTPUT_TIMEOUT": "0"}):
                self._publish_stop_after(store, "session-raw-enter", 0.5)
                result = session.ask("raw input", timeout=2)

            self.assertIn("raw-response:raw input", result.text)
        finally:
            session.close()

    def test_ask_writes_message_and_submit_enter_separately(self):
        store = HookEventStore()
        session = InteractivePtySession(
            MOCK_INTERACTIVE_COMMAND,
            session_id="session-split-submit",
            events=store,
        )
        writes = []

        def record_write(fd: int, data: bytes) -> int:
            writes.append(data)
            return original_write(fd, data)

        original_write = __import__("os").write

        try:
            self._publish_stop_after(store, "session-split-submit", 0.5)
            with patch("agentpty.session.os.write", side_effect=record_write):
                result = session.ask("split submit", timeout=2)

            self.assertIn("response-1:split submit", result.text)
            self.assertGreaterEqual(len(writes), 2)
            self.assertEqual(writes[-2], b"split submit")
            self.assertEqual(writes[-1], b"\r")
        finally:
            session.close()

    def test_ask_does_not_include_startup_banner_in_first_turn(self):
        store = HookEventStore()
        session = InteractivePtySession(
            STARTUP_BANNER_COMMAND,
            session_id="session-startup",
            events=store,
        )

        try:
            self._publish_stop_after(store, "session-startup", 0.3)
            result = session.ask("first", timeout=2)

            self.assertNotIn("startup-banner", result.text)
            self.assertIn("answer:first", result.text)
        finally:
            session.close()

    def test_ask_waits_for_delayed_startup_banner_before_first_turn_cursor(self):
        store = HookEventStore()
        session = InteractivePtySession(
            DELAYED_STARTUP_BANNER_COMMAND,
            session_id="session-delayed-startup",
            events=store,
        )

        try:
            self._publish_stop_after(store, "session-delayed-startup", 0.7)
            result = session.ask("first", timeout=2)

            self.assertNotIn("delayed-startup-banner", result.text)
            self.assertIn("answer:first", result.text)
        finally:
            session.close()

    def test_ask_ignores_stale_stop_events_from_previous_turns(self):
        store = HookEventStore()
        session = InteractivePtySession(
            SLOW_RESPONSE_COMMAND,
            session_id="session-stale-hook",
            events=store,
        )

        try:
            store.publish("session-stale-hook", "stop", {"session_id": "session-stale-hook"})
            self._publish_stop_after(store, "session-stale-hook", 0.5)
            result = session.ask("fresh", timeout=2)

            self.assertIn("slow-answer:fresh", result.text)
        finally:
            session.close()

    def test_ask_returns_turn_duration_and_output_tokens_from_status_suffix(self):
        store = HookEventStore()
        session = InteractivePtySession(
            CLAUDE_STATUS_COMMAND,
            session_id="session-turn-metadata",
            events=store,
        )

        try:
            self._publish_stop_after(store, "session-turn-metadata", 0.2)
            result = session.ask("metadata", timeout=2)

            self.assertEqual(result.text, "answer:metadata")
            self.assertEqual(result.duration_seconds, 3)
            self.assertEqual(result.output_tokens, 1)
        finally:
            session.close()

    def test_ask_sends_input_even_when_startup_output_never_gets_quiet(self):
        store = HookEventStore()
        session = InteractivePtySession(
            CONTINUOUS_STARTUP_OUTPUT_COMMAND,
            session_id="session-continuous-startup",
            events=store,
        )
        result_holder = {}

        def ask() -> None:
            result_holder["result"] = session.ask("submit me", timeout=2)

        try:
            ask_thread = threading.Thread(target=ask)
            ask_thread.start()
            self._publish_stop_after(store, "session-continuous-startup", 0.8)
            ask_thread.join(timeout=2)

            self.assertIn("result", result_holder)
            self.assertEqual(result_holder["result"].text, "submitted:submit me")
        finally:
            session.close()

    def test_ask_auto_trusts_workspace_prompt_when_enabled(self):
        store = HookEventStore()
        session = InteractivePtySession(
            TRUST_WORKSPACE_COMMAND,
            session_id="session-auto-trust",
            events=store,
        )

        try:
            with patch.dict("os.environ", {"AGENTPTY_AUTO_TRUST_WORKSPACE": "true"}):
                self._publish_stop_after(store, "session-auto-trust", 0.7)
                result = session.ask("after trust", timeout=2)

            self.assertEqual(result.text, "trusted-response:after trust")
        finally:
            session.close()

    def _publish_stop_after(
        self,
        store: HookEventStore,
        session_id: str,
        delay: float,
    ) -> None:
        def publish() -> None:
            time.sleep(delay)
            store.publish(session_id, "stop", {"session_id": session_id})

        threading.Thread(target=publish, daemon=True).start()


if __name__ == "__main__":
    unittest.main()
