"""The API server: local by default, a bearer token on every route, cross-origin only from localhost."""
import types

import pytest
from fastapi.testclient import TestClient
from starlette.routing import Mount, Route, WebSocketRoute
from starlette.websockets import WebSocketDisconnect

from tanishi import core
from tanishi.api import server
from tanishi.core import TanishiConfig

TOKEN = "test-token-123"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture(autouse=True)
def quiet_env(monkeypatch):
    for name in ("TANISHI_HOST", "TANISHI_OFFLINE"):
        monkeypatch.delenv(name, raising=False)


def use_token(monkeypatch, tmp_path, token):
    if token is None:
        monkeypatch.delenv("TANISHI_API_TOKEN", raising=False)
    else:
        monkeypatch.setenv("TANISHI_API_TOKEN", token)
    monkeypatch.setattr(core, "_config", TanishiConfig(_env_file=None, tanishi_home=tmp_path / "tanishi"))


@pytest.fixture
def client(monkeypatch, tmp_path):
    use_token(monkeypatch, tmp_path, TOKEN)
    return TestClient(server.app, raise_server_exceptions=False)  # no lifespan: no brain, no network


def http_routes():
    found = []
    for route in server.app.routes:
        assert isinstance(route, (Route, WebSocketRoute)) and not isinstance(route, Mount), route
        if isinstance(route, Route):
            path = route.path.replace("{asset_path:path}", "x.js").replace("{query}", "x").replace("{task_id}", "x")
            found += [(method, path) for method in sorted(route.methods)]
    return found


def test_binds_to_localhost_by_default(monkeypatch):
    assert TanishiConfig(_env_file=None).host == "127.0.0.1"


def test_main_serves_on_localhost(monkeypatch, tmp_path):
    import uvicorn

    use_token(monkeypatch, tmp_path, TOKEN)
    started = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: started.update(kwargs))
    monkeypatch.setattr("sys.argv", ["tanishi-server"])
    server.main()
    assert started["host"] == "127.0.0.1"


@pytest.mark.parametrize("token", [None, "", "   "])
def test_main_refuses_to_start_without_a_token(monkeypatch, tmp_path, token):
    import uvicorn

    use_token(monkeypatch, tmp_path, token)
    started = []
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: started.append(1))
    monkeypatch.setattr("sys.argv", ["tanishi-server"])
    with pytest.raises(SystemExit, match="TANISHI_API_TOKEN"):
        server.main()
    assert started == []


def test_every_route_needs_the_token(client):
    routes = http_routes()
    assert ("GET", "/memory") in routes and ("POST", "/chat") in routes and ("GET", "/openapi.json") in routes
    open_routes = [(m, p) for m, p in routes if client.request(m, p).status_code != 401]
    assert open_routes == []


def test_an_unknown_path_needs_the_token_too(client):
    assert client.get("/no-such-page").status_code == 401
    assert client.get("/no-such-page", headers=AUTH).status_code == 404


@pytest.mark.parametrize("header", [
    "Bearer wrong", "Bearer", "Bearer ", TOKEN, f"Basic {TOKEN}", f"Bearer {TOKEN}x", f"Bearer {TOKEN[:-1]}",
    "Bearer t\u00f6ken".encode("latin-1"),
])
def test_a_bad_token_gets_401(client, header):
    reply = client.get("/health", headers={"Authorization": header})
    assert reply.status_code == 401
    assert reply.headers["www-authenticate"] == "Bearer"


def test_the_token_in_the_url_is_not_accepted(client):
    assert client.get(f"/health?token={TOKEN}").status_code == 401


def test_the_right_token_gets_in(client):
    assert client.get("/health", headers=AUTH).status_code == 200
    assert client.get("/health", headers={"Authorization": f"bearer {TOKEN}"}).status_code == 200


@pytest.mark.parametrize("token", [None, "", "   "])
@pytest.mark.parametrize("header", [None, "Bearer ", "Bearer    ", "Bearer None"])
def test_no_configured_token_means_nobody_gets_in(monkeypatch, tmp_path, token, header):
    """`uvicorn tanishi.api.server:app` skips main(), so the app itself must fail closed."""
    use_token(monkeypatch, tmp_path, token)
    client = TestClient(server.app, raise_server_exceptions=False)
    assert client.get("/health", headers={"Authorization": header} if header else {}).status_code == 401


# --- websocket ---------------------------------------------------------------------------------

@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"},
                                     {**AUTH, "Origin": "http://evil.example"}])
def test_websocket_refuses(client, headers):
    with pytest.raises(WebSocketDisconnect), client.websocket_connect("/ws", headers=headers):
        pass


@pytest.mark.parametrize("origin", [None, "http://localhost:5173", "http://127.0.0.1:8888"])
def test_websocket_accepts_the_token(client, origin):
    headers = {**AUTH, "Origin": origin} if origin else AUTH
    with client.websocket_connect("/ws", headers=headers) as ws:
        ws.send_text('{"message": "hi"}')
        assert ws.receive_json() == {"type": "error", "detail": "Brain not initialized"}


# --- cross-origin ------------------------------------------------------------------------------

LOCAL = ["http://localhost", "http://localhost:5173", "http://127.0.0.1:8888", "https://localhost:3000",
         "http://[::1]:8888"]
FOREIGN = ["http://evil.example", "http://localhost.evil.example", "http://evil.example:8888", "null",
           "http://127.0.0.1.evil.example", "http://notlocalhost", "http://localhost:80@evil.example",
           "http://192.168.1.5:8888"]


@pytest.mark.parametrize("origin", LOCAL)
def test_localhost_origins_are_allowed(client, origin):
    reply = client.get("/health", headers={**AUTH, "Origin": origin})
    assert reply.headers["access-control-allow-origin"] == origin
    preflight = client.options("/chat", headers={"Origin": origin, "Access-Control-Request-Method": "POST",
                                                 "Access-Control-Request-Headers": "authorization"})
    assert preflight.status_code == 200
    assert preflight.headers["access-control-allow-origin"] == origin


@pytest.mark.parametrize("origin", FOREIGN)
def test_other_origins_are_not_allowed(client, origin):
    reply = client.get("/health", headers={**AUTH, "Origin": origin})
    assert "access-control-allow-origin" not in reply.headers
    preflight = client.options("/chat", headers={"Origin": origin, "Access-Control-Request-Method": "POST"})
    assert preflight.status_code == 400
    assert "access-control-allow-origin" not in preflight.headers


def test_a_401_is_readable_by_a_local_page(client):
    """Otherwise the dashboard sees a bare network error instead of "wrong token"."""
    reply = client.get("/health", headers={"Origin": "http://localhost:5173"})
    assert reply.status_code == 401
    assert reply.headers["access-control-allow-origin"] == "http://localhost:5173"


def test_memory_is_served_with_the_token_only(client, monkeypatch):
    fake = types.SimpleNamespace(get_stats=dict, get_all_core=lambda: {"fruit": "durian"},
                                 get_recent_memories=lambda n: [])
    monkeypatch.setattr(server, "memory", fake)
    assert "durian" not in client.get("/memory").text
    assert client.get("/memory", headers=AUTH).json()["core"] == {"fruit": "durian"}
