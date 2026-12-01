import json
import os
import secrets
import time
from datetime import datetime, timedelta

import pybreaker
import requests
from flask import Flask, Response, abort, jsonify, render_template, request
from flask_sqlalchemy import SQLAlchemy

app = Flask(__name__)
app.config["SQLALCHEMY_DATABASE_URI"] = os.getenv(
    "DATABASE_URL", "postgresql://retro:retro_secret@postgres-board:5432/boarddb"
)
app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {"pool_pre_ping": True}
db = SQLAlchemy(app)

COLUMNS = ["went_well", "didnt_go_well", "learned", "action_items"]
COLUMN_LABELS = {
    "went_well": "What Went Well",
    "didnt_go_well": "What Didn't Go Well",
    "learned": "What Did We Learn",
    "action_items": "Action Items",
}
RABBITMQ_URL = os.getenv("RABBITMQ_URL", "amqp://retro:retro_secret@rabbitmq:5672/")
VOTE_SERVICE = os.getenv("VOTE_SERVICE_URL", "http://vote-service:5002")
FAC_SERVICE = os.getenv("FAC_SERVICE_URL", "http://facilitator-service:5003")

# Circuit breaker: Board Service → Vote Service (fail_max=3 failures, reset after 30s)
vote_breaker = pybreaker.CircuitBreaker(fail_max=3, reset_timeout=30, name="vote-service")


# ── Models ────────────────────────────────────────────────────────────────────

