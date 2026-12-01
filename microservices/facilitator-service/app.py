import json
import os
import threading
import time
from datetime import datetime, timedelta

from flask import Flask, jsonify, request
from flask_sqlalchemy import SQLAlchemy

app = Flask(__name__)
app.config["SQLALCHEMY_DATABASE_URI"] = os.getenv(
    "DATABASE_URL", "sqlite:////data/facilitator.db"
)
app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {"pool_pre_ping": True}
db = SQLAlchemy(app)

RABBITMQ_URL = os.getenv("RABBITMQ_URL", "amqp://retro:retro_secret@rabbitmq:5672/")


# ── Model ─────────────────────────────────────────────────────────────────────

class FacState(db.Model):
    __tablename__ = "fac_state"
    board_id = db.Column(db.String(12), primary_key=True)
    facilitator_token = db.Column(db.String(16), nullable=False)
    notes_revealed = db.Column(db.Boolean, default=False)
    columns_locked = db.Column(db.Boolean, default=False)
    phase = db.Column(db.String(20), default="collecting")
    voting_ends_at = db.Column(db.String(40), nullable=True)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _publish(routing_key: str, payload: dict):
    try:
        import pika
        conn = pika.BlockingConnection(pika.URLParameters(RABBITMQ_URL))
        ch = conn.channel()
        ch.exchange_declare(exchange="retroboard", exchange_type="topic", durable=True)
        ch.basic_publish(
            exchange="retroboard",
            routing_key=routing_key,
            body=json.dumps(payload).encode(),
            properties=pika.BasicProperties(delivery_mode=2),
        )
        conn.close()
    except Exception as exc:
        app.logger.warning("RabbitMQ publish failed (%s): %s", routing_key, exc)


def _state_dict(fs: FacState) -> dict:
    return {
        "phase": fs.phase,
        "notes_revealed": fs.notes_revealed,
        "columns_locked": fs.columns_locked,
        "voting_ends_at": fs.voting_ends_at,
    }


def _check_fac(board_id: str, body: dict):
    """Returns (FacState, error_response). One of them is None."""
    fs = FacState.query.get(board_id)
    if fs is None:
        return None, (jsonify({"error": "Board not found"}), 404)
    token = (body.get("facilitator_token") or "").strip()
    if not token or token != fs.facilitator_token:
        return None, (jsonify({"error": "Invalid or missing facilitator token"}), 403)
    return fs, None


# ── RabbitMQ consumer ─────────────────────────────────────────────────────────

def _rabbitmq_consumer():
    """Listen for board.created events to register facilitator tokens."""
    while True:
        try:
            import pika
            conn = pika.BlockingConnection(pika.URLParameters(RABBITMQ_URL))
            ch = conn.channel()
            ch.exchange_declare(exchange="retroboard", exchange_type="topic", durable=True)
            q = ch.queue_declare(queue="fac-service-created", durable=True)

            ch.queue_bind(exchange="retroboard", queue="fac-service-created",
                          routing_key="board.created")

            def on_message(ch, method, properties, body):
                try:
                    data = json.loads(body)
                    board_id = data.get("board_id")
                    fac_token = data.get("facilitator_token")
                    if not board_id or not fac_token:
                        return
                    with app.app_context():
                        if not FacState.query.get(board_id):
                            db.session.add(FacState(
                                board_id=board_id,
                                facilitator_token=fac_token,
                            ))
                            db.session.commit()
                except Exception as exc:
                    app.logger.error("board.created handler error: %s", exc)

            ch.basic_consume(queue="fac-service-created",
                             on_message_callback=on_message, auto_ack=True)
            ch.start_consuming()
        except Exception as exc:
            app.logger.warning("RabbitMQ consumer error, retrying in 5s: %s", exc)
            time.sleep(5)


# ── Endpoints ─────────────────────────────────────────────────────────────────

@app.route("/health")
def health():
    return jsonify({"status": "ok", "service": "facilitator-service"})


@app.route("/api/boards/<board_id>/facilitator/state")
def get_state(board_id):
    fs = FacState.query.get(board_id)
    if fs is None:
        return jsonify({"error": "Board not found"}), 404
    return jsonify(_state_dict(fs))


@app.route("/api/boards/<board_id>/facilitator/reveal", methods=["POST"])
def fac_reveal(board_id):
    body = request.get_json(silent=True) or {}
    fs, err = _check_fac(board_id, body)
    if err:
        return err
    fs.notes_revealed = not fs.notes_revealed
    db.session.commit()
    state = _state_dict(fs)
    _publish("facilitator.state_changed",
             {**state, "board_id": board_id, "also_refresh_notes": True})
    return jsonify(state)


@app.route("/api/boards/<board_id>/facilitator/lock", methods=["POST"])
def fac_lock(board_id):
    body = request.get_json(silent=True) or {}
    fs, err = _check_fac(board_id, body)
    if err:
        return err
    fs.columns_locked = not fs.columns_locked
    db.session.commit()
    state = _state_dict(fs)
    _publish("facilitator.state_changed",
             {**state, "board_id": board_id, "also_refresh_notes": False})
    return jsonify(state)


@app.route("/api/boards/<board_id>/facilitator/phase", methods=["POST"])
def fac_phase(board_id):
    body = request.get_json(silent=True) or {}
    fs, err = _check_fac(board_id, body)
    if err:
        return err
    phase = body.get("phase", "")
    if phase not in ("collecting", "voting", "discussing"):
        return jsonify({"error": "phase must be collecting, voting, or discussing"}), 400
    fs.phase = phase
    db.session.commit()
    state = _state_dict(fs)
    _publish("facilitator.state_changed",
             {**state, "board_id": board_id, "also_refresh_notes": False})
    return jsonify(state)


@app.route("/api/boards/<board_id>/facilitator/timer", methods=["POST"])
def fac_timer(board_id):
    body = request.get_json(silent=True) or {}
    fs, err = _check_fac(board_id, body)
    if err:
        return err
    minutes = body.get("minutes", 0)
    if minutes and int(minutes) > 0:
        fs.voting_ends_at = (
            datetime.utcnow() + timedelta(minutes=int(minutes))
        ).isoformat() + "Z"
    else:
        fs.voting_ends_at = None
    db.session.commit()
    state = _state_dict(fs)
    _publish("facilitator.state_changed",
             {**state, "board_id": board_id, "also_refresh_notes": False})
    return jsonify(state)


def _init():
    for attempt in range(10):
        try:
            with app.app_context():
                db.create_all()
            break
        except Exception as exc:
            if attempt == 9:
                raise
            time.sleep(2)
    t = threading.Thread(target=_rabbitmq_consumer, daemon=True)
    t.start()


_init()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5003, debug=False)
