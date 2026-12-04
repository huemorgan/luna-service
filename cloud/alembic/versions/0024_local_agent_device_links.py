"""Local agents: links by one-time code (luna-mac plan 028).

A Luna for Mac that is not linked asks for a link, shows a short code and
opens the approval page; a signed-in person approves it and the app's poll
gets the device token. One row per link, short-lived; the code is stored as
a sha256 only.

Revision ID: 0024
Revises: 0023
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0024"
down_revision = "0023"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "local_agent_device_links",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("user_code_hash", sa.Text(), nullable=False),
        sa.Column("challenge", sa.Text(), nullable=False),
        sa.Column("device", postgresql.JSONB(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False, server_default="pending"),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=True),
        sa.Column("account_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("accounts.id", ondelete="CASCADE"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_poll_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "uq_local_agent_device_links_code", "local_agent_device_links", ["user_code_hash"], unique=True,
    )


def downgrade() -> None:
    op.drop_index("uq_local_agent_device_links_code", table_name="local_agent_device_links")
    op.drop_table("local_agent_device_links")
