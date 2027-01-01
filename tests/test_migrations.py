from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text


REPO_ROOT = Path(__file__).resolve().parents[1]
MAIN_REVISION = "8f3a2b1c9d04"
HEAD_REVISION = "d1e2f3a4b5c6"


def _migration_config(connection):
    config = Config(str(REPO_ROOT / "alembic.ini"))
    config.attributes["connection"] = connection
    return config


def _register_models():
    from database import db
    import ai_models  # noqa: F401
    import pro_models  # noqa: F401
    import entitlements  # noqa: F401

    return db


def _insert_artisan(connection, email: str, name: str) -> None:
    connection.execute(
        text(
            "INSERT INTO artisans (nom, email, password_hash, telephone, ville) "
            "VALUES (:nom, :email, :password_hash, :telephone, :ville)"
        ),
        {
            "nom": name,
            "email": email,
            "password_hash": "hash",
            "telephone": "0000000000",
            "ville": "Paris",
        },
    )


def _tables(connection) -> set[str]:
    return set(
        connection.execute(
            text("SELECT name FROM sqlite_master WHERE type='table'")
        ).scalars()
    )


def _columns(connection, table: str) -> set[str]:
    return {column["name"] for column in inspect(connection).get_columns(table)}


def _indexes(connection, table: str) -> set[str]:
    return {index["name"] for index in inspect(connection).get_indexes(table)}


def _prepare_existing_main_with_runtime(connection):
    db = _register_models()
    config = _migration_config(connection)
    command.upgrade(config, MAIN_REVISION)
    db.metadata.create_all(connection)
    return config


def test_fresh_database_migrates_and_survives_restart(tmp_path):
    _register_models()
    database_url = f"sqlite:///{tmp_path / 'fresh.db'}"
    engine = create_engine(database_url)
    with engine.begin() as connection:
        config = _migration_config(connection)
        command.upgrade(config, "head")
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
            "stripe_processed_events",
            "pro_pending_actions",
            "pro_laz_connections",
            "pro_marketplace_sync_jobs",
            "pro_missions",
        } <= _tables(connection)
        assert {"current_period_start", "plan_code"} <= _columns(
            connection, "pro_agent_subscriptions"
        )
        assert {"refuse", "motif"} <= _columns(connection, "lead_access_logs")
        _insert_artisan(connection, "migration@example.invalid", "Test Artisan")
        command.upgrade(config, "head")
    engine.dispose()

    engine = create_engine(database_url)
    with engine.begin() as connection:
        config = _migration_config(connection)
        command.upgrade(config, "head")
        assert connection.execute(
            text("SELECT nom FROM artisans WHERE email = :email"),
            {"email": "migration@example.invalid"},
        ).scalar_one() == "Test Artisan"
        assert connection.execute(
            text("SELECT version_num FROM alembic_version")
        ).scalar_one() == HEAD_REVISION
    engine.dispose()


def test_existing_main_schema_with_runtime_objects_preserves_rows():
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        config = _prepare_existing_main_with_runtime(connection)
        _insert_artisan(connection, "existing@example.invalid", "Existing Artisan")
        connection.execute(
            text(
                "INSERT INTO stripe_processed_events "
                "(event_id, event_type, processed_at) "
                "VALUES ('evt-existing', 'test', '2026-01-01 00:00:00')"
            )
        )

        command.upgrade(config, "head")

        assert connection.execute(
            text("SELECT nom FROM artisans WHERE email = :email"),
            {"email": "existing@example.invalid"},
        ).scalar_one() == "Existing Artisan"
        assert connection.execute(
            text("SELECT event_id FROM stripe_processed_events WHERE event_id = 'evt-existing'")
        ).scalar_one() == "evt-existing"
        assert {"current_period_start", "plan_code"} <= _columns(
            connection, "pro_agent_subscriptions"
        )
        assert {"refuse", "motif"} <= _columns(connection, "lead_access_logs")
        command.upgrade(config, "head")
    engine.dispose()


def test_partial_runtime_schema_is_completed_without_losing_rows():
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        config = _prepare_existing_main_with_runtime(connection)
        _insert_artisan(connection, "partial@example.invalid", "Partial Artisan")
        connection.execute(text("DROP INDEX idx_laz_connection_sync_enabled"))
        connection.execute(text("DROP TABLE pro_missions"))

        command.upgrade(config, "head")

        assert "pro_missions" in _tables(connection)
        assert "idx_laz_connection_sync_enabled" in _indexes(
            connection, "pro_laz_connections"
        )
        assert {
            "idx_pro_mission_artisan_status",
            "idx_pro_mission_artisan_conversation",
        } <= _indexes(connection, "pro_missions")
        assert connection.execute(
            text("SELECT nom FROM artisans WHERE email = :email"),
            {"email": "partial@example.invalid"},
        ).scalar_one() == "Partial Artisan"
    engine.dispose()
