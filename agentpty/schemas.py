from typing import List, Optional

from pydantic import BaseModel, Field


class CreateSessionRequest(BaseModel):
    session_id: Optional[str] = None
    command: Optional[List[str]] = None


class SessionResponse(BaseModel):
    session_id: str
    alive: bool
    returncode: Optional[int] = None


class HookEventDebugResponse(BaseModel):
    session_id: str
    kind: str
    received_at: float


class SessionDebugResponse(BaseModel):
    session_id: str
    alive: bool
    returncode: Optional[int] = None
    buffer_bytes: int
    raw_tail: str
    cleaned_tail: str
    busy: bool = False
    needs_recovery: bool = False
    last_turn_status: str = "idle"
    last_error: Optional[str] = None
    recent_hooks: List[HookEventDebugResponse] = Field(default_factory=list)


class SessionsResponse(BaseModel):
    sessions: List[SessionResponse]


class AskRequest(BaseModel):
    session_id: Optional[str] = None
    message: str = Field(min_length=1)
    timeout: Optional[float] = Field(default=None, gt=0)
    command: Optional[List[str]] = None


class AskResponse(BaseModel):
    session_id: str
    event: Optional[str]
    text: str
    prompt_submitted: bool = False
    duration_seconds: Optional[int] = None
    output_tokens: Optional[int] = None
    returncode: Optional[int] = None
