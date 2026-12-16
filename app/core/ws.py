import asyncio
from datetime import datetime, timezone
import json
from typing import Any, Dict, List

from fastapi import WebSocket, WebSocketDisconnect

WS_HEARTBEAT_INTERVAL_SECONDS = 45.0


class ConnectionManager:
    """Manages active WebSocket ticker subscribers."""

    def __init__(self) -> None:
        self.active_connections: List[WebSocket] = []

    async def connect(self, websocket: WebSocket) -> None:
        await websocket.accept()
        if websocket not in self.active_connections:
            self.active_connections.append(websocket)

    def disconnect(self, websocket: WebSocket) -> None:
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)

    async def broadcast(self, message: Dict[str, Any]) -> None:
        disconnected: List[WebSocket] = []
        for connection in list(self.active_connections):
            try:
                await connection.send_json(message)
            except Exception:
                disconnected.append(connection)
        for dead_conn in disconnected:
            self.disconnect(dead_conn)


ws_manager = ConnectionManager()


async def handle_ticker_websocket(
    websocket: WebSocket,
    *,
    heartbeat_interval_seconds: float = WS_HEARTBEAT_INTERVAL_SECONDS,
) -> None:
    """Handle /ws/ticker and /api/v1/ws/ticker connection lifecycle cleanly, including idle clients."""
    await ws_manager.connect(websocket)
    try:
        await websocket.send_json({
            "type": "CONNECTION_ESTABLISHED",
            "message": "Connected to AMETHEUS Live Tournament Engine Ticker",
            "channel": "ticker",
            "tournaments": [],
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })
        while True:
            try:
                data = await asyncio.wait_for(
                    websocket.receive_text(),
                    timeout=heartbeat_interval_seconds,
                )
            except asyncio.TimeoutError:
                await websocket.send_json({
                    "type": "HEARTBEAT",
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                })
                continue

            cleaned = (data or "").strip()
            if cleaned == "ping":
                await websocket.send_text("pong")
            elif cleaned.startswith("{"):
                try:
                    parsed = json.loads(cleaned)
                    if isinstance(parsed, dict) and parsed.get("type") == "ping":
                        await websocket.send_json({"type": "pong"})
                except ValueError:
                    pass
    except (WebSocketDisconnect, ConnectionError, RuntimeError):
        pass
    finally:
        ws_manager.disconnect(websocket)
