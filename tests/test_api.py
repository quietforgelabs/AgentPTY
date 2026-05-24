import sys
import threading
import time
import unittest

from fastapi.testclient import TestClient

from agentpty.api import create_app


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
        "    print(f'api-response-{turn}:{line.strip()}', flush=True)\n"
    ),
]

CUSTOM_INTERACTIVE_COMMAND = [
    sys.executable,
    "-u",
    "-c",
    (
        "import sys\n"
        "print('custom-ready', flush=True)\n"
        "for line in sys.stdin:\n"
        "    print('custom-response:' + line.strip(), flush=True)\n"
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
        "    print('⏺api-answer:' + line.strip(), flush=True)\n"
        "    print('◌Meandering… (4s · ↓12 tokens)', flush=True)\n"
    ),
]

SLOW_API_COMMAND = [
    sys.executable,
    "-u",
    "-c",
    (
        "import sys, time\n"
        "print('ready', flush=True)\n"
        "for line in sys.stdin:\n"
        "    time.sleep(0.3)\n"
        "    print('slow-api-response:' + line.strip(), flush=True)\n"
    ),
]


class FastApiBackendTests(unittest.TestCase):
    def test_session_lifecycle_and_ask_via_stop_hook(self):
        app = create_app(default_command=MOCK_INTERACTIVE_COMMAND)
        client = TestClient(app)
        created = client.post("/sessions")

        self.assertEqual(created.status_code, 201)
        session_id = created.json()["session_id"]
        self.assertTrue(created.json()["alive"])

        response_holder = {}

        def ask() -> None:
            response_holder["response"] = client.post(
                f"/sessions/{session_id}/ask",
                json={"message": "hello api", "timeout": 2},
            )

        ask_thread = threading.Thread(target=ask)
        ask_thread.start()
        time.sleep(0.2)

        hook = client.post("/hooks/claude-stop", json={"session_id": session_id})
        ask_thread.join(timeout=3)

        self.assertEqual(hook.status_code, 204)
        self.assertIn("response", response_holder)
        asked = response_holder["response"]
        self.assertEqual(asked.status_code, 200)
        self.assertEqual(asked.json()["session_id"], session_id)
        self.assertEqual(asked.json()["event"], "stop")
        self.assertIn("api-response-1:hello api", asked.json()["text"])

        status = client.get(f"/sessions/{session_id}")
        self.assertEqual(status.status_code, 200)
        self.assertTrue(status.json()["alive"])

        deleted = client.delete(f"/sessions/{session_id}")
        self.assertEqual(deleted.status_code, 200)
        self.assertFalse(deleted.json()["alive"])

        missing = client.get(f"/sessions/{session_id}")
        self.assertEqual(missing.status_code, 404)

    def test_ask_timeout_returns_gateway_timeout(self):
        app = create_app(default_command=MOCK_INTERACTIVE_COMMAND)
        client = TestClient(app)
        session_id = client.post("/sessions").json()["session_id"]

        try:
            response = client.post(
                f"/sessions/{session_id}/ask",
                json={"message": "no hook", "timeout": 0.05},
            )

            self.assertEqual(response.status_code, 504)
            self.assertIn("timed out waiting for hook", response.json()["detail"])
        finally:
            client.delete(f"/sessions/{session_id}")

    def test_session_debug_returns_pty_buffer_after_timeout(self):
        app = create_app(default_command=MOCK_INTERACTIVE_COMMAND)
        client = TestClient(app)
        session_id = client.post("/sessions").json()["session_id"]

        try:
            response = client.post(
                f"/sessions/{session_id}/ask",
                json={"message": "debug timeout", "timeout": 0.05},
            )
            self.assertEqual(response.status_code, 504)

            debug = client.get(f"/sessions/{session_id}/debug")

            self.assertEqual(debug.status_code, 200)
            payload = debug.json()
            self.assertEqual(payload["session_id"], session_id)
            self.assertTrue(payload["alive"])
            self.assertGreater(payload["buffer_bytes"], 0)
            self.assertIn("api-response-1:debug timeout", payload["raw_tail"])
            self.assertIn("api-response-1:debug timeout", payload["cleaned_tail"])
        finally:
            client.delete(f"/sessions/{session_id}")

    def test_ask_without_session_id_creates_session_automatically(self):
        app = create_app(default_command=MOCK_INTERACTIVE_COMMAND)
        client = TestClient(app)
        response_holder = {}
        session_holder = {}

        def ask() -> None:
            response_holder["response"] = client.post(
                "/ask",
                json={"message": "auto id", "timeout": 2},
            )

        ask_thread = threading.Thread(target=ask)
        ask_thread.start()
        time.sleep(0.2)

        sessions = client.get("/sessions").json()["sessions"]
        self.assertEqual(len(sessions), 1)
        session_holder["session_id"] = sessions[0]["session_id"]
        hook = client.post(
            "/hooks/claude-stop",
            json={"session_id": session_holder["session_id"]},
        )
        ask_thread.join(timeout=3)

        self.assertEqual(hook.status_code, 204)
        asked = response_holder["response"]
        self.assertEqual(asked.status_code, 200)
        self.assertEqual(asked.json()["session_id"], session_holder["session_id"])
        self.assertIn("api-response-1:auto id", asked.json()["text"])

        client.delete(f"/sessions/{session_holder['session_id']}")

    def test_ask_with_unknown_session_id_creates_that_session(self):
        app = create_app(default_command=MOCK_INTERACTIVE_COMMAND)
        client = TestClient(app)
        response_holder = {}

        def ask() -> None:
            response_holder["response"] = client.post(
                "/ask",
                json={"session_id": "test01", "message": "create named", "timeout": 2},
            )

        ask_thread = threading.Thread(target=ask)
        ask_thread.start()
        time.sleep(0.2)

        status = client.get("/sessions/test01")
        self.assertEqual(status.status_code, 200)
        hook = client.post("/hooks/claude-stop", json={"session_id": "test01"})
        ask_thread.join(timeout=3)

        self.assertEqual(hook.status_code, 204)
        asked = response_holder["response"]
        self.assertEqual(asked.status_code, 200)
        self.assertEqual(asked.json()["session_id"], "test01")
        self.assertIn("api-response-1:create named", asked.json()["text"])

        client.delete("/sessions/test01")

    def test_ask_with_command_creates_session_with_that_command(self):
        app = create_app(default_command=MOCK_INTERACTIVE_COMMAND)
        client = TestClient(app)
        response_holder = {}

        def ask() -> None:
            response_holder["response"] = client.post(
                "/ask",
                json={
                    "session_id": "custom-command",
                    "message": "uses custom",
                    "timeout": 2,
                    "command": CUSTOM_INTERACTIVE_COMMAND,
                },
            )

        ask_thread = threading.Thread(target=ask)
        ask_thread.start()
        time.sleep(0.2)

        status = client.get("/sessions/custom-command")
        self.assertEqual(status.status_code, 200)
        hook = client.post("/hooks/claude-stop", json={"session_id": "custom-command"})
        ask_thread.join(timeout=3)

        self.assertEqual(hook.status_code, 204)
        asked = response_holder["response"]
        self.assertEqual(asked.status_code, 200)
        self.assertEqual(asked.json()["session_id"], "custom-command")
        self.assertIn("custom-response:uses custom", asked.json()["text"])

        client.delete("/sessions/custom-command")

    def test_ask_with_command_rejects_existing_session(self):
        app = create_app(default_command=MOCK_INTERACTIVE_COMMAND)
        client = TestClient(app)
        created = client.post("/sessions", json={"session_id": "existing-command"})

        self.assertEqual(created.status_code, 201)
        try:
            response = client.post(
                "/ask",
                json={
                    "session_id": "existing-command",
                    "message": "do not reuse silently",
                    "timeout": 0.05,
                    "command": CUSTOM_INTERACTIVE_COMMAND,
                },
            )

            self.assertEqual(response.status_code, 409)
            self.assertIn("command", response.json()["detail"])
        finally:
            client.delete("/sessions/existing-command")

    def test_ask_with_existing_body_session_id_reuses_that_session(self):
        app = create_app(default_command=MOCK_INTERACTIVE_COMMAND)
        client = TestClient(app)
        created = client.post("/sessions", json={"session_id": "body-reuse"})

        self.assertEqual(created.status_code, 201)
        response_holder = {}

        def ask() -> None:
            response_holder["response"] = client.post(
                "/ask",
                json={"session_id": "body-reuse", "message": "reuse named", "timeout": 2},
            )

        ask_thread = threading.Thread(target=ask)
        ask_thread.start()
        time.sleep(0.2)

        sessions = client.get("/sessions").json()["sessions"]
        self.assertEqual([session["session_id"] for session in sessions], ["body-reuse"])
        hook = client.post("/hooks/claude-stop", json={"session_id": "body-reuse"})
        ask_thread.join(timeout=3)

        self.assertEqual(hook.status_code, 204)
        asked = response_holder["response"]
        self.assertEqual(asked.status_code, 200)
        self.assertEqual(asked.json()["session_id"], "body-reuse")
        self.assertIn("api-response-1:reuse named", asked.json()["text"])

        client.delete("/sessions/body-reuse")

    def test_ask_response_includes_turn_duration_and_output_tokens(self):
        app = create_app(default_command=CLAUDE_STATUS_COMMAND)
        client = TestClient(app)
        response_holder = {}

        def ask() -> None:
            response_holder["response"] = client.post(
                "/ask",
                json={"message": "metadata", "timeout": 2},
            )

        ask_thread = threading.Thread(target=ask)
        ask_thread.start()
        time.sleep(0.2)

        session_id = client.get("/sessions").json()["sessions"][0]["session_id"]
        hook = client.post("/hooks/claude-stop", json={"session_id": session_id})
        ask_thread.join(timeout=3)

        self.assertEqual(hook.status_code, 204)
        asked = response_holder["response"]
        self.assertEqual(asked.status_code, 200)
        self.assertEqual(asked.json()["text"], "api-answer:metadata")
        self.assertEqual(asked.json()["duration_seconds"], 4)
        self.assertEqual(asked.json()["output_tokens"], 12)

        client.delete(f"/sessions/{session_id}")

    def test_prompt_submit_hook_does_not_complete_ask_before_stop(self):
        app = create_app(default_command=MOCK_INTERACTIVE_COMMAND)
        client = TestClient(app)
        session_id = client.post("/sessions").json()["session_id"]
        response_holder = {}

        def ask() -> None:
            response_holder["response"] = client.post(
                f"/sessions/{session_id}/ask",
                json={"message": "diagnose submit", "timeout": 2},
            )

        ask_thread = threading.Thread(target=ask)
        ask_thread.start()
        time.sleep(0.2)

        prompt_submit = client.post(
            "/hooks/claude-prompt-submit",
            json={"session_id": session_id, "prompt": "diagnose submit"},
        )
        time.sleep(0.2)
        self.assertEqual(prompt_submit.status_code, 204)
        self.assertNotIn("response", response_holder)

        stop = client.post("/hooks/claude-stop", json={"session_id": session_id})
        ask_thread.join(timeout=3)

        self.assertEqual(stop.status_code, 204)
        self.assertIn("response", response_holder)
        asked = response_holder["response"]
        self.assertEqual(asked.status_code, 200)
        self.assertEqual(asked.json()["event"], "stop")
        self.assertTrue(asked.json()["prompt_submitted"])

        client.delete(f"/sessions/{session_id}")

    def test_concurrent_ask_returns_conflict_for_busy_session(self):
        app = create_app(default_command=SLOW_API_COMMAND)
        client = TestClient(app)
        session_id = client.post("/sessions").json()["session_id"]
        response_holder = {}

        def ask_first() -> None:
            response_holder["response"] = client.post(
                f"/sessions/{session_id}/ask",
                json={"message": "first", "timeout": 2},
            )

        try:
            ask_thread = threading.Thread(target=ask_first)
            ask_thread.start()
            time.sleep(0.1)

            conflict = client.post(
                f"/sessions/{session_id}/ask",
                json={"message": "second", "timeout": 0.2},
            )

            self.assertEqual(conflict.status_code, 409)
            self.assertIn("busy", conflict.json()["detail"])

            debug = client.get(f"/sessions/{session_id}/debug")
            self.assertEqual(debug.status_code, 200)
            self.assertTrue(debug.json()["busy"])
            self.assertEqual(debug.json()["last_turn_status"], "running")

            time.sleep(0.3)
            client.post("/hooks/claude-stop", json={"session_id": session_id})
            ask_thread.join(timeout=3)
            self.assertEqual(response_holder["response"].status_code, 200)
        finally:
            client.delete(f"/sessions/{session_id}")

    def test_timeout_recovery_state_is_exposed_and_rejects_next_ask(self):
        app = create_app(default_command=MOCK_INTERACTIVE_COMMAND)
        client = TestClient(app)
        session_id = client.post("/sessions").json()["session_id"]

        try:
            timeout = client.post(
                f"/sessions/{session_id}/ask",
                json={"message": "no hook", "timeout": 0.05},
            )
            self.assertEqual(timeout.status_code, 504)

            debug = client.get(f"/sessions/{session_id}/debug")
            self.assertEqual(debug.status_code, 200)
            payload = debug.json()
            self.assertFalse(payload["busy"])
            self.assertTrue(payload["needs_recovery"])
            self.assertEqual(payload["last_turn_status"], "timeout")
            self.assertIn("timed out waiting for hook", payload["last_error"])

            rejected = client.post(
                f"/sessions/{session_id}/ask",
                json={"message": "later", "timeout": 0.2},
            )
            self.assertEqual(rejected.status_code, 409)
            self.assertIn("needs recovery", rejected.json()["detail"])
        finally:
            client.delete(f"/sessions/{session_id}")

    def test_session_debug_includes_recent_hooks(self):
        app = create_app(default_command=MOCK_INTERACTIVE_COMMAND)
        client = TestClient(app)
        session_id = client.post("/sessions").json()["session_id"]

        try:
            prompt = client.post(
                "/hooks/claude-prompt-submit",
                json={"session_id": session_id, "prompt": "hello"},
            )
            stop = client.post("/hooks/claude-stop", json={"session_id": session_id})

            self.assertEqual(prompt.status_code, 204)
            self.assertEqual(stop.status_code, 204)

            debug = client.get(f"/sessions/{session_id}/debug")
            payload = debug.json()

            self.assertEqual(debug.status_code, 200)
            self.assertEqual(
                [event["kind"] for event in payload["recent_hooks"]],
                ["prompt_submit", "stop"],
            )
            self.assertEqual(
                [event["session_id"] for event in payload["recent_hooks"]],
                [session_id, session_id],
            )
            self.assertIsInstance(payload["recent_hooks"][0]["received_at"], float)
        finally:
            client.delete(f"/sessions/{session_id}")


if __name__ == "__main__":
    unittest.main()
