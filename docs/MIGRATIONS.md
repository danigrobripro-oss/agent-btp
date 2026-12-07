# Agent BTP database migrations

## New database

Install the requirements and set `DATABASE_URL`, then run `python -m alembic upgrade head` before starting Gunicorn. Migrations are forward-only for the initial schema baseline: its downgrade is disabled so a routine rollback cannot drop application data.

## Existing database

Back up the database first. For an existing installation whose schema has already been created by the application's additive initializer, record the baseline without re-creating tables:

```powershell
python -m alembic stamp head
```

Then use `python -m alembic upgrade head` for later versioned changes. The current startup initializer remains in place for compatibility with the deployed schema and continues to add missing legacy columns without deleting rows. Do not run `stamp` against a new, empty database.

## Multi-instance services

Run migrations once as a release step before starting or scaling application instances. Do not run the migration command from each Gunicorn worker. For production rate limiting, set the shared `RATELIMIT_STORAGE_URI` to the same Redis service for every instance; production startup rejects the process-local `memory://` backend. Scheduled work uses PostgreSQL advisory locks and can run from multiple workers without duplicate job execution.
