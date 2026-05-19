import sys
import threading
import time
import unittest

from agentpty.manager import SessionManager


ENV_ECHO_COMMAND = [
    sys.executable,
    "-u",
    "-c",
    (
        "import os, sys\n"
        "print('ready', flush=True)\n"
        "for line in sys.stdin:\n"
        "    print('session-env:' + str(os.environ.get('AGENTPTY_SESSION_ID')), flush=True)\n"
    ),
]


class SessionManagerTests(unittest.TestCase):
    def test_create_session_injects_agentpty_session_id_into_child_env(self):
        manager = SessionManager(default_command=ENV_ECHO_COMMAND)
        session = manager.create_session(session_id="manager-session")

        try:
            self._publish_stop_after(manager, "manager-session", 0.2)
            result = manager.ask("manager-session", "check env", timeout=2)

            self.assertIn("session-env:manager-session", result.text)
            self.assertTrue(session.is_alive())
        finally:
            manager.close_all()

    def _publish_stop_after(
        self,
        manager: SessionManager,
        session_id: str,
        delay: float,
    ) -> None:
        def publish() -> None:
            time.sleep(delay)
            manager.publish_hook(session_id, "stop", {"session_id": session_id})

        threading.Thread(target=publish, daemon=True).start()


if __name__ == "__main__":
    unittest.main()
