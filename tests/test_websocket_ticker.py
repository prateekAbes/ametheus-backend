import asyncio
import json
import socket
import threading

import pytest
import websockets
from fastapi.testclient import TestClient

from app.core.ws import ConnectionManager, handle_ticker_websocket, ws_manager
from app.main import app


def _collect_all_route_paths(routes, prefix: str = "") -> set[str]:
    paths: set[str] = set()
    for route in routes:
        path = getattr(route, "path", None)
        if path:
            paths.add(f"{prefix}{path}")
        orig_router = getattr(route, "original_router", None)
        if orig_router is not None:
            ctx = getattr(route, "include_context", None)
            sub_prefix = prefix + (getattr(ctx, "prefix", "") or "")
            paths.update(_collect_all_route_paths(orig_router.routes, prefix=sub_prefix))
        nested = getattr(route, "routes", None)
        if nested:
            paths.update(_collect_all_route_paths(nested, prefix=prefix))
    return paths


def test_websocket_ticker_routes_registered_for_both_canonical_and_root_paths():
    direct_ws_paths = {getattr(r, "path", None) for r in app.routes}
    assert "/api/v1/ws/ticker" in direct_ws_paths
    assert "/ws/ticker" in direct_ws_paths

    ws_paths = _collect_all_route_paths(app.router.routes)
    assert "/api/v1/ws/ticker" in ws_paths
    assert "/ws/ticker" in ws_paths


@pytest.mark.parametrize("ws_path", ["/api/v1/ws/ticker", "/ws/ticker"])
def test_websocket_ticker_handshake_ping_pong_and_clean_disconnect(ws_path):
    ws_manager.active_connections.clear()
    client = TestClient(app)

    with client.websocket_connect(ws_path) as ws:
        assert len(ws_manager.active_connections) == 1
        greeting = ws.receive_json()
        assert greeting["type"] == "CONNECTION_ESTABLISHED"
        assert greeting["channel"] == "ticker"
        assert isinstance(greeting["tournaments"], list)
        assert isinstance(greeting["timestamp"], str) and greeting["timestamp"]

        ws.send_text("ping")
        assert ws.receive_text() == "pong"

        ws.send_text(json.dumps({"type": "ping"}))
        assert ws.receive_json() == {"type": "pong"}

    assert ws_manager.active_connections == []


def test_websocket_bypasses_http_rate_limiter_middleware_and_deps_and_nginx_configured():
    from pathlib import Path
    from app.core.rate_limit import classify_rate_limit, rate_limiter

    # Saturate HTTP rate-limit bucket for testclient and verify WebSocket upgrade still passes untouched.
    rate_limiter.reset()
    policy = classify_rate_limit("GET", "/api/v1/games", api_prefix="/api/v1", is_authenticated=False)
    for _ in range(policy.limit + 5):
        rate_limiter.check(f"ip:testclient:{policy.category}", limit=policy.limit, window_seconds=policy.window_seconds)
    assert not rate_limiter.check(
        f"ip:testclient:{policy.category}", limit=policy.limit, window_seconds=policy.window_seconds
    ).allowed

    ws_manager.active_connections.clear()
    client = TestClient(app)
    with client.websocket_connect("/api/v1/ws/ticker", headers={"origin": "https://www.ametheus.games"}) as ws:
        payload = ws.receive_json()
        assert payload["type"] == "CONNECTION_ESTABLISHED"
    assert ws_manager.active_connections == []
    rate_limiter.reset()

    backend_root = Path(__file__).resolve().parents[1]
    reqs = (backend_root / "requirements.txt").read_text(encoding="utf-8")
    pyproj = (backend_root / "pyproject.toml").read_text(encoding="utf-8")
    assert "websockets" in reqs
    assert "websockets" in pyproj

    nginx_ws = (backend_root / "deploy" / "nginx" / "ametheus-ws.conf").read_text(encoding="utf-8")
    assert "location /api/v1/ws/" in nginx_ws
    assert "proxy_http_version 1.1;" in nginx_ws
    assert "proxy_set_header Upgrade $http_upgrade;" in nginx_ws
    assert 'proxy_set_header Connection "upgrade";' in nginx_ws
    assert "proxy_read_timeout 86400s;" in nginx_ws


@pytest.mark.asyncio
async def test_websocket_ticker_broadcast_idle_heartbeat_and_dead_socket_cleanup():
    manager = ConnectionManager()

    class _HealthySocket:
        def __init__(self):
            self.accepted = False
            self.sent_json = []

        async def accept(self):
            self.accepted = True

        async def send_json(self, payload):
            self.sent_json.append(payload)

    class _DeadSocket:
        async def accept(self):
            return None

        async def send_json(self, _payload):
            raise ConnectionResetError("client vanished mid-broadcast")

    healthy = _HealthySocket()
    dead = _DeadSocket()
    await manager.connect(healthy)
    await manager.connect(healthy)  # duplicate connect should remain idempotent
    await manager.connect(dead)
    assert len(manager.active_connections) == 2

    await manager.broadcast({"type": "TOURNAMENT_ENGINE_EVENT", "tournament_id": "t_1"})
    assert healthy.sent_json == [{"type": "TOURNAMENT_ENGINE_EVENT", "tournament_id": "t_1"}]
    assert manager.active_connections == [healthy]

    # Verify idle client receives keepalive HEARTBEAT without crashing, then disconnects cleanly
    class _IdleThenDisconnectSocket:
        def __init__(self):
            self.sent_json = []
            self.sent_text = []
            self._calls = 0

        async def accept(self):
            return None

        async def send_json(self, payload):
            self.sent_json.append(payload)

        async def send_text(self, text):
            self.sent_text.append(text)

        async def receive_text(self):
            self._calls += 1
            if self._calls == 1:
                await asyncio.sleep(0.2)
            raise ConnectionResetError("idle peer dropped")

    ws_manager.active_connections.clear()
    idle_ws = _IdleThenDisconnectSocket()
    await handle_ticker_websocket(idle_ws, heartbeat_interval_seconds=0.02)
    assert idle_ws.sent_json[0]["type"] == "CONNECTION_ESTABLISHED"
    assert any(msg.get("type") == "HEARTBEAT" for msg in idle_ws.sent_json[1:])
    assert ws_manager.active_connections == []


@pytest.mark.asyncio
async def test_websocket_ticker_real_uvicorn_handshake_and_idle_disconnect():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    import uvicorn

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    try:
        for _ in range(300):
            if server.started:
                break
            await asyncio.sleep(0.05)
        assert server.started is True

        for ws_path in ("/api/v1/ws/ticker", "/ws/ticker"):
            uri = f"ws://127.0.0.1:{port}{ws_path}"
            async with websockets.connect(uri, origin="https://www.ametheus.games") as ws:
                greeting = json.loads(await asyncio.wait_for(ws.recv(), timeout=5.0))
                assert greeting["type"] == "CONNECTION_ESTABLISHED"
                await ws.send("ping")
                pong = await asyncio.wait_for(ws.recv(), timeout=5.0)
                assert pong == "pong"
        await asyncio.sleep(0.05)
        assert ws_manager.active_connections == []
    finally:
        server.should_exit = True
        thread.join(timeout=3.0)
