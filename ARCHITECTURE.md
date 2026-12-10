# Skein — Architecture

This document describes how Skein is put together: its parts, how they talk to
each other, where state lives, how a request and an event travel through the
system, how authentication is layered, and how it is deployed. It deliberately
does not catalogue features, endpoints, environment variables, tables or MCP
tools — those live next to the code (see [Configuration](#configuration)).

## Principles

1. **Single public edge, plus one API port.** One HTTP entry point faces the
   outside for the web UI, MCP and agents. It sends the browser's backend
   paths to `skein-web` and the paths of programmatic clients (MCP, the agent
   task-monitor API, the OAuth discovery documents) to the MCP listener of
   `skein-api`. It authenticates `/mcp` (API key) and the monitor script and
   poll (monitor token) itself; the monitor loader and the OAuth discovery
   documents are public. `skein-web` and
   the main port of `skein-api` are not exposed publicly. The one exception is
   the public REST API: a separate port of `skein-api`, published on a host of
   its own and reached without `skein-web`. It serves nothing but `/api/v1`, and
   who may reach it is decided by the deployment's ingress, not by the
   application.
2. **Few moving parts.** Two backend services (`skein-api` in Go, `skein-web` in
   .NET) and one frontend (`skein-frontend`, a React SPA served by nginx).
3. **Stateless services.** State lives in PostgreSQL, Redis, NATS and object
   storage; every service scales horizontally.
4. **Pluggable authentication.** Local passwords, SSO via Keycloak, or both —
   selected by installation settings.
5. **Deployable anywhere.** Docker Compose for small installations and
   development, Kubernetes for production.

## Components

| Component | Role | Public? |
|---|---|---|
| `skein-frontend` | nginx serving the SPA bundle; the public edge in Docker Compose, routing the browser's backend paths to `skein-web` and the paths of programmatic clients to the MCP listener of `skein-api` | yes (Compose) / behind the gateway (k8s) |
| `skein-web` | BFF: browser sessions, login, SignalR hub, reverse proxy of the browser's API to `skein-api` | no |
| `skein-api` | All business logic and data access: internal REST API of the web UI, public REST API, MCP server, agent task-monitor API, background workers | its MCP listener (through the edge) and its public REST API port |
| PostgreSQL | System of record, including the event log / outbox, full-text and vector search | no |
| Redis | `skein-web` state: sessions, cookie-encryption keys, login throttling, SignalR backplane | no |
| NATS (Core) | Live-event bus from `skein-api` to `skein-web` | no |
| S3-compatible object storage (bundled Garage, SeaweedFS or RustFS single node, or any external S3) | Attachments; browsers upload and download directly via presigned URLs | reached by browsers via presigned URLs |
| Ollama (external) | Embeddings for semantic search and duplicate detection | no |
| Keycloak (external, optional) | Identity provider for SSO modes | yes, as the IdP |
| SMTP relay (external, optional) | Outgoing mail sent by `skein-api` | — |
| Web Push services (external) | Browser push delivery, called by `skein-api` | — |

### `skein-api` (Go)

The primary backend. Go with `chi`, `pgx/v5` + `pgxpool`, `golang-migrate`,
`mark3labs/mcp-go` (MCP Streamable HTTP), `nats.go`, `minio-go`, `log/slog`.

- **Code shape.** Flat domain packages under `src/internal/` (issues, projects,
  users, notifications, spaces, …) hold the business logic; `handler/` holds the
  HTTP handlers and `mcp/` the MCP tools. SQL is written by hand over `pgx` in
  the domain packages; a small part of it is generated with `sqlc`
  (`internal/storage/queries` → `internal/storage/generated`). There is no ORM.
- **Surfaces.** On the main port: the internal REST API of the web UI under
  `/ui/v1` (reached only through `skein-web`), and `/healthz`, `/ready`,
  `/metrics`. For one transitional release the main port also accepts the old prefix
  `/api/v1` for the internal API, so old and new `skein-web` both work against
  it and the UI has no downtime during the rollout. `skein-api` is rolled out
  before or together with `skein-web`: a new `skein-web` does not become ready
  against an old `skein-api`. The release after it removes the old prefix
  ([DEPLOYMENT-NOTES §4.2](DEPLOYMENT-NOTES.md)).
- **MCP listener.** A listener on its own port (5104 by default, always on)
  serves the programmatic clients and nothing else: the MCP server under `/mcp`
  (and `/mcp/`), the read-only agent task-monitor API under `/agent/v1`
  (short-lived `skm_` tokens) and the RFC 9728 protected-resource metadata
  under `/.well-known/oauth-protected-resource` (only when authorization
  servers are configured); every other path is 404. The edge routes these
  paths to it directly. It trusts no inbound `X-Skein-*` header except the API
  key and no cookie, and it strips them before any handler runs: identity
  comes only from the API key or the monitor token. It has no write timeout,
  so the server does not cut a long MCP stream. `/ready` does not
  succeed until this port is bound, and on shutdown the listener closes its
  streams and waits for its handlers within the same shutdown budget, before
  the background workers and the database pool stop.
- **Public REST API.** A second listener on its own port (5103 by default; on
  by default, switched off by a setting) serves `/api/v1` and only that:
  authenticated by an API key, with the key's permissions, scope and expiry
  checked on every request, a request limit per key and a limit of failed
  authentications per client IP. Its OpenAPI 3.1 document is
  `/api/v1/openapi.json`.
- **Operator API.** Account administration is a third, optional listener on its
  own port, guarded by its own key; it is never routed through the public edge
  ([DEPLOYMENT-NOTES §3.4](DEPLOYMENT-NOTES.md)).
- **Schema.** Migrations are applied by the service itself at startup, guarded by
  golang-migrate's advisory lock so concurrent replicas do not race. The
  `migrate` CLI is also shipped in the image for manual operation. Settings that
  contradict each other or the existing data stop the process before the listener opens
  ([DEPLOYMENT-NOTES §3.2](DEPLOYMENT-NOTES.md)).
- **Background workers** run as goroutines inside the same process: the outbox
  dispatcher (events → NATS), Web Push delivery, mail delivery and cleanup,
  embedding backfill, reminders, invitation expiry, stale-lock release and
  retention / cleanup jobs. They coordinate through PostgreSQL, so there is no
  separate worker deployment.

### `skein-web` (.NET 10)

The BFF between the browser and `skein-api`. It does not serve the SPA.

- **Sessions.** Cookie authentication with the ticket stored server-side in
  Redis; cookie-encryption keys are in Redis too, so any replica can serve any
  session.
- **Own endpoints.** `/api/auth/*` (login, logout, current user, client
  configuration, account flows such as sign-up and password reset), the OIDC
  challenge `/oauth2/start` in native-OIDC mode, and the SignalR hub at `/hub`.
- **Reverse proxy.** `/api/v1/*` is forwarded to `skein-api`'s internal API at
  `/ui/v1/*` (the browser's paths do not change) by our own small middleware
  rather than YARP: one upstream and a
  fixed identity-forwarding shape do not justify the dependency, and it keeps the
  trust boundary readable in a couple of files (rationale in the
  `ApiProxyMiddleware` doc comment). MCP, the agent API and the OAuth
  discovery documents do not pass through `skein-web`.
- **Settings come from `skein-api`.** `skein-web` keeps no installation settings
  of its own: it reads the authentication mode from `skein-api` before the host
  is built and refuses to start without an answer; behaviour flags are fetched
  per request ([DEPLOYMENT-NOTES §3.3](DEPLOYMENT-NOTES.md)).

### `skein-frontend` (React)

React 18 + TypeScript, Vite, Mantine, TanStack Query, `@microsoft/signalr`.
`npm run build` produces a static bundle that is baked into an `nginx` image
that runs as a non-root user. It is a separate image from `skein-web` on
purpose: a frontend release does not restart the BFF or drop live SignalR connections,
and the "new version available" banner tracks the SPA version alone.

## High-level diagram

```
 Browser (SPA + SignalR)     MCP clients / agents        Task-monitor runner      REST API clients
          │ HTTPS                    │ HTTPS                    │ HTTPS                 │ HTTPS, own host
          ▼                          ▼                          ▼                       │
┌──────────────────────────────────────────────────────────────────────────┐          │
│ Public edge: skein-frontend nginx (Compose) / cluster gateway (k8s)      │          │
│   SPA static files                                                       │          │
│   /api/  /hub  /oauth2/ ──────────────────► skein-web                    │          │
│   /mcp  /agent/v1  /.well-known/oauth-protected-resource*                │          │
│        └──────────────────────────────────► skein-api, MCP listener      │          │
└──────────────────────────────────────┬────────────────────────┬──────────┘          │
                                       ▼ HTTP (internal)        │                     │ TLS proxy /
┌──────────────────────────────────────────────────────────┐    │                     │ Ingress
│ skein-web (BFF)                                          │    │                     │
│   /api/auth/*   /oauth2/start   /hub (SignalR)           │    │                     │
│   proxy: /api/v1/* → /ui/v1/*                            │    │                     │
└────┬──────────────────────────┬─────────────▲────────────┘    │                     │
     │ sessions, keys,          │ HTTP +      │ subscribe       │ HTTP                │
     │ backplane                │ X-Skein-*   │                 │                     │
  ┌──┴───┐                      │          ┌──┴───┐             │                     │
  │Redis │                      │          │ NATS │             │                     │
  └──────┘                      │          └──▲───┘             │                     │
                                ▼             │ pub             ▼                     │
             ┌────────────────────────────────┴──────────────────────────────┐        │
             │ skein-api                                                     │        │
             │   main port: /ui/v1                                           │        │
             │   MCP listener: /mcp  /agent/v1  /.well-known/…               │        │
             │   public port: /api/v1 ◄──────────────────────────────────────┼────────┘
             │   domain packages + background workers                        │
             └──┬─────────────┬──────────────┬───────────────────────────────┘
                ▼             ▼              ▼
          ┌──────────┐  ┌──────────┐  ┌────────────────────────────────┐
          │PostgreSQL│  │ S3 store │  │ External: Ollama, Keycloak,    │
          │+pgvector │  │  Garage  │  │ SMTP relay, Web Push services  │
          │+pg_trgm  │  └──────────┘  └────────────────────────────────┘
          └──────────┘
   Browsers also talk to the S3 store directly, using presigned URLs.
```

## Communication flows

### Browser → internal REST API

```
SPA ──GET /api/v1/…, session cookie──► edge ──► skein-web
  skein-web: validates the cookie, strips any inbound X-Skein-* headers,
             adds X-Skein-Internal-Secret and the X-Skein-User-* identity headers,
             rewrites the prefix /api/v1 to /ui/v1
  ──► skein-api /ui/v1/…: checks the internal secret, resolves the user, runs the query
  ◄── JSON ── skein-web ◄── edge ◄──
```

`skein-api` trusts identity headers only on a request that carries the shared
internal secret, so the browser cannot reach it except through `skein-web`.
The link between them is plain HTTP inside the private network; the secret,
not the transport, authenticates the caller. This internal API is shaped for
the web UI and changes with it; it is not a contract for other clients.

### API client → public REST API

```
client ──GET /api/v1/…, X-Skein-Api-Key: ska_…──► TLS proxy / Ingress (own host)
  ──► skein-api public port: limit of failed authentications per client IP →
      key (status, expiry, active owner) → request limit per key →
      the key's permission for the operation → the key's scope → the same
      domain operation the web UI and MCP use
  ◄── JSON, or an RFC 9457 problem ──
```

`skein-web` is not on this path. The public port ignores the identity headers
of the internal path (`X-Skein-User-*`, `X-Skein-Internal-Secret`) and
`Mcp-Session-Id`: identity comes from the key alone. The client IP is the
direct peer; `X-Forwarded-For` / `X-Real-IP` count only from the proxies the
installation declares as trusted. The OpenAPI document of this surface is
served by the instance at `/api/v1/openapi.json`.

Every route of the public port takes JSON bodies of at most 1 MiB, except the
import route `POST /api/v1/imports`: it also takes `multipart/form-data` with
the manifest file, up to the import file limit (10 MiB) plus 64 KiB for the
parameters and the envelope, with 60 s to read the body once the headers are
read.
Two ways bring a file in:

```
multipart:  client ──POST /api/v1/imports (file + parameters)──► edge ──► skein-api public port
by upload:  client ──POST /api/v1/imports/uploads (JSON)──► edge ──► skein-api public port
              ◄── uploadId + presigned POST form
            client ──POST form + file──► object storage (directly, not through the API edge)
            client ──POST /api/v1/imports {uploadId, …} (JSON)──► edge ──► skein-api public port
```

`POST /api/v1/imports/retry` takes a project and an import id. It does not
start or continue writing issues: it answers the outcome of that import with
a fresh link to its result or report, and while the import runs it waits for
the outcome within the call's window (202 when the window ends first). When
the executor of a running import has lost its lease, the call ends that pass
itself, as the import janitor would. Its answers and refusals are in the
public API reference below. The
multipart way needs an edge that lets the whole file through; the upload way
sends only small JSON bodies through the API edge, so the API edge's default
1 MiB limit does not stop it. The file then goes to the address in the storage
form, and whatever stands in front of the object storage must accept the
whole file. The edge settings per deployment are in
[INSTALL.md](INSTALL.md) (A3 and B5); the import operations, their answers
and limits are in the skein-api
[public API reference](https://github.com/tryskein/skein-api/blob/main/docs/public-api.md).

### Write → event → live update

```
1. A write in skein-api changes rows, appends an event row and, in the same
   transaction, materializes notifications for watchers and mentioned users.
2. The outbox dispatcher polls unpublished events (FOR UPDATE SKIP LOCKED),
   publishes them to NATS Core and marks them published. Delivery is
   at-least-once; subscribers deduplicate by event id.
3. Subjects:
     skein.events.project.{projectId}.{entity}.{action}.{entityId}   project-scoped
     skein.user.{userId}.{action}                                     user-scoped
   {entityId} is always one non-empty token: bytes A-Z, a-z, 0-9, "_", ":"
   and "-" stand for themselves, every other byte ("." and "%" included) is
   "%" plus two upper-case hex digits, and an empty id is "%". An id whose
   encoding would exceed 1024 bytes is sent as "%%" plus the upper-case hex
   SHA-256 of the id. The envelope always carries the original id.
4. Every skein-web replica subscribes to skein.events.> and skein.user.> in one
   queue group (each message is handled once), decides the audience, and
   pushes into SignalR project groups or to the specific user. The Redis
   backplane carries the push to whichever replica holds the connection.
5. The SPA invalidates the affected TanStack Query caches and refetches.
```

The events table is the source of truth: NATS only carries notifications of
change, so a NATS outage delays live updates but loses nothing — the backlog is
published once NATS is back. Notifications and mentions do not depend on NATS at
all. Web Push and mail are separate transports driven by their own workers from
PostgreSQL, not by NATS.

Access to a project's live stream is checked against `skein-api` when the hub
admits a connection to a project group; access changes are propagated over the
same bus.

### Agent → MCP

```
MCP client ──POST /mcp, X-Skein-Api-Key: ska_… (or Authorization: Bearer ska_…),
             Mcp-Session-Id──► edge (no buffering) ──► skein-api, MCP listener
  skein-api: ignores identity headers and cookies the client sends, picks
             the key (Bearer compatibility), validates it, identifies the
             owning user and the agent session, runs the tool, streams the
             response back
```

`skein-web` is not on this path. Requests of one MCP session may land on
different `skein-api` replicas: the session id is only checked for its format,
so the edge needs no affinity for `/mcp`.

### Agent task-monitor

A small runner script, fetched from `/agent/v1/monitor-script`, polls
`/agent/v1/notifications/poll` with a short-lived read-only `skm_` token. The
edge sends `/agent/v1` to the MCP listener of `skein-api`, which accepts only
the monitor token there (no API key, no cookie) and re-checks the visibility
of every event it returns.

## Authentication

### Modes

`SKEIN_AUTH_MODE` on `skein-api` selects the identity source; `skein-web` reads
it from `skein-api` and configures itself accordingly.

| Mode | Browser login |
|---|---|
| `local` (default) | Email + password. `skein-web` forwards the credentials to `skein-api`, which verifies the bcrypt hash; `skein-web` then issues the session cookie. |
| `keycloak` | SSO. Either **native OIDC** — `skein-web` runs the OIDC flow itself (`/oauth2/start` → Keycloak → callback) — or **legacy** — oauth2-proxy in front of `skein-web` authenticates and passes trusted identity headers. Users can be provisioned on first login. |
| `hybrid` | SSO for internal users and password login for external accounts at the same time. |

In SSO modes a single configured break-glass admin may still log in with a
password, so a misconfigured IdP cannot lock the installation.

### Agents

- **API key.** Agents and REST API clients authenticate with a per-user `ska_`
  key in `X-Skein-Api-Key`; `skein-api` verifies it against a bcrypt hash. The
  key identifies the owning user (the permission boundary) and carries its own
  permissions, scope and expiry, which narrow what the owner may do; the same
  check applies on `/mcp` and on the public REST API. On `/mcp`,
  `Mcp-Session-Id` identifies the individual agent session for audit.
- **Bearer compatibility.** MCP clients that only send `Authorization: Bearer`
  are supported on `/mcp`: the MCP listener of `skein-api` takes a
  `Bearer ska_…` value as the key and removes `Authorization` before any
  handler. A bearer token that is not a Skein key (another token, a non-ASCII
  value) is ignored and the request goes on as if it were absent. Two
  different credentials on one request, `Authorization` sent more than once
  with a Skein key, or `X-Skein-Api-Key` with more than one non-empty value are
  rejected with `400 invalid_request` (RFC 6750) before the key is checked.
- **Any owner's key.** Keys of internal and external owners are admitted on
  `/mcp` alike, subject to the usual checks of the key. The listener does not
  check `Host` against an allow-list (the edge decides which host names reach
  it); the MCP SDK's DNS-rebinding guard still answers 403 when the connection
  arrives on a loopback address with a `Host` that is not `localhost` or a
  loopback address.
- **Discovery.** When authorization servers are configured, `skein-api`
  publishes RFC 9728 protected-resource metadata and advertises it in
  `WWW-Authenticate` on a 401 from `/mcp`. It does not serve authorization-server
  metadata itself; the client fetches that from the IdP. Validating IdP-issued
  JWTs on `/mcp` is not implemented — agents use API keys.

## Data and tenancy

PostgreSQL 18 with the `vector` (pgvector) and `pg_trgm` extensions. The
extensions are created when the cluster is initialized, not by migrations
(migrations run without `CREATE EXTENSION` rights). The development stacks
build a Postgres image that does this, from `skein-api/infra/postgres` in the
neighbouring `skein-api` repository; `docker-compose.production.yml` runs the
stock `pgvector/pgvector:pg18` image and creates the extensions with an inline
SQL script on the first start of an empty volume. Database locale requirements are in
[DEPLOYMENT-NOTES §1](DEPLOYMENT-NOTES.md).

The tenant boundary is the **space**: one installation, one database, many
spaces, each with its own members and projects. External users (accounts
outside the SSO directory), self-service sign-up and invitations are built on
the same model and leave the service topology unchanged.

## Deployment

### Repository layout

Skein is split across four repositories. `skein` is the top of the workspace;
the three code repositories are cloned into its `projects/` directory:

```
skein/                    Compose files, test harnesses, release and project docs
└── projects/
    ├── skein-api/        Go backend; also the Postgres image (infra/postgres)
    ├── skein-web/        .NET BFF
    └── skein-frontend/   React SPA + nginx image
```

The development overlay `docker-compose.local.build.yml` builds the images
straight from those working trees (`build: context: ./projects/skein-api` and so
on); the test and end-to-end stacks build from them too. The integration and
end-to-end harnesses live in [`scripts/`](scripts/).

### Docker Compose

[`docker-compose.local.yml`](docker-compose.local.yml) runs the whole stack:
PostgreSQL, Valkey (Redis-compatible), NATS, Garage (S3), `skein-api`, `skein-web` and `skein-frontend`.

```bash
docker compose --env-file versions.env -f docker-compose.local.yml up -d
```

It starts the published images of the release pinned in `versions.env`; adding
`-f docker-compose.local.build.yml` builds them from `projects/` instead and adds a
Vite dev-server service for frontend development.

The application is reached through `skein-frontend` on host port 8080; its
nginx sends MCP and the agent paths to the MCP listener of `skein-api` (5104),
finding the container by name, so a re-created `skein-api` with a new address
is found without restarting nginx. `skein-web`, the main port and the MCP
listener of `skein-api` have no host ports. The public REST
API port of `skein-api` (5103) is published for API clients, and Garage's S3
port is published so that browsers can follow presigned URLs. All three ports
are bound to `127.0.0.1`. Ollama, Keycloak and SMTP are not part of the stack
and are configured as external addresses. The public REST API port does not go
through the nginx of `skein-frontend`, so the stack sets no request-body limit
in front of the import route; only the TLS proxy the installation puts before
port 5103 can add one ([INSTALL.md](INSTALL.md), A3).

### Kubernetes

```
Internet → Ingress / Gateway (TLS)
             ├─ main host: /api/  /hub  /oauth2/ → skein-web Service
             ├─ main host: /mcp  /agent/v1  /.well-known/oauth-protected-resource*
             │        → skein-api Service, MCP port (5104)
             ├─ main host: everything else → skein-frontend Service
             └─ public API host: /api/v1 → skein-api Service, public port
           skein-web → skein-api Service, main port (cluster-internal)
           skein-api operator port → no route; reachable only from the operator's workload
```

`skein-api`, `skein-web` and `skein-frontend` are stateless Deployments with
ordinary ClusterIP Services. PostgreSQL, Redis, NATS and object storage are
treated as external stateful dependencies, provisioned and operated separately
and passed in as addresses. A single NATS node is sufficient: it carries only
change notifications, and durability is in PostgreSQL. Example manifests and the
installation guide are in `deploy/kubernetes/` and
[INSTALL.md](INSTALL.md) (Target B).

The public API host is its own Ingress (`skein-public-api`) or, in the Cilium
variant, its own HTTPRoute. The example manifests set no request-body size on
it: ingress-nginx then applies its default limit of 1 MiB (unless the
controller's own configuration sets another), and the limit of the
Cilium Gateway on that route has not been verified. A multipart import larger
than that limit is refused at the edge before it reaches `skein-api`; either
raise the limit for `/api/v1/imports` ([INSTALL.md](INSTALL.md), B5) or import
by upload, whose calls through the API edge are small JSON bodies (the file
itself goes to the object storage, whose edge must accept it).

The examples run **two replicas of each application service**. SignalR keeps
connection state in the BFF replica that handled negotiation, so `/hub` uses
cookie affinity at the entry point. The base configures ingress-nginx; the
[`kubernetes-cilium/` variant](deploy/kubernetes-cilium/) uses Gateway API cookie
`sessionPersistence`. Both route `/hub` directly to skein-web and retain
WebSocket, SSE and Long Polling. The routing cookie is separate from the
authentication cookie; replicas share the Redis session store, encryption keys
and SignalR backplane. When a pod disappears, the browser establishes a new
connection on an available replica, restores its subscriptions and refreshes
its data. Controller prerequisites and verification are in
[INSTALL.md](INSTALL.md#target-b--kubernetes).

Ordinary releases are rolling updates. A release whose migrations change the
meaning of existing rows requires a stop-all of `skein-api` and `skein-web`
([DEPLOYMENT-NOTES §2](DEPLOYMENT-NOTES.md), [§3.1](DEPLOYMENT-NOTES.md)).

## Configuration

This document intentionally lists no environment variables. Each service keeps
its own reference next to its code, changed in the same commit as the code
that reads a variable; they are in the neighbouring repositories:

| Service | Reference (in the service repository) |
|---|---|
| `skein-api` | `skein-api/docs/env-reference.md` |
| `skein-web` | `skein-web/docs/env-reference.md` |
| `skein-frontend` | `skein-frontend/docs/env-reference.md` |

Release-time and operational detail is in [DEPLOYMENT-NOTES.md](DEPLOYMENT-NOTES.md).

## Open questions

- **Several installations.** Tenancy is settled within one installation (spaces).
  Still open: routing spaces across several installations ("cells"), for when
  a single database can no longer keep up or data must reside in a particular region.
