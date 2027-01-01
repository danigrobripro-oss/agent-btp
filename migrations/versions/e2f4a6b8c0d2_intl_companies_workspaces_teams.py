"""International company registry, workspaces, teams and audit trail.

Revision ID: e2f4a6b8c0d2
Revises: d1e2f3a4b5c6
Create Date: 2027-01-01 00:00:00.000000
"""

import sqlalchemy as sa
from alembic import op

revision = "e2f4a6b8c0d2"
down_revision = "d1e2f3a4b5c6"
branch_labels = None
depends_on = None


_TRACKING_TABLE = "_e2f4a6b8c0d2_created_objects"


def _bind():
    return op.get_bind()


def _record_created_object(object_type: str, name: str, table_name: str | None = None) -> None:
    _bind().execute(
        sa.text(
            f"INSERT INTO {_TRACKING_TABLE} (object_type, name, table_name) "
            "VALUES (:object_type, :name, :table_name)"
        ),
        {"object_type": object_type, "name": name, "table_name": table_name},
    )


def _ensure_tracking_table() -> None:
    inspector = sa.inspect(_bind())
    if not inspector.has_table(_TRACKING_TABLE):
        op.create_table(
            _TRACKING_TABLE,
            sa.Column("object_type", sa.String(length=16), primary_key=True),
            sa.Column("name", sa.String(length=255), primary_key=True),
            sa.Column("table_name", sa.String(length=255), nullable=True),
        )


def _column_type_matches(actual, expected) -> bool:
    if actual._type_affinity is not expected.type._type_affinity:
        return False
    actual_length = getattr(actual, "length", None)
    expected_length = getattr(expected.type, "length", None)
    return actual_length == expected_length


def _ensure_columns(table_name: str, columns: list[sa.Column]) -> None:
    bind = _bind()
    inspector = sa.inspect(bind)
    actual_columns = {column["name"]: column for column in inspector.get_columns(table_name)}
    for column in columns:
        existing = actual_columns.get(column.name)
        if existing is None:
            if not column.nullable and column.server_default is None:
                row_count = bind.execute(
                    sa.text(f"SELECT COUNT(*) FROM {table_name}")
                ).scalar_one()
                if row_count:
                    raise RuntimeError(
                        f"Cannot add required column {table_name}.{column.name} "
                        "to a populated table without a server default."
                    )
            op.add_column(table_name, column)
            continue

        if not _column_type_matches(existing["type"], column):
            raise RuntimeError(
                f"Existing column {table_name}.{column.name} has an incompatible type."
            )
        if existing["nullable"] != column.nullable and not column.primary_key:
            raise RuntimeError(
                f"Existing column {table_name}.{column.name} has incompatible nullability."
            )

    expected_pk = [column.name for column in columns if column.primary_key]
    actual_pk = inspector.get_pk_constraint(table_name).get("constrained_columns") or []
    if actual_pk != expected_pk:
        raise RuntimeError(
            f"Existing table {table_name} has primary key {actual_pk!r}; "
            f"expected {expected_pk!r}."
        )


