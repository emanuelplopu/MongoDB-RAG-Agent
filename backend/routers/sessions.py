"""Chat sessions router - Manage chat sessions, folders, and message history."""

import logging
import time
import uuid
import json
import asyncio
import traceback
from datetime import datetime
from typing import Optional, List, Dict, Any, AsyncGenerator
from fastapi import APIRouter, HTTPException, Request, Depends, Body
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from backend.core.config import settings
from backend.routers.auth import get_current_user, UserResponse
from backend.routers.debug import register_active_request, unregister_active_request
from backend.agent.schemas import AgentMode, AgentModeConfig
from backend.agent.coordinator import FederatedAgent
from backend.services.activity_logger import ActivityLogger

logger = logging.getLogger(__name__)

def protect_fleet_history(request: Request) -> None:
    """Fleet IDs belong to a read-only collection outside the editable sessions API."""
    if request.method not in ("GET", "HEAD") and request.path_params.get("session_id", "").startswith("fleet-"):
        raise HTTPException(status_code=403, detail="Fleet Ask history is read-only")


router = APIRouter(dependencies=[Depends(protect_fleet_history)])


# ============== Model Pricing Data (per 1M tokens) ==============

MODEL_PRICING: Dict[str, Dict[str, float]] = {
    # GPT-5 series
    "gpt-5.2-pro": {"input": 10.00, "output": 30.00},
    "gpt-5.2": {"input": 3.00, "output": 10.00},
    "gpt-5.1": {"input": 2.50, "output": 7.50},
    "gpt-5": {"input": 1.50, "output": 5.00},
    "gpt-5-mini": {"input": 0.50, "output": 1.50},
    # GPT-4.1 series
    "gpt-4.1": {"input": 2.00, "output": 8.00},
    "gpt-4.1-mini": {"input": 0.40, "output": 1.60},
    "gpt-4.1-nano": {"input": 0.10, "output": 0.40},
    # GPT-4o series
    "gpt-4o": {"input": 2.50, "output": 10.00},
    "gpt-4o-mini": {"input": 0.15, "output": 0.60},
    "gpt-4o-2024-11-20": {"input": 2.50, "output": 10.00},
    # O-series reasoning
    "o4-mini": {"input": 1.10, "output": 4.40},
    "o3": {"input": 10.00, "output": 40.00},
    "o3-mini": {"input": 1.10, "output": 4.40},
    "o1": {"input": 15.00, "output": 60.00},
    "o1-pro": {"input": 150.00, "output": 600.00},
    "o1-preview": {"input": 15.00, "output": 60.00},
    "o1-mini": {"input": 3.00, "output": 12.00},
    # GPT-4 series
    "gpt-4-turbo": {"input": 10.00, "output": 30.00},
    "gpt-4": {"input": 30.00, "output": 60.00},
    # GPT-3.5 series
    "gpt-3.5-turbo": {"input": 0.50, "output": 1.50},
    # Google Gemini
    "gemini-2.5-pro": {"input": 1.25, "output": 10.00},
    "gemini-2.5-flash": {"input": 0.15, "output": 0.60},
    "gemini-2.0-flash": {"input": 0.10, "output": 0.40},
    "gemini-2.0-flash-exp": {"input": 0.15, "output": 0.60},
    "gemini-2.0-flash-lite": {"input": 0.075, "output": 0.30},
    "gemini-1.5-pro": {"input": 1.25, "output": 5.00},
    "gemini-1.5-flash": {"input": 0.075, "output": 0.30},
    # Anthropic Claude
    "claude-sonnet-4-20250514": {"input": 3.00, "output": 15.00},
    "claude-3-7-sonnet": {"input": 3.00, "output": 15.00},
    "claude-3-5-sonnet": {"input": 3.00, "output": 15.00},
    "claude-3-5-haiku": {"input": 0.80, "output": 4.00},
    "claude-3-opus": {"input": 15.00, "output": 75.00},
    "claude-3-haiku": {"input": 0.25, "output": 1.25},
    # Default fallback
    "default": {"input": 2.50, "output": 10.00},
}


def get_model_pricing(model_id: str) -> Dict[str, float]:
    """Get pricing for a model."""
    # Try exact match first
    if model_id in MODEL_PRICING:
        return MODEL_PRICING[model_id]
    # Try prefix match
    for key in MODEL_PRICING:
        if model_id.startswith(key):
            return MODEL_PRICING[key]
    return MODEL_PRICING["default"]


def calculate_cost(model_id: str, input_tokens: int, output_tokens: int) -> float:
    """Calculate cost in USD for token usage."""
    pricing = get_model_pricing(model_id)
    input_cost = (input_tokens / 1_000_000) * pricing["input"]
    output_cost = (output_tokens / 1_000_000) * pricing["output"]
    return input_cost + output_cost


def estimate_image_tokens(width: int = 1024, height: int = 1024, detail: str = "auto") -> int:
    """
    Estimate tokens for an image based on OpenAI's vision token calculation.
    
    OpenAI Vision token calculation:
    - Low detail: 85 tokens fixed
    - High detail: 85 base + 170 tokens per 512x512 tile
    
    For auto detail, we estimate based on image size.
    """
    if detail == "low":
        return 85
    
    # High detail calculation
    # Scale image to fit in 2048x2048 while maintaining aspect ratio
    max_size = 2048
    scale = min(max_size / max(width, height), 1.0)
    scaled_width = int(width * scale)
    scaled_height = int(height * scale)
    
    # Scale shortest side to 768px
    if min(scaled_width, scaled_height) > 768:
        scale_768 = 768 / min(scaled_width, scaled_height)
        scaled_width = int(scaled_width * scale_768)
        scaled_height = int(scaled_height * scale_768)
    
    # Calculate number of 512x512 tiles
    tiles_x = (scaled_width + 511) // 512
    tiles_y = (scaled_height + 511) // 512
    total_tiles = tiles_x * tiles_y
    
    # 85 base + 170 per tile
    return 85 + (170 * total_tiles)


def estimate_attachment_tokens(attachment: 'AttachmentInfo') -> int:
    """
    Estimate tokens for an attachment.
    
    For images: Uses OpenAI vision token calculation
    For documents: Estimates based on typical compression ratios
    For audio: Estimates based on duration
    """
    content_type = attachment.content_type
    size_bytes = attachment.size_bytes
    
    if content_type.startswith("image/"):
        # Default estimate for images without dimensions
        # Assume 1024x1024 for typical images
        return estimate_image_tokens(1024, 1024, "auto")
    
    elif content_type.startswith("audio/"):
        # Whisper: ~1 minute of audio = ~1500 tokens transcribed
        # Estimate duration from file size (rough estimate: 1MB = 1 minute for MP3)
        estimated_minutes = size_bytes / (1024 * 1024)
        return int(estimated_minutes * 1500)
    
    elif content_type in ["application/pdf", "application/msword", 
                          "application/vnd.openxmlformats-officedocument.wordprocessingml.document"]:
        # Estimate ~4 chars per token, documents are often text-heavy
        # Estimate text ratio from file size
        estimated_chars = size_bytes * 0.5  # Rough estimate of text content
        return int(estimated_chars / 4)
    
    elif content_type.startswith("text/"):
        # Text files: ~4 chars per token
        return size_bytes // 4
    
    else:
        # Unknown type - rough estimate
        return size_bytes // 100


