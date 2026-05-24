import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

from agentpty.hooks import HookEventStore, start_hook_server
from agentpty.pty_runner import clean_pty_output, extract_turn_metadata, run_command_until_hook


class HookServerTests(unittest.TestCase):
    def test_store_keeps_recent_hook_history_after_wait_consumes_queue(self):
        store = HookEventStore()
        store.publish("session-a", "prompt_submit", {"session_id": "session-a"})
        store.publish("session-a", "stop", {"session_id": "session-a"})

        consumed = store.wait("session-a", timeout=0, kinds={"stop"})

        self.assertIsNotNone(consumed)
        history = store.recent("session-a")
        self.assertEqual([event.kind for event in history], ["prompt_submit", "stop"])

    def test_store_trims_hook_history_to_configured_limit(self):
        store = HookEventStore(history_limit=2)
        store.publish("session-a", "prompt_submit", {"index": 1})
        store.publish("session-a", "stop", {"index": 2})
        store.publish("session-a", "stop_failure", {"index": 3})

        history = store.recent("session-a")

        self.assertEqual([event.kind for event in history], ["stop", "stop_failure"])
        self.assertEqual([event.payload["index"] for event in history], [2, 3])

    def test_http_stop_hook_wakes_waiter_by_session_id(self):
        store = HookEventStore()
        server = start_hook_server(store=store, host="127.0.0.1", port=0)

        try:
            host, port = server.server_address
            url = f"http://{host}:{port}/hooks/claude-stop"
            payload = {
                "session_id": "session-a",
                "last_assistant_message": "answer is complete",
            }
            request = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )

            with urllib.request.urlopen(request, timeout=2) as response:
                self.assertEqual(response.status, 204)

            event = store.wait("session-a", timeout=1)

            self.assertIsNotNone(event)
            self.assertEqual(event.kind, "stop")
            self.assertEqual(event.payload["last_assistant_message"], "answer is complete")
        finally:
            server.shutdown()
            server.server_close()

    def test_http_prompt_submit_hook_publishes_prompt_submit_event(self):
        store = HookEventStore()
        server = start_hook_server(store=store, host="127.0.0.1", port=0)

        try:
            host, port = server.server_address
            url = f"http://{host}:{port}/hooks/claude-prompt-submit"
            payload = {
                "session_id": "session-a",
                "prompt": "hello",
            }
            request = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )

            with urllib.request.urlopen(request, timeout=2) as response:
                self.assertEqual(response.status, 204)

            event = store.wait("session-a", timeout=1)

            self.assertIsNotNone(event)
            self.assertEqual(event.kind, "prompt_submit")
            self.assertEqual(event.payload["prompt"], "hello")
        finally:
            server.shutdown()
            server.server_close()

    def test_wait_can_ignore_prompt_submit_until_stop_arrives(self):
        store = HookEventStore()
        store.publish("session-a", "prompt_submit", {"session_id": "session-a"})

        self.assertIsNone(store.wait("session-a", timeout=0, kinds={"stop", "stop_failure"}))

        store.publish("session-a", "stop", {"session_id": "session-a"})
        event = store.wait("session-a", timeout=1, kinds={"stop", "stop_failure"})

        self.assertIsNotNone(event)
        self.assertEqual(event.kind, "stop")
        prompt_event = store.wait("session-a", timeout=0, kinds={"prompt_submit"})
        self.assertIsNotNone(prompt_event)
        self.assertEqual(prompt_event.kind, "prompt_submit")


