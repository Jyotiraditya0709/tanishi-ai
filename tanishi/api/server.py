"""
Tanishi API Server v2 — REST + WebSocket + Dashboard.

Serves the web dashboard and provides API endpoints for:
- Chat (with tool use)
- Memory (core + recall)
- Tasks (autonomy engine)
- Notifications
- Screenshot
- Status
"""

import os
import sys
import re
import hmac
import json
import uuid
import asyncio
import argparse
import threading
from datetime import datetime
from pathlib import Path
from contextlib import asynccontextmanager

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, FileResponse
from pydantic import BaseModel
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from typing import Optional

from tanishi import __version__
from tanishi.core import get_config
from tanishi.core.chat_context import chat_extra_context
from tanishi.core.brain import NoModelAvailableError, TanishiBrain
from tanishi.core.privacy import CloudBlockedError
from tanishi.tools import register_all_tools
from tanishi.tools.registry import REFUSED, ToolRegistry
from tanishi.memory.manager import MemoryManager
from tanishi.core.autonomy import AutonomyEngine
from tanishi.skills.skill_loader import SkillLoader


# ============================================================
# State
# ============================================================

brain: TanishiBrain = None
memory: MemoryManager = None
autonomy: AutonomyEngine = None
config = None


def _is_offline_requested() -> bool:
    v = os.getenv("TANISHI_OFFLINE", "").strip().lower()
    return v in {"1", "true", "on", "yes"}


def _apply_offline_overrides(cfg) -> bool:
    if not _is_offline_requested():
        return False
    cfg.offline_mode = True
    cfg.default_llm = "ollama"
    cfg.privacy_mode = True
    print("[offline] Tanishi starting in offline mode — all cloud calls disabled")
    return True


@asynccontextmanager
async def lifespan(app: FastAPI):
    global brain, memory, autonomy, config
    config = get_config()
    _apply_offline_overrides(config)
    if config.offline_mode:
        try:
            from tanishi.memory.embeddings import prewarm_local_embedder

            print("[embeddings] pre-warming local model in background...")
            threading.Thread(
                target=prewarm_local_embedder,
                daemon=True,
                name="embeddings-prewarm",
            ).start()
        except Exception as e:
            print(f"[embeddings] pre-warm skipped: {e}")

    # Tools — no approval callback: registry is fail-closed, so high-risk tools
    # (run_command, send_email, write_file, kill_process, control_system) are
    # intentionally DENIED in the API context (no human approver). By design.
    registry = ToolRegistry()
    register_all_tools(None, registry)
    SkillLoader().load_all(Path(__file__).resolve().parents[1] / "skills", registry)

    brain = TanishiBrain(tool_registry=registry)
    memory = MemoryManager(config.db_path)
    autonomy = AutonomyEngine(config.tanishi_home)

    # Start autonomy background loop
    async def brain_callback(command: str) -> str:
        resp = await brain.think(command)
        return resp.content

    autonomy.set_brain_callback(brain_callback)
    bg_task = asyncio.create_task(autonomy.run_background())

    status = brain.get_status()
    print(f"\n⚡ Tanishi API + Dashboard online")
    print(f"   Default LLM: {status.get('default_llm', '?')}")
    print(f"   Ollama: {status.get('ollama', '?')}")
    print(f"   Claude: {status['claude']}")
    print(f"   Tools: {status['tools']}")
    print(f"   Dashboard: http://localhost:{config.port}\n")

    yield

    autonomy.stop()
    bg_task.cancel()
    print("\n💤 Tanishi going to sleep...")


app = FastAPI(title="Project Tanishi", version=__version__, lifespan=lifespan)

# ============================================================
# Access: a bearer token on every route, cross-origin from localhost only
# ============================================================

LOCAL_ORIGIN = r"https?://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?"


def _token_ok(authorization: str) -> bool:
    """True for "Bearer <TANISHI_API_TOKEN>". With no token configured nothing is accepted."""
    expected = get_config().api_token.strip()
    scheme, _, given = authorization.partition(" ")
    if not expected or scheme.lower() != "bearer":
        return False
    return hmac.compare_digest(given.strip().encode("utf-8"), expected.encode("utf-8"))


