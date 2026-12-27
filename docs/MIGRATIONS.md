# Agent BTP database migrations

## New database

Install the requirements and set `DATABASE_URL`, then run `python -m alembic upgrade head` before starting Gunicorn. Migrations are forward-only for the initial schema baseline: its downgrade is disabled so a routine rollback cannot drop application data.

## Existing database

Back up the database first, then run `python -m alembic upgrade head` before starting Gunicorn. The additive Pro/Laz migrations check whether runtime-created tables, columns, and indexes already exist before creating them, so an existing schema can be upgraded without deleting rows.

Do not use `alembic stamp head` to make a divergent schema appear up to date. `stamp` records a revision but does not validate or change the schema. If `alembic check` reports differences, prepare a forward migration for those differences and verify it against a database copy first. The current startup initializer remains in place for compatibility with the deployed schema and continues to add missing legacy columns without deleting rows. Do not run `stamp` against a new, empty database.

## Multi-instance services

Run migrations once as a release step before starting or scaling application instances. Do not run the migration command from each Gunicorn worker.

## Production rate-limit storage on Render

`render.yaml` declares a shared Render Key Value service (`agent-btp-ratelimit-cache`) and wires `RATELIMIT_STORAGE_URI` automatically via `fromService` (do not duplicate `RATELIMIT_STORAGE_URI` with `sync: false`). For an existing service created without that Blueprint link, configure `RATELIMIT_STORAGE_URI` manually as follows:

When infrastructure approval is given:

1. Create a Render Key Value service manually in the same workspace and region as Agent BTP.
2. From its **Connect** panel, copy the internal connection URL. Render internal URLs use `redis://` or `rediss://`; internal authentication is optional and, when enabled, the authenticated URL must be used.
3. Set the Agent BTP service variable `RATELIMIT_STORAGE_URI` to that internal URL in the Render dashboard. Do not put the URL in `.env`, source code, or `render.yaml`. Use the exact same Redis backend for every Agent BTP instance and worker.
4. Confirm the application can reach that backend and that rate-limit state is shared across workers before increasing the worker count. A syntactically valid remote hostname does not prove that the backend is shared.

Production accepts only a well-formed `redis://` or `rediss://` URL with a non-loopback host. This syntax check cannot prove the Redis service is shared. The limiter has no in-memory fallback and does not swallow storage errors; a Redis outage must fail requests rather than silently continue without rate limiting. This repository change does not provision Redis, set the Render variable, or verify a live Redis connection. The current Gunicorn command remains at one worker. Scheduled jobs use PostgreSQL advisory locks, which coordinate job attempts across workers when the scheduler is enabled.

## Laz API configuration (`LAZ_API_URL`)

In production (`FLASK_ENV=production`), `laz_connector.py` requires `LAZ_API_URL` to use `https://` and refuses to start with an HTTP or loopback URL such as `http://localhost:8000`.

Set `LAZ_API_URL` manually in the Render dashboard (`sync: false` in `render.yaml`) to the real HTTPS URL of the deployed BâtiSwift-Laz API once available, along with `LAZ_CLIENT_ID`, `LAZ_CLIENT_SECRET`, and `PRO_TOKEN_ENC_KEY`.