class PtyRunnerTests(unittest.TestCase):
    def test_pty_reader_returns_when_stop_hook_arrives(self):
        store = HookEventStore()
        command = [
            sys.executable,
            "-c",
            (
                "import sys, time; "
                "print('assistant answer', flush=True); "
                "time.sleep(5); "
                "print('late output', flush=True)"
            ),
        ]

        def publish_stop():
            time.sleep(0.2)
            store.publish("session-pty", "stop", {"session_id": "session-pty"})

        sender = threading.Thread(target=publish_stop, daemon=True)
        sender.start()

        result = run_command_until_hook(
            command,
            session_id="session-pty",
            events=store,
            timeout=2,
        )

        sender.join(timeout=1)
        self.assertEqual(result.event.kind, "stop")
        self.assertIn("assistant answer", result.text)
        self.assertNotIn("late output", result.text)

    def test_clean_pty_output_strips_ansi_and_normalizes_newlines(self):
        raw = "\x1b[31mHello\x1b[0m\r\n> prompt\r\n"

        self.assertEqual(clean_pty_output(raw), "Hello\n> prompt\n")

    def test_clean_pty_output_extracts_claude_answer_from_tui_noise(self):
        raw = (
            "\x1b]0;⠂ Claude Code\x07\n"
            "❯ 안녕. 한 문장으로 답해줘.\n"
            "✢ Hashing…\n"
            "────────────────────────────────────────────────────────────────────────────────\n"
            "⏺안녕하세요, 무엇을 도와드릴까요?\n"
            "✶ Hashing… (2s · ↓ 2 tokens)\n"
            "❯  \n"
            "⏵⏵bypass permissions on (shift+tab to cycle) · esc to interrupt\n"
        )

        self.assertEqual(clean_pty_output(raw), "안녕하세요, 무엇을 도와드릴까요?")

    def test_clean_pty_output_stops_answer_at_spinner_status_line(self):
        raw = (
            "⏺첫 줄입니다.\n"
            "둘째 줄입니다.\n"
            "\n"
            "✽Shenaniganing\n"
            "❯  \n"
        )

        self.assertEqual(clean_pty_output(raw), "첫 줄입니다.\n둘째 줄입니다.")

    def test_clean_pty_output_stops_at_duration_token_status_suffix(self):
        raw = (
            "⏺첫 줄입니다.\n"
            "둘째 줄입니다.\n"
            "\n"
            "◌Meandering… (3s · ↓1 tokens)\n"
            "❯  \n"
        )

        self.assertEqual(clean_pty_output(raw), "첫 줄입니다.\n둘째 줄입니다.")

    def test_extract_turn_metadata_reads_last_duration_and_token_status(self):
        raw = (
            "✶ Hashing… (2s · ↓ 2 tokens)\n"
            "⏺안녕하세요.\n"
            "◌Meandering… (3s · ↓1 tokens)\n"
        )

        metadata = extract_turn_metadata(raw)

        self.assertEqual(metadata.duration_seconds, 3)
        self.assertEqual(metadata.output_tokens, 1)

    def test_clean_pty_output_joins_multiple_claude_answer_blocks(self):
        raw = (
            "⏺첫 번째 답변입니다.\n"
            "◌Meandering… (1s · ↓ 1 token)\n"
            "⏺두 번째 답변입니다.\n"
            "❯  \n"
        )

        self.assertEqual(
            clean_pty_output(raw),
            "첫 번째 답변입니다.\n\n두 번째 답변입니다.",
        )

    def test_clean_pty_output_keeps_readable_fallback_without_answer_marker(self):
        raw = "\x1b[32mplain output\x1b[0m\r\nnext line\r\n"

        self.assertEqual(clean_pty_output(raw), "plain output\nnext line\n")

    def test_extract_turn_metadata_accepts_comma_separated_token_count(self):
        raw = "⏺answer\n◌Meandering… (12s · ↓ 1,234 tokens)\n"

        metadata = extract_turn_metadata(raw)

        self.assertEqual(metadata.duration_seconds, 12)
        self.assertEqual(metadata.output_tokens, 1234)


class CommandHookScriptTests(unittest.TestCase):
    def test_command_hook_writes_signal_file_per_session(self):
        script = Path(__file__).parents[1] / "scripts" / "claude_stop_hook.py"

        with tempfile.TemporaryDirectory() as signal_dir:
            env = os.environ.copy()
            env["AGENTPTY_STOP_SIGNAL_DIR"] = signal_dir
            process = subprocess.run(
                [sys.executable, str(script)],
                input=json.dumps(
                    {
                        "session_id": "session-file",
                        "transcript_path": "/tmp/claude-transcript.jsonl",
                    }
                ),
                text=True,
                capture_output=True,
                env=env,
            )

            self.assertEqual(process.returncode, 0, process.stderr)
            signal_path = Path(signal_dir) / "claude-stop-session-file.json"
            signal = json.loads(signal_path.read_text())

            self.assertEqual(signal["event"], "stop")
            self.assertEqual(signal["session_id"], "session-file")
            self.assertEqual(signal["payload"]["transcript_path"], "/tmp/claude-transcript.jsonl")

    def test_command_hook_prefers_agentpty_session_id_env(self):
        script = Path(__file__).parents[1] / "scripts" / "claude_stop_hook.py"

        with tempfile.TemporaryDirectory() as signal_dir:
            env = os.environ.copy()
            env["AGENTPTY_STOP_SIGNAL_DIR"] = signal_dir
            env["AGENTPTY_SESSION_ID"] = "agentpty-session"
            process = subprocess.run(
                [sys.executable, str(script)],
                input=json.dumps({"session_id": "claude-session"}),
                text=True,
                capture_output=True,
                env=env,
            )

            self.assertEqual(process.returncode, 0, process.stderr)
            signal_path = Path(signal_dir) / "claude-stop-agentpty-session.json"
            signal = json.loads(signal_path.read_text())

            self.assertEqual(signal["session_id"], "agentpty-session")
            self.assertEqual(signal["payload"]["session_id"], "agentpty-session")


if __name__ == "__main__":
    unittest.main()
