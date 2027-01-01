# api

### tanishi/api/__init__.py (2 lines)
Tanishi API Server — FastAPI + WebSocket (Phase 3-4).

### tanishi/api/server.py (534 lines)
Tanishi API Server v2 — REST + WebSocket + Dashboard.
- L141 class **RequireToken** Plain ASGI, so it covers every route: pages, assets, /docs, unknown paths and the websocket.
- L181 class **ChatRequest**
- L186 class **ChatResponse**
- L195 class **TaskToggle**
- L72 `async lifespan(app)`
- L204 `async dashboard()` Serve the configured dashboard.
- L218 `async dashboard_current()`
- L223 `async dashboard_legacy()`
- L231 `async dashboard_v2()`
- L239 `async dashboard_v2_assets(asset_path)`
- L251 `async status()`
- L261 `async health()`
- L277 `async chat(request)`
- L325 `async websocket_chat(websocket)`
- L384 `async get_memory()`
- L398 `async remember(body)`
- L410 `async recall(query)`
- L423 `async list_tasks()`
- L437 `async toggle_task(task_id, body)`
- L452 `async get_notifications()`
- L465 `async mark_read()`
- L479 `async screenshot(body)` Capture the screen and describe it, as the `take_screenshot` tool.
- L507 `main()`