# ============== Pydantic Models ==============

class MessageStats(BaseModel):
    """Statistics for a single message."""
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    cost_usd: float = 0.0
    tokens_per_second: float = 0.0
    latency_ms: float = 0.0


class SearchResultExcerpt(BaseModel):
    """Brief excerpt from a search result."""
    title: str
    excerpt: str
    score: Optional[float] = None


class SearchOperationResponse(BaseModel):
    """Details of a single search operation."""
    index_type: str  # "vector" or "text"
    index_name: str
    query: str
    results_count: int
    duration_ms: float
    top_score: Optional[float] = None
    top_results: Optional[List[SearchResultExcerpt]] = None


class SearchThinkingResponse(BaseModel):
    """Captures the agent's search thought process."""
    search_type: str  # "hybrid", "semantic", "text"
    query: str
    total_results: int
    operations: List[SearchOperationResponse] = []
    total_duration_ms: float = 0.0


class ToolOperationResponse(BaseModel):
    """Details of a tool operation (e.g., browser, code execution)."""
    tool_name: str  # "browse_web", "execute_code", etc.
    tool_input: Dict[str, Any] = {}  # Input parameters
    success: bool
    result_summary: str = ""  # Brief summary of result
    duration_ms: float = 0.0
    error: Optional[str] = None


class AgentThinkingResponse(BaseModel):
    """Complete thinking/reasoning response including search and tool usage."""
    search: Optional[SearchThinkingResponse] = None
    tool_calls: List[ToolOperationResponse] = []
    total_duration_ms: float = 0.0


class FederatedAgentTraceResponse(BaseModel):
    """Federated agent trace for transparency."""
    id: str
    mode: str
    models: Dict[str, str]  # {"orchestrator": "...", "worker": "..."}
    iterations: int
    orchestrator_steps: List[Dict[str, Any]] = []
    worker_steps: List[Dict[str, Any]] = []
    sources: Dict[str, Any] = {}  # {"documents": [...], "web_links": [...]}
    timing: Dict[str, float] = {}  # {"total_ms": ..., "orchestrator_ms": ..., "worker_ms": ...}
    tokens: Dict[str, int] = {}  # {"total": ..., "orchestrator": ..., "worker": ...}
    cost_usd: float = 0.0


class Message(BaseModel):
    """Chat message with stats."""
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    role: str
    content: str
    timestamp: datetime = Field(default_factory=datetime.now)
    stats: Optional[MessageStats] = None
    model: Optional[str] = None
    sources: Optional[List[Dict[str, Any]]] = None
    attachments: Optional[List[Dict[str, Any]]] = None  # Attached files for multimodal
    thinking: Optional[AgentThinkingResponse] = None  # Search and tool operations performed
    agent_trace: Optional[Dict[str, Any]] = None  # Federated agent full trace
    strategy_trace: Optional[Dict[str, Any]] = None  # Strategy OS execution trace (T3 / Task 91)


class SessionStats(BaseModel):
    """Aggregated statistics for a session."""
    total_messages: int = 0
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    total_tokens: int = 0
    total_cost_usd: float = 0.0
    avg_tokens_per_second: float = 0.0
    avg_latency_ms: float = 0.0


class ChatSession(BaseModel):
    """Chat session with folder support."""
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    title: str = "New Chat"
    read_only: bool = False
    fleet_state: Optional[str] = None
    folder_id: Optional[str] = None
    user_id: Optional[str] = None  # Owner of the session
    model: str = Field(default_factory=lambda: settings.llm_model)
    created_at: datetime = Field(default_factory=datetime.now)
    updated_at: datetime = Field(default_factory=datetime.now)
    messages: List[Message] = Field(default_factory=list)
    stats: SessionStats = Field(default_factory=SessionStats)
    is_pinned: bool = False
    is_archived: bool = False
    archived_at: Optional[datetime] = None
    profile: Optional[str] = None
    orchestrator_model: Optional[str] = None  # Admin per-session override
    worker_model: Optional[str] = None  # Admin per-session override


class Folder(BaseModel):
    """Folder for organizing chat sessions."""
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    name: str
    user_id: Optional[str] = None  # Owner of the folder
    color: str = "#6366f1"
    created_at: datetime = Field(default_factory=datetime.now)
    is_expanded: bool = True


# ============== Request/Response Models ==============

class CreateSessionRequest(BaseModel):
    title: Optional[str] = "New Chat"
    folder_id: Optional[str] = None
    model: Optional[str] = None


class UpdateSessionRequest(BaseModel):
    title: Optional[str] = None
    folder_id: Optional[str] = None
    model: Optional[str] = None
    is_pinned: Optional[bool] = None
    orchestrator_model: Optional[str] = None  # Admin-only per-session override
    worker_model: Optional[str] = None  # Admin-only per-session override


class AttachmentInfo(BaseModel):
    """Information about an attached file."""
    filename: str
    content_type: str
    size_bytes: int
    data_url: Optional[str] = None  # Base64 data URL for images
    token_estimate: int = 0  # Estimated tokens for the attachment


class SendMessageRequest(BaseModel):
    content: str = Field(..., min_length=1)
    search_type: str = "hybrid"
    match_count: int = 10
    include_sources: bool = True
    attachments: Optional[List[AttachmentInfo]] = None  # File attachments for multimodal
    agent_mode: Optional[str] = None  # "auto", "thinking", "fast" - overrides session default
    strategy_id: Optional[str] = None  # Strategy to use for this message (A/B testing)
    language: Optional[str] = None  # UI language code (e.g. "en", "de") - agent responds in this language


class CreateFolderRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    color: Optional[str] = "#6366f1"


class UpdateFolderRequest(BaseModel):
    name: Optional[str] = None
    color: Optional[str] = None
    is_expanded: Optional[bool] = None


class BulkSessionsRequest(BaseModel):
    """Request for bulk session operations."""
    session_ids: List[str] = Field(..., min_length=1)


class BulkMoveToFolderRequest(BaseModel):
    """Request for moving multiple sessions to a folder."""
    session_ids: List[str] = Field(..., min_length=1)
    folder_id: Optional[str] = None  # None means move to unfiled


class ModelInfo(BaseModel):
    id: str
    pricing: Dict[str, float]


class SessionListResponse(BaseModel):
    sessions: List[ChatSession]
    folders: List[Folder]


# ============== Database Helpers ==============

async def get_sessions_collection(request: Request):
    """Get chat sessions collection."""
    return request.app.state.db.db["chat_sessions"]


async def get_folders_collection(request: Request):
    """Get folders collection."""
    return request.app.state.db.db["chat_folders"]


