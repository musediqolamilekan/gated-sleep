"""Initial Gated Sleep PostgreSQL schema.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-26
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0001_initial_schema"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_RLS_TABLES = (
    "agents",
    "memory_snapshots",
    "memory_revisions",
    "snapshot_memories",
    "evidence",
    "update_requests",
    "update_operations",
    "audit_events",
)


def upgrade() -> None:
    op.create_table(
        "agents",
        sa.Column("agent_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("current_memory_version", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "btrim(current_memory_version) <> ''",
            name=op.f("ck_agents_current_memory_version_not_blank"),
        ),
        sa.PrimaryKeyConstraint("agent_id", name=op.f("pk_agents")),
    )

    op.create_table(
        "memory_snapshots",
        sa.Column("snapshot_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("agent_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("version", sa.Text(), nullable=False),
        sa.Column("parent_version", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "btrim(version) <> ''",
            name=op.f("ck_memory_snapshots_version_not_blank"),
        ),
        sa.CheckConstraint(
            "parent_version IS NULL OR btrim(parent_version) <> ''",
            name=op.f("ck_memory_snapshots_parent_version_not_blank"),
        ),
        sa.CheckConstraint(
            "parent_version IS NULL OR parent_version <> version",
            name=op.f("ck_memory_snapshots_parent_version_differs"),
        ),
        sa.ForeignKeyConstraint(
            ["agent_id"],
            ["agents.agent_id"],
            name=op.f("fk_memory_snapshots_agent_id_agents"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("snapshot_id", name=op.f("pk_memory_snapshots")),
        sa.UniqueConstraint(
            "agent_id",
            "version",
            name="uq_memory_snapshots_agent_id_version",
        ),
        sa.UniqueConstraint(
            "agent_id",
            "snapshot_id",
            name="uq_memory_snapshots_agent_id_snapshot_id",
        ),
    )
    op.create_index(
        "ix_memory_snapshots_agent_id_created_at",
        "memory_snapshots",
        ["agent_id", "created_at"],
    )

    op.create_table(
        "memory_revisions",
        sa.Column("revision_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("agent_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("memory_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("subject", sa.Text(), nullable=False),
        sa.Column("predicate", sa.Text(), nullable=False),
        sa.Column("value", sa.Text(), nullable=False),
        sa.Column("scope", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("valid_from", sa.DateTime(timezone=True), nullable=True),
        sa.Column("valid_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("supersedes_memory_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "btrim(subject) <> ''",
            name=op.f("ck_memory_revisions_subject_not_blank"),
        ),
        sa.CheckConstraint(
            "btrim(predicate) <> ''",
            name=op.f("ck_memory_revisions_predicate_not_blank"),
        ),
        sa.CheckConstraint(
            "btrim(value) <> ''",
            name=op.f("ck_memory_revisions_value_not_blank"),
        ),
        sa.CheckConstraint(
            "btrim(scope) <> ''",
            name=op.f("ck_memory_revisions_scope_not_blank"),
        ),
        sa.CheckConstraint(
            "status IN ('active', 'superseded', 'archived')",
            name=op.f("ck_memory_revisions_status_valid"),
        ),
        sa.CheckConstraint(
            "valid_until IS NULL OR valid_from IS NULL OR valid_until > valid_from",
            name=op.f("ck_memory_revisions_validity_period_valid"),
        ),
        sa.CheckConstraint(
            "supersedes_memory_id IS NULL OR supersedes_memory_id <> memory_id",
            name=op.f("ck_memory_revisions_supersedes_differs"),
        ),
        sa.ForeignKeyConstraint(
            ["agent_id"],
            ["agents.agent_id"],
            name=op.f("fk_memory_revisions_agent_id_agents"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("revision_id", name=op.f("pk_memory_revisions")),
        sa.UniqueConstraint(
            "revision_id",
            "memory_id",
            name="uq_memory_revisions_revision_id_memory_id",
        ),
        sa.UniqueConstraint(
            "agent_id",
            "revision_id",
            name="uq_memory_revisions_agent_id_revision_id",
        ),
    )
    op.create_index(
        "ix_memory_revisions_agent_id_memory_id_created_at",
        "memory_revisions",
        ["agent_id", "memory_id", "created_at"],
    )
    op.create_index(
        "ix_memory_revisions_agent_id_status",
        "memory_revisions",
        ["agent_id", "status"],
    )

    op.create_table(
        "snapshot_memories",
        sa.Column("snapshot_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("revision_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("memory_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["snapshot_id"],
            ["memory_snapshots.snapshot_id"],
            name=op.f("fk_snapshot_memories_snapshot_id_memory_snapshots"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["revision_id", "memory_id"],
            ["memory_revisions.revision_id", "memory_revisions.memory_id"],
            name="fk_snapshot_memories_revision_id_memory_id_memory_revisions",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint(
            "snapshot_id",
            "memory_id",
            name=op.f("pk_snapshot_memories"),
        ),
    )
    op.create_index(
        "ix_snapshot_memories_revision_id_memory_id",
        "snapshot_memories",
        ["revision_id", "memory_id"],
    )

    op.create_table(
        "evidence",
        sa.Column("evidence_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("agent_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("evidence_type", sa.Text(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("source_reference", sa.Text(), nullable=True),
        sa.Column(
            "observed_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "evidence_type IN ('conversation', 'document', 'tool_output', 'external_source')",
            name=op.f("ck_evidence_evidence_type_valid"),
        ),
        sa.CheckConstraint(
            "btrim(content) <> ''",
            name=op.f("ck_evidence_content_not_blank"),
        ),
        sa.ForeignKeyConstraint(
            ["agent_id"],
            ["agents.agent_id"],
            name=op.f("fk_evidence_agent_id_agents"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("evidence_id", name=op.f("pk_evidence")),
    )
    op.create_index(
        "ix_evidence_agent_id_observed_at",
        "evidence",
        ["agent_id", "observed_at"],
    )

    op.create_table(
        "update_requests",
        sa.Column("request_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("agent_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("idempotency_key", sa.Text(), nullable=False),
        sa.Column("expected_memory_version", sa.Text(), nullable=False),
        sa.Column("resulting_memory_version", sa.Text(), nullable=True),
        sa.Column("decision", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "btrim(idempotency_key) <> ''",
            name=op.f("ck_update_requests_idempotency_key_not_blank"),
        ),
        sa.CheckConstraint(
            "btrim(expected_memory_version) <> ''",
            name=op.f("ck_update_requests_expected_memory_version_not_blank"),
        ),
        sa.CheckConstraint(
            "resulting_memory_version IS NULL OR btrim(resulting_memory_version) <> ''",
            name=op.f("ck_update_requests_resulting_memory_version_not_blank"),
        ),
        sa.CheckConstraint(
            "decision IS NULL OR decision IN ('commit', 'reject', 'quarantine')",
            name=op.f("ck_update_requests_decision_valid"),
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'processing', 'completed', 'failed')",
            name=op.f("ck_update_requests_status_valid"),
        ),
        sa.CheckConstraint(
            "completed_at IS NULL OR completed_at >= created_at",
            name=op.f("ck_update_requests_completed_at_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["agent_id"],
            ["agents.agent_id"],
            name=op.f("fk_update_requests_agent_id_agents"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("request_id", name=op.f("pk_update_requests")),
        sa.UniqueConstraint(
            "agent_id",
            "idempotency_key",
            name="uq_update_requests_agent_id_idempotency_key",
        ),
        sa.UniqueConstraint(
            "agent_id",
            "request_id",
            name="uq_update_requests_agent_id_request_id",
        ),
    )
    op.create_index(
        "ix_update_requests_agent_id_status_created_at",
        "update_requests",
        ["agent_id", "status", "created_at"],
    )

    op.create_table(
        "update_operations",
        sa.Column("update_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("request_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("operation", sa.Text(), nullable=False),
        sa.Column("target_memory_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("new_memory_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("rationale", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "operation IN ('create', 'replace', 'supersede', 'archive')",
            name=op.f("ck_update_operations_operation_valid"),
        ),
        sa.CheckConstraint(
            "("
            "  (operation = 'create' AND target_memory_id IS NULL AND new_memory_id IS NOT NULL) OR "
            "  (operation = 'replace' AND target_memory_id IS NOT NULL AND new_memory_id IS NULL) OR "
            "  (operation = 'supersede' AND target_memory_id IS NOT NULL AND new_memory_id IS NOT NULL) OR "
            "  (operation = 'archive' AND target_memory_id IS NOT NULL AND new_memory_id IS NULL)"
            ")",
            name=op.f("ck_update_operations_operation_memory_ids_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["request_id"],
            ["update_requests.request_id"],
            name=op.f("fk_update_operations_request_id_update_requests"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("update_id", name=op.f("pk_update_operations")),
    )
    op.create_index(
        "ix_update_operations_request_id",
        "update_operations",
        ["request_id"],
    )
    op.create_index(
        "ix_update_operations_target_memory_id",
        "update_operations",
        ["target_memory_id"],
        postgresql_where=sa.text("target_memory_id IS NOT NULL"),
    )
    op.create_index(
        "ix_update_operations_new_memory_id",
        "update_operations",
        ["new_memory_id"],
        postgresql_where=sa.text("new_memory_id IS NOT NULL"),
    )

    op.create_table(
        "audit_events",
        sa.Column("event_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("agent_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("request_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("event_type", sa.Text(), nullable=False),
        sa.Column(
            "details",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["agent_id"],
            ["agents.agent_id"],
            name=op.f("fk_audit_events_agent_id_agents"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["agent_id", "request_id"],
            ["update_requests.agent_id", "update_requests.request_id"],
            name="fk_audit_events_agent_id_request_id_update_requests",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "btrim(event_type) <> ''",
            name=op.f("ck_audit_events_event_type_not_blank"),
        ),
        sa.PrimaryKeyConstraint("event_id", name=op.f("pk_audit_events")),
    )
    op.create_index(
        "ix_audit_events_agent_id_created_at",
        "audit_events",
        ["agent_id", "created_at"],
    )
    op.create_index(
        "ix_audit_events_request_id",
        "audit_events",
        ["request_id"],
        postgresql_where=sa.text("request_id IS NOT NULL"),
    )
    op.create_index(
        "ix_audit_events_event_type",
        "audit_events",
        ["event_type"],
    )

    # Deny-by-default RLS: no permissive policies are created here.
    # Direct PostgreSQL table-owner connections continue to work normally;
    # Supabase Data API roles (anon/authenticated) are denied until explicit
    # ownership policies and grants are intentionally added.
    for table_name in _RLS_TABLES:
        op.execute(sa.text(f"ALTER TABLE {table_name} ENABLE ROW LEVEL SECURITY"))


def downgrade() -> None:
    op.drop_index("ix_audit_events_event_type", table_name="audit_events")
    op.drop_index("ix_audit_events_request_id", table_name="audit_events")
    op.drop_index("ix_audit_events_agent_id_created_at", table_name="audit_events")
    op.drop_table("audit_events")

    op.drop_index("ix_update_operations_new_memory_id", table_name="update_operations")
    op.drop_index("ix_update_operations_target_memory_id", table_name="update_operations")
    op.drop_index("ix_update_operations_request_id", table_name="update_operations")
    op.drop_table("update_operations")

    op.drop_index("ix_update_requests_agent_id_status_created_at", table_name="update_requests")
    op.drop_table("update_requests")

    op.drop_index("ix_evidence_agent_id_observed_at", table_name="evidence")
    op.drop_table("evidence")

    op.drop_index("ix_snapshot_memories_revision_id_memory_id", table_name="snapshot_memories")
    op.drop_table("snapshot_memories")

    op.drop_index("ix_memory_revisions_agent_id_status", table_name="memory_revisions")
    op.drop_index(
        "ix_memory_revisions_agent_id_memory_id_created_at",
        table_name="memory_revisions",
    )
    op.drop_table("memory_revisions")

    op.drop_index("ix_memory_snapshots_agent_id_created_at", table_name="memory_snapshots")
    op.drop_table("memory_snapshots")

    op.drop_table("agents")