class RequireToken:
    """Plain ASGI, so it covers every route: pages, assets, /docs, unknown paths and the websocket."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        headers = Headers(scope=scope)
        allowed = _token_ok(headers.get("authorization", ""))
        if scope["type"] == "websocket":
            # CORS does not apply to websockets, so the origin is checked here.
            origin = headers.get("origin")
            if allowed and (origin is None or re.fullmatch(LOCAL_ORIGIN, origin)):
                return await self.app(scope, receive, send)
            await receive()  # websocket.connect; closing before accept refuses the handshake
            return await send({"type": "websocket.close", "code": 1008, "reason": "Unauthorized"})
        if allowed:
            return await self.app(scope, receive, send)
        denied = JSONResponse({"detail": "Missing or wrong bearer token"}, status_code=401,
                              headers={"WWW-Authenticate": "Bearer"})
        return await denied(scope, receive, send)


# CORS is added last, so it runs first: it answers preflights, which never carry a token, and labels the 401s.
app.add_middleware(RequireToken)
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=LOCAL_ORIGIN,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ============================================================
# Models
# ============================================================

class ChatRequest(BaseModel):
    message: str
    mood: str = "casual"
    session_id: str = ""

class ChatResponse(BaseModel):
    response: str
    model_used: str
    tokens_in: int = 0
    tokens_out: int = 0
    tools_used: list = []
    session_id: str = ""
    timestamp: str = ""

class TaskToggle(BaseModel):
    enabled: bool


# ============================================================
# Dashboard
# ============================================================

@app.get("/", response_class=HTMLResponse)
async def dashboard():
    """Serve the configured dashboard."""
    use_new_frontend = os.getenv("TANISHI_NEW_FRONTEND", "off").lower() in {"1", "true", "on", "yes"}
    if use_new_frontend:
        v2_index = Path(__file__).parent.parent / "dashboard_v2" / "index.html"
        if v2_index.exists():
            return FileResponse(v2_index)
    dashboard_path = Path(__file__).parent.parent / "dashboard" / "index.html"
    if dashboard_path.exists():
        return HTMLResponse(content=dashboard_path.read_text(encoding="utf-8"))
    return HTMLResponse(content="<h1>Tanishi</h1><p>Dashboard not found.</p>")


@app.get("/dashboard", response_class=HTMLResponse)
async def dashboard_current():
    return await dashboard()


@app.get("/dashboard-legacy", response_class=HTMLResponse)
async def dashboard_legacy():
    dashboard_path = Path(__file__).parent.parent / "dashboard" / "index.html"
    if dashboard_path.exists():
        return HTMLResponse(content=dashboard_path.read_text(encoding="utf-8"))
    return HTMLResponse(content="<h1>Tanishi</h1><p>Legacy dashboard not found.</p>")


@app.get("/dashboard-v2")
async def dashboard_v2():
    v2_index = Path(__file__).parent.parent / "dashboard_v2" / "index.html"
    if v2_index.exists():
        return FileResponse(v2_index)
    raise HTTPException(status_code=404, detail="Dashboard v2 is not built yet")


@app.get("/assets/{asset_path:path}")
async def dashboard_v2_assets(asset_path: str):
    asset_file = Path(__file__).parent.parent / "dashboard_v2" / "assets" / asset_path
    if asset_file.exists():
        return FileResponse(asset_file)
    raise HTTPException(status_code=404, detail="Asset not found")


# ============================================================
# Core Endpoints
# ============================================================

@app.get("/status")
async def status():
    return {
        "brain": brain.get_status() if brain else {},
        "autonomy": autonomy.get_status() if autonomy else {},
        "offline_mode": bool(config.offline_mode) if config else False,
        "timestamp": datetime.now().isoformat(),
    }


@app.get("/health")
async def health():
    brain_status = brain.get_status() if brain else {}
    return {
        "ok": bool(brain and memory and autonomy),
        "tools": brain_status.get("tools", 0),
        "deps": {
            "brain": brain is not None,
            "memory": memory is not None,
            "autonomy": autonomy is not None,
            "llm_available": brain_status.get("claude") == "online"
            or brain_status.get("ollama") == "online",
        },
    }


@app.post("/chat", response_model=ChatResponse)
async def chat(request: ChatRequest):
    if not brain:
        raise HTTPException(status_code=503, detail="Brain not initialized")

    session_id = request.session_id or str(uuid.uuid4())
    brain.switch_session(session_id, max_turns=30)
    extra_context = chat_extra_context(memory, brain.tool_registry)

    try:
        response = await brain.think(
            user_input=request.message,
            mood=request.mood,
            extra_context=extra_context,
        )
    except (NoModelAvailableError, CloudBlockedError) as e:
        # No model can answer this (none configured or reachable, or the cloud is off limits): say so plainly.
        # The server itself is fine, so this is "unavailable", not an internal error.
        raise HTTPException(status_code=503, detail=f"No language model can answer right now: {e}") from None

    if memory:
        memory.log_message(session_id, "user", request.message)
        memory.log_message(
            session_id, "assistant", response.content, response.model_used
        )

    # Auto-learn from conversation
    # (never from a failed or refused turn: its text is an apology, not a conversation)
    try:
        if not response.failed:
            from tanishi.memory.auto_learn import AutoMemory
            # D26: extraction runs on the local model, or not at all; never on a cloud model.
            auto = AutoMemory(memory, local_chat=brain.local_model_reply)
            await auto.extract_and_store(request.message, response.content)
    except Exception:
        pass

    return ChatResponse(
        response=response.content,
        model_used=response.model_used,
        tokens_in=response.tokens_in,
        tokens_out=response.tokens_out,
        tools_used=response.tools_used,
        session_id=session_id,
        timestamp=datetime.now().isoformat(),
    )


@app.websocket("/ws")
async def websocket_chat(websocket: WebSocket):
    await websocket.accept()
    ws_session_id = str(uuid.uuid4())
    try:
        while True:
            data = await websocket.receive_text()
            user_message = ""
            session_id = ws_session_id
            try:
                obj = json.loads(data)
                if isinstance(obj, dict):
                    if isinstance(obj.get("message"), str):
                        user_message = obj["message"]
                    if isinstance(obj.get("session_id"), str) and obj["session_id"].strip():
                        session_id = obj["session_id"].strip()
                        ws_session_id = session_id
            except json.JSONDecodeError:
                user_message = data

            if not user_message:
                await websocket.send_text(
                    json.dumps({"type": "error", "detail": "Invalid websocket payload: expected JSON with 'message'"})
                )
                continue

            if not brain:
                await websocket.send_text(
                    json.dumps({"type": "error", "detail": "Brain not initialized"})
                )
                continue

            try:
                brain.switch_session(session_id, max_turns=30)
                ws_ctx = chat_extra_context(memory, brain.tool_registry)
                assembled = ""
                async for frame in brain.stream_think(user_message, extra_context=ws_ctx):
                    await websocket.send_text(json.dumps(frame))
                    if isinstance(frame, dict) and frame.get("type") == "chunk":
                        assembled += frame.get("text") or ""
                if brain.conversation_history:
                    last = brain.conversation_history[-1]
                    if last.role == "assistant":
                        assembled = last.content or assembled
                if memory:
                    memory.log_message(session_id, "user", user_message)
                    memory.log_message(session_id, "assistant", assembled, "")
            except Exception as e:
                await websocket.send_text(
                    json.dumps({"type": "error", "detail": str(e)})
                )
    except WebSocketDisconnect:
        pass


# ============================================================
# Memory Endpoints
# ============================================================

@app.get("/memory")
async def get_memory():
    if not memory:
        return {}
    return {
        "stats": memory.get_stats(),
        "core": memory.get_all_core(),
        "recent": [
            {"content": m.content, "category": m.category, "importance": m.importance}
            for m in memory.get_recent_memories(10)
        ],
    }


@app.post("/memory/remember")
async def remember(body: dict):
    fact = body.get("fact", "")
    if not fact:
        raise HTTPException(status_code=400, detail="No fact provided")
    from tanishi.memory.manager import MemoryEntry, new_memory_id
    entry_id = new_memory_id("api")
    entry = MemoryEntry(id=entry_id, content=fact, category="fact", importance=0.7, source="api")
    memory.remember(entry)
    return {"status": "remembered", "id": entry_id}


@app.get("/memory/recall/{query}")
async def recall(query: str):
    results = memory.recall(query)
    return [
        {"content": m.content, "category": m.category, "importance": m.importance}
        for m in results
    ]


# ============================================================
# Task Endpoints (Autonomy)
# ============================================================

@app.get("/tasks")
async def list_tasks():
    if not autonomy:
        return []
    return [
        {
            "id": t.id, "name": t.name, "description": t.description,
            "interval_minutes": t.interval_minutes, "enabled": t.enabled,
            "last_run": t.last_run, "run_count": t.run_count,
        }
        for t in autonomy.list_tasks()
    ]


@app.post("/tasks/{task_id}/toggle")
async def toggle_task(task_id: str, body: TaskToggle):
    if body.enabled:
        task = autonomy.enable_task(task_id)
    else:
        task = autonomy.disable_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return {"status": "updated", "enabled": task.enabled}


# ============================================================
# Notification Endpoints
# ============================================================

@app.get("/notifications")
async def get_notifications():
    if not autonomy:
        return []
    return [
        {
            "id": n.id, "message": n.message, "priority": n.priority,
            "source": n.source, "timestamp": n.timestamp, "read": n.read,
        }
        for n in autonomy.notifications[-20:]
    ]


@app.post("/notifications/read")
async def mark_read():
    if autonomy:
        autonomy.mark_all_read()
    return {"status": "done"}


# ============================================================
# Screenshot Endpoint
# ============================================================

DEFAULT_SCREEN_QUESTION = "What's on my screen?"


@app.post("/screenshot")
async def screenshot(body: dict | None = None):
    """Capture the screen and describe it, as the `take_screenshot` tool.

    The capture is a tool call like any other, so it goes through ToolRegistry.execute(): the Warden is asked first
    (when the guard is on, the default) and nothing is captured unless it allows the call. A refusal (the Warden
    denied it, could not be reached, or asked for an approval this API cannot give) is 403; a capture or
    description that failed is 502."""
    if not brain:
        raise HTTPException(status_code=503, detail="Brain not initialized")
    body = body if isinstance(body, dict) else {}
    question = body.get("question", DEFAULT_SCREEN_QUESTION)
    if not isinstance(question, str):
        raise HTTPException(status_code=400, detail="'question' must be a string")
    question = question.strip() or DEFAULT_SCREEN_QUESTION
    if "take_screenshot" not in brain.tool_registry.tools:
        raise HTTPException(status_code=501, detail="The screenshot tool is not available in this install")
    result = await brain.tool_registry.execute("take_screenshot", {"question": question})
    if result.success:
        return {"status": "captured", "result": result.output}
    if result.failure_kind == REFUSED:
        raise HTTPException(status_code=403, detail=f"Screenshot not allowed: {result.error}")
    raise HTTPException(status_code=502, detail=f"Screenshot failed: {result.error}")


# ============================================================
# Run
# ============================================================

def main():
    import uvicorn
    parser = argparse.ArgumentParser(description="Run Tanishi API server")
    parser.add_argument("--offline", action="store_true", help="force offline mode (Ollama only)")
    args = parser.parse_args()

    if args.offline:
        os.environ["TANISHI_OFFLINE"] = "1"

    config = get_config()
    if not config.api_token.strip():
        raise SystemExit(
            "TANISHI_API_TOKEN is not set, so the API server will not start.\n"
            'Make a token with: python -c "import secrets; print(secrets.token_urlsafe(32))"\n'
            "and put TANISHI_API_TOKEN=<token> in .env or the environment."
        )
    _apply_offline_overrides(config)
    from tanishi.safety_switch import startup_warning
    warning = startup_warning()  # F01: a guard turned off is said loudly at startup
    if warning:
        print(warning, file=sys.stderr)
    print(f"\n🧠 Starting Tanishi Dashboard on http://localhost:{config.port}")
    uvicorn.run(app, host=config.host, port=config.port)


if __name__ == "__main__":
    main()
