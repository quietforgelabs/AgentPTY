from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Dict, Optional, Sequence

from fastapi import Body, FastAPI, HTTPException, Response, status
from fastapi.concurrency import run_in_threadpool

from .manager import SessionManager
from .schemas import (
    AskRequest,
    AskResponse,
    CreateSessionRequest,
    HookEventDebugResponse,
    SessionDebugResponse,
    SessionResponse,
    SessionsResponse,
)
from .session import SessionBusyError, SessionNeedsRecoveryError


def create_app(
    *,
    default_command: Optional[Sequence[str]] = None,
    manager: Optional[SessionManager] = None,
) -> FastAPI:
    session_manager = manager or SessionManager(default_command=default_command)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            session_manager.close_all()

    app = FastAPI(title="AgentPTY", lifespan=lifespan)
    app.state.manager = session_manager

    @app.post("/sessions", response_model=SessionResponse, status_code=status.HTTP_201_CREATED)
    async def create_session(
        request: Optional[CreateSessionRequest] = Body(default=None),
    ) -> SessionResponse:
        payload = request or CreateSessionRequest()
        try:
            session = await run_in_threadpool(
                session_manager.create_session,
                session_id=payload.session_id,
                command=payload.command,
            )
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

        return _session_response(session.session_id, session)

    @app.get("/sessions", response_model=SessionsResponse)
    async def list_sessions() -> SessionsResponse:
        sessions = await run_in_threadpool(session_manager.list_sessions)
        return SessionsResponse(
            sessions=[
                _session_response(session.session_id, session)
                for session in sessions
            ]
        )

    @app.get("/sessions/{session_id}", response_model=SessionResponse)
    async def get_session(session_id: str) -> SessionResponse:
        try:
            session = session_manager.get_session(session_id)
        except KeyError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error

        return _session_response(session_id, session)

    @app.get("/sessions/{session_id}/debug", response_model=SessionDebugResponse)
    async def get_session_debug(session_id: str) -> SessionDebugResponse:
        try:
            session = session_manager.get_session(session_id)
        except KeyError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error

        snapshot = await run_in_threadpool(session.debug_snapshot)
        recent_hooks = await run_in_threadpool(session_manager.recent_hooks, session_id)
        return SessionDebugResponse(
            session_id=session_id,
            alive=session.is_alive(),
            returncode=snapshot.returncode,
            buffer_bytes=snapshot.buffer_bytes,
            raw_tail=snapshot.raw_tail,
            cleaned_tail=snapshot.cleaned_tail,
            busy=snapshot.busy,
            needs_recovery=snapshot.needs_recovery,
            last_turn_status=snapshot.last_turn_status,
            last_error=snapshot.last_error,
            recent_hooks=[
                HookEventDebugResponse(
                    session_id=event.session_id,
                    kind=event.kind,
                    received_at=event.received_at,
                )
                for event in recent_hooks
            ],
        )

    @app.post("/ask", response_model=AskResponse)
    async def ask_any_session(request: AskRequest) -> AskResponse:
        return await _ask(session_manager, request.session_id, request)

    @app.post("/sessions/{session_id}/ask", response_model=AskResponse)
    async def ask(session_id: str, request: AskRequest) -> AskResponse:
        return await _ask(session_manager, session_id, request)

    async def _ask(
        manager: SessionManager,
        session_id: Optional[str],
        request: AskRequest,
    ) -> AskResponse:
        try:
            resolved_session_id, result = await run_in_threadpool(
                manager.ask_or_create,
                session_id=session_id,
                message=request.message,
                timeout=request.timeout,
                command=request.command,
            )
        except SessionBusyError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except SessionNeedsRecoveryError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        except TimeoutError as error:
            raise HTTPException(status_code=504, detail=str(error)) from error
        except RuntimeError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

        return AskResponse(
            session_id=resolved_session_id,
            event=result.event.kind if result.event else None,
            text=result.text,
            prompt_submitted=result.prompt_submitted,
            duration_seconds=result.duration_seconds,
            output_tokens=result.output_tokens,
            returncode=result.returncode,
        )

    @app.delete("/sessions/{session_id}", response_model=SessionResponse)
    async def delete_session(session_id: str) -> SessionResponse:
        session = await run_in_threadpool(session_manager.close_session, session_id)
        if session is None:
            raise HTTPException(status_code=404, detail=f"session not found: {session_id}")

        return SessionResponse(
            session_id=session_id,
            alive=False,
            returncode=session.returncode(),
        )

    @app.post("/hooks/claude-stop", status_code=status.HTTP_204_NO_CONTENT)
    async def claude_stop(payload: Dict[str, Any] = Body(default_factory=dict)) -> Response:
        _publish_hook(session_manager, "stop", payload)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @app.post("/hooks/claude-stop-failure", status_code=status.HTTP_204_NO_CONTENT)
    async def claude_stop_failure(
        payload: Dict[str, Any] = Body(default_factory=dict),
    ) -> Response:
        _publish_hook(session_manager, "stop_failure", payload)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @app.post("/hooks/claude-prompt-submit", status_code=status.HTTP_204_NO_CONTENT)
    async def claude_prompt_submit(
        payload: Dict[str, Any] = Body(default_factory=dict),
    ) -> Response:
        _publish_hook(session_manager, "prompt_submit", payload)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    return app


app = create_app()


def _publish_hook(
    session_manager: SessionManager,
    kind: str,
    payload: Dict[str, Any],
) -> None:
    session_id = str(payload.get("session_id") or "unknown")
    session_manager.publish_hook(session_id, kind, payload)


def _session_response(session_id: str, session: Any) -> SessionResponse:
    return SessionResponse(
        session_id=session_id,
        alive=session.is_alive(),
        returncode=session.returncode(),
    )
