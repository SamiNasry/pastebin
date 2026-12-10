# pastebin

A self-hosted pastebin: paste text, get a link, share it. Syntax highlighting, expiry, burn-after-read, optional password protection.

Live at: https://pastebin.nasrysami.com

## What this is actually about

The pastebin itself is a small application. The point of the project is the infrastructure around it: taking a service from an empty directory to a containerized, deployed, self-updating system on a VPS administered from scratch. The application was chosen specifically because it has persistent state (justifying a database and migrations), background work (paste expiry, justifying a scheduled worker process), and cacheable public reads (a paste never changes after creation, which is a natural fit for CDN caching).

## Stack

- **API**: FastAPI, async
- **Database**: PostgreSQL, SQLAlchemy (async), Alembic migrations
- **Syntax highlighting**: Pygments, rendered once at write time
- **Containerization**: Docker, Docker Compose
- **Reverse proxy / TLS**: Nginx, Let's Encrypt
- **CDN / DDoS protection**: Cloudflare, proxied DNS, Full (strict) TLS
- **CI/CD**: GitHub Actions, GitHub Container Registry
- **Load testing**: k6

## Architecture

```
client -> Cloudflare (proxy, TLS, DNS) -> Nginx (host, TLS termination, rate limiting)
                                              -> app container (FastAPI, port 8000, localhost only)
                                              -> worker container (expiry cleanup, no exposed port)
                                              -> db container (Postgres, named volume)
```

The app, worker, and a one-shot migration runner all share a single image with different entrypoints. The image contains code only. The database is a named Docker volume, mounted into the `db` container, independent of container lifecycle. Secrets live in an env file on the server, never in the image or the repository.

## Data model

Single table, `pastes`:

| Column | Type | Notes |
|---|---|---|
| `id` | `String(8)` PK | Random base62, generated with `secrets`, not `random` |
| `content` | `Text` | Original paste text |
| `rendered_html` | `Text`, nullable | Pygments output, computed once at write time |
| `language` | `String(32)` | Resolved language |
| `created_at` | `DateTime(tz=True)` | Server-side default, Postgres stamps it |
| `expires_at` | `DateTime(tz=True)`, nullable | Null means no expiry |
| `burn_after_read` | `Boolean` | |
| `password_hash` | `String(255)`, nullable | bcrypt |
| `delete_token` | `String(64)` | Returned once at creation, required to delete |
| `views` | `Integer` | Incremented atomically in SQL (`views = views + 1`) on each HTML view |

The ID is the primary key. There is no separate auto-incrementing integer, because a sequential ID would let anyone enumerate every paste on the service and would leak total volume. The security model is unguessability, not authentication — the same model an unlisted video link uses. Possession of the link is authorization.

## Design decisions

### Highlighting happens once, at write time

Pygments runs when a paste is created, and the resulting HTML is stored. Highlighting is deterministic, so computing it once and serving it on every read avoids paying identical CPU cost on every view, works with JavaScript disabled, and gives the CDN something meaningful to cache. The stored HTML is class-tagged rather than inline-styled, so the color theme is controlled by a separate stylesheet and can change without touching stored data.

### Wrong password returns 404, not 401

A 401 confirms the paste exists. Since the entire access model depends on IDs being unguessable, no endpoint can be allowed to confirm a guess. A missing paste, a wrong password, and a burn-paste fetched a second time all return an identical 404.

### Burn-after-read is handled as a concurrency problem, not a boolean flag

The naive approach — read the row, check the flag, delete it — has a race: two concurrent requests can both read the row before either deletes it, and both get served. This is a check-then-act bug. The fix is a single atomic statement:

```sql
DELETE FROM pastes WHERE id = $1 AND burn_after_read = true RETURNING *;
```

Postgres guarantees that a `DELETE` on a given row succeeds for exactly one transaction; the losing request gets zero rows back. There is no window between check and act, because there is no separate check. An application-level lock would not fix this, since in production there are multiple worker processes, each with its own memory — a Python lock only protects a process from itself. Postgres is the only state shared by all of them, so it has to be the one to arbitrate. The same pattern is used for ID collision handling (attempt insert, catch the constraint violation, retry — never check-then-insert) and for delete-by-token (both conditions in the SQL statement, never fetched into Python and compared).