async def fleet_history(request: Request, user: Optional[UserResponse], thread: Optional[str] = None):
    """Project the authenticated owner's Fleet turns into the shared chat response format."""
    if not user or not user.is_active or settings.tenant_id != "quellex" or not settings.require_auth:
        raise HTTPException(status_code=404, detail="Session not found")
    # Fleet history is independent of the global document search profile. No
    # mutable chat or bulk endpoint has a reference to this collection.
    turns = request.app.state.db.client["rag_fleet_historian_6552"]["fleet_ask_turns"]
    query = {"user_id":user.id, "profile":"fleet-historian-6552"}
    if thread:
        query["thread"] = thread
    projection = {"thread":1, "created_at":1, "updated_at":1, "state":1, "title":1}
    if thread:
        projection["messages"] = 1
    grouped = {}
    async for row in turns.find(query, projection).sort([("thread",1),("created_at",1)]):
        key = row["thread"]
        if key not in grouped:
            grouped[key] = ChatSession(id=key, title=row["title"], user_id=user.id,
                model="ollama/gemma4:12b", profile="fleet-historian-6552", read_only=True,
                created_at=row["created_at"], updated_at=row["updated_at"])
        session = grouped[key]
        session.updated_at = max(row["updated_at"],session.updated_at)
        session.fleet_state = row["state"]
        session.stats.total_messages += 2 if row["state"] == "done" else 1
        if thread:
            session.messages.extend(Message(**message) for message in row["messages"])
    if thread:
        if thread not in grouped:
            raise HTTPException(status_code=404, detail="Session not found")
        return grouped[thread]
    return SessionListResponse(sessions=sorted(grouped.values(), key=lambda s: s.updated_at, reverse=True), folders=[])


# ============== Folder Endpoints ==============

@router.get("/folders")
async def list_folders(
    request: Request,
    user: Optional[UserResponse] = Depends(get_current_user)
):
    """List all folders for the current user."""
    collection = await get_folders_collection(request)
    
    # Filter by user if authenticated
    query = {}
    if user:
        query["user_id"] = user.id
    else:
        query["user_id"] = None  # Only show folders without owner if not logged in
    
    folders = []
    async for doc in collection.find(query).sort("created_at", 1):
        doc["id"] = str(doc["_id"])
        del doc["_id"]
        folders.append(Folder(**doc))
    return {"folders": folders}


@router.post("/folders")
async def create_folder(
    request: Request,
    folder_request: CreateFolderRequest,
    user: Optional[UserResponse] = Depends(get_current_user)
):
    """Create a new folder."""
    collection = await get_folders_collection(request)
    
    folder = Folder(
        name=folder_request.name,
        color=folder_request.color or "#6366f1",
        user_id=user.id if user else None
    )
    doc = folder.model_dump()
    doc["_id"] = doc.pop("id")
    
    await collection.insert_one(doc)
    return folder


@router.put("/folders/{folder_id}")
async def update_folder(
    request: Request,
    folder_id: str,
    update: UpdateFolderRequest,
    user: Optional[UserResponse] = Depends(get_current_user)
):
    """Update a folder."""
    collection = await get_folders_collection(request)
    
    # Check ownership
    query = {"_id": folder_id}
    if user:
        query["user_id"] = user.id
    
    update_dict = {k: v for k, v in update.model_dump().items() if v is not None}
    if not update_dict:
        raise HTTPException(status_code=400, detail="No fields to update")
    
    result = await collection.update_one(query, {"$set": update_dict})
    
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Folder not found")
    
    return {"success": True}


@router.delete("/folders/{folder_id}")
async def delete_folder(
    request: Request,
    folder_id: str,
    user: Optional[UserResponse] = Depends(get_current_user)
):
    """Delete a folder and move its sessions to unfiled."""
    folders_collection = await get_folders_collection(request)
    sessions_collection = await get_sessions_collection(request)
    
    # Check ownership
    query = {"_id": folder_id}
    if user:
        query["user_id"] = user.id
    
    # Move sessions to no folder
    session_query = {"folder_id": folder_id}
    if user:
        session_query["user_id"] = user.id
    
    await sessions_collection.update_many(
        session_query,
        {"$set": {"folder_id": None}}
    )
    
    result = await folders_collection.delete_one(query)
    
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Folder not found")
    
    return {"success": True}


# ============== Session Endpoints ==============

@router.get("")
@router.get("/")
async def list_sessions(
    request: Request,
    folder_id: Optional[str] = None,
    include_archived: bool = False,
    user: Optional[UserResponse] = Depends(get_current_user)
):
    """List all chat sessions for the current user, optionally filtered by folder.
    
    By default, archived sessions are excluded. Pass include_archived=true to include them.
    """
    if folder_id == "fleet-ask":
        return await fleet_history(request, user)
    sessions_collection = await get_sessions_collection(request)
    folders_collection = await get_folders_collection(request)

    # Get sessions - filter by user
    query = {}
    if user:
        query["user_id"] = user.id
    else:
        query["user_id"] = None  # Only show sessions without owner if not logged in
    
    # Exclude archived by default
    if not include_archived:
        query["is_archived"] = {"$ne": True}
    
    if folder_id is not None:
        query["folder_id"] = folder_id if folder_id != "none" else None
    
    sessions = []
    async for doc in sessions_collection.find(query).sort("updated_at", -1):
        doc["id"] = str(doc["_id"])
        del doc["_id"]
        # Don't return full messages in list view
        doc["messages"] = []
        sessions.append(ChatSession(**doc))
    
    # Get folders - filter by user
    folder_query = {}
    if user:
        folder_query["user_id"] = user.id
    else:
        folder_query["user_id"] = None
    
    folders = []
    async for doc in folders_collection.find(folder_query).sort("created_at", 1):
        doc["id"] = str(doc["_id"])
        del doc["_id"]
        folders.append(Folder(**doc))
    
    return SessionListResponse(sessions=sessions, folders=folders)


@router.post("")
@router.post("/")
async def create_session(
    request: Request,
    session_request: CreateSessionRequest,
    user: Optional[UserResponse] = Depends(get_current_user)
):
    """Create a new chat session."""
    collection = await get_sessions_collection(request)
    
    # Get active profile
    try:
        from src.profile import get_profile_manager
        pm = get_profile_manager()
        profile = pm.active_profile_key
    except Exception:
        profile = "default"
    
    session = ChatSession(
        title=session_request.title or "New Chat",
        folder_id=session_request.folder_id,
        user_id=user.id if user else None,
        model=session_request.model or settings.llm_model,
        profile=profile
    )
    
    doc = session.model_dump()
    doc["_id"] = doc.pop("id")
    
    await collection.insert_one(doc)
    return session


@router.get("/{session_id}")
async def get_session(
    request: Request,
    session_id: str,
    user: Optional[UserResponse] = Depends(get_current_user)
):
    """Get a chat session with full message history."""
    if session_id.startswith("fleet-"):
        return await fleet_history(request, user, session_id)
    collection = await get_sessions_collection(request)
    
    # Check ownership
    query = {"_id": session_id}
    if user:
        query["user_id"] = user.id
    
    doc = await collection.find_one(query)
    if not doc:
        raise HTTPException(status_code=404, detail="Session not found")
    
    doc["id"] = str(doc["_id"])
    del doc["_id"]
    
    return ChatSession(**doc)


