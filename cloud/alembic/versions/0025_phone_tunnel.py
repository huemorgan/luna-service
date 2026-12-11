"""Phone tunnel (plan 085): the Lunas a Mac reports, the phones and browsers
that asked to open one, and a log of who was given or lost access.

Additive: three new tables, nothing existing changes.

Revision ID: 0025
Revises: 0024
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0025"
down_revision = "0024"
branch_labels = None
depends_on = None

_UUID = postgresql.UUID(as_uuid=True)
_TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "local_lunas",
        sa.Column("id", _UUID, primary_key=True),
        sa.Column("agent_id", _UUID, sa.ForeignKey("agents.id", ondelete="CASCADE"), nullable=False),
        sa.Column("luna_key", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("slug", sa.Text(), nullable=False),
        sa.Column("remote_enabled", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("last_seen_at", _TS, nullable=True),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.func.now()),
        sa.Column("deleted_at", _TS, nullable=True),
    )
    op.create_index("uq_local_lunas_agent_key", "local_lunas", ["agent_id", "luna_key"], unique=True)
    op.create_index("uq_local_lunas_slug", "local_lunas", ["slug"], unique=True)

    op.create_table(
        "remote_clients",
        sa.Column("id", _UUID, primary_key=True),
        sa.Column("account_id", _UUID, sa.ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", _UUID, sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("label", sa.Text(), nullable=False),
        sa.Column("secret_hash", sa.Text(), nullable=False),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.func.now()),
        sa.Column("last_used_at", _TS, nullable=True),
        sa.Column("revoked_at", _TS, nullable=True),
    )
    op.create_index("ix_remote_clients_account", "remote_clients", ["account_id"])

    op.create_table(
        "remote_access_log",
        sa.Column("id", _UUID, primary_key=True),
        sa.Column("account_id", _UUID, sa.ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("agent_id", _UUID, nullable=True),
        sa.Column("local_luna_id", _UUID, nullable=True),
        sa.Column("client_id", _UUID, nullable=True),
        sa.Column("user_id", _UUID, nullable=True),
        sa.Column("event", sa.Text(), nullable=False),
        sa.Column("at", _TS, nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_remote_access_log_account_at", "remote_access_log", ["account_id", "at"])


def downgrade() -> None:
    op.drop_index("ix_remote_access_log_account_at", table_name="remote_access_log")
    op.drop_table("remote_access_log")
    op.drop_index("ix_remote_clients_account", table_name="remote_clients")
    op.drop_table("remote_clients")
    op.drop_index("uq_local_lunas_slug", table_name="local_lunas")
    op.drop_index("uq_local_lunas_agent_key", table_name="local_lunas")
    op.drop_table("local_lunas")
