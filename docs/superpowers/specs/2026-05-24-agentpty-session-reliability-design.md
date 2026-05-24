# AgentPTY Session Reliability Design

Date: 2026-05-24

## Goal

Make AgentPTY safer to use as a personal internal service by hardening the three most likely failure modes:

- concurrent requests against the same PTY session
- timeout after a turn has been submitted
- brittle Claude Code TUI output parsing

The design keeps the project small. It favors explicit failure, easy debugging, and recoverability over background automation that may hide a corrupted terminal state.

## Non-Goals

- No multi-user auth system.
- No durable session persistence.
- No request queue.
- No broad rewrite of the PTY reader or parser.
- No attempt to automatically repair every Claude Code TUI state.

## Approach

### Session Concurrency

Each `InteractivePtySession` gets a non-blocking per-session ask lock. When `ask()` starts, it tries to acquire the lock. If another turn is already running, the session raises a dedicated busy error.

The FastAPI layer maps that busy error to HTTP `409 Conflict`. This makes concurrent misuse obvious to callers and avoids interleaving two prompts in the same pseudo-terminal.

The session exposes `busy` in its debug snapshot so a stuck request can be diagnosed.

### Timeout Handling

When a submitted turn times out while waiting for a terminal hook, the session marks itself as needing recovery. The next `ask()` call fails with a dedicated recovery-required error until the caller deletes and recreates the session.

This is intentionally conservative. After a timeout, the CLI may still be generating output, waiting on permissions, or sitting in a partial input state. Reusing the same PTY automatically could contaminate the next prompt.

The debug snapshot includes:

- `needs_recovery`
- last turn status
- last error message
- raw and cleaned output tails

### Hook Diagnostics

`HookEventStore` keeps a small bounded history per session in addition to its existing wait queue. The default history size is 20 events per session. The debug endpoint returns recent hook events for the requested session with kind and receipt time.

This helps distinguish:

- no hook arrived
- only `prompt_submit` arrived
- a stale terminal hook arrived before the current turn
- no hook arrived for this session, which often means a hook was sent with the wrong session id

The existing queue semantics remain unchanged for `ask()`.

### Parser Regression Coverage

`clean_pty_output()` remains the primary parser. The first hardening pass adds fixture-style tests for Claude Code TUI variants that are likely to break extraction:

- status suffix spacing variants
- multiple answer blocks
- permission/status/footer lines after an answer
- fallback behavior when no answer marker is found

The parser should continue returning readable text even when it cannot isolate a Claude answer block. Deeper parsing changes are deferred until a real fixture fails.

## API Changes

`GET /sessions/{session_id}/debug` adds:

- `busy: bool`
- `needs_recovery: bool`
- `last_turn_status: str | null`
- `last_error: str | null`
- `recent_hooks: list`

Existing fields remain unchanged.

`last_turn_status` uses a small string enum: `idle`, `running`, `completed`, `timeout`, `failed`, or `needs_recovery`.

`POST /ask` and `POST /sessions/{session_id}/ask` may now return `409 Conflict` when:

- the session is busy
- the session needs recovery after a timeout
- the underlying process has exited

## Testing

Add tests for:

- a second request against the same session receives conflict while the first is running
- timeout marks the session as needing recovery
- a later ask against a recovery-required session is rejected
- debug response shows busy/recovery state and recent hooks
- parser fixtures for expected Claude TUI variants

Run the full suite with:

```bash
.venv/bin/python -m unittest discover -s tests
```

The local sandbox may block localhost socket binding in hook-server tests. If that happens, rerun the same command with normal local permissions.

## Implementation Notes

Introduce small dedicated exceptions in `agentpty.session` rather than matching generic `RuntimeError` strings in the API layer. Keep these exceptions narrow:

- `SessionBusyError`
- `SessionNeedsRecoveryError`

Avoid changing public response shapes beyond the debug additions and existing error details.
