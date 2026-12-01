import os

import redis
from flask import Flask, jsonify, request

app = Flask(__name__)

REDIS_URL = os.getenv("REDIS_URL", "redis://redis-vote:6379")
RABBITMQ_URL = os.getenv("RABBITMQ_URL", "amqp://retro:retro_secret@rabbitmq:5672/")
rdb = redis.from_url(REDIS_URL, decode_responses=True)

import json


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


# ── Endpoints ─────────────────────────────────────────────────────────────────

@app.route("/health")
def health():
    return jsonify({"status": "ok", "service": "vote-service"})


@app.route("/api/boards/<board_id>/notes/<note_id>/vote", methods=["POST"])
def vote_note(board_id, note_id):
    body = request.get_json(silent=True) or {}
    token = (body.get("user_token") or "").strip()
    if not token:
        return jsonify({"error": "user_token is required"}), 400

    user_key = f"user_votes:{board_id}:{token}"
    count_key = f"vote_count:{note_id}"

    # Atomic toggle: check if user already voted on this note
    if rdb.sismember(user_key, note_id):
        rdb.srem(user_key, note_id)
        new_count = max(0, rdb.decr(count_key))
        action = "removed"
    else:
        rdb.sadd(user_key, note_id)
        new_count = rdb.incr(count_key)
        action = "added"

    _publish("vote.changed", {"board_id": board_id, "note_id": note_id,
                               "votes": new_count, "action": action})
    return jsonify({"votes": new_count, "action": action})


@app.route("/api/boards/<board_id>/my_votes")
def my_votes(board_id):
    token = request.args.get("user_token", "")
    if not token:
        return jsonify({"voted_notes": []})
    user_key = f"user_votes:{board_id}:{token}"
    voted = list(rdb.smembers(user_key))
    return jsonify({"voted_notes": voted})


@app.route("/internal/votes")
def batch_votes():
    """Internal endpoint called by Board Service to get vote counts for a list of note IDs."""
    raw = request.args.get("note_ids", "")
    note_ids = [n.strip() for n in raw.split(",") if n.strip()]
    if not note_ids:
        return jsonify({})
    pipe = rdb.pipeline()
    for note_id in note_ids:
        pipe.get(f"vote_count:{note_id}")
    results = pipe.execute()
    counts = {note_id: int(val or 0) for note_id, val in zip(note_ids, results)}
    return jsonify(counts)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5002, debug=False)