This is verified by a test that fires ten concurrent requests at a burn-after-read paste and asserts exactly one receives a 200.

### Burn-after-read pastes are excluded from the raw endpoint

Burning requires the atomic delete, which lives on the HTML read path. If burn pastes were servable from the raw endpoint, an automated link-preview fetch — something that happens automatically when a link is pasted into most chat apps — would silently burn the paste before a human ever opened it.

### Expiry is enforced at read time; the background worker only reclaims disk

A paste can expire between worker runs. For that window the row still exists, so the read path treats an expired row as absent regardless of whether the worker has processed it yet. The worker's only job is deleting rows nobody will ever be served again. If the worker died permanently, no expired paste would ever be served — the failure mode is disk usage, not a correctness bug.

No task queue is used for the worker. A loop that sleeps and runs one query is correct for a single scheduled DELETE; a broker, result backend, and worker pool would be pure overhead at this scale.

### ID generation uses `secrets`, not `random`

Python's `random` module is a Mersenne Twister: fast and statistically fine, but its output is predictable if enough of it is observed, because the internal state can be reconstructed. Since the ID is the entire access control mechanism, that would quietly defeat the whole security model. `secrets` draws from the OS's cryptographic entropy source instead.

### Models and schemas are kept separate

The database model includes `password_hash` and `delete_token`. If it were returned directly from an endpoint, FastAPI would serialize every attribute on it, including both secrets. A separate response schema makes that leak structurally impossible rather than something that has to be remembered on every new endpoint.

### Cache-Control is set per route, deliberately

| Route | Header | Reason |
|---|---|---|
| `/api/pastes/{id}/raw` | `public, max-age=31536000, immutable` | Content is fixed at creation; there is no edit endpoint |
| `/{id}` (HTML) | `no-store` | Displays view count and burn state, which must never be cached |
| `/static/highlight.css` | `public, max-age=86400` | Changes rarely |

The long cache on the raw endpoint is what makes the CDN meaningful — a popular paste is served entirely from Cloudflare's edge, and the origin never sees the request.

## Containerization

The app, worker, and migration runner build from one Dockerfile and share one image; they differ only in the command each container runs. This means one build produces everything except the database, which pulls the official `postgres:17` image.

The Dockerfile installs dependencies from `uv.lock` before copying application code, so changing a source file does not invalidate the dependency layer and rebuilds stay fast.

Migrations run as a separate one-shot service (`migrate`) rather than from inside the app's startup or the worker's. It runs `alembic upgrade head` and exits; the app and worker containers have a dependency condition requiring that exit to be successful before they start. This avoids two failure modes: the app crashing because it queries a table that doesn't exist yet, and multiple app instances racing to apply the same migration.

The database container's healthcheck (`pg_isready`) gates startup for every other service. This replaces a fixed sleep, which is unreliable — Postgres initialization time varies, and a sleep either wastes time or isn't long enough.

Application data lives in a named Docker volume mounted into the `db` container. Containers are recreated on every deploy; the volume is not, which is what allows the database to survive a redeploy.

## Deployment

Ubuntu VPS, Docker and Docker Compose, no other software installed by hand beyond Nginx and Certbot.

**DNS and edge**: Cloudflare proxies the domain (orange-cloud DNS), which hides the origin's IP address and puts caching and basic DDoS mitigation in front of the server.

**TLS**: terminated at two points. Cloudflare issues a certificate for the browser-facing connection, and the origin holds its own Let's Encrypt certificate. Cloudflare's SSL mode is set to Full (strict), meaning the connection from Cloudflare to the origin is also encrypted and certificate-verified. The alternative, Flexible, encrypts only the browser-to-Cloudflare leg and leaves Cloudflare-to-origin in plaintext while still showing a padlock to visitors — which is a materially different and weaker guarantee than what it appears to offer.

