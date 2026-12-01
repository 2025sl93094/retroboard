# RetroBoard — Microservices Architecture
### Scalable Services Assignment-2 | BITS Pilani WILP

**Student:** Aamir Khan
**ID:** 2025sl93094
**Course:** Scalable Services
**Deadline:** 5-12-2026
**GitHub:** https://github.com/2025sl93072/retroboard
**Docker Hub:** https://hub.docker.com/u/2025sl93094

---

## Table of Contents

1. [Domain and Objectives](#1-domain-and-objectives)
2. [Core Principle](#2-core-principle)
3. [Architecture](#3-architecture)
4. [Service Table](#4-service-table)
5. [Communication Between Services](#5-communication-between-services)
6. [Architectural Components](#6-architectural-components)
7. [Dockerfiles](#7-dockerfiles)
8. [Docker Compose](#8-docker-compose)
9. [Registry — Docker Hub](#9-registry--docker-hub)
10. [Before and After Docker](#10-before-and-after-docker)
11. [Kubernetes Deployment](#11-kubernetes-deployment)
12. [Failure Demonstrations](#12-failure-demonstrations)
13. [Exact Run Steps](#13-exact-run-steps)

---

## 1. Domain and Objectives

**RetroBoard** is a real-time collaborative retrospective tool for agile development teams. Teams use it to run structured retrospectives with four columns — *What Went Well*, *What Didn't Go Well*, *What Did We Learn*, and *Action Items* — with anonymous sticky notes, voting, facilitator controls (reveal/hide, phase management, countdown timer), and live WebSocket presence.

The original project was a Flask monolith (single `app.py`, JSON file storage). For this assignment it was decomposed into **four independent microservices**, each owning its own data store, communicating through synchronous REST and asynchronous RabbitMQ, deployed behind an NGINX API Gateway, with a circuit breaker and Kubernetes self-healing demonstration.

**Objectives:**
- Apply the Single Responsibility Principle to split the monolith into bounded services
- Demonstrate heterogeneous data stores matched to each service's access pattern
- Show fault tolerance through a circuit breaker with graceful degradation
- Deploy to Kubernetes with self-healing, probes, persistent storage, and config separation

---

## 2. Core Principle

**Principle:** Single Responsibility — each service owns exactly one domain and its data store.

**Why it matters for RetroBoard:** A retrospective tool has four naturally distinct domains — board/note management, voting, facilitator controls, and real-time notifications. Each has different scalability needs (votes need atomic Redis ops; notifications need WebSocket broadcasting; boards need relational integrity). Mixing them in one process means scaling one forces scaling all.

**Where it is implemented:** Board Service (PostgreSQL), Vote Service (Redis), Facilitator Service (SQLite), Notification Service (Redis pub/sub + RabbitMQ consumer). No service shares a database with another.

**How it is demonstrated:** Killing the Vote Service causes only vote counts to degrade (show as 0 via circuit breaker fallback). Boards load, notes work, facilitator controls work — the other services are unaffected.

---

## 3. Architecture

```
┌─────────────────────────────────────────────────────────────┐
│                      Browser / Client                        │
└─────────────────────────┬───────────────────────────────────┘
                          │  HTTP / WebSocket
                          ▼
┌─────────────────────────────────────────────────────────────┐
│                  NGINX API Gateway (:80)                      │
│  /socket.io/           → Notification Service               │
│  /api/*/notes/*/vote   → Vote Service                       │
│  /api/*/my_votes       → Vote Service                       │
│  /api/*/facilitator/*  → Facilitator Service                │
│  / (default)           → Board Service                      │
└──────┬──────────────┬────────────────┬──────────────┬───────┘
       │              │                │              │
       ▼              ▼                ▼              ▼
  ┌─────────┐  ┌──────────┐  ┌──────────────┐  ┌──────────────┐
  │  Board  │  │   Vote   │  │  Facilitator │  │ Notification │
  │ Service │  │ Service  │  │   Service    │  │   Service    │
  │  :5001  │  │  :5002   │  │   :5003      │  │  :5004 (×2) │
  └────┬────┘  └────┬─────┘  └──────┬───────┘  └──────┬───────┘
       │            │               │                  │
       │  REST      │               │   WebSocket      │
       │◄───────────┘               │                  │
       │  (vote counts)             │                  │
       ▼            ▼               ▼                  ▼
  PostgreSQL      Redis           SQLite          Redis pub/sub
  (boards,      (counters,      (fac state)    (Socket.IO bus)
   notes)        user votes)
                    │               │                  │
                    └───────────────┴──────────────────┘
                                    │
                           ┌────────┴────────┐
                           │    RabbitMQ     │
                           │  topic exchange │
                           │  "retroboard"   │
                           └─────────────────┘
```

---

## 4. Service Table

| # | Service | Responsibility | Tech Stack | Own Data Store | Key Endpoints |
|---|---|---|---|---|---|
| 1 | **Board Service** | Create and manage boards and notes; serve HTML pages | Flask, SQLAlchemy, psycopg2, pybreaker, pika | PostgreSQL | `POST /api/boards`, `GET /api/boards/<id>`, `POST /api/boards/<id>/notes`, `DELETE /api/boards/<id>/notes/<nid>`, `GET /health` |
| 2 | **Vote Service** | Toggle votes atomically; track per-user votes; return batch vote counts | Flask, redis-py, pika | Redis | `POST /api/boards/<id>/notes/<nid>/vote`, `GET /api/boards/<id>/my_votes`, `GET /internal/votes?note_ids=...`, `GET /health` |
| 3 | **Facilitator Service** | Manage facilitator-controlled board state: reveal/hide notes, lock columns, set phase and timer | Flask, SQLAlchemy (SQLite), pika | SQLite | `GET /api/boards/<id>/facilitator/state`, `POST /api/boards/<id>/facilitator/reveal`, `POST /api/boards/<id>/facilitator/lock`, `POST /api/boards/<id>/facilitator/phase`, `GET /health` |
| 4 | **Notification Service** | Manage WebSocket connections; broadcast real-time events to all connected clients | Flask-SocketIO, redis-py, pika, pybreaker | Redis (pub/sub) | Socket.IO: `join_board`, `typing_start`, `typing_stop`; HTTP: `GET /health` |

---

## 5. Communication Between Services

| From → To | Style | Sync / Async | Why This Choice | Behaviour on Failure |
|---|---|---|---|---|
| Board Service → Vote Service | REST (`GET /internal/votes`) | **Synchronous** | Vote counts must be in the board response — the browser needs them immediately to render the UI | Circuit breaker opens after 3 failures; votes default to 0 (graceful degradation) |
| Board Service → Facilitator Service | REST (`GET /api/.../facilitator/state`) | **Synchronous** | Board response must include facilitator state (phase, reveal status) for correct rendering | try/except fallback returns default state: revealed=True, locked=False, phase=collecting |
| Board Service → RabbitMQ | Topic exchange publish | **Asynchronous** | Broadcasting is a side effect — Board Service should not wait for Notification Service | Fire-and-forget; if RabbitMQ is down, board operations still succeed (pika exception caught) |
| Vote Service → RabbitMQ | Topic exchange publish | **Asynchronous** | Same reasoning — vote toggle response must not wait for broadcast | Fire-and-forget |
| Facilitator Service → RabbitMQ | Topic exchange publish | **Asynchronous** | Facilitator state change triggers board reload for all clients, not a synchronous need | Fire-and-forget |
| RabbitMQ → Notification Service | Queue consumer (thread) | **Asynchronous** | Notification Service subscribes to events and broadcasts via WebSocket; decoupled from producers | Consumer reconnects on RabbitMQ restart; durable queue retains messages |
| RabbitMQ → Facilitator Service | Queue consumer (thread) | **Asynchronous** | Facilitator Service subscribes to `board.created` to register facilitator tokens locally — avoids synchronous cross-service call on every token validation | Consumer reconnects on restart |
| Notification Service → Board Service | REST (`GET /api/boards/<id>`) | **Synchronous** | Optional enhancement: push initial board state to newly connected WebSocket clients | Circuit breaker opens after 3 failures; initial push skipped (client's normal HTTP request still loads the board) |

**RabbitMQ routing keys:**

| Routing Key | Publisher | Consumer(s) |
|---|---|---|
| `board.created` | Board Service | Facilitator Service |
| `board.note_added` | Board Service | Notification Service |
| `board.note_deleted` | Board Service | Notification Service |
| `vote.changed` | Vote Service | Notification Service |
| `facilitator.state_changed` | Facilitator Service | Notification Service |

---

## 6. Architectural Components

### API Gateway — NGINX

| Component | Tool | What is shown |
|---|---|---|
| API Gateway | NGINX 1.27 | Single entry point on port 80. Routes `/socket.io/` to Notification Service (with WebSocket upgrade headers), vote endpoints to Vote Service, facilitator endpoints to Facilitator Service, everything else to Board Service. Browser always calls one origin — no CORS complexity. |
| Message Queue | RabbitMQ 3.13 | Topic exchange `retroboard`. Board Service publishes `board.note_added`; Notification Service consumes it and emits `board_updated` via WebSocket to all connected clients. Producer and consumer running independently — if Notification Service restarts, the durable queue holds undelivered messages. |
| Circuit Breaker | pybreaker 1.2.0 | `fail_max=3, reset_timeout=30s`. Board Service wraps calls to Vote Service. After 3 consecutive failures the circuit OPENS and all subsequent calls fast-fail with the fallback (votes=0). After 30 seconds the circuit enters HALF-OPEN and tries one request. On success → CLOSED. Demo in Section 12. |
| Service Registry | Kubernetes DNS | Services are discovered by name (`vote-service`, `board-service`, etc.), not by IP. Kubernetes internal DNS resolves `vote-service` to `vote-service.retroboard.svc.cluster.local`. No Eureka or Consul needed. |

---

## 7. Dockerfiles

Each service has its own Dockerfile. All use `python:3.11-slim` as the base image.

**Base image justification (python:3.11-slim vs alternatives):**

`python:3.11-slim` is 50 MB compared to 920 MB for the full `python:3.11` Debian image. The `slim` variant omits build tools, documentation, and dev headers — reducing attack surface and container startup time. Python 3.11 was chosen over 3.12 for stability; Flask-SQLAlchemy 3.1 and psycopg2-binary are well-tested on 3.11. `alpine` was considered but rejected because psycopg2-binary requires glibc (not musl libc used by Alpine), which would force a source compilation or a workaround.

**Board Service Dockerfile** (uses project root as build context to access shared `static/`):
```dockerfile
FROM python:3.11-slim
WORKDIR /app
COPY microservices/board-service/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY microservices/board-service/app.py .
COPY microservices/board-service/templates/ templates/
COPY static/ static/
EXPOSE 5001
CMD ["python", "app.py"]
```

**Vote, Facilitator, Notification Dockerfiles** follow the same pattern — WORKDIR, COPY requirements.txt, pip install, COPY app.py, EXPOSE, CMD.

**Facilitator Service** additionally runs `RUN mkdir -p /data` to create the SQLite mount path.

---

## 8. Docker Compose

`docker compose up --build` starts the complete application — 4 services, 4 infrastructure containers (PostgreSQL, Redis×2, RabbitMQ), and NGINX gateway — in the correct order.

**Health-based startup order:**
```
postgres-board (healthy) ──┐
rabbitmq (healthy)         ├──► board-service
redis-vote (healthy)       ├──► vote-service
                           ├──► facilitator-service
redis-notify (healthy)     │
rabbitmq (healthy)         └──► notification-service
                                        └──► gateway
```

Each service uses `condition: service_healthy` on its dependencies. No manual sleep commands needed.

**Named volumes:** `postgres_board_data`, `redis_vote_data`, `rabbitmq_data`, `facilitator_data`

**Shared network:** All containers on the default `microservices_default` bridge network. Services reach each other by container name (e.g., `postgres-board`, `rabbitmq`).

**`.env.example`** provides defaults for `POSTGRES_PASSWORD`, `RABBITMQ_PASSWORD`, `GATEWAY_PORT`.

---

## 9. Registry — Docker Hub

All images are pushed to Docker Hub with explicit version tags `1.0.0`:

```
2025sl93094/retroboard-board-service:1.0.0
2025sl93094/retroboard-vote-service:1.0.0
2025sl93094/retroboard-facilitator-service:1.0.0
2025sl93094/retroboard-notification-service:1.0.0
```

The same tags are referenced in every Kubernetes Deployment manifest (not `latest`) — ensuring the exact same image runs in Docker Compose locally and in the Kubernetes cluster.

**Commands used to push:**
```bash
docker compose build
docker tag microservices-board-service 2025sl93094/retroboard-board-service:1.0.0
docker tag microservices-vote-service 2025sl93094/retroboard-vote-service:1.0.0
docker tag microservices-facilitator-service 2025sl93094/retroboard-facilitator-service:1.0.0
docker tag microservices-notification-service 2025sl93094/retroboard-notification-service:1.0.0
docker push 2025sl93094/retroboard-board-service:1.0.0
docker push 2025sl93094/retroboard-vote-service:1.0.0
docker push 2025sl93094/retroboard-facilitator-service:1.0.0
docker push 2025sl93094/retroboard-notification-service:1.0.0
```

---

## 10. Before and After Docker

| Aspect | Without Docker | With Docker |
|---|---|---|
| **Setup** | Install Python 3.11, PostgreSQL 16, Redis 7, RabbitMQ 3.13 manually on each machine. Configure pg_hba.conf, create databases, set passwords. Estimated: **~45 minutes per machine** | Environment packaged in image. `docker compose up --build`. Measured: **~45 seconds** |
| **Dependencies** | Each service needs specific library versions. psycopg2 requires libpq-dev. Flask version conflicts between services are common. | Each service isolated in its own image with pinned versions in requirements.txt. No conflicts. |
| **Start order** | Start PostgreSQL, wait for it to accept connections, start Redis, start RabbitMQ, wait for management plugin, start each of the 4 services manually in order | Compose handles it with `depends_on: condition: service_healthy`. Health checks verify each dependency before the next service starts. |
| **Consistency** | "Works on my machine" — developer has Postgres 14, CI has Postgres 16, production has Postgres 15 | Same `python:3.11-slim` image with identical dependencies runs in Docker Compose (dev) and Kubernetes (prod). |
| **Kubernetes** | Cannot deploy to Kubernetes without container images | `kubectl apply -f k8s/` pulls versioned images `2025sl93094/...:1.0.0` from Docker Hub directly |
| **Teardown** | Stop each process manually, uninstall packages if needed | `docker compose down -v` removes all containers and volumes in one command |

---

## 11. Kubernetes Deployment

### Manifests overview (`microservices/k8s/`)

| File | Kind | Description |
|---|---|---|
| `namespace.yaml` | Namespace | `retroboard` namespace isolates all resources |
| `configmap.yaml` | ConfigMap | Non-sensitive config: service URLs, DB name, RabbitMQ URL |
| `secret.yaml` | Secret | Base64-encoded credentials: DB password, RabbitMQ password, Flask secret key |
| `postgres.yaml` | StatefulSet + PVC + Service | PostgreSQL 16, 1Gi PVC, liveness/readiness on `pg_isready` |
| `redis.yaml` | 2× Deployment + 2× Service | redis-vote (500Mi PVC, AOF persistence), redis-notify (ephemeral) |
| `rabbitmq.yaml` | Deployment + PVC + Service | RabbitMQ 3.13, 500Mi PVC, liveness on `rabbitmq-diagnostics ping` |
| `board-service.yaml` | Deployment + Service | 1 replica, resources 100m/128Mi req, 500m/256Mi limit |
| `vote-service.yaml` | Deployment + Service | 1 replica |
| `facilitator-service.yaml` | Deployment + PVC + Service | 1 replica, 100Mi PVC for SQLite |
| `notification-service.yaml` | Deployment + Service | **2 replicas** (for self-healing demo), Redis message_queue for cross-replica Socket.IO |
| `gateway.yaml` | ConfigMap + Deployment + LoadBalancer Service | NGINX on port 80, accessible at `http://localhost` |

### Liveness and readiness probes

Every service Deployment includes both probes on `GET /health`:
- **Liveness:** Kubernetes restarts the container if it stops responding
- **Readiness:** Traffic only routed to pods that pass the check; old pods stay live during rolling updates

### Persistent storage

| PVC | Size | Service |
|---|---|---|
| `postgres-board-pvc` | 1 Gi | PostgreSQL data |
| `redis-vote-pvc` | 500 Mi | Redis AOF log |
| `rabbitmq-pvc` | 500 Mi | RabbitMQ queues |
| `facilitator-pvc` | 100 Mi | SQLite database |

### Image tags in manifests

All Deployment manifests reference explicit version tags, not `latest`:
```yaml
image: 2025sl93094/retroboard-board-service:1.0.0
```

---

## 12. Failure Demonstrations

### (a) Circuit Breaker

**Configuration:** `fail_max=3, reset_timeout=30 seconds` (pybreaker library, board-service/app.py)

**Step-by-step (Docker Compose):**

```bash
# 1. Start the stack
cd microservices && docker compose up

# 2. Open http://localhost:8080, create a board, add notes and vote
#    → Confirm votes display correctly

# 3. Kill vote-service
docker compose stop vote-service

# 4. Reload the board 3-4 times
#    → Board still loads (board-service and other services unaffected)
#    → Vote counts show as 0 (circuit OPEN, fallback active)
#    → board-service logs: "Vote-service circuit is OPEN — votes defaulting to 0"

# 5. Restore vote-service
docker compose start vote-service

# 6. Wait 30 seconds (reset_timeout), reload browser
#    → Vote counts reappear (circuit CLOSED)
```

**Step-by-step (Kubernetes):**

```bash
# Kill vote-service
kubectl scale deployment vote-service -n retroboard --replicas=0

# Reload http://localhost 3-4 times → votes show as 0

# Restore
kubectl scale deployment vote-service -n retroboard --replicas=1
# Wait 30 seconds → votes reappear
```

**Circuit breaker states:**
- **CLOSED** → Normal operation. All calls pass through.
- **OPEN** → After 3 failures. Fast-fail immediately. Fallback: votes = 0.
- **HALF-OPEN** → After 30s. One test request allowed. Success → CLOSED. Failure → OPEN.

---

### (b) Kubernetes Self-Healing

```bash
# Terminal 1 — watch pods
kubectl get pods -n retroboard -w

# Terminal 2 — delete a pod
kubectl delete pod <notification-service-pod-name> -n retroboard
```

**What you observe:**
```
notification-service-xxx   1/1   Terminating        → pod deleted
notification-service-yyy   0/1   Pending            → ReplicaSet detects count=1 < desired=2
notification-service-yyy   0/1   ContainerCreating  → new pod being created
notification-service-yyy   0/1   Running            → container started
notification-service-yyy   1/1   Running            → readiness probe passed, ~12 seconds total
```

**Explanation:** The Deployment's ReplicaSet continuously reconciles the actual pod count against the desired count (2). When a pod is deleted, the ReplicaSet immediately detects the deficit and schedules a new pod. The liveness probe (`GET /health`) ensures only healthy pods receive traffic. The two replicas share Socket.IO state via the Redis `message_queue` parameter, so clients connected to either replica receive all broadcast events without interruption.

---

## 13. Exact Run Steps

### Prerequisites

```bash
# Install kubectl (if not already installed)
brew install kubectl

# Verify Docker Desktop is running and Kubernetes is enabled
kubectl config use-context docker-desktop
kubectl get nodes
# Expected: docker-desktop   Ready
```

### Run with Docker Compose (local dev/testing)

```bash
git clone https://github.com/2025sl93072/retroboard.git
cd retroboard/microservices
cp .env.example .env
docker compose up --build
# Open http://localhost:8080
```

### Deploy to Kubernetes

```bash
cd retroboard/microservices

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

# Wait for all pods
kubectl get pods -n retroboard -w
# Open http://localhost (port 80)
```

### Teardown Kubernetes

```bash
kubectl delete namespace retroboard
```

### Teardown Docker Compose

```bash
docker compose down -v
```

---

## Project Structure

```
microservices/
├── board-service/
│   ├── app.py              Flask + SQLAlchemy + pybreaker circuit breaker
│   ├── requirements.txt
│   ├── Dockerfile
│   └── templates/          index.html, board.html (Jinja2)
├── vote-service/
│   ├── app.py              Flask + redis-py atomic vote toggle
│   ├── requirements.txt
│   └── Dockerfile
├── facilitator-service/
│   ├── app.py              Flask + SQLAlchemy (SQLite) + RabbitMQ consumer thread
│   ├── requirements.txt
│   └── Dockerfile
├── notification-service/
│   ├── app.py              Flask-SocketIO + pybreaker + RabbitMQ consumer thread
│   ├── requirements.txt
│   └── Dockerfile
├── gateway/
│   └── nginx.conf          NGINX routing rules
├── k8s/
│   ├── namespace.yaml
│   ├── configmap.yaml
│   ├── secret.yaml
│   ├── postgres.yaml
│   ├── redis.yaml
│   ├── rabbitmq.yaml
│   ├── board-service.yaml
│   ├── vote-service.yaml
│   ├── facilitator-service.yaml
│   ├── notification-service.yaml  (2 replicas)
│   └── gateway.yaml               (LoadBalancer, port 80)
├── docker-compose.yml
├── .env.example
├── README.md               (this file)
└── SCALABLE_REPORT.md      Full 10-page assignment report
```
