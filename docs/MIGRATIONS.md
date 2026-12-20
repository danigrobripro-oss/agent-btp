# Agent BTP database migrations

## New database

Install the requirements and set `DATABASE_URL`, then run `python -m alembic upgrade head` before starting Gunicorn. Migrations are forward-only for the initial schema baseline: its downgrade is disabled so a routine rollback cannot drop application data.

## Existing database

Back up the database first. Against the existing database, run `python -m alembic check` and review its result. Only if the current schema matches the application's models (including the existing additive columns) should the baseline be recorded without re-creating tables:

```powershell
python -m alembic stamp head
```

Then use `python -m alembic upgrade head` for later versioned changes. If `alembic check` reports differences, do not stamp; prepare a forward migration for those differences and verify it against a database copy first. `stamp` records a revision but does not validate or change the schema. The current startup initializer remains in place for compatibility with the deployed schema and continues to add missing legacy columns without deleting rows. Do not run `stamp` against a new, empty database.

## Multi-instance services

Run migrations once as a release step before starting or scaling application instances. Do not run the migration command from each Gunicorn worker.

## Production rate-limit storage on Render

No Key Value service is provisioned by this repository, and the current Render service variables must be configured manually. `render.yaml` declares `RATELIMIT_STORAGE_URI` as `sync: false`; it does not create Redis or supply a value.

When infrastructure approval is given:

1. Create a Render Key Value service manually in the same workspace and region as Agent BTP.
2. From its **Connect** panel, copy the internal connection URL. Render internal URLs use `redis://` or `rediss://`; internal authentication is optional and, when enabled, the authenticated URL must be used.
3. Set the Agent BTP service variable `RATELIMIT_STORAGE_URI` to that internal URL in the Render dashboard. Do not put the URL in `.env`, source code, or `render.yaml`. Use the exact same Redis backend for every Agent BTP instance and worker.
4. Confirm the application can reach that backend and that rate-limit state is shared across workers before increasing the worker count. A syntactically valid remote hostname does not prove that the backend is shared.

Production accepts only a well-formed `redis://` or `rediss://` URL with a non-loopback host. This syntax check cannot prove the Redis service is shared. The limiter has no in-memory fallback and does not swallow storage errors; a Redis outage must fail requests rather than silently continue without rate limiting. This repository change does not provision Redis, set the Render variable, or verify a live Redis connection. The current Gunicorn command remains at one worker. Scheduled jobs use PostgreSQL advisory locks, which coordinate job attempts across workers when the scheduler is enabled.
