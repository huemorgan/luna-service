"""Local agents: gateway_tenant_tokens gains label, last_used_at, expires_at, link_jti.

A local agent is a Luna running on a user's own Mac. Its gateway token is
per-device, expiring and revocable. All four columns are nullable with no
backfill: every existing (hosted) token keeps NULL, which means "no label,
never expires", so hosted behaviour does not change.

Revision ID: 0023
Revises: 0022
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0023"
down_revision = "0022"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("gateway_tenant_tokens", sa.Column("label", sa.Text(), nullable=True))
    op.add_column(
        "gateway_tenant_tokens",
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "gateway_tenant_tokens",
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column("gateway_tenant_tokens", sa.Column("link_jti", sa.Text(), nullable=True))
    # Unique on non-NULL only (Postgres semantics): one token per sign-in
    # hand-off code; hosted and rotated tokens keep NULL and are unaffected.
    op.create_index(
        "uq_gateway_tenant_tokens_link_jti",
        "gateway_tenant_tokens",
        ["link_jti"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("uq_gateway_tenant_tokens_link_jti", table_name="gateway_tenant_tokens")
    op.drop_column("gateway_tenant_tokens", "link_jti")
    op.drop_column("gateway_tenant_tokens", "expires_at")
    op.drop_column("gateway_tenant_tokens", "last_used_at")
    op.drop_column("gateway_tenant_tokens", "label")