class Board(db.Model):
    __tablename__ = "boards"
    id = db.Column(db.String(12), primary_key=True)
    title = db.Column(db.String(200), nullable=False, default="Sprint Retrospective")
    facilitator_token = db.Column(db.String(16), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    notes = db.relationship("Note", backref="board", lazy=True, cascade="all, delete-orphan")


class Note(db.Model):
    __tablename__ = "notes"
    id = db.Column(db.String(8), primary_key=True)
    board_id = db.Column(db.String(12), db.ForeignKey("boards.id"), nullable=False)
    column_name = db.Column(db.String(50), nullable=False)
    text = db.Column(db.Text, nullable=False)
    user_token = db.Column(db.String(50), default="")
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _new_id(length=12):
    return secrets.token_urlsafe(length)[:length]


def _publish(routing_key: str, payload: dict):
    """Fire-and-forget RabbitMQ publish. Silently drops on failure."""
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


@vote_breaker
def _fetch_vote_counts(note_ids: list[str]) -> dict:
    """Call Vote Service for batch vote counts. Wrapped by circuit breaker."""
    if not note_ids:
        return {}
    resp = requests.get(
        f"{VOTE_SERVICE}/internal/votes",
        params={"note_ids": ",".join(note_ids)},
        timeout=2,
    )
    resp.raise_for_status()
    return resp.json()


def _get_vote_counts(note_ids: list[str]) -> dict:
    """Returns vote counts, falls back to zeros when Vote Service is unavailable."""
    try:
        return _fetch_vote_counts(note_ids)
    except pybreaker.CircuitBreakerError:
        app.logger.warning("Vote-service circuit is OPEN — votes defaulting to 0")
        return {}
    except Exception as exc:
        app.logger.warning("Vote-service call failed: %s", exc)
        return {}


def _get_fac_state(board_id: str) -> dict:
    """Fetch facilitator state. Returns safe defaults on failure."""
    defaults = {
        "phase": "collecting",
        "notes_revealed": True,   # show notes when Fac Service is unreachable
        "columns_locked": False,
        "voting_ends_at": None,
    }
    try:
        resp = requests.get(
            f"{FAC_SERVICE}/api/boards/{board_id}/facilitator/state", timeout=2
        )
        if resp.status_code == 200:
            return resp.json()
    except Exception:
        pass
    return defaults


# ── Routes ────────────────────────────────────────────────────────────────────

@app.route("/health")
def health():
    return jsonify({"status": "ok", "service": "board-service"})


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/board/<board_id>")
def board_page(board_id):
    board = Board.query.get_or_404(board_id)
    fac_token = request.args.get("facilitator", "")
    is_facilitator = bool(fac_token and fac_token == board.facilitator_token)
    return render_template(
        "board.html",
        board_id=board_id,
        is_facilitator=is_facilitator,
        facilitator_token=fac_token if is_facilitator else "",
    )


@app.route("/api/boards", methods=["POST"])
def create_board():
    body = request.get_json(silent=True) or {}
    board_id = _new_id(12)
    fac_token = _new_id(16)
    board = Board(
        id=board_id,
        title=(body.get("title") or "Sprint Retrospective").strip()[:200],
        facilitator_token=fac_token,
    )
    db.session.add(board)
    db.session.commit()
    _publish("board.created", {"board_id": board_id, "facilitator_token": fac_token})
    return jsonify({"id": board_id, "facilitator_token": fac_token}), 201


@app.route("/api/boards/<board_id>")
def get_board(board_id):
    board = Board.query.get_or_404(board_id)
    fac_token = request.args.get("facilitator_token", "")
    is_facilitator = bool(fac_token and fac_token == board.facilitator_token)

    fac_state = _get_fac_state(board_id)
    vote_counts = _get_vote_counts([n.id for n in board.notes])

    columns: dict[str, list] = {col: [] for col in COLUMNS}
    for note in board.notes:
        note_data = {
            "id": note.id,
            "text": note.text,
            "votes": vote_counts.get(note.id, 0),
            "user_token": note.user_token,
        }
        if not fac_state.get("notes_revealed", True) and not is_facilitator:
            note_data["text"] = ""
            note_data["hidden"] = True
        if note.column_name in columns:
            columns[note.column_name].append(note_data)

    return jsonify({
        "id": board_id,
        "title": board.title,
        "columns": columns,
        "phase": fac_state.get("phase", "collecting"),
        "notes_revealed": fac_state.get("notes_revealed", True),
        "columns_locked": fac_state.get("columns_locked", False),
        "voting_ends_at": fac_state.get("voting_ends_at"),
    })


@app.route("/api/boards/<board_id>/notes", methods=["POST"])
def add_note(board_id):
    board = Board.query.get_or_404(board_id)
    body = request.get_json(silent=True) or {}

    fac_state = _get_fac_state(board_id)
    if fac_state.get("columns_locked", False):
        return jsonify({"error": "Columns are locked by the facilitator"}), 403

    column = body.get("column")
    text = (body.get("text") or "").strip()

    if column not in COLUMNS:
        return jsonify({"error": "Invalid column"}), 400
    if not text:
        return jsonify({"error": "Note text is required"}), 400
    if len(text) > 500:
        return jsonify({"error": "Note too long (max 500 characters)"}), 400

    note = Note(
        id=_new_id(8),
        board_id=board_id,
        column_name=column,
        text=text,
        user_token=(body.get("user_token") or "").strip(),
    )
    db.session.add(note)
    db.session.commit()

    _publish("board.note_added", {"board_id": board_id, "note_id": note.id})
    return jsonify({
        "id": note.id, "text": note.text, "votes": 0,
        "user_token": note.user_token,
    }), 201


@app.route("/api/boards/<board_id>/notes/<note_id>", methods=["DELETE"])
def delete_note(board_id, note_id):
    board = Board.query.get_or_404(board_id)
    note = Note.query.filter_by(id=note_id, board_id=board_id).first_or_404()

    fac_token = request.args.get("facilitator_token", "")
    user_token = request.args.get("user_token", "")
    is_facilitator = bool(fac_token and fac_token == board.facilitator_token)

    if not is_facilitator and note.user_token != user_token:
        return jsonify({"error": "Not authorized to delete this note"}), 403

    db.session.delete(note)
    db.session.commit()
    _publish("board.note_deleted", {"board_id": board_id, "note_id": note_id})
    return jsonify({"ok": True})


@app.route("/api/boards/<board_id>/export")
def export_board(board_id):
    board = Board.query.get_or_404(board_id)
    vote_counts = _get_vote_counts([n.id for n in board.notes])
    today = datetime.utcnow().strftime("%Y-%m-%d")

    columns: dict[str, list] = {col: [] for col in COLUMNS}
    for note in board.notes:
        if note.column_name in columns:
            columns[note.column_name].append({
                "text": note.text,
                "votes": vote_counts.get(note.id, 0),
            })

    lines = [f"# {board.title}", f"> Exported on {today} · Board ID: `{board_id}`", ""]
    for col in COLUMNS:
        notes = sorted(columns[col], key=lambda n: n["votes"], reverse=True)
        lines.append(f"## {COLUMN_LABELS[col]} ({len(notes)})")
        for note in notes:
            votes = f" _(+{note['votes']} votes)_" if note["votes"] else ""
            lines.append(f"- {note['text']}{votes}")
        lines.append("")

    return Response(
        "\n".join(lines),
        mimetype="text/markdown",
        headers={"Content-Disposition": f"attachment; filename=retroboard-{today}.md"},
    )


def _init_db():
    for attempt in range(10):
        try:
            with app.app_context():
                db.create_all()
            return
        except Exception as exc:
            if attempt == 9:
                raise
            app.logger.warning("DB not ready, retrying in 2s: %s", exc)
            time.sleep(2)


_init_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5001, debug=False)
