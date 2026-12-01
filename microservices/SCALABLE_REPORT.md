# Scalable Services Assignment-2
## RetroBoard — Microservices Architecture

**Name:** Aamir Khan
**ID:** 2025sl93094
**Course:** Scalable Services (BITS Pilani, Work Integrated Learning Programme)
**Submission Date:** December 2026
**GitHub Repository:** https://github.com/2025sl93072/retroboard
**Docker Hub:** https://hub.docker.com/u/aamir94

---

## Table of Contents

1. [Project Overview](#1-project-overview)
2. [Microservices Architecture Design](#2-microservices-architecture-design)
3. [Service Details](#3-service-details)
4. [Data Store Justification](#4-data-store-justification)
5. [Inter-Service Communication](#5-inter-service-communication)
6. [Architectural Components](#6-architectural-components)
7. [Docker and Containerization](#7-docker-and-containerization)
8. [Kubernetes Deployment](#8-kubernetes-deployment)
9. [Failure Demonstration](#9-failure-demonstration)
10. [Conclusion and Learnings](#10-conclusion-and-learnings)

---

## 1. Project Overview

**RetroBoard** is an open-source, self-hosted retrospective tool for agile development teams. It enables teams to run structured retrospectives with four columns — *What Went Well*, *What Didn't Go Well*, *What Did We Learn*, and *Action Items* — along with real-time collaboration features, anonymous voting, facilitator controls, and countdown timers.

The original project is a Flask monolith (a single `app.py`) backed by JSON file storage. For this assignment, the monolith was decomposed into four independent microservices, each owning its own data store and communicating through a combination of synchronous REST calls and asynchronous RabbitMQ events. An NGINX API Gateway handles all external traffic, and all services are deployable to Kubernetes.

**Why RetroBoard is a good fit for this assignment:**
RetroBoard has four naturally distinct functional domains — board management, voting, facilitator controls, and real-time notifications. Each domain has different scalability requirements (e.g., the notification service needs WebSocket support; the vote service needs high-speed atomic increments) and different data characteristics (relational notes, ephemeral vote counters, session state, pub/sub events). This maps cleanly to four microservices with heterogeneous data stores.

---

## 2. Microservices Architecture Design

### 2.1 Decomposition Strategy

The monolith was split using the **Single Responsibility Principle** and **bounded context** approach from Domain-Driven Design. Each service owns one functional domain and its data.

```
┌─────────────────────────────────────────────────────────────────┐
│                        Browser / Client                          │
└──────────────────────────┬──────────────────────────────────────┘
                           │  HTTP / WebSocket
                           ▼
┌─────────────────────────────────────────────────────────────────┐
│                    NGINX API Gateway (:80)                        │
│  Routes:  /socket.io/ → Notification                             │
│           /api/*/notes/*/vote → Vote                             │
│           /api/*/my_votes → Vote                                 │
│           /api/*/facilitator/* → Facilitator                     │
│           / (default) → Board                                    │
└────┬──────────────┬───────────────┬────────────────┬────────────┘
     │              │               │                │
     ▼              ▼               ▼                ▼
┌─────────┐  ┌────────────┐  ┌──────────────┐  ┌──────────────┐
│  Board  │  │   Vote     │  │  Facilitator │  │ Notification │
│ Service │  │  Service   │  │   Service    │  │   Service    │
│ :5001   │  │  :5002     │  │   :5003      │  │   :5004      │
└────┬────┘  └─────┬──────┘  └──────┬───────┘  └──────┬───────┘
     │             │                │                  │
     │   REST      │                │      WebSocket   │
     │◄────────────┘                │                  │
     │  (vote counts)               │                  │
     │                              │                  │
     ▼              ▼               ▼                  ▼
┌──────────┐  ┌──────────┐  ┌────────────┐  ┌────────────────┐
│PostgreSQL│  │  Redis   │  │   SQLite   │  │  Redis Pub/Sub │
│ (boards, │  │ (vote    │  │(fac state) │  │ (Socket.IO msg │
│  notes)  │  │ counters)│  │            │  │   bus)         │
└──────────┘  └──────────┘  └────────────┘  └────────────────┘
                    │               │                │
                    └───────────────┴────────────────┘
                                    │
                           ┌────────┴────────┐
                           │    RabbitMQ     │
                           │  (topic exch.)  │
                           └─────────────────┘
```

### 2.2 Event Flow

When a user adds a note:
1. Browser → Gateway → **Board Service**: `POST /api/boards/{id}/notes`
2. Board Service saves the note to PostgreSQL
3. Board Service publishes `board.note_added` to RabbitMQ
4. **Notification Service** consumes the event and emits `board_updated` via WebSocket
5. All connected browsers reload the board (fetch latest data from Board Service, which queries Vote Service for vote counts)

---

## 3. Service Details

### 3.1 Board Service (Port 5001)

**Responsibility:** Create and manage boards and notes. Serve HTML pages.

**Data store:** PostgreSQL — chosen for its ACID guarantees and relational foreign-key constraint between boards and notes (a note cannot outlive its board).

**Endpoints:**

| Method | Path | Description |
|---|---|---|
| GET | `/` | Landing page (HTML) |
| GET | `/board/<id>` | Board page (HTML, Jinja2 template) |
| POST | `/api/boards` | Create a board |
| GET | `/api/boards/<id>` | Get board with notes and state |
| POST | `/api/boards/<id>/notes` | Add a note |
| DELETE | `/api/boards/<id>/notes/<nid>` | Delete a note |
| GET | `/api/boards/<id>/export` | Export board as Markdown |
| GET | `/health` | Health check |

**Key design decisions:**
- The board GET response internally calls **Vote Service** (via circuit-broken HTTP) to embed vote counts in note objects, keeping the frontend unchanged.
- Also calls **Facilitator Service** to include facilitator state (phase, lock, reveal, timer) in the response.
- Both inter-service calls have graceful fallbacks: votes default to 0, facilitator state defaults to safe values.

**Publishes to RabbitMQ:**
- `board.created` — includes `facilitator_token` so Facilitator Service can register it
- `board.note_added` — triggers board reload for all WebSocket clients
- `board.note_deleted` — triggers board reload for all WebSocket clients

---

### 3.2 Vote Service (Port 5002)

**Responsibility:** Toggle votes, track which notes each user has voted on, return vote counts.

**Data store:** Redis — chosen for atomic `INCR`/`DECR` operations (prevents race conditions during concurrent votes) and sub-millisecond latency for counter operations.

**Redis key schema:**

| Key | Type | Value |
|---|---|---|
| `vote_count:{note_id}` | String (integer) | Total votes on the note |
| `user_votes:{board_id}:{user_token}` | Set | Note IDs voted by this user |

**Endpoints:**

| Method | Path | Description |
|---|---|---|
| POST | `/api/boards/<id>/notes/<nid>/vote` | Toggle vote (add or remove) |
| GET | `/api/boards/<id>/my_votes` | Get note IDs voted by a user |
| GET | `/internal/votes?note_ids=...` | Batch vote counts (called by Board Service internally) |
| GET | `/health` | Health check |

**Vote toggle logic:** A Redis `SISMEMBER` check determines if the user has already voted. If yes, `SREM` + `DECR`; if no, `SADD` + `INCR`. This is atomic per operation and handles concurrent users correctly.

**Publishes to RabbitMQ:**
- `vote.changed` — triggers board reload for all WebSocket clients

---

### 3.3 Facilitator Service (Port 5003)

**Responsibility:** Manage facilitator-controlled board state: reveal/hide notes, lock columns, set phase, set timer.

**Data store:** SQLite — appropriate for low-write, low-volume structured data. Facilitator state changes are infrequent (a few per session) and SQLite handles this with zero operational overhead.

**SQLite schema:**

```sql
CREATE TABLE fac_state (
    board_id         TEXT PRIMARY KEY,
    facilitator_token TEXT NOT NULL,
    notes_revealed   BOOLEAN DEFAULT 0,
    columns_locked   BOOLEAN DEFAULT 0,
    phase            TEXT DEFAULT 'collecting',
    voting_ends_at   TEXT
);
```

**Endpoints:**

| Method | Path | Description |
|---|---|---|
| GET | `/api/boards/<id>/facilitator/state` | Get current board state |
| POST | `/api/boards/<id>/facilitator/reveal` | Toggle note visibility |
| POST | `/api/boards/<id>/facilitator/lock` | Toggle column lock |
| POST | `/api/boards/<id>/facilitator/phase` | Set phase |
| POST | `/api/boards/<id>/facilitator/timer` | Set countdown timer |
| GET | `/health` | Health check |

**Token registration:** The Facilitator Service subscribes to `board.created` events from RabbitMQ. When a board is created, Board Service publishes the board ID and facilitator token; Facilitator Service inserts a row with the default state. All subsequent facilitator actions validate the token against this local copy — no synchronous cross-service call needed for auth.

**Publishes to RabbitMQ:**
- `facilitator.state_changed` — includes full state + `also_refresh_notes` flag (true for reveal/hide only)

---

### 3.4 Notification Service (Port 5004)

**Responsibility:** Manage WebSocket connections, broadcast real-time events to connected clients, track presence and typing indicators.

**Data store:** Redis (pub/sub + Socket.IO message bus) — required for distributing Socket.IO events across multiple replicas in Kubernetes. The Redis `message_queue` parameter in Flask-SocketIO ensures events emitted on any replica reach clients connected to any other replica.

**Socket.IO events handled:**

| Event (inbound) | Action |
|---|---|
| `join_board` | Join Socket.IO room, update presence, optionally push initial board state |
| `typing_start` | Update typing state, broadcast `typing_update` |
| `typing_stop` | Clear typing state, broadcast `typing_update` |
| `disconnect` | Remove from presence, broadcast updated presence |

**Events consumed from RabbitMQ:**

| Routing Key | Socket.IO event emitted |
|---|---|
| `board.note_added` | `board_updated` → all clients reload |
| `board.note_deleted` | `board_updated` → all clients reload |
| `vote.changed` | `board_updated` → all clients reload |
| `facilitator.state_changed` | `board_state` (always) + `board_updated` (if `also_refresh_notes`) |

**Circuit Breaker:** When a client first connects to a board via WebSocket, the Notification Service optionally fetches the current board state from Board Service to send it immediately (before the client's HTTP request completes). This call is wrapped with a `pybreaker.CircuitBreaker` (threshold: 3 failures, reset: 30 seconds). If Board Service is unreachable, the circuit opens and the enhancement is skipped — the client's normal HTTP requests still work and the board loads correctly. See Section 6.2 for the full circuit breaker description.

---

## 4. Data Store Justification

| Service | Store | Justification |
|---|---|---|
| Board Service | **PostgreSQL** | Relational integrity: notes belong to boards (FK constraint). ACID transactions for create/delete. Rich SQL querying for future analytics. |
| Vote Service | **Redis** | Atomic `INCR`/`DECR` and `SADD`/`SREM` for race-condition-free concurrent voting. Sub-millisecond latency for high-frequency vote reads. TTL support for future vote expiry. |
| Facilitator Service | **SQLite** | Facilitator state changes are infrequent (a few times per session). SQLite requires zero infrastructure, appropriate for a low-volume service. File backed by a Kubernetes PVC for persistence. |
| Notification Service | **Redis (pub/sub)** | Socket.IO's `message_queue` parameter uses Redis pub/sub to broadcast events across all replicas, enabling horizontal scaling without sticky sessions. |

Each service's data store is **completely isolated** — no shared database connections, no shared schema. This is a core microservices principle: services own their data.

---

## 5. Inter-Service Communication

### 5.1 Synchronous Communication (REST)

Three synchronous REST calls occur per board page load:

| Caller | Callee | Endpoint | Fallback |
|---|---|---|---|
| Board Service | Vote Service | `GET /internal/votes?note_ids=...` | Votes default to 0 (circuit breaker) |
| Board Service | Facilitator Service | `GET /api/boards/{id}/facilitator/state` | Default state: revealed, unlocked, collecting |
| Notification Service | Board Service | `GET /api/boards/{id}` (on join) | Skip initial state push (circuit breaker) |

**Justification for synchronous:** These calls are on the critical path of user-facing reads. The response must include vote counts and facilitator state to render correctly. Using async events here would require complex client-side reconciliation. Synchronous REST with circuit breaker fallbacks gives the best balance of data consistency and fault tolerance.

### 5.2 Asynchronous Communication (RabbitMQ)

Events that change data but don't need an immediate response use RabbitMQ:

```
Exchange: retroboard (topic, durable)

board.created           → Facilitator Service registers the board
board.note_added        → Notification Service broadcasts board_updated
board.note_deleted      → Notification Service broadcasts board_updated
vote.changed            → Notification Service broadcasts board_updated
facilitator.state_changed → Notification Service broadcasts board_state (+board_updated for reveal)
```

**Justification for asynchronous:** WebSocket broadcasting is a side effect — Board Service should not wait for Notification Service to broadcast before returning the HTTP response. Decoupling via RabbitMQ means Board Service's response time is not affected by Notification Service health. If Notification Service is restarted, it reconnects and processes any queued events (durable queues with `delivery_mode=2`).

---

## 6. Architectural Components

### 6.1 API Gateway (NGINX)

**Technology:** NGINX 1.27 (reverse proxy + WebSocket upgrade support)

NGINX serves as the single entry point on port 80. All external traffic — HTTP REST and WebSocket — passes through the gateway. Internal services are not directly reachable from outside the Docker/Kubernetes network.

**Routing rules:**

```nginx
# WebSocket (Socket.IO)
location /socket.io/  → notification-service:5004
    (Upgrade + Connection headers set for WebSocket)

# Vote Service
location ~ ^/api/boards/[^/]+/notes/[^/]+/vote$  → vote-service:5002
location ~ ^/api/boards/[^/]+/my_votes            → vote-service:5002

# Facilitator Service
location ~ ^/api/boards/[^/]+/facilitator         → facilitator-service:5003

# Default (Board Service: HTML pages + board/notes APIs)
location /  → board-service:5001
```

**Benefits:**
- Single origin for CORS — no cross-origin complexity in the frontend
- SSL termination point (single cert, not per service)
- Load balancing can be added per upstream without changing client code
- Internal services use Docker/Kubernetes internal DNS

### 6.2 Circuit Breaker (pybreaker)

**Technology:** Python `pybreaker` library (version 1.2.0)

Circuit breakers are implemented in two services:

**Circuit Breaker 1 — Board Service → Vote Service**

```python
vote_breaker = pybreaker.CircuitBreaker(
    fail_max=3,       # open after 3 consecutive failures
    reset_timeout=30, # attempt reset after 30 seconds
    name="vote-service"
)

@vote_breaker
def _fetch_vote_counts(note_ids):
    resp = requests.get(f"{VOTE_SERVICE}/internal/votes", ...)
    resp.raise_for_status()
    return resp.json()

def _get_vote_counts(note_ids):
    try:
        return _fetch_vote_counts(note_ids)
    except pybreaker.CircuitBreakerError:
        # Circuit is OPEN — Vote Service is down
        app.logger.warning("Vote-service circuit is OPEN — votes defaulting to 0")
        return {}   # all notes show 0 votes (graceful degradation)
```

**Circuit Breaker 2 — Notification Service → Board Service**

```python
board_breaker = pybreaker.CircuitBreaker(
    fail_max=3,
    reset_timeout=30,
    name="board-service"
)

@board_breaker
def _fetch_board(board_id):
    resp = requests.get(f"{BOARD_SERVICE}/api/boards/{board_id}", timeout=2)
    resp.raise_for_status()
    return resp.json()
```

**State machine:**

```
      3 consecutive failures
CLOSED ───────────────────────► OPEN
  ▲                               │
  │  success                      │  after 30s
  │                               ▼
  └──────────────────────── HALF-OPEN
         (1 test request)
```

- **CLOSED:** Normal operation. All calls pass through.
- **OPEN:** Fast-fail. `CircuitBreakerError` raised immediately without calling the service. Fallback activates.
- **HALF-OPEN:** After 30 seconds, one test request is allowed. Success → CLOSED. Failure → OPEN again.

**Demo step (see Section 9):** Kill the vote-service container. Within 3 board loads, the circuit opens. Board loads continue working but show votes as 0. Restart vote-service. Within 30 seconds the circuit resets and votes reappear.

### 6.3 Message Queue (RabbitMQ)

**Technology:** RabbitMQ 3.13 with the Management Plugin

**Configuration:**
- Exchange: `retroboard` (topic exchange, durable)
- Durable queues with persistent messages (`delivery_mode=2`) — events survive RabbitMQ restarts
- Consumer queues: `fac-service-created` (Facilitator Service), `notify-service` (Notification Service)

**Topic exchange benefits over direct exchange:** A topic exchange with routing keys like `board.note_added` allows future services to subscribe selectively (e.g., an audit-log service could subscribe to `board.*` without touching existing code).

---

## 7. Docker and Containerization

### 7.1 Base Image Choice

All services use `python:3.11-slim` as the base image.

**Justification:**
- `python:3.11-slim` is 50 MB vs 920 MB for `python:3.11` (Debian full) — reduces container startup time and attack surface
- Python 3.11 brings 10–60% performance improvements over 3.10 (PEP 659 — specialising adaptive interpreter)
- `slim` variant includes only necessary runtime libraries; no build tools that could be exploited

### 7.2 Dockerfile Per Service

Each service has an independent Dockerfile. Services that do not need the HTML templates (vote, facilitator, notification) have minimal Dockerfiles.

**Board Service** uses a build context of `..` (project root) so the Dockerfile can access both `microservices/board-service/` and the shared `static/` directory:

```dockerfile
FROM python:3.11-slim
WORKDIR /app
COPY microservices/board-service/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY microservices/board-service/app.py .
COPY microservices/board-service/templates/ templates/
COPY static/ static/      # shared CSS/JS from project root
EXPOSE 5001
CMD ["python", "app.py"]
```

### 7.3 Docker Compose

The `docker-compose.yml` runs the full stack locally on port 8080:

```
postgres-board  (PostgreSQL 16)
redis-vote      (Redis 7, AOF persistence)
redis-notify    (Redis 7, ephemeral)
rabbitmq        (RabbitMQ 3.13 + management UI on 15672)
board-service
vote-service
facilitator-service
notification-service
gateway         (NGINX, host port 8080)
```

**Health-based startup ordering:** Each microservice `depends_on` its data store with `condition: service_healthy`. PostgreSQL and RabbitMQ both declare `healthcheck` blocks using their native ping commands. This ensures services do not start until their dependencies are ready, eliminating startup race conditions.

**Startup sequence:**
```
postgres-board (healthy) ──┐
rabbitmq (healthy)         ├──► board-service ──► gateway
redis-vote (healthy) ──────┤
                           ├──► vote-service ──► gateway
                           │
                           ├──► facilitator-service ──► gateway
                           │
redis-notify (healthy) ────┤
rabbitmq (healthy)         └──► notification-service ──► gateway
```

### 7.4 Docker Hub Image Tags

```bash
# From microservices/ directory
docker compose build

docker tag microservices-board-service    aamir94/retroboard-board-service:1.0.0
docker tag microservices-vote-service     aamir94/retroboard-vote-service:1.0.0
docker tag microservices-facilitator-service aamir94/retroboard-facilitator-service:1.0.0
docker tag microservices-notification-service aamir94/retroboard-notification-service:1.0.0

docker push aamir94/retroboard-board-service:1.0.0
docker push aamir94/retroboard-vote-service:1.0.0
docker push aamir94/retroboard-facilitator-service:1.0.0
docker push aamir94/retroboard-notification-service:1.0.0
```

Version `1.0.0` follows SemVer. The image tag in each K8s Deployment manifest references this exact tag.

---

## 8. Kubernetes Deployment

### 8.1 Cluster Setup

```bash
# Apply all manifests in order
kubectl apply -f k8s/namespace.yaml
kubectl apply -f k8s/configmap.yaml
kubectl apply -f k8s/secret.yaml
kubectl apply -f k8s/postgres.yaml
kubectl apply -f k8s/redis.yaml
kubectl apply -f k8s/rabbitmq.yaml
kubectl apply -f k8s/board-service.yaml
kubectl apply -f k8s/vote-service.yaml
kubectl apply -f k8s/facilitator-service.yaml
kubectl apply -f k8s/notification-service.yaml
kubectl apply -f k8s/gateway.yaml

# Wait for all pods to be Ready
kubectl get pods -n retroboard -w
```

### 8.2 Workloads

| Workload | Kind | Replicas | Reason |
|---|---|---|---|
| `postgres-board` | StatefulSet | 1 | Stateful — stable network identity required for PVC |
| `redis-vote` | Deployment | 1 | Single instance; PVC for AOF persistence |
| `redis-notify` | Deployment | 1 | Ephemeral; no persistence needed |
| `rabbitmq` | Deployment | 1 | Single broker; PVC for durable queue storage |
| `board-service` | Deployment | 1 | Stateless; can scale horizontally |
| `vote-service` | Deployment | 1 | Stateless; Redis handles concurrency |
| `facilitator-service` | Deployment | 1 | Stateful SQLite — single replica for simplicity |
| `notification-service` | Deployment | **2** | 2 replicas for self-healing demo (Section 9.2) |
| `gateway` | Deployment | 1 | LoadBalancer Service; single entry point |

### 8.3 Persistent Volumes

| PVC | Size | Used By |
|---|---|---|
| `postgres-board-pvc` | 1 Gi | PostgreSQL data directory |
| `redis-vote-pvc` | 500 Mi | Redis AOF log |
| `rabbitmq-pvc` | 500 Mi | RabbitMQ queue storage |
| `facilitator-pvc` | 100 Mi | SQLite database file |

### 8.4 Liveness and Readiness Probes

Every service Deployment includes both probe types:

```yaml
livenessProbe:
  httpGet:
    path: /health
    port: 5001
  initialDelaySeconds: 30   # allow DB init time
  periodSeconds: 10

readinessProbe:
  httpGet:
    path: /health
    port: 5001
  initialDelaySeconds: 15
  periodSeconds: 5
```

- **Liveness probe:** If the app stops responding, Kubernetes restarts the container.
- **Readiness probe:** Kubernetes only sends traffic to pods that pass the readiness check. During a rolling update, old pods serve traffic until new ones are ready.

All services expose `GET /health` returning `{"status": "ok", "service": "<name>"}`.

### 8.5 ConfigMap and Secret

Non-sensitive configuration (service URLs, database names) is in `ConfigMap`. Credentials are in `Secret` (base64-encoded values):

```yaml
# ConfigMap
VOTE_SERVICE_URL: http://vote-service:5002
FAC_SERVICE_URL: http://facilitator-service:5003
RABBITMQ_URL: amqp://retro:...@rabbitmq:5672/

# Secret
POSTGRES_PASSWORD: <base64>
RABBITMQ_PASSWORD: <base64>
SECRET_KEY: <base64>
```

Kubernetes injects these as environment variables at pod startup. No secrets are hardcoded in Docker images or source code.

### 8.6 Service Discovery

Kubernetes internal DNS resolves service names within the `retroboard` namespace. For example:
- Board Service calls `http://vote-service:5002/internal/votes`
- This resolves to `vote-service.retroboard.svc.cluster.local:5002`

No external service registry (like Consul or Eureka) is needed — Kubernetes DNS fulfills this role.

---

## 9. Failure Demonstration

### 9.1 Circuit Breaker Demonstration (Docker Compose)

**Setup:**
```bash
cd microservices
cp .env.example .env
docker compose up --build
# Wait for all services to be healthy, then open http://localhost:8080
```

**Demo steps:**

1. **Normal operation:** Create a board, add notes, vote on them. Notes display vote counts correctly.

2. **Kill Vote Service:**
   ```bash
   docker compose stop vote-service
   ```

3. **Trigger circuit to open:** Reload the board 3 times. Each reload, Board Service tries to call Vote Service and fails. After the 3rd failure, the circuit opens.

4. **Observe graceful degradation:** Board still loads. All vote counts show as `0`. The board remains usable — users can add notes, delete notes, use facilitator controls. Only vote counts are missing.

5. **Check circuit state:** The `/health` endpoint of Notification Service reports circuit state:
   ```bash
   curl http://localhost:8080/health  # (notification service)
   # {"circuit_breaker": {"board-service": "open"}}
   ```

6. **Restore Vote Service:**
   ```bash
   docker compose start vote-service
   ```

7. **Wait 30 seconds** (circuit reset timeout). Reload the board — vote counts reappear. The circuit is CLOSED again.

**Console log evidence during open circuit:**
```
board-service | WARNING Vote-service circuit is OPEN — votes defaulting to 0
board-service | WARNING Vote-service circuit is OPEN — votes defaulting to 0
```

### 9.2 Kubernetes Self-Healing Demonstration

**Setup:**
```bash
kubectl apply -f k8s/
kubectl get pods -n retroboard
# NAME                                   READY   STATUS
# notification-service-6b7f8d-abc12      1/1     Running
# notification-service-6b7f8d-def34      1/1     Running
```

**Demo steps:**

1. **Open the app:** Get the LoadBalancer IP and open the board in a browser. Note presence indicator shows active connections.

2. **Kill one Notification Service pod:**
   ```bash
   kubectl delete pod notification-service-6b7f8d-abc12 -n retroboard
   ```

3. **Observe self-healing:**
   ```bash
   kubectl get pods -n retroboard -w
   # notification-service-6b7f8d-abc12   0/1     Terminating
   # notification-service-6b7f8d-gh789   0/1     ContainerCreating
   # notification-service-6b7f8d-gh789   1/1     Running
   ```
   Kubernetes detects the pod is gone and starts a new one within ~15 seconds (liveness probe `initialDelaySeconds: 20`).

4. **Clients reconnect automatically:** Socket.IO clients reconnect within seconds. The Redis message bus (shared across both replicas) ensures the new pod can immediately broadcast events to all clients — no event loss.

5. **Verify:** Add a note in the browser. The WebSocket event (`board_updated`) arrives and the board reloads — confirming the replacement pod is fully functional.

---

## 10. Conclusion and Learnings

### 10.1 Architecture Summary

RetroBoard was successfully decomposed from a 440-line Flask monolith into four independently deployable microservices:

| Metric | Monolith | Microservices |
|---|---|---|
| Services | 1 | 4 |
| Data stores | JSON files | PostgreSQL, Redis (×2), SQLite |
| Communication | In-process | REST + RabbitMQ |
| Gateway | None (Flask serves all) | NGINX |
| Fault isolation | None | Circuit breaker per dependency |
| Deployment | Single process | 4 containers + 5 infra containers |
| K8s replicas | N/A | 2 (Notification), 1 (others) |

### 10.2 Architectural Component Coverage

| Requirement | Implementation | Evidence |
|---|---|---|
| API Gateway | NGINX 1.27 | `gateway/nginx.conf`, `k8s/gateway.yaml` |
| Message Queue | RabbitMQ 3.13 (topic exchange) | `_publish()` in each service, consumer thread in Notification and Facilitator |
| Circuit Breaker | `pybreaker` 1.2.0 | `vote_breaker` in board-service, `board_breaker` in notification-service |
| Service isolation | Own data stores per service | PostgreSQL, Redis, SQLite, Redis |
| Kubernetes | Deployments + Services + PVCs + ConfigMap + Secret + probes | All files in `k8s/` |
| Docker | Dockerfile per service, Compose file | `*/Dockerfile`, `docker-compose.yml` |
| Failure demo | Circuit breaker + K8s self-healing | Section 9 |

### 10.3 Challenges and Solutions

**Challenge 1 — Token validation without shared state:**
The Facilitator Service needs the facilitator token to validate requests, but the token is created by Board Service. Rather than a synchronous cross-service call on every facilitator action (tight coupling), Facilitator Service subscribes to the `board.created` RabbitMQ event and stores the token locally. This decouples the services at the cost of eventual consistency during a brief startup window.

**Challenge 2 — Vote counts in board response:**
The frontend expects `GET /api/boards/{id}` to return notes with vote counts. Since vote counts live in Vote Service's Redis (not Board Service's PostgreSQL), Board Service makes a synchronous internal call to Vote Service per board load. This is wrapped with a circuit breaker so that Vote Service downtime does not bring down the entire board. The fallback (votes = 0) is acceptable degradation.

**Challenge 3 — WebSocket across Kubernetes replicas:**
Socket.IO's default in-memory pub/sub only distributes events to clients on the same process. With 2 Notification Service replicas, a `board_updated` event emitted by replica A would not reach clients connected to replica B. This was solved by setting the `message_queue` parameter in Flask-SocketIO to Redis (`redis://redis-notify:6379`), which uses Redis pub/sub as a shared message bus across replicas.

### 10.4 Key Learnings

1. **Microservices trade operational complexity for independence.** The monolith was 440 lines. The microservices version is ~1,100 lines of application code plus ~400 lines of infrastructure config. The benefit is that Vote Service can be scaled independently, and Facilitator Service downtime does not affect note creation.

2. **Data store heterogeneity is a feature, not a problem.** Matching the data store to the access pattern (Redis for fast atomic increments, PostgreSQL for relational data, SQLite for low-volume structured state) gives better performance than a single store trying to serve all patterns.

3. **Circuit breakers must have meaningful fallbacks.** A circuit breaker that just throws an error on open is worse than no circuit breaker. The fallback (votes = 0, default facilitator state) keeps the application usable during partial failure.

4. **Event-driven communication simplifies eventual consistency.** The `board.created` event that registers the facilitator token is a natural fit for event sourcing. Listening to events rather than polling removes the need for a synchronous dependency.

---

## Appendix: File Structure

```
microservices/
├── board-service/
│   ├── app.py              Flask + SQLAlchemy + pybreaker
│   ├── requirements.txt
│   ├── Dockerfile
│   └── templates/          Jinja2 HTML (index.html, board.html)
├── vote-service/
│   ├── app.py              Flask + redis-py
│   ├── requirements.txt
│   └── Dockerfile
├── facilitator-service/
│   ├── app.py              Flask + SQLAlchemy + RabbitMQ consumer
│   ├── requirements.txt
│   └── Dockerfile
├── notification-service/
│   ├── app.py              Flask-SocketIO + pybreaker + RabbitMQ consumer
│   ├── requirements.txt
│   └── Dockerfile
├── gateway/
│   └── nginx.conf          NGINX routing rules
├── k8s/
│   ├── namespace.yaml
│   ├── configmap.yaml
│   ├── secret.yaml
│   ├── postgres.yaml       StatefulSet + Service + PVC
│   ├── redis.yaml          Two Redis Deployments + Services
│   ├── rabbitmq.yaml       Deployment + Service + PVC
│   ├── board-service.yaml  Deployment + Service + probes
│   ├── vote-service.yaml   Deployment + Service + probes
│   ├── facilitator-service.yaml
│   ├── notification-service.yaml  (2 replicas)
│   └── gateway.yaml        Deployment + LoadBalancer Service
├── docker-compose.yml
├── .env.example
└── SCALABLE_REPORT.md      (this document)
```
