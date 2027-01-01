# Agent BTP database migrations

## New database

Install the requirements and set `DATABASE_URL`, then run `python -m alembic upgrade head` before starting Gunicorn. Migrations are forward-only for the initial schema baseline: its downgrade is disabled so a routine rollback cannot drop application data.

## Existing database

Back up the database first, then run `python -m alembic upgrade head` before starting Gunicorn. The additive Pro/Laz migrations check whether runtime-created tables, columns, and indexes already exist before creating them, so an existing schema can be upgraded without deleting rows.

Do not use `alembic stamp head` to make a divergent schema appear up to date. `stamp` records a revision but does not validate or change the schema. If `alembic check` reports differences, prepare a forward migration for those differences and verify it against a database copy first. The current startup initializer remains in place for compatibility with the deployed schema and continues to add missing legacy columns without deleting rows. Do not run `stamp` against a new, empty database.

## Multi-instance services

Run migrations once as a release step before starting or scaling application instances. Do not run the migration command from each Gunicorn worker.

## Company registry, workspaces, and teams

Revision `e2f4a6b8c0d2` adds the normalized company registry, source/audit records, personal or company workspaces, and subscription-team memberships/invitations. It follows `d1e2f3a4b5c6`; use the normal `alembic upgrade head` release procedure after reviewing the schema against a database copy. Do not use `stamp` or manually drop/recreate these tables.

The authenticated API exposes provider metadata and search/verification at `/api/companies/providers`, `/api/companies/search`, and `/api/companies/verify`; company claims, workspace and team membership operations require the existing artisan identity. Team invitations use the configured email adapter. Team access and seat capacity are resolved server-side from the central entitlement registry; never treat browser-supplied company verification, plan, or seat counts as authoritative.

The default public provider list enables only sources configured for public access. Commercial or credentialed providers remain disabled until their terms, licenses, and required credentials are confirmed. Provider catalog availability is not proof that a live provider request was tested.

## Production rate-limit storage on Render

`render.yaml` declares the shared Render Key Value service `agent-btp-ratelimit-cache` and wires `RATELIMIT_STORAGE_URI` automatically through `fromService` and its `connectionString`. Applying this Blueprint provisions the Key Value service and links its connection string to Agent BTP; do not duplicate `RATELIMIT_STORAGE_URI` with `sync: false`.

For an existing Render service that has not yet applied this Blueprint, verify the service and its connection manually before making any configuration change:

1. In the Render dashboard, confirm that `agent-btp-ratelimit-cache` exists as a Key Value service in the same workspace and region as Agent BTP. If it is absent, apply the Blueprint through the approved infrastructure process rather than creating an untracked replacement.
2. Confirm that the Agent BTP service receives `RATELIMIT_STORAGE_URI` from that service through `fromService`. If the Blueprint has not been applied, use the Key Value service's **Connect** panel to copy its internal connection URL. Render internal URLs use `redis://` or `rediss://`; internal authentication is optional and, when enabled, the authenticated URL must be used. After infrastructure approval, set the Agent BTP service variable `RATELIMIT_STORAGE_URI` to that internal URL. Do not put the URL in `.env`, source code, or `render.yaml`. Use the exact same Redis backend for every Agent BTP instance and worker.
3. Confirm that the application can reach that backend and that rate-limit state is shared across workers before increasing the worker count. A syntactically valid remote hostname does not prove that the backend is shared.

Production accepts only a well-formed `redis://` or `rediss://` URL with a non-loopback host. This syntax check cannot prove the Redis service is shared. The limiter has no in-memory fallback and does not swallow storage errors; a Redis outage must fail requests rather than silently continue without rate limiting. Applying the Blueprint provisions and links the Key Value service, but does not verify a live Redis connection. The current Gunicorn command remains at one worker. Scheduled jobs use PostgreSQL advisory locks, which coordinate job attempts across workers when the scheduler is enabled.

## Laz API configuration (`LAZ_API_URL`)

In production (`FLASK_ENV=production`), `laz_connector.py` requires `LAZ_API_URL` to use `https://` and refuses to start with an HTTP or loopback URL such as `http://localhost:8000`.

Set `LAZ_API_URL` manually in the Render dashboard (`sync: false` in `render.yaml`) to the real HTTPS URL of the deployed BâtiSwift-Laz API once available, along with `LAZ_CLIENT_ID`, `LAZ_CLIENT_SECRET`, and `PRO_TOKEN_ENC_KEY`.