**Origin lock**: the firewall (ufw) is configured to accept traffic on ports 80 and 443 only from Cloudflare's published IP ranges. Direct requests to the server's own IP address time out; the site is only reachable through Cloudflare. This was verified by requesting the origin's IP directly with the Host header forced to the real domain, from an external network, and confirming the connection does not complete.

**Real client IPs**: Nginx is configured with `set_real_ip_from` for Cloudflare's ranges and reads the real visitor IP from the `CF-Connecting-IP` header. Without this, every request would appear to originate from Cloudflare's own infrastructure, which would make IP-based rate limiting meaningless — it would throttle all visitors as a single client rather than each visitor individually. The header is only trusted when the connection genuinely originates from a Cloudflare range, so it cannot be forged by a client connecting directly.

**Rate limiting**: the paste-creation endpoint is limited per IP at the Nginx layer (5 requests/minute, burst of 3). It is a public, unauthenticated, disk-writing endpoint, and the access logs show automated scanning traffic reaching the server within days of the domain going live — rate limiting here is not precautionary, it addresses observed behavior.

## CI/CD

On every pull request, GitHub Actions runs the test suite against a real Postgres service container — the same reasoning that applies to local testing applies here: mocking the database would test the framework, not the atomic-delete and constraint-based logic that the application actually depends on.

On merge to `main` (one workflow, each job depending on the previous one):

1. Tests run again, and the build job `needs` them: a red test run on `main` never produces an image.
2. The Compose file is validated (`docker compose config`), then a new image is built and pushed to GitHub Container Registry, tagged with both `latest` and the commit SHA. Tagging by SHA means rollback is deploying a previous tag rather than reverting a commit and rebuilding.
3. GitHub Actions connects to the VPS over SSH, using a key stored as a repository secret and scoped to a dedicated deploy key on the server, pulls the new image, and restarts the containers. It then polls `/health` on the new app container and fails the job if it does not come up, and finally prunes old images so disk usage doesn't grow unbounded across deploys.

No manual step touches the server during a normal deploy. Every step in the pipeline was performed by hand first, then automated — the deployment process was not written until it had already been done manually and understood.

The image contains only application code. The database, the secrets, and the Nginx configuration are not part of it; they live on the server and persist independently of what gets deployed.

## Backups

The database is dumped nightly (`pg_dump`, compressed) and pushed to an off-server location, with retention limiting how many historical dumps are kept. A backup that lives on the same machine as the data it protects is not a backup — the entire point is surviving the loss of that machine.

Current gap: a restore from one of these backups has not yet been tested end to end. An unverified backup is a file, not a proven recovery path, and this is called out here rather than left implicit.

## Load testing

Tested with k6 against the live domain (through Cloudflare, not the origin directly, since that is what a real visitor experiences), 50 concurrent virtual users sustained for one minute against a paste's read path:

```
46.6 req/s sustained
p99 latency: 774ms
p95 latency: 692ms
p90 latency: 661ms
success rate: 99.98% (1 transient failure out of 4,674 requests)
```

The create endpoint was excluded from this test, since it is intentionally rate-limited and testing it under load would measure the rate limiter's rejection behavior rather than the application's performance.

## Known gaps

- Backup restore has not been tested.
- No metrics dashboard (Prometheus/Grafana) or structured logging yet.
- No public uptime monitor.
- Deploys recreate the single app container, so there is a second or two of downtime; two replicas with a rolling restart would remove it.
- The password-unlock form is not rate-limited at the Nginx layer yet (only paste creation is); bcrypt slows guessing but does not stop it.

## Local development

```bash
uv sync
cp .env.example .env
docker compose up -d db
uv run alembic upgrade head
uv run uvicorn app.main:app --reload
```

Run the cleanup worker separately:

```bash
uv run python -m worker.cleanup
```

Run tests:

```bash
uv run pytest -v
```

## Running with Docker

```bash
docker compose up -d
```

Builds the application image, starts Postgres, runs migrations to completion, then starts the app and worker. No manual steps required on a clean machine.