@router.put("/{session_id}")
async def update_session(
    request: Request,
    session_id: str,
    update: UpdateSessionRequest,
    user: Optional[UserResponse] = Depends(get_current_user)
):
    """Update a chat session."""
    collection = await get_sessions_collection(request)
    
    # Check ownership
    query = {"_id": session_id}
    if user:
        query["user_id"] = user.id
    
    # Model override fields require admin privileges
    is_admin = user.is_admin if user and hasattr(user, "is_admin") else False
    if (update.orchestrator_model is not None or update.worker_model is not None) and not is_admin:
        raise HTTPException(
            status_code=403,
            detail="Only admins can set per-session model overrides"
        )
    
    update_dict = {k: v for k, v in update.model_dump().items() if v is not None}
    update_dict["updated_at"] = datetime.now()
    
    if not update_dict:
        raise HTTPException(status_code=400, detail="No fields to update")
    
    # Validate model override if provided (warn but don't hard-fail)
    if is_admin and (update.orchestrator_model or update.worker_model):
        try:
            db = request.app.state.db
            capabilities_col = db.db["model_capabilities"]
            if update.orchestrator_model:
                cap = await capabilities_col.find_one({"model_id": update.orchestrator_model})
                if not cap:
                    logger.warning(
                        f"Admin set orchestrator_model={update.orchestrator_model} "
                        f"but model not found in model_capabilities collection"
                    )
            if update.worker_model:
                cap = await capabilities_col.find_one({"model_id": update.worker_model})
                if not cap:
                    logger.warning(
                        f"Admin set worker_model={update.worker_model} "
                        f"but model not found in model_capabilities collection"
                    )
        except Exception as e:
            logger.warning(f"Could not validate model capabilities: {e}")
    
    result = await collection.update_one(query, {"$set": update_dict})
    
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Session not found")
    
    return {"success": True}


@router.delete("/{session_id}")
async def delete_session(
    request: Request,
    session_id: str,
    user: Optional[UserResponse] = Depends(get_current_user)
):
    """Delete a chat session."""
    collection = await get_sessions_collection(request)
    
    # Check ownership
    query = {"_id": session_id}
    if user:
        query["user_id"] = user.id
    
    result = await collection.delete_one(query)
    
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Session not found")
    
    return {"success": True}


# ============== Archive Endpoints ==============

@router.get("/archived/list")
async def list_archived_sessions(
    request: Request,
    user: Optional[UserResponse] = Depends(get_current_user)
):
    """List all archived chat sessions for the current user."""
    collection = await get_sessions_collection(request)
    
    query = {"is_archived": True}
    if user:
        query["user_id"] = user.id
    else:
        query["user_id"] = None
    
    sessions = []
    async for doc in collection.find(query).sort("archived_at", -1):
        doc["id"] = str(doc["_id"])
        del doc["_id"]
        # Don't return full messages in list view
        doc["messages"] = []
        sessions.append(ChatSession(**doc))
    
    return {"sessions": sessions}


@router.post("/archive")
async def archive_sessions(
    request: Request,
    bulk_request: BulkSessionsRequest,
    user: Optional[UserResponse] = Depends(get_current_user)
):
    """Archive multiple chat sessions."""
    collection = await get_sessions_collection(request)
    
    query = {"_id": {"$in": bulk_request.session_ids}}
    if user:
        query["user_id"] = user.id
    
    result = await collection.update_many(
        query,
        {
            "$set": {
                "is_archived": True,
                "archived_at": datetime.now(),
                "is_pinned": False  # Unpin when archiving
            }
        }
    )
    
    return {
        "success": True,
        "archived_count": result.modified_count
    }


@router.post("/restore")
async def restore_sessions(
    request: Request,
    bulk_request: BulkSessionsRequest,
    user: Optional[UserResponse] = Depends(get_current_user)
):
    """Restore multiple archived chat sessions."""
    collection = await get_sessions_collection(request)
    
    query = {
        "_id": {"$in": bulk_request.session_ids},
        "is_archived": True
    }
    if user:
        query["user_id"] = user.id
    
    result = await collection.update_many(
        query,
        {
            "$set": {
                "is_archived": False,
                "archived_at": None
            }
        }
    )
    
    return {
        "success": True,
        "restored_count": result.modified_count
    }


@router.post("/move-to-folder")
async def move_sessions_to_folder(
    request: Request,
    bulk_request: BulkMoveToFolderRequest,
    user: Optional[UserResponse] = Depends(get_current_user)
):
    """Move multiple chat sessions to a folder (or unfiled)."""
    collection = await get_sessions_collection(request)
    
    query = {"_id": {"$in": bulk_request.session_ids}}
    if user:
        query["user_id"] = user.id
    
    result = await collection.update_many(
        query,
        {
            "$set": {
                "folder_id": bulk_request.folder_id
            }
        }
    )
    
    return {
        "success": True,
        "moved_count": result.modified_count
    }


@router.post("/delete-permanent")
async def delete_sessions_permanently(
    request: Request,
    bulk_request: BulkSessionsRequest,
    user: Optional[UserResponse] = Depends(get_current_user)
):
    """Permanently delete multiple chat sessions (cannot be undone)."""
    collection = await get_sessions_collection(request)
    
    query = {"_id": {"$in": bulk_request.session_ids}}
    if user:
        query["user_id"] = user.id
    
    result = await collection.delete_many(query)
    
    return {
        "success": True,
        "deleted_count": result.deleted_count
    }


@router.get("/{session_id}/export")
async def export_session(
    request: Request,
    session_id: str,
    user: Optional[UserResponse] = Depends(get_current_user)
):
    """Export a chat session as JSON for download."""
    collection = await get_sessions_collection(request)
    
    query = {"_id": session_id}
    if user:
        query["user_id"] = user.id
    
    doc = await collection.find_one(query)
    if not doc:
        raise HTTPException(status_code=404, detail="Session not found")
    
    doc["id"] = str(doc["_id"])
    del doc["_id"]
    
    # Format for export
    session = ChatSession(**doc)
    export_data = {
        "exported_at": datetime.now().isoformat(),
        "session": {
            "id": session.id,
            "title": session.title,
            "model": session.model,
            "created_at": session.created_at.isoformat(),
            "updated_at": session.updated_at.isoformat(),
            "messages": [
                {
                    "role": msg.role,
                    "content": msg.content,
                    "timestamp": msg.timestamp.isoformat() if msg.timestamp else None
                }
                for msg in session.messages
            ],
            "stats": session.stats.model_dump() if session.stats else None
        }
    }
    
    return export_data


# ============== Message Endpoints ==============