def _ensure_constraints(table_name: str, elements: tuple) -> None:
    bind = _bind()
    inspector = sa.inspect(bind)
    expected_foreign_keys = []
    expected_unique_constraints = []
    for element in elements:
        if isinstance(element, sa.Column):
            expected_foreign_keys.extend(element.foreign_keys)
            if element.unique:
                expected_unique_constraints.append((element.name,))
        elif isinstance(element, sa.ForeignKeyConstraint):
            expected_foreign_keys.extend(element.elements)
        elif isinstance(element, sa.UniqueConstraint):
            expected_unique_constraints.append(tuple(element._pending_colargs))

    actual_foreign_keys = inspector.get_foreign_keys(table_name)
    for foreign_key in expected_foreign_keys:
        target = foreign_key.target_fullname.split(".")
        referred_table, referred_column = target[-2], target[-1]
        column_name = foreign_key.parent.name
        ondelete = foreign_key.ondelete
        matching_target = [
            item
            for item in actual_foreign_keys
            if item["constrained_columns"] == [column_name]
            and item["referred_table"] == referred_table
            and item["referred_columns"] == [referred_column]
        ]
        if any(
            (item.get("options", {}).get("ondelete") or "").upper()
            == (ondelete or "").upper()
            for item in matching_target
        ):
            continue
        if matching_target:
            raise RuntimeError(
                f"Existing table {table_name} has an incompatible delete action "
                f"for foreign key {column_name} -> {referred_table}.{referred_column}."
            )
        if bind.dialect.name == "sqlite":
            raise RuntimeError(
                f"Existing table {table_name} is missing the foreign key "
                f"{column_name} -> {referred_table}.{referred_column}; "
                "SQLite cannot add it without rebuilding the table."
            )
        constraint_name = f"fk_{table_name}_{column_name}_{referred_table}"
        op.create_foreign_key(
            constraint_name,
            table_name,
            referred_table,
            [column_name],
            [referred_column],
            ondelete=ondelete,
        )
        _record_created_object("foreign_key", constraint_name, table_name)
        actual_foreign_keys = inspector.get_foreign_keys(table_name)

    actual_unique_sets = {
        tuple(item["column_names"])
        for item in inspector.get_unique_constraints(table_name)
        if item.get("column_names")
    }
    actual_unique_sets.update(
        tuple(item["column_names"])
        for item in inspector.get_indexes(table_name)
        if item.get("unique") and item.get("column_names")
    )
    for columns in expected_unique_constraints:
        if columns in actual_unique_sets:
            continue
        non_null_columns = " AND ".join(f"{column} IS NOT NULL" for column in columns)
        duplicate = bind.execute(
            sa.text(
                f"SELECT 1 FROM {table_name} WHERE {non_null_columns} "
                f"GROUP BY {', '.join(columns)} "
                "HAVING COUNT(*) > 1 LIMIT 1"
            )
        ).first()
        if duplicate:
            raise RuntimeError(
                f"Cannot add unique constraint on {table_name}({', '.join(columns)}): "
                "duplicate rows already exist."
            )
        name = f"uq_{table_name}_{'_'.join(columns)}"
        if bind.dialect.name == "sqlite":
            op.create_index(name, table_name, list(columns), unique=True)
            _record_created_object("index", name, table_name)
        else:
            op.create_unique_constraint(name, table_name, list(columns))
            _record_created_object("constraint", name, table_name)


def _create_table_if_missing(table_name: str, *elements) -> None:
    _ensure_tracking_table()
    inspector = sa.inspect(_bind())
    if not inspector.has_table(table_name):
        op.create_table(table_name, *elements)
        _record_created_object("table", table_name)
        return

    columns = [element for element in elements if isinstance(element, sa.Column)]
    _ensure_columns(table_name, columns)
    _ensure_constraints(table_name, elements)


def _create_index_if_missing(name: str, table_name: str, columns: list[str]) -> None:
    inspector = sa.inspect(_bind())
    indexes = {index["name"]: index for index in inspector.get_indexes(table_name)}
    existing = indexes.get(name)
    if existing is not None:
        if existing["column_names"] != columns or existing["unique"]:
            raise RuntimeError(f"Existing index {name} has an incompatible definition.")
        return

    op.create_index(name, table_name, columns)
    _record_created_object("index", name, table_name)


