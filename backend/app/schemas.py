"""Request/response shapes (Pydantic models) for the document API.

Success responses are plain objects such as {"document": {...}} or {"documents": [...]}.
Errors keep the Phase 1 shape: {"error": {"code": "...", "message": "..."}}.
"""
from enum import Enum
from typing import Literal

from pydantic import BaseModel, model_serializer


class DocumentStatus(str, Enum):
    # uploaded -> processing -> ready | failed
    UPLOADED = "uploaded"
    PROCESSING = "processing"
    READY = "ready"
    FAILED = "failed"


class DocumentOut(BaseModel):
    """Everything the API (and the registry file) knows about one document.

    The server-side file path is NOT stored here: it is always rebuilt from the session
    and document IDs, so no user-controlled text ever becomes part of a path.
    """

    document_id: str
    filename: str  # sanitized display name, never used as a path
    file_type: Literal["pdf", "docx"]
    size_bytes: int
    status: DocumentStatus
    error_code: str | None = None
    error: str | None = None  # human-readable message when status == "failed"
    page_count: int | None = None  # PDF only (DOCX has no real pages)
    chunk_count: int = 0
    created_at: str
    updated_at: str


class DocumentResponse(BaseModel):
    document: DocumentOut


class DocumentListResponse(BaseModel):
    documents: list[DocumentOut]


class StatusResponse(BaseModel):
    document_id: str
    status: DocumentStatus
    error_code: str | None = None
    error: str | None = None


class DeleteResponse(BaseModel):
    deleted: bool
    document_id: str


class Chunk(BaseModel):
    """One searchable piece of a document (what gets embedded)."""

    document_id: str
    filename: str
    page_number: int | None  # None for DOCX (no real pages)
    chunk_index: int
    paragraph_index: int | None = None  # DOCX only: position of the first paragraph used
    char_count: int
    text: str


# --------------------------------------------------------------------------- Phase 3: chat
class ChatRequest(BaseModel):
    """Body of POST /chat.

    `question` is deliberately loosely typed here: the route checks it by hand so that EVERY
    problem with it (missing, not text, blank, too long) gets the same INVALID_QUESTION code
    instead of a generic validation error.
    """

    question: object = None


class SourceOut(BaseModel):
    document_id: str
    document_name: str
    page: int | None = None  # None for DOCX (no real pages). Never guessed.
    section: str | None = None  # DOCX only: paragraph position, never invented as a page
    snippet: str  # short excerpt of the chunk that was given to Gemini

    @model_serializer(mode="plain")
    def _serialize(self):
        # Keep `page: null` for DOCX (the documented contract) but do not add a meaningless
        # `section: null` to PDF sources.
        data = {
            "document_id": self.document_id,
            "document_name": self.document_name,
            "page": self.page,
            "snippet": self.snippet,
        }
        if self.section is not None:
            data["section"] = self.section
        return data


class ChatResponse(BaseModel):
    answer: str
    sources: list[SourceOut]


# --------------------------------------------------------------------------- Day 2: auth
# Fields are typed as `object` on purpose: the service validates them by hand so every bad
# value produces our own error code instead of a generic 422.
class EmailRequest(BaseModel):
    email: object = None


class SignupRequest(EmailRequest):
    password: object = None


class LoginRequest(SignupRequest):
    pass


class TokenRequest(BaseModel):
    token: object = None


class ResetPasswordRequest(TokenRequest):
    password: object = None


class AuthUserOut(BaseModel):
    id: str
    email: str
    email_verified: bool


class AuthResponse(BaseModel):
    user: AuthUserOut
    session_id: str
    access_token: str


class SignupResponse(AuthResponse):
    email_sent: bool
    email_delivery_blocked: str | None = None
    verification_token: str | None = None


class MessageResponse(BaseModel):
    message: str


class MeResponse(BaseModel):
    user: AuthUserOut
    session_id: str
    active_sessions: int