@router.post("/{session_id}/messages")
async def send_message(
    request: Request,
    session_id: str,
    msg_request: SendMessageRequest,
    user: Optional[UserResponse] = Depends(get_current_user)
):
    """Send a message in a chat session and get AI response.
    
    This endpoint uses the Federated Agent system:
    1. Orchestrator (thinking LLM) analyzes intent and plans
    2. Workers execute parallel searches across all accessible databases
    3. Results are evaluated and refined if needed
    4. Final response is synthesized with full source attribution
    """
    start_time = time.time()
    db = request.app.state.db
    collection = await get_sessions_collection(request)

    # Stamp interactive-chat activity for the strategy resource snapshot
    # collector (Task 86 / F9). Best-effort; never breaks the request.
    tracker = getattr(request.app.state, "activity_tracker", None)
    if tracker is not None:
        try:
            await tracker.mark_active()
        except Exception as _exc:  # noqa: BLE001 - never break chat
            logger.debug(
                "activity_tracker.mark_active failed (non-fatal): %s", _exc
            )
    
    # Log the incoming request
    logger.info(
        f"Chat request: session={session_id}, user={user.id if user else 'anonymous'}, "
        f"content_length={len(msg_request.content)}"
    )
    
    # Get session - check ownership
    query = {"_id": session_id}
    if user:
        query["user_id"] = user.id
    
    try:
        doc = await collection.find_one(query)
    except Exception as e:
        logger.error(
            f"Database error finding session: session_id={session_id}, "
            f"error={type(e).__name__}: {str(e)}\n{traceback.format_exc()}"
        )
        raise HTTPException(
            status_code=500,
            detail="Unable to retrieve chat session. Please try again."
        )
    
    if not doc:
        logger.warning(
            f"Session not found: session_id={session_id}, user_id={user.id if user else 'anonymous'}"
        )
        raise HTTPException(status_code=404, detail="Session not found")
    
    session_model = doc.get("model", settings.llm_model)
    logger.debug(f"Using model: {session_model} for session {session_id}")
    
    # Create user message with attachments
    attachment_list = None
    if msg_request.attachments:
        attachment_list = [a.model_dump() for a in msg_request.attachments]
    
    user_message = Message(
        role="user",
        content=msg_request.content,
        attachments=attachment_list
    )
    
    # Build conversation history for the agent
    messages = doc.get("messages", [])
    conversation_history = [
        {"role": msg["role"], "content": msg["content"]}
        for msg in messages[-20:]  # Last 20 messages
    ]
    
    # Get active profile information
    active_profile_key = None
    active_profile_database = None
    try:
        from src.profile import get_profile_manager
        pm = get_profile_manager(settings.profiles_path)
        active_profile_key = pm.active_profile_key
        if pm.active_profile:
            active_profile_database = pm.active_profile.database
    except Exception as e:
        logger.warning(f"Could not get active profile: {e}")
    
    # Determine agent mode
    agent_mode_str = msg_request.agent_mode or settings.agent_mode
    try:
        agent_mode = AgentMode(agent_mode_str)
    except ValueError:
        agent_mode = AgentMode.AUTO
    
    # Configure federated agent - model resolution priority:
    # session override (admin-only) > global settings
    req_id = uuid.uuid4().hex[:8]
    is_admin = user.is_admin if user and hasattr(user, "is_admin") else False
    
    if is_admin and doc.get("orchestrator_model"):
        orchestrator_model = doc["orchestrator_model"]
        model_source = "session_override"
    else:
        orchestrator_model = settings.orchestrator_model
        model_source = "global_config"
    
    if is_admin and doc.get("worker_model"):
        worker_model = doc["worker_model"]
    else:
        worker_model = settings.worker_model
    
    logger.info(f"[req={req_id}] Model routing: orchestrator={orchestrator_model}, worker={worker_model}, source={model_source}, session_model={session_model}")
    
    # Create activity logger for observability
    activity_logger = ActivityLogger(
        db=db.db, is_admin=is_admin, request_id=req_id,
        session_id=session_id, user_id=user.id if user else "anon"
    )
    
    register_active_request(
        request_id=req_id, session_id=session_id,
        user_id=user.id if user else "anon",
        model=orchestrator_model, is_admin=is_admin
    )
    
    config = AgentModeConfig(
        mode=agent_mode,
        orchestrator_model=orchestrator_model,
        worker_model=worker_model,
        max_iterations=settings.agent_max_iterations,
        parallel_workers=settings.agent_parallel_workers,
        request_id=req_id,
        is_admin=is_admin,
        model_source=model_source
    )
    
    # Create and run federated agent
    agent = FederatedAgent(config=config, strategy_id=msg_request.strategy_id, activity_logger=activity_logger)
    generation_start = time.time()
    
    try:
        response_text, trace = await agent.process(
            user_message=msg_request.content,
            user_id=user.id if user else "anonymous",
            user_email=user.email if user else "anonymous@local",
            session_id=session_id,
            conversation_history=conversation_history,
            active_profile_key=active_profile_key,
            active_profile_database=active_profile_database,
            accessible_profile_keys=[active_profile_key] if active_profile_key else None,
            language=msg_request.language
        )
    except Exception as e:
        logger.error(
            f"Federated agent error: session={session_id}, "
            f"error_type={type(e).__name__}, error={str(e)}\n{traceback.format_exc()}"
        )
        raise HTTPException(
            status_code=500,
            detail="An error occurred while processing your request. Please try again."
        )
    finally:
        unregister_active_request(req_id)
        await agent.cleanup()
        await activity_logger.flush()
    
    generation_time = time.time() - generation_start
    total_time = time.time() - start_time
    
    # Get token counts from trace
    total_tokens = trace.total_tokens
    input_tokens = trace.orchestrator_tokens  # Rough approximation
    output_tokens = trace.worker_tokens
    
    logger.info(
        f"Federated agent response: session={session_id}, mode={agent_mode}, "
        f"iterations={trace.iterations}, tokens={total_tokens}, "
        f"generation_time={generation_time:.2f}s, total_time={total_time:.2f}s"
    )
    
    # Calculate stats
    tokens_per_second = output_tokens / generation_time if generation_time > 0 else 0
    cost = trace.estimated_cost_usd or calculate_cost(session_model, input_tokens, output_tokens)
    
    # Convert trace to response format
    trace_response = trace.to_response_dict()

    # Strategy OS trace (T3 / Task 91): when the coordinator ran the
    # Strategy DAG (or attempted to) it stashes a StrategyTraceResponse
    # on ``agent.strategy_trace``. Serialise here so persistence and
    # the frontend payload pick it up alongside the legacy trace.
    strategy_trace_payload: Optional[Dict[str, Any]] = None
    if agent.strategy_trace is not None:
        try:
            strategy_trace_payload = agent.strategy_trace.model_dump(mode="json")
        except Exception as e:  # noqa: BLE001 - trace serialisation must not fail the request
            logger.warning(f"Failed to serialise strategy_trace for session={session_id}: {e}")
            strategy_trace_payload = None
    
    # Build sources from trace
    sources = []
    for doc_ref in trace.all_documents[:10]:  # Top 10 documents
        sources.append({
            "title": doc_ref.title,
            "source": doc_ref.document_source or doc_ref.metadata.get("document_source", ""),
            "source_type": doc_ref.source_type,
            "database": doc_ref.source_database,
            "relevance": doc_ref.similarity_score,
            "excerpt": doc_ref.excerpt[:300]
        })
    for web_ref in trace.all_web_links[:5]:  # Top 5 web links
        sources.append({
            "title": web_ref.title,
            "source": "web",
            "url": web_ref.url,
            "excerpt": web_ref.excerpt[:300]
        })
    
    assistant_message = Message(
        role="assistant",
        content=response_text,
        model=session_model,
        sources=sources if sources else None,
        agent_trace=trace_response,
        strategy_trace=strategy_trace_payload,
        stats=MessageStats(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=total_tokens,
            cost_usd=cost,
            tokens_per_second=round(tokens_per_second, 1),
            latency_ms=round(total_time * 1000, 0)
        )
    )
    
    # Update session stats
    current_stats = doc.get("stats", {})
    new_stats = {
        "total_messages": current_stats.get("total_messages", 0) + 2,
        "total_input_tokens": current_stats.get("total_input_tokens", 0) + input_tokens,
        "total_output_tokens": current_stats.get("total_output_tokens", 0) + output_tokens,
        "total_tokens": current_stats.get("total_tokens", 0) + total_tokens,
        "total_cost_usd": current_stats.get("total_cost_usd", 0) + cost,
    }
    
    # Calculate averages
    msg_count = new_stats["total_messages"] // 2  # Number of exchanges
    if msg_count > 0:
        new_stats["avg_tokens_per_second"] = round(
            (current_stats.get("avg_tokens_per_second", 0) * (msg_count - 1) + tokens_per_second) / msg_count, 1
        )
        new_stats["avg_latency_ms"] = round(
            (current_stats.get("avg_latency_ms", 0) * (msg_count - 1) + total_time * 1000) / msg_count, 0
        )
    
    # Auto-generate title using LLM after 3 exchanges (6 messages)
    title_update = {}
    message_count_after_this = len(messages) + 2  # +2 for user and assistant messages being added
    
    # Generate title on first message (simple) or after 3 exchanges (LLM-based)
    if len(messages) == 0:
        # First message - use first few words as placeholder
        first_words = msg_request.content.split()[:6]
        title = " ".join(first_words)
        if len(title) > 40:
            title = title[:40] + "..."
        title_update["title"] = title
    elif message_count_after_this == 6:  # After 3 exchanges (3 user + 3 assistant = 6)
        # Generate a better title using LLM
        try:
            import litellm
            
            # Build conversation summary for title generation
            conversation_summary = []
            for msg in messages[-6:]:  # Last 6 messages
                role = "User" if msg["role"] == "user" else "Assistant"
                content_preview = msg["content"][:200] if len(msg["content"]) > 200 else msg["content"]
                conversation_summary.append(f"{role}: {content_preview}")
            conversation_summary.append(f"User: {msg_request.content[:200]}")
            
            title_prompt = [
                {
                    "role": "system",
                    "content": "Generate a short, descriptive title (max 8 words) for this conversation. Return ONLY the title, nothing else."
                },
                {
                    "role": "user",
                    "content": "\n".join(conversation_summary)
                }
            ]
            
            # Resolve provider from model prefix for proper routing
            title_model = session_model
            title_api_base = settings.llm_base_url if settings.llm_base_url else None
            title_api_key = settings.llm_api_key
            if session_model.startswith("ollama/"):
                title_api_base = settings.ollama_base_url
                title_api_key = ""  # Ollama doesn't need an API key
            
            title_response = await litellm.acompletion(
                model=title_model,
                messages=title_prompt,
                temperature=0.7,
                max_tokens=30,
                api_key=title_api_key,
                api_base=title_api_base,
            )
            
            generated_title = title_response.choices[0].message.content.strip()
            # Clean up the title - remove quotes if present, limit length
            generated_title = generated_title.strip('"\'')
            words = generated_title.split()[:8]  # Max 8 words
            generated_title = " ".join(words)
            if generated_title:
                title_update["title"] = generated_title
                logger.info(f"Generated title for session {session_id}: {generated_title}")
        except Exception as e:
            logger.warning(f"Failed to generate title for session {session_id}: {e}")
            # Keep existing title if generation fails
    
    # Update session in database
    try:
        await collection.update_one(
            {"_id": session_id},
            {
                "$push": {
                    "messages": {
                        "$each": [user_message.model_dump(), assistant_message.model_dump()]
                    }
                },
                "$set": {
                    "updated_at": datetime.now(),
                    "stats": new_stats,
                    **title_update
                }
            }
        )
        logger.debug(f"Session updated successfully: session_id={session_id}")
    except Exception as e:
        logger.error(
            f"Failed to update session in database: session_id={session_id}, "
            f"error={type(e).__name__}: {str(e)}\n{traceback.format_exc()}"
        )
        # The response was generated successfully, so we return it even if DB update fails
        logger.warning(f"Returning response despite DB update failure for session {session_id}")
    
    return {
        "user_message": user_message,
        "assistant_message": assistant_message,
        "session_stats": SessionStats(**new_stats),
        "title": title_update.get("title"),  # Return updated title if changed
        "agent_trace": trace_response  # Full trace for transparency
    }


