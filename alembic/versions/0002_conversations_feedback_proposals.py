"""Milestone 5: conversations, chat messages, workout feedback and plan-change proposals.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-10
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "conversations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_key", sa.String(length=160), nullable=False),
        sa.Column("title", sa.String(length=120), nullable=False),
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
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_conversations")),
    )
    op.create_index(
        "ix_conversations_user_updated", "conversations", ["user_key", "updated_at"], unique=False
    )
    op.create_table(
        "workout_feedback",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_key", sa.String(length=160), nullable=False),
        sa.Column("activity_id", sa.Uuid(), nullable=False),
        sa.Column("workout_id", sa.Uuid(), nullable=True),
        sa.Column("activity_date", sa.Date(), nullable=True),
        sa.Column("perceived_exertion", sa.SmallInteger(), nullable=False),
        sa.Column("felt", sa.String(length=16), nullable=False),
        sa.Column("difficulty", sa.SmallInteger(), nullable=True),
        sa.Column("comment", sa.Text(), nullable=True),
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
            "felt IN ('easier', 'as_expected', 'harder')", name=op.f("ck_workout_feedback_felt")
        ),
        sa.CheckConstraint(
            "comment IS NULL OR char_length(comment) <= 1000",
            name=op.f("ck_workout_feedback_comment_length"),
        ),
        sa.CheckConstraint(
            "difficulty IS NULL OR difficulty BETWEEN 1 AND 5",
            name=op.f("ck_workout_feedback_difficulty"),
        ),
        sa.CheckConstraint(
            "perceived_exertion BETWEEN 1 AND 10", name=op.f("ck_workout_feedback_rpe_range")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_workout_feedback")),
        sa.UniqueConstraint("user_key", "activity_id", name="uq_workout_feedback_user_activity"),
    )
    op.create_index(
        "ix_workout_feedback_user_date",
        "workout_feedback",
        ["user_key", "activity_date"],
        unique=False,
    )
    op.create_table(
        "chat_messages",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("seq", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("conversation_id", sa.Uuid(), nullable=False),
        sa.Column("user_key", sa.String(length=160), nullable=False),
        sa.Column("role", sa.String(length=16), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("client_message_id", sa.Uuid(), nullable=True),
        sa.Column("reply_to_id", sa.Uuid(), nullable=True),
        sa.Column("intent", sa.String(length=40), nullable=True),
        sa.Column("proposal_id", sa.Uuid(), nullable=True),
        sa.Column("provider", sa.String(length=40), nullable=True),
        sa.Column("model", sa.String(length=120), nullable=True),
        sa.Column("usage", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("total_tokens", sa.Integer(), nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("error_code", sa.String(length=60), nullable=True),
        sa.Column("context", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "role IN ('user', 'assistant', 'status')", name=op.f("ck_chat_messages_role")
        ),
        sa.CheckConstraint("status IN ('complete', 'error')", name=op.f("ck_chat_messages_status")),
        sa.CheckConstraint(
            "char_length(content) <= 20000", name=op.f("ck_chat_messages_content_length")
        ),
        sa.ForeignKeyConstraint(
            ["conversation_id"],
            ["conversations.id"],
            name=op.f("fk_chat_messages_conversation_id_conversations"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["reply_to_id"],
            ["chat_messages.id"],
            name=op.f("fk_chat_messages_reply_to_id_chat_messages"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_chat_messages")),
        sa.UniqueConstraint(
            "conversation_id", "client_message_id", name="uq_chat_messages_client_id"
        ),
        sa.UniqueConstraint("seq", name=op.f("uq_chat_messages_seq")),
    )
    op.create_index(
        "ix_chat_messages_conversation_seq",
        "chat_messages",
        ["conversation_id", "seq"],
        unique=False,
    )
    op.create_index(
        op.f("ix_chat_messages_proposal_id"), "chat_messages", ["proposal_id"], unique=False
    )
    op.create_index(
        "ix_chat_messages_user_created", "chat_messages", ["user_key", "created_at"], unique=False
    )
    op.create_table(
        "plan_change_proposals",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_key", sa.String(length=160), nullable=False),
        sa.Column("conversation_id", sa.Uuid(), nullable=True),
        sa.Column("source_message_id", sa.Uuid(), nullable=True),
        sa.Column("plan_id", sa.Uuid(), nullable=False),
        sa.Column("base_version", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("schema_version", sa.SmallInteger(), nullable=False),
        sa.Column("operations", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("assumptions", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("conflicts", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("validation", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("last_error", sa.String(length=300), nullable=True),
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
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("applied_version", sa.Integer(), nullable=True),
        sa.CheckConstraint(
            "status <> 'accepted' OR (applied_version IS NOT NULL AND approved_at IS NOT NULL)",
            name=op.f("ck_plan_change_proposals_accepted_has_version"),
        ),
        sa.CheckConstraint(
            "status IN ('draft', 'validating', 'ready_for_review', 'invalid', 'applying', 'accepted', 'rejected', 'expired', 'stale')",  # noqa: E501
            name=op.f("ck_plan_change_proposals_status"),
        ),
        sa.CheckConstraint(
            "status NOT IN ('applying', 'accepted') OR approved_at IS NOT NULL",
            name=op.f("ck_plan_change_proposals_approval_recorded"),
        ),
        sa.CheckConstraint("base_version >= 1", name=op.f("ck_plan_change_proposals_base_version")),
        sa.ForeignKeyConstraint(
            ["conversation_id"],
            ["conversations.id"],
            name=op.f("fk_plan_change_proposals_conversation_id_conversations"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["source_message_id"],
            ["chat_messages.id"],
            name=op.f("fk_plan_change_proposals_source_message_id_chat_messages"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_plan_change_proposals")),
    )
    op.create_index(
        "ix_plan_change_proposals_user_created",
        "plan_change_proposals",
        ["user_key", "created_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_plan_change_proposals_user_created", table_name="plan_change_proposals")
    op.drop_table("plan_change_proposals")
    op.drop_index("ix_chat_messages_user_created", table_name="chat_messages")
    op.drop_index(op.f("ix_chat_messages_proposal_id"), table_name="chat_messages")
    op.drop_index("ix_chat_messages_conversation_seq", table_name="chat_messages")
    op.drop_table("chat_messages")
    op.drop_index("ix_workout_feedback_user_date", table_name="workout_feedback")
    op.drop_table("workout_feedback")
    op.drop_index("ix_conversations_user_updated", table_name="conversations")
    op.drop_table("conversations")
