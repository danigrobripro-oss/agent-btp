from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text


REPO_ROOT = Path(__file__).resolve().parents[1]


def _migration_config(connection):
    config = Config(str(REPO_ROOT / "alembic.ini"))
    config.attributes["connection"] = connection
    return config


def test_fresh_database_migrates_and_keeps_existing_rows():
    # Register every model without importing agent.py, whose normal startup
    # intentionally launches the legacy database initializer in a thread.
    from database import db
    import ai_models  # noqa: F401
    import pro_models  # noqa: F401

    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        config = _migration_config(connection)
        command.upgrade(config, "head")
        tables = set(
            connection.execute(
                text("SELECT name FROM sqlite_master WHERE type='table'")
            ).scalars()
        )
        assert {
            "artisans",
            "leads",
            "pro_agent_tasks",
            "ai_usage_events",
            "scheduler_job_states",
            "scheduler_job_deliveries",
            "plan_definitions",
            "entitlements",
            "subscription_events",
        } <= tables
        connection.execute(
            text(
                "INSERT INTO artisans (nom, email, password_hash, telephone, ville) "
                "VALUES (:nom, :email, :password_hash, :telephone, :ville)"
            ),
            {
                "nom": "Test Artisan",
                "email": "migration@example.invalid",
                "password_hash": "hash",
                "telephone": "0000000000",
                "ville": "Paris",
            },
        )
        command.upgrade(config, "head")
        row = connection.execute(
            text("SELECT nom FROM artisans WHERE email = :email"),
            {"email": "migration@example.invalid"},
        ).scalar_one()
        assert row == "Test Artisan"
    engine.dispose()


def test_existing_schema_can_be_stamped_without_losing_rows():
    from database import db
    import ai_models  # noqa: F401
    import pro_models  # noqa: F401

    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        db.metadata.create_all(connection)
        connection.execute(
            text(
                "INSERT INTO artisans (nom, email, password_hash, telephone, ville) "
                "VALUES (:nom, :email, :password_hash, :telephone, :ville)"
            ),
            {
                "nom": "Existing Artisan",
                "email": "existing@example.invalid",
                "password_hash": "hash",
                "telephone": "0000000000",
                "ville": "Lyon",
            },
        )
        config = _migration_config(connection)
        command.stamp(config, "head")
        command.upgrade(config, "head")
        assert connection.execute(
            text("SELECT nom FROM artisans WHERE email = :email"),
            {"email": "existing@example.invalid"},
        ).scalar_one() == "Existing Artisan"
    engine.dispose()