def upgrade() -> None:
    _ensure_tracking_table()
    _create_table_if_missing(
        "company_entities",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("legal_name", sa.String(length=255), nullable=False),
        sa.Column("normalized_name", sa.String(length=255), nullable=False),
        sa.Column("trade_name", sa.String(length=255), nullable=True),
        sa.Column("former_names_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("country_code", sa.String(length=2), nullable=True),
        sa.Column("jurisdiction", sa.String(length=32), nullable=True),
        sa.Column("legal_form", sa.String(length=120), nullable=True),
        sa.Column("activity_status", sa.String(length=32), nullable=False, server_default="unknown"),
        sa.Column("creation_date", sa.String(length=32), nullable=True),
        sa.Column("closure_date", sa.String(length=32), nullable=True),
        sa.Column("address_street", sa.String(length=255), nullable=True),
        sa.Column("address_postal_code", sa.String(length=32), nullable=True),
        sa.Column("address_city", sa.String(length=120), nullable=True),
        sa.Column("address_formatted", sa.String(length=500), nullable=True),
        sa.Column("verification_status", sa.String(length=32), nullable=False, server_default="unverified"),
        sa.Column("merged_into_id", sa.Integer(), sa.ForeignKey("company_entities.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    _create_index_if_missing("idx_company_entities_country_name", "company_entities", ["country_code", "normalized_name"])
    _create_index_if_missing("ix_company_entities_normalized_name", "company_entities", ["normalized_name"])
    _create_index_if_missing("ix_company_entities_country_code", "company_entities", ["country_code"])

    _create_table_if_missing(
        "company_identifiers",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("company_id", sa.Integer(), sa.ForeignKey("company_entities.id", ondelete="CASCADE"), nullable=False),
        sa.Column("country_code", sa.String(length=2), nullable=False, server_default=""),
        sa.Column("jurisdiction", sa.String(length=32), nullable=True),
        sa.Column("id_type", sa.String(length=32), nullable=False),
        sa.Column("raw_value", sa.String(length=120), nullable=False),
        sa.Column("normalized_value", sa.String(length=120), nullable=False),
        sa.Column("authority_id", sa.String(length=80), nullable=True),
        sa.Column("source_provider", sa.String(length=64), nullable=True),
        sa.Column("verified_official", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("country_code", "id_type", "normalized_value", name="uq_company_identifier_norm"),
    )
    _create_index_if_missing("idx_company_identifier_company", "company_identifiers", ["company_id"])

    _create_table_if_missing(
        "company_source_records",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("company_id", sa.Integer(), sa.ForeignKey("company_entities.id", ondelete="CASCADE"), nullable=False),
        sa.Column("provider_id", sa.String(length=64), nullable=False),
        sa.Column("source_tier", sa.String(length=40), nullable=False),
        sa.Column("official_confirmation", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("source_url", sa.String(length=500), nullable=True),
        sa.Column("source_updated_at", sa.String(length=64), nullable=True),
        sa.Column("fetched_at", sa.DateTime(), nullable=False),
        sa.Column("freshness_status", sa.String(length=20), nullable=False, server_default="fresh"),
        sa.Column("conflicts_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("raw_payload_json", sa.Text(), nullable=True),
    )
    _create_index_if_missing("idx_company_source_company_provider", "company_source_records", ["company_id", "provider_id"])

    _create_table_if_missing(
        "company_merge_audits",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("source_company_id", sa.Integer(), sa.ForeignKey("company_entities.id", ondelete="SET NULL"), nullable=True),
        sa.Column("target_company_id", sa.Integer(), sa.ForeignKey("company_entities.id", ondelete="SET NULL"), nullable=True),
        sa.Column("actor_type", sa.String(length=32), nullable=False, server_default="admin"),
        sa.Column("actor_id", sa.String(length=120), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )

    _create_table_if_missing(
        "workspaces",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(length=160), nullable=False),
        sa.Column("workspace_type", sa.String(length=32), nullable=False, server_default="personal"),
        sa.Column("owner_artisan_id", sa.Integer(), sa.ForeignKey("artisans.id", ondelete="CASCADE"), nullable=False),
        sa.Column("company_id", sa.Integer(), sa.ForeignKey("company_entities.id", ondelete="SET NULL"), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    _create_index_if_missing("idx_workspaces_owner", "workspaces", ["owner_artisan_id"])

    _create_table_if_missing(
        "company_memberships",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("company_id", sa.Integer(), sa.ForeignKey("company_entities.id", ondelete="CASCADE"), nullable=False),
        sa.Column("artisan_id", sa.Integer(), sa.ForeignKey("artisans.id", ondelete="CASCADE"), nullable=False),
        sa.Column("authority_role", sa.String(length=40), nullable=False, server_default="applicant"),
        sa.Column("verification_status", sa.String(length=32), nullable=False, server_default="pending_review"),
        sa.Column("verification_notes", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("company_id", "artisan_id", name="uq_company_membership_artisan"),
    )

    _create_table_if_missing(
        "subscription_teams",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(length=160), nullable=False),
        sa.Column("owner_artisan_id", sa.Integer(), sa.ForeignKey("artisans.id", ondelete="CASCADE"), nullable=False),
        sa.Column("workspace_id", sa.Integer(), sa.ForeignKey("workspaces.id", ondelete="SET NULL"), nullable=True),
        sa.Column("plan_code", sa.String(length=50), nullable=False),
        sa.Column("status", sa.String(length=30), nullable=False, server_default="inactive"),
        sa.Column("seat_limit", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("stripe_subscription_id", sa.String(length=255), nullable=True),
        sa.Column("current_period_end", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "stripe_subscription_id",
            name="uq_subscription_teams_stripe_subscription",
        ),
    )
    _create_index_if_missing("idx_subscription_teams_owner", "subscription_teams", ["owner_artisan_id"])

    _create_table_if_missing(
        "team_memberships",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("team_id", sa.Integer(), sa.ForeignKey("subscription_teams.id", ondelete="CASCADE"), nullable=False),
        sa.Column("artisan_id", sa.Integer(), sa.ForeignKey("artisans.id", ondelete="CASCADE"), nullable=False),
        sa.Column("role", sa.String(length=32), nullable=False, server_default="member"),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="active"),
        sa.Column("joined_at", sa.DateTime(), nullable=False),
        sa.Column("ended_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("team_id", "artisan_id", name="uq_team_membership_artisan"),
    )
    _create_index_if_missing("idx_team_memberships_artisan", "team_memberships", ["artisan_id", "status"])

    _create_table_if_missing(
        "team_invitations",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("team_id", sa.Integer(), sa.ForeignKey("subscription_teams.id", ondelete="CASCADE"), nullable=False),
        sa.Column("email", sa.String(length=255), nullable=False),
        sa.Column("role", sa.String(length=32), nullable=False, server_default="member"),
        sa.Column("token_hash", sa.String(length=128), nullable=False, unique=True),
        sa.Column("status", sa.String(length=24), nullable=False, server_default="pending"),
        sa.Column("invited_by_artisan_id", sa.Integer(), sa.ForeignKey("artisans.id", ondelete="SET NULL"), nullable=True),
        sa.Column("accepted_by_artisan_id", sa.Integer(), sa.ForeignKey("artisans.id", ondelete="SET NULL"), nullable=True),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    _create_index_if_missing("idx_team_invitations_team_status", "team_invitations", ["team_id", "status"])
    _create_index_if_missing("idx_team_invitations_email", "team_invitations", ["email"])

    _create_table_if_missing(
        "ecosystem_audit_events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("actor_artisan_id", sa.Integer(), nullable=True),
        sa.Column("actor_type", sa.String(length=32), nullable=False, server_default="user"),
        sa.Column("action", sa.String(length=80), nullable=False),
        sa.Column("target_type", sa.String(length=64), nullable=True),
        sa.Column("target_id", sa.String(length=120), nullable=True),
        sa.Column("context_workspace_id", sa.Integer(), nullable=True),
        sa.Column("details_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    _create_index_if_missing("idx_eco_audit_action_created", "ecosystem_audit_events", ["action", "created_at"])
    _create_index_if_missing("idx_eco_audit_actor", "ecosystem_audit_events", ["actor_artisan_id"])


def downgrade() -> None:
    bind = _bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table(_TRACKING_TABLE):
        return
    created = bind.execute(
        sa.text(f"SELECT object_type, name, table_name FROM {_TRACKING_TABLE}")
    ).mappings()
    objects = list(created)
    for item in reversed(objects):
        if item["object_type"] in {"foreign_key", "constraint"} and sa.inspect(
            bind
        ).has_table(item["table_name"]):
            op.drop_constraint(
                item["name"],
                item["table_name"],
                type_="foreignkey"
                if item["object_type"] == "foreign_key"
                else "unique",
            )
    for item in reversed(objects):
        if item["object_type"] == "index" and sa.inspect(bind).has_table(item["table_name"]):
            existing_indexes = {
                index["name"] for index in sa.inspect(bind).get_indexes(item["table_name"])
            }
            if item["name"] in existing_indexes:
                op.drop_index(item["name"], table_name=item["table_name"])
    for item in reversed(objects):
        if item["object_type"] == "table" and sa.inspect(bind).has_table(item["name"]):
            op.drop_table(item["name"])
    op.drop_table(_TRACKING_TABLE)
