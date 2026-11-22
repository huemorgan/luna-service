"""Local agents (a Luna running on a user's own Mac): HTTP API.

Admin side: read and change the policy that governs local agents. The policy
is one ``app_settings`` row; see ``cloud/gateway/local_agents.py`` for the keys,
their defaults and their bounds. The feature is off until an admin sets
``enabled`` to true here.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Request

from cloud.api.admin_routes import _audit, _client_ip
from cloud.auth.deps import enforce_same_origin, require_admin
from cloud.db import session as db_session
from cloud.db.models import User
from cloud.gateway import local_agents

log = logging.getLogger(__name__)

# CSRF: mutations on cookie-authenticated admin routes verify Origin/Referer.
admin_router = APIRouter(
    prefix="/api/admin/local-agents",
    tags=["local-agents-admin"],
    dependencies=[Depends(enforce_same_origin)],
)


def _settings_response(stored: Any, updated_at) -> dict:
    """``settings`` is what the service acts on (defaults overlaid by the
    stored object, or the switched-off defaults when the stored object is
    invalid); ``stored`` is the row as it is."""
    return {
        "settings": local_agents.effective_policy(stored).public_dict(),
        "stored": stored if isinstance(stored, dict) else {},
        "updated_at": local_agents.iso_utc(updated_at),
    }


@admin_router.get("/settings")
async def get_local_agent_settings(admin: User = Depends(require_admin)):
    """The policy as stored now (read from the database, not from the cache)."""
    async with db_session.get_session() as db:
        stored, updated_at = await local_agents.read_stored_policy(db)
    return _settings_response(stored, updated_at)


@admin_router.put("/settings")
async def update_local_agent_settings(
    request: Request,
    patch: dict[str, Any] = Body(...),
    admin: User = Depends(require_admin),
):
    """Partial update: only the keys in the body change. An unknown key or a
    value out of bounds is refused with 422 and nothing is stored."""
    ip = _client_ip(request)
    async with db_session.get_session() as db:
        try:
            before, after, _policy = await local_agents.update_stored_policy(db, patch)
        except local_agents.PolicyError as exc:
            # Same shape as FastAPI's own validation errors, without the input.
            raise HTTPException(
                422, detail=[{**e, "loc": ["body", *e["loc"]]} for e in exc.errors],
            ) from None
        await _audit(
            db, action="local_agents.settings_updated", actor=admin, actor_ip=ip,
            target=local_agents.SETTINGS_KEY, metadata={"keys": sorted(patch)},
            before_state=before, after_state=after,
        )
        await db.commit()
        stored, updated_at = await local_agents.read_stored_policy(db)
    local_agents.invalidate_policy_cache()
    # Key names only: the allow list holds email addresses.
    log.info("local agents settings updated by admin %s: %s", admin.id, sorted(patch))
    return _settings_response(stored, updated_at)