# ============== Streaming Message Endpoint ==============

@router.post("/{session_id}/messages/stream")
async def send_message_stream(
    request: Request,
    session_id: str,
    user: Optional[UserResponse] = Depends(get_current_user)
):
    """Send a message and stream back agent operations via SSE.
    
    This endpoint streams real-time updates as the agent processes:
    - Orchestrator steps (analyze, plan, evaluate, synthesize)
    - Worker executions with search results
    - Final response with full trace
    
    Event types:
    - orchestrator_step: An orchestrator phase completed
    - worker_step: A worker task completed
    - trace_update: Updated aggregate stats
    - response: Final response with full data
    - error: An error occurred
    """
    # Manually parse the request body to avoid FastAPI body parsing issues
    try:
        body_bytes = await request.body()
        body_data = json.loads(body_bytes)
        msg_request = SendMessageRequest(**body_data)
    except json.JSONDecodeError as e:
        raise HTTPException(status_code=400, detail=f"Invalid JSON: {str(e)}")
    except Exception as e:
        raise HTTPException(status_code=422, detail=f"Invalid request data: {str(e)}")
    
    db = request.app.state.db
    collection = await get_sessions_collection(request)

    # Stamp interactive-chat activity for the strategy resource snapshot
    # collector (Task 86 / F9). Best-effort; never breaks the SSE setup.
    tracker = getattr(request.app.state, "activity_tracker", None)
    if tracker is not None:
        try:
            await tracker.mark_active()
        except Exception as _exc:  # noqa: BLE001 - never break chat
            logger.debug(
                "activity_tracker.mark_active failed (non-fatal): %s", _exc
            )
    
    # Validate session
    query = {"_id": session_id}
    if user:
        query["user_id"] = user.id
    
    doc = await collection.find_one(query)
    if not doc:
        raise HTTPException(status_code=404, detail="Session not found")
    
    async def event_generator() -> AsyncGenerator[str, None]:
        """Generate SSE events as agent processes."""
        start_time = time.time()
        
        try:
            # Get session model and profile info
            session_model = doc.get("model", settings.llm_model)
            messages = doc.get("messages", [])
            conversation_history = [
                {"role": msg["role"], "content": msg["content"]}
                for msg in messages[-20:]
            ]
            
            # Get active profile
            active_profile_key = None
            active_profile_database = None
            try:
                from src.profile import get_profile_manager
                pm = get_profile_manager(settings.profiles_path)
                active_profile_key = pm.active_profile_key
                if pm.active_profile:
                    active_profile_database = pm.active_profile.database
            except Exception as e:
                logger.warning(f"Could not get active profile: {e}")
            
            # Determine agent mode
            agent_mode_str = msg_request.agent_mode or settings.agent_mode
            try:
                agent_mode = AgentMode(agent_mode_str)
            except ValueError:
                agent_mode = AgentMode.AUTO
            
            # Configure agent - model resolution priority:
            # session override (admin-only) > global settings
            stream_req_id = uuid.uuid4().hex[:8]
            stream_is_admin = user.is_admin if user and hasattr(user, "is_admin") else False
            
            if stream_is_admin and doc.get("orchestrator_model"):
                orchestrator_model = doc["orchestrator_model"]
                model_source = "session_override"
            else:
                orchestrator_model = settings.orchestrator_model
                model_source = "global_config"
            
            if stream_is_admin and doc.get("worker_model"):
                worker_model = doc["worker_model"]
            else:
                worker_model = settings.worker_model
            
            logger.info(f"[req={stream_req_id}] Stream model routing: orchestrator={orchestrator_model}, worker={worker_model}, source={model_source}, session_model={session_model}")
            
            # Create activity logger for observability
            stream_activity_logger = ActivityLogger(
                db=db.db, is_admin=stream_is_admin, request_id=stream_req_id,
                session_id=session_id, user_id=user.id if user else "anon"
            )
            
            register_active_request(
                request_id=stream_req_id, session_id=session_id,
                user_id=user.id if user else "anon",
                model=orchestrator_model, is_admin=stream_is_admin
            )
            
            config = AgentModeConfig(
                mode=agent_mode,
                orchestrator_model=orchestrator_model,
                worker_model=worker_model,
                max_iterations=settings.agent_max_iterations,
                parallel_workers=settings.agent_parallel_workers,
                request_id=stream_req_id,
                is_admin=stream_is_admin,
                model_source=model_source
            )
            
            agent = FederatedAgent(config=config, strategy_id=msg_request.strategy_id, activity_logger=stream_activity_logger)
            
            # Send initial event
            yield f"data: {json.dumps({'type': 'start', 'mode': agent_mode_str, 'models': {'orchestrator': orchestrator_model, 'worker': worker_model}})}\n\n"
            
            # Create event queue for real-time streaming
            event_queue: asyncio.Queue = asyncio.Queue()
            response_holder = {'text': '', 'trace': None, 'error': None}
            
            async def on_event(event_type: str, event_data: dict):
                """Callback to receive real-time events from agent."""
                await event_queue.put({'type': event_type, 'data': event_data})
            
            async def process_agent():
                """Run agent processing in background."""
                try:
                    response_text, trace = await agent.process(
                        user_message=msg_request.content,
                        user_id=user.id if user else "anonymous",
                        user_email=user.email if user else "anonymous@local",
                        session_id=session_id,
                        conversation_history=conversation_history,
                        active_profile_key=active_profile_key,
                        active_profile_database=active_profile_database,
                        accessible_profile_keys=[active_profile_key] if active_profile_key else None,
                        on_event=on_event,
                        language=msg_request.language
                    )
                    response_holder['text'] = response_text
                    response_holder['trace'] = trace
                except Exception as e:
                    logger.error(f"Agent processing error: {e}")
                    response_holder['error'] = str(e)
                finally:
                    # Signal completion
                    await event_queue.put({'type': 'done', 'data': {}})
            
            # Start agent processing in background
            agent_task = asyncio.create_task(process_agent())
            
            # Stream events as they arrive.
            #
            # Two independent caps, both configurable via settings:
            #   - idle_timeout: seconds of silence (no agent events) before
            #     we give up. Reset every time an event is forwarded.
            #   - total_timeout: absolute wall-clock cap for the entire
            #     streamed response. Catches runaway loops.
            # Keepalive pings are emitted on every short-idle interval so
            # Cloudflare / reverse proxies do not close idle SSE connections.
            KEEPALIVE_INTERVAL = 15  # seconds between heartbeats
            idle_timeout = max(KEEPALIVE_INTERVAL, int(settings.agent_sse_idle_timeout))
            total_timeout = max(idle_timeout, int(settings.agent_sse_total_timeout))
            stream_started = time.time()
            idle_elapsed = 0
            timeout_reason: Optional[str] = None

            while True:
                total_elapsed = time.time() - stream_started
                if total_elapsed >= total_timeout:
                    timeout_reason = (
                        f"total wall-clock cap of {total_timeout}s reached "
                        f"(agent_sse_total_timeout)"
                    )
                    break
                if idle_elapsed >= idle_timeout:
                    timeout_reason = (
                        f"{idle_timeout}s without any agent events "
                        f"(agent_sse_idle_timeout)"
                    )
                    break

                # Bound the per-iteration wait so we still emit keepalives
                # and re-check the total cap even under sustained silence.
                wait_budget = min(
                    KEEPALIVE_INTERVAL,
                    max(1, idle_timeout - idle_elapsed),
                    max(1, int(total_timeout - total_elapsed)),
                )

                try:
                    event = await asyncio.wait_for(event_queue.get(), timeout=wait_budget)

                    if event['type'] == 'done':
                        break

                    # Progress received: reset idle counter.
                    idle_elapsed = 0

                    # Forward the event immediately
                    if event['type'] == 'phase':
                        yield f"data: {json.dumps({'type': 'phase', **event['data']})}\n\n"
                    elif event['type'] == 'orchestrator_step':
                        yield f"data: {json.dumps({'type': 'orchestrator_step', **event['data']})}\n\n"
                    elif event['type'] == 'worker_step':
                        yield f"data: {json.dumps({'type': 'worker_step', **event['data']})}\n\n"
                    elif event['type'] == 'strategy_node':
                        # Per-node Strategy DAG progress (Task 92 / T4)
                        yield f"data: {json.dumps({'type': 'strategy_node', **event['data']})}\n\n"
                    else:
                        yield f"data: {json.dumps(event)}\n\n"

                except asyncio.TimeoutError:
                    # No event received within the bounded wait. Emit an SSE
                    # keepalive to preserve the connection and accumulate
                    # idle time toward the idle cap.
                    idle_elapsed += wait_budget
                    yield f": keepalive\n\n"

            if timeout_reason is not None:
                logger.error(
                    f"[req={stream_req_id}] Agent SSE stream aborted: {timeout_reason}"
                )
                yield (
                    f"data: {json.dumps({'type': 'error', 'message': f'Processing timed out: {timeout_reason}'})}\n\n"
                )
                # Cancel the background agent task so we don't leak work.
                if not agent_task.done():
                    agent_task.cancel()
                    try:
                        await agent_task
                    except (asyncio.CancelledError, Exception):
                        pass
                unregister_active_request(stream_req_id)
                return
            
            # Wait for agent task to complete
            await agent_task
            
            if response_holder['error']:
                unregister_active_request(stream_req_id)
                yield f"data: {json.dumps({'type': 'error', 'message': response_holder['error']})}\n\n"
                return
            
            response_text = response_holder['text']
            trace = response_holder['trace']
            
            # Log response for debugging
            logger.info(f"Agent response text length: {len(response_text) if response_text else 0}")
            if not response_text:
                logger.error("Agent returned empty response text!")
                response_text = "I apologize, but I was unable to generate a response. Please try again."
            
            await agent.cleanup()
            await stream_activity_logger.flush()
            unregister_active_request(stream_req_id)
            
            # Calculate final stats
            generation_time = time.time() - start_time
            total_tokens = trace.total_tokens
            tokens_per_second = total_tokens / generation_time if generation_time > 0 and total_tokens > 0 else 0
            
            # Send final response
            trace_response = trace.to_response_dict()

            # Strategy OS trace (Task 92 / T4): mirror the non-streaming
            # path so SSE clients receive the same trace shape.
            strategy_trace_sse: Optional[Dict[str, Any]] = None
            if agent.strategy_trace is not None:
                try:
                    strategy_trace_sse = agent.strategy_trace.model_dump(mode="json")
                except Exception as e:  # noqa: BLE001 - never fail the stream
                    logger.warning(
                        f"[req={stream_req_id}] Failed to serialise strategy_trace: {e}"
                    )
                    strategy_trace_sse = None

            # Build sources
            sources = []
            for doc_ref in trace.all_documents[:10]:
                sources.append({
                    "title": doc_ref.title,
                    "source": doc_ref.document_source or doc_ref.metadata.get("document_source", ""),
                    "source_type": doc_ref.source_type,
                    "database": doc_ref.source_database,
                    "relevance": doc_ref.similarity_score,
                    "excerpt": doc_ref.excerpt[:300]
                })
            
            final_event = {
                'type': 'response',
                'content': response_text,
                'sources': sources,
                'stats': {
                    'total_tokens': total_tokens,
                    'orchestrator_tokens': trace.orchestrator_tokens,
                    'worker_tokens': trace.worker_tokens,
                    'cost_usd': trace.estimated_cost_usd,
                    'tokens_per_second': round(tokens_per_second, 1),
                    'latency_ms': round(generation_time * 1000, 0)
                },
                'trace': trace_response,
                'strategy_trace': strategy_trace_sse,
            }
            yield f"data: {json.dumps(final_event)}\n\n"
            
            # Update session in database (same as non-streaming)
            user_message = Message(
                role="user",
                content=msg_request.content,
                attachments=[a.model_dump() for a in msg_request.attachments] if msg_request.attachments else None
            )
            
            assistant_message = Message(
                role="assistant",
                content=response_text,
                model=session_model,
                sources=sources if sources else None,
                agent_trace=trace_response,
                strategy_trace=strategy_trace_sse,
                stats=MessageStats(
                    input_tokens=trace.orchestrator_tokens,
                    output_tokens=trace.worker_tokens,
                    total_tokens=total_tokens,
                    cost_usd=trace.estimated_cost_usd,
                    tokens_per_second=round(tokens_per_second, 1),
                    latency_ms=round(generation_time * 1000, 0)
                )
            )
            
            current_stats = doc.get("stats", {})
            new_stats = {
                "total_messages": current_stats.get("total_messages", 0) + 2,
                "total_tokens": current_stats.get("total_tokens", 0) + total_tokens,
                "total_cost_usd": current_stats.get("total_cost_usd", 0) + trace.estimated_cost_usd,
            }
            
            # Auto-generate title (same logic as non-streaming path)
            title_update = {}
            message_count_after_this = len(messages) + 2  # +2 for user and assistant messages being added
            
            if len(messages) == 0:
                # First message - use first few words as placeholder
                first_words = msg_request.content.split()[:6]
                title = " ".join(first_words)
                if len(title) > 40:
                    title = title[:40] + "..."
                title_update["title"] = title
            elif message_count_after_this == 6:  # After 3 exchanges
                # Generate a better title using LLM
                try:
                    import litellm
                    
                    conversation_summary = []
                    for msg in messages[-6:]:
                        role = "User" if msg["role"] == "user" else "Assistant"
                        content_preview = msg["content"][:200] if len(msg["content"]) > 200 else msg["content"]
                        conversation_summary.append(f"{role}: {content_preview}")
                    conversation_summary.append(f"User: {msg_request.content[:200]}")
                    
                    title_prompt = [
                        {
                            "role": "system",
                            "content": "Generate a short, descriptive title (max 8 words) for this conversation. Return ONLY the title, nothing else."
                        },
                        {
                            "role": "user",
                            "content": "\n".join(conversation_summary)
                        }
                    ]
                    
                    # Resolve provider from model prefix for proper routing
                    title_model = session_model
                    title_api_base = settings.llm_base_url if settings.llm_base_url else None
                    title_api_key = settings.llm_api_key
                    if session_model.startswith("ollama/"):
                        title_api_base = settings.ollama_base_url
                        title_api_key = ""  # Ollama doesn't need an API key
                    
                    title_response = await litellm.acompletion(
                        model=title_model,
                        messages=title_prompt,
                        temperature=0.7,
                        max_tokens=30,
                        api_key=title_api_key,
                        api_base=title_api_base,
                    )
                    
                    generated_title = title_response.choices[0].message.content.strip()
                    generated_title = generated_title.strip('"\'')
                    words = generated_title.split()[:8]
                    generated_title = " ".join(words)
                    if generated_title:
                        title_update["title"] = generated_title
                        logger.info(f"Generated title for session {session_id}: {generated_title}")
                except Exception as e:
                    logger.warning(f"Failed to generate title for session {session_id}: {e}")
            
            await collection.update_one(
                {"_id": session_id},
                {
                    "$push": {
                        "messages": {
                            "$each": [user_message.model_dump(), assistant_message.model_dump()]
                        }
                    },
                    "$set": {
                        "updated_at": datetime.now(),
                        "stats": new_stats,
                        **title_update
                    }
                }
            )
            
            # Send title update event if title changed, so frontend can update sidebar
            if title_update:
                yield f"data: {json.dumps({'type': 'title_update', 'title': title_update['title']})}\n\n"
            
            yield f"data: {json.dumps({'type': 'done'})}\n\n"
            
        except Exception as e:
            logger.error(f"Streaming error: {e}\n{traceback.format_exc()}")
            unregister_active_request(stream_req_id)
            yield f"data: {json.dumps({'type': 'error', 'message': str(e)})}\n\n"
    
    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no"  # Disable nginx buffering
        }
    )


