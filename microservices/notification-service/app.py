import json
import os
import threading
import time

import pybreaker
import requests
from flask import Flask, jsonify, request
from flask_socketio import SocketIO, join_room, emit as socket_emit

app = Flask(__name__)
app.config["SECRET_KEY"] = os.getenv("SECRET_KEY", "retro_notify_secret")

RABBITMQ_URL = os.getenv("RABBITMQ_URL", "amqp://retro:retro_secret@rabbitmq:5672/")
REDIS_URL = os.getenv("REDIS_URL", "redis://redis-notify:6379")
BOARD_SERVICE = os.getenv("BOARD_SERVICE_URL", "http://board-service:5001")

# Redis as message_queue enables Socket.IO events to be shared across multiple
# Notification Service replicas (Kubernetes 2-replica self-healing demo).
socketio = SocketIO(
    app,
    cors_allowed_origins="*",
    async_mode="threading",
    message_queue=REDIS_URL,
)

# In-memory presence: board_id -> { sid: {avatar, color, typing_in} }
_board_rooms: dict[str, dict] = {}
_rooms_lock = threading.Lock()

# Circuit breaker: Notification Service → Board Service
# After 3 consecutive failures, circuit opens for 30s.
board_breaker = pybreaker.CircuitBreaker(
    fail_max=3, reset_timeout=30, name="board-service"
)


# ── Circuit-broken Board Service call ─────────────────────────────────────────

@board_breaker
def _fetch_board(board_id: str) -> dict:
    resp = requests.get(f"{BOARD_SERVICE}/api/boards/{board_id}", timeout=2)
    resp.raise_for_status()
    return resp.json()


def _get_board_safe(board_id: str):
    """Returns board data or None if Board Service is unavailable (circuit open)."""
    try:
        return _fetch_board(board_id)
    except pybreaker.CircuitBreakerError:
        app.logger.warning(
            "Board-service circuit is OPEN — skipping initial board state for %s", board_id
        )
        return None
    except Exception as exc:
        app.logger.warning("Board-service call failed for %s: %s", board_id, exc)
        return None


# ── Presence helpers ──────────────────────────────────────────────────────────

def _emit_presence(board_id: str):
    with _rooms_lock:
        room = _board_rooms.get(board_id, {})
        users = [{"avatar": v["avatar"], "color": v["color"]} for v in room.values()]
        count = len(room)
    socketio.emit("presence", {"count": count, "users": users}, to=board_id)


def _emit_typing(board_id: str):
    with _rooms_lock:
        room = _board_rooms.get(board_id, {})
        typing = [
            {"avatar": v["avatar"], "color": v["color"], "column": v["typing_in"]}
            for v in room.values() if v["typing_in"]
        ]
    socketio.emit("typing_update", {"typing": typing}, to=board_id)


# ── Socket.IO handlers ────────────────────────────────────────────────────────

@socketio.on("join_board")
def on_join(data):
    board_id = data.get("board_id")
    if not board_id:
        return
    join_room(board_id)
    with _rooms_lock:
        _board_rooms.setdefault(board_id, {})[request.sid] = {
            "avatar": data.get("avatar", "?"),
            "color": data.get("color", "#6b7280"),
            "typing_in": None,
        }
    _emit_presence(board_id)

    # Optionally push the initial board state directly to the new joiner.
    # Wrapped with circuit breaker — if Board Service is down, we skip gracefully.
    board_data = _get_board_safe(board_id)
    if board_data:
        fac_state = {
            "phase": board_data.get("phase", "collecting"),
            "notes_revealed": board_data.get("notes_revealed", True),
            "columns_locked": board_data.get("columns_locked", False),
            "voting_ends_at": board_data.get("voting_ends_at"),
        }
        socket_emit("board_state", fac_state)


@socketio.on("typing_start")
def on_typing_start(data):
    board_id = data.get("board_id")
    column = data.get("column")
    if not board_id:
        return
    with _rooms_lock:
        if board_id in _board_rooms and request.sid in _board_rooms[board_id]:
            _board_rooms[board_id][request.sid]["typing_in"] = column
    _emit_typing(board_id)


@socketio.on("typing_stop")
def on_typing_stop(data):
    board_id = data.get("board_id")
    if not board_id:
        return
    with _rooms_lock:
        if board_id in _board_rooms and request.sid in _board_rooms[board_id]:
            _board_rooms[board_id][request.sid]["typing_in"] = None
    _emit_typing(board_id)


@socketio.on("disconnect")
def on_disconnect():
    sid = request.sid
    with _rooms_lock:
        for board_id, room in list(_board_rooms.items()):
            if sid in room:
                room.pop(sid)
                break
    # Re-emit presence after the lock is released
    for board_id, room in _board_rooms.items():
        if sid not in room:
            # Only re-emit if we just removed from this room
            pass
    # Simple approach: re-emit for all rooms (infrequent)
    with _rooms_lock:
        affected = [bid for bid, room in _board_rooms.items() if sid not in room]
    for board_id in affected:
        _emit_presence(board_id)


# ── RabbitMQ consumer ─────────────────────────────────────────────────────────

def _rabbitmq_consumer():
    """
    Background thread consuming all retroboard events and broadcasting
    the appropriate Socket.IO events to connected clients.
    """
    while True:
        try:
            import pika
            conn = pika.BlockingConnection(pika.URLParameters(RABBITMQ_URL))
            ch = conn.channel()
            ch.exchange_declare(exchange="retroboard", exchange_type="topic", durable=True)
            q = ch.queue_declare(queue="notify-service", durable=True)

            for key in [
                "board.note_added",
                "board.note_deleted",
                "vote.changed",
                "facilitator.state_changed",
            ]:
                ch.queue_bind(exchange="retroboard", queue="notify-service", routing_key=key)

            def on_message(ch, method, properties, body):
                try:
                    data = json.loads(body)
                    board_id = data.get("board_id")
                    if not board_id:
                        return
                    key = method.routing_key

                    if key in ("board.note_added", "board.note_deleted", "vote.changed"):
                        socketio.emit("board_updated", {}, to=board_id)

                    elif key == "facilitator.state_changed":
                        state = {
                            "phase": data.get("phase"),
                            "notes_revealed": data.get("notes_revealed"),
                            "columns_locked": data.get("columns_locked"),
                            "voting_ends_at": data.get("voting_ends_at"),
                        }
                        socketio.emit("board_state", state, to=board_id)
                        if data.get("also_refresh_notes"):
                            socketio.emit("board_updated", {}, to=board_id)

                except Exception as exc:
                    app.logger.error("Message handler error: %s", exc)

            ch.basic_consume(
                queue="notify-service", on_message_callback=on_message, auto_ack=True
            )
            app.logger.info("RabbitMQ consumer started")
            ch.start_consuming()
        except Exception as exc:
            app.logger.warning("RabbitMQ consumer error, retrying in 5s: %s", exc)
            time.sleep(5)


# ── Health ────────────────────────────────────────────────────────────────────

@app.route("/health")
def health():
    cb_state = board_breaker.current_state
    return jsonify({
        "status": "ok",
        "service": "notification-service",
        "circuit_breaker": {"board_service": cb_state},
    })


# Start consumer thread
_consumer_thread = threading.Thread(target=_rabbitmq_consumer, daemon=True)
_consumer_thread.start()

if __name__ == "__main__":
    socketio.run(app, host="0.0.0.0", port=5004, debug=False,
                 allow_unsafe_werkzeug=True)
