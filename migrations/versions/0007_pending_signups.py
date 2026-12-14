"""Pending sign-ups: self sign-ups waiting for their email to be confirmed.

The email address, the organization name typed on the form, the SHA-256 of the random
link token, its expiry and when it was used. No password, no account: those are made
when the link is used.

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-14
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "pending_signups",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("token_hash", sa.LargeBinary(), nullable=False),
        sa.Column("email", sa.String(length=254), nullable=False),
        sa.Column("organization_name", sa.String(length=200), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "octet_length(token_hash) = 32", name=op.f("ck_pending_signups_token_hash_length")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_pending_signups")),
        sa.UniqueConstraint("token_hash", name=op.f("uq_pending_signups_token_hash")),
    )
    op.create_index(
        op.f("ix_pending_signups_created_at"), "pending_signups", ["created_at"], unique=False
    )
    op.create_index(
        "ix_pending_signups_email_lower",
        "pending_signups",
        [sa.literal_column("lower(email)")],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_pending_signups_email_lower", table_name="pending_signups")
    op.drop_index(op.f("ix_pending_signups_created_at"), table_name="pending_signups")
    op.drop_table("pending_signups")