@router.delete("/{session_id}/messages")
async def clear_messages(
    request: Request,
    session_id: str,
    user: Optional[UserResponse] = Depends(get_current_user)
):
    """Clear all messages in a session."""
    collection = await get_sessions_collection(request)
    
    # Check ownership
    query = {"_id": session_id}
    if user:
        query["user_id"] = user.id
    
    result = await collection.update_one(
        query,
        {
            "$set": {
                "messages": [],
                "stats": SessionStats().model_dump(),
                "updated_at": datetime.now()
            }
        }
    )
    
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Session not found")
    
    return {"success": True}


# ============== Utility Endpoints ==============
# NOTE: These endpoints use "meta/" prefix to avoid conflict with /{session_id}

@router.get("/meta/models")
async def get_available_models():
    """Get list of available models with pricing."""
    return {
        "models": [
            {"id": model_id, "pricing": pricing}
            for model_id, pricing in MODEL_PRICING.items()
            if model_id != "default"
        ]
    }


@router.get("/meta/pricing")
async def get_model_pricing_info():
    """Get pricing information for all models."""
    return {
        "models": [
            ModelInfo(id=model_id, pricing=pricing)
            for model_id, pricing in MODEL_PRICING.items()
            if model_id != "default"
        ]
    }


@router.post("/meta/estimate-tokens")
async def estimate_tokens_endpoint(
    attachments: List[AttachmentInfo]
):
    """
    Estimate tokens for a list of attachments.
    
    Returns individual token estimates and total for price calculation.
    """
    estimates = []
    total = 0
    
    for attachment in attachments:
        tokens = estimate_attachment_tokens(attachment)
        estimates.append({
            "filename": attachment.filename,
            "content_type": attachment.content_type,
            "size_bytes": attachment.size_bytes,
            "token_estimate": tokens
        })
        total += tokens
    
    return {
        "attachments": estimates,
        "total_tokens": total,
        "cost_estimates": {
            model_id: calculate_cost(model_id, total, 0)
            for model_id in ["gpt-4o", "gpt-4o-mini", "gpt-4-turbo"]
        }
    }
