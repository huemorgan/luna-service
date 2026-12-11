"""Universal credential-gateway proxy: /proxy/{service_slug}/{path}.

Tenant Luna machines call this thinking it's the real provider. Requests
carrying an lsv1- tenant token get the real pool key injected (managed,
billable). Anything else is BYOK passthrough: forwarded unchanged, never
billed, never logged.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from typing import Callable

import httpx
from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import JSONResponse, Response, StreamingResponse
from sqlalchemy import select

from cloud.billing.rating import AttemptFacts
from cloud.db import session as db_session
from cloud.db.models import Account, Agent, GatewayKey, GatewayService
from cloud.gateway import adapters as usage_adapters
from cloud.gateway import enforcement
from cloud.gateway import keys as key_pool
from cloud.gateway import local_agents, local_limits
from cloud.gateway import policy
from cloud.gateway import tokens as token_svc
from cloud.gateway.crypto import decrypt_key
from cloud.gateway.metering import UsageScanner, record_usage
from cloud.observability.error_sink import record_error_event
from cloud.gateway.registry import AuthStyle, get_service_cached, parse_auth_style
from cloud.provisioning.model_catalog import cached_system_catalog, catalog_has
from cloud.relay import capture as composio_capture

log = logging.getLogger(__name__)

router = APIRouter(tags=["gateway"])

_client: httpx.AsyncClient | None = None

# Plan 018: managed requests to these services are gated on the model catalog.
# service_slug == provider for both. Other services (e.g. composio) are not gated.
_MODEL_GATED_PROVIDERS = {"anthropic", "openai", "xai", "moonshot", "gemini", "openrouter"}

# Plan 086: OpenRouter fronts hundreds of models (Claude included) and picks
# one itself when a request names none, or names a fallback list in `models`.
# A managed OpenRouter call must name exactly one model, which the catalog
# gate then checks.
_SINGLE_MODEL_PROVIDERS = {"openrouter"}


def _unpinned_model_reason(body: bytes) -> str | None:
    """Why a managed request to a single-model provider is refused, or None."""
    if not body:
        return None
    try:
        data = json.loads(body)
    except (ValueError, TypeError):
        return "Request body must be JSON"
    if not isinstance(data, dict):
        return "Request body must be a JSON object"
    if "models" in data:
        return "Model fallback lists ('models') are not supported; name one model"
    model = data.get("model")
    if not isinstance(model, str) or not model:
        return "Name a model ('model') from this workspace's catalog"
    return None

# Status codes that trigger a fallback to the next pool key (managed flow only).
_FALLBACK_STATUSES = (401, 403, 429)
# Hop-by-hop / proxy-internal headers never forwarded upstream.
_DROP_REQUEST_HEADERS = ("host", "cookie", "content-length", "accept-encoding", "connection")
_DROP_RESPONSE_HEADERS = ("transfer-encoding", "content-length", "content-encoding", "connection")


def _get_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        from cloud.observability import httpx_timing_hooks
        _client = httpx.AsyncClient(
            timeout=httpx.Timeout(300, connect=15),
            event_hooks=httpx_timing_hooks("gateway"),
        )
    return _client


async def _mark_key_used_bg(key_id: uuid.UUID) -> None:
    """Post-response bookkeeping — runs as a task so streaming starts immediately."""
    try:
        async with db_session.get_session() as db:
            await key_pool.mark_key_used(db, key_id)
            await db.commit()
    except Exception:  # noqa: BLE001 — bookkeeping must never break the response
        log.exception("mark_key_used failed for key %s", key_id)


# ── Local agents (a Luna on a user's Mac) ─────────────────────────────────────
# A local agent's token is checked further than a hosted one's and its
# requests are limited per device. Nothing below runs for a hosted agent.

_LOCAL_401 = {
    "token_revoked": "This Mac was disconnected. Sign in again.",
    "token_expired": "This credential has expired. Sign in again.",
    "local_agents_disabled": "Luna on a Mac is not available right now.",
    "agent_unlinked": "This Mac is no longer linked. Sign in again.",
}
_LOCAL_429 = {
    local_limits.RATE_LIMIT: "This Mac is sending requests too fast. Try again shortly.",
    local_limits.CONCURRENCY_LIMIT:
        "This Mac has too many requests in progress. Try again when one has finished.",
}


def _local_unauthorized(code: str) -> JSONResponse:
    """401 for a local agent's token. ``detail`` is the text every dead tenant
    token gets; ``error.code`` tells the Mac app which of the device routes'
    reasons it is (same names as /api/agent/local/*)."""
    return JSONResponse(
        status_code=status.HTTP_401_UNAUTHORIZED,
        content={
            "detail": "Invalid tenant token",
            "error": {"type": "authentication", "code": code, "message": _LOCAL_401[code]},
        },
    )


def _local_forbidden(code: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status.HTTP_403_FORBIDDEN,
        content={"error": {"type": "forbidden", "code": code, "message": message}},
    )


def _local_limited(refused: local_limits.Refused) -> JSONResponse:
    return JSONResponse(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        content={"error": {
            "type": "rate_limited",
            "code": refused.code,
            "message": _LOCAL_429[refused.code],
        }},
        headers={"Retry-After": str(refused.retry_after)},
    )


class _LocalLease:
    """The limiter slot of one proxied request of a local agent, from the
    moment it is admitted until its response is over. Empty for every other
    request. The handler releases it on each path that ends before a response
    is streamed; a streamed response takes it over (``hand_over``) and
    releases it itself."""

    __slots__ = ("slot", "streaming")

    def __init__(self) -> None:
        self.slot: local_limits.Slot | None = None
        self.streaming = False

    def release(self) -> None:
        if self.slot is not None:
            self.slot.release()

    def hand_over(self) -> Callable[[], None] | None:
        """What the streamed response must call when it is over; None when
        there is no slot, which leaves the response exactly as it was."""
        if self.slot is None:
            return None
        self.streaming = True
        return self.slot.release


class _ReleasingStreamingResponse(StreamingResponse):
    """A streamed response that calls ``on_close`` when it is over, however
    it ends: sent in full, the client gone, the task cancelled, or the body
    never started (in which case the generator's own ``finally`` never runs).
    Used only for a request that holds a limiter slot."""

    def __init__(self, *args, on_close: Callable[[], None], **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._on_close = on_close

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._on_close()


_background: set[asyncio.Task] = set()


async def _touch_token_now(token_hash: str) -> None:
    """Write the token's last_used_at in a session of its own. Never raises."""
    try:
        async with db_session.get_session() as db:
            await token_svc.touch_token(db, token_hash)
            await db.commit()
    except Exception:  # noqa: BLE001 — bookkeeping must never break the response
        log.exception("last_used_at write failed for token %s", token_svc.token_id(token_hash))


async def _record_token_use(token_hash: str) -> None:
    """Start the last_used_at write and return at once, like
    ``_mark_key_used_bg``: it must not hold up the first byte. Tests replace
    this with ``_touch_token_now`` to have the write inline."""
    task = asyncio.create_task(_touch_token_now(token_hash))
    _background.add(task)
    task.add_done_callback(_background.discard)


async def _dead_local_token(db, credential: str) -> str | None:
    """For a tenant token that did not verify: the reason code when the token
    belongs to a local agent, None for any other token (unknown, or a hosted
    agent's). Never raises: when it cannot tell, the caller treats the token
    as it always did."""
    try:
        info = await token_svc.inspect_token(db, credential)
        if info is None:
            return None
        kind = await local_agents.agent_kind_cached(db, info.agent_id)
    except Exception:  # noqa: BLE001
        log.exception("could not tell whether a dead tenant token is a local agent's")
        return None
    if not kind.is_local:
        return None
    log.info(
        "gateway refused a local agent's dead token: agent=%s token=%s revoked=%s expired=%s",
        info.agent_id, info.token_id, info.revoked, info.expired,
    )
    return "token_revoked" if info.revoked else "token_expired"


async def _admit_local(
    db, *, agent_id: uuid.UUID, service_slug: str, credential: str, lease: _LocalLease,
) -> tuple[local_agents.LocalAgentPolicy | None, JSONResponse | None]:
    """The checks a local agent's verified token passes before anything else
    is done for it. Returns ``(policy, None)`` when the request may go on and
    ``(None, response)`` when it is refused. In this order:

    1. the feature switch, which is also the kill switch (401);
    2. the device is linked and not removed (401) and its account is active
       (403), read from the database on every request: the agent-kind cache
       is only trusted for "is this a local agent", which never changes;
    3. the device's rate and open-request limits (429, nothing written);
    4. the allow list of services (403).

    From step 3 on the request holds a limiter slot in ``lease``."""
    local_policy = await local_agents.get_policy(db)
    if not local_policy.enabled:
        log.info("gateway refused local agent %s: feature switched off", agent_id)
        return None, _local_unauthorized("local_agents_disabled")

    row = (await db.execute(
        select(Agent.status, Agent.deleted_at, Account.status)
        .select_from(Agent)
        .outerjoin(Account, Account.id == Agent.account_id)
        .where(Agent.id == agent_id)
    )).one_or_none()
    if row is None or row[1] is not None or row[0] != local_agents.STATUS_LINKED:
        log.info("gateway refused local agent %s: not linked", agent_id)
        return None, _local_unauthorized("agent_unlinked")
    if row[2] != "active":
        log.info("gateway refused local agent %s: account not active", agent_id)
        return None, _local_forbidden("account_unavailable", "This account is not available.")

    admitted = local_limits.acquire(
        agent_id,
        per_minute=local_policy.rate_limit_per_minute,
        burst=local_policy.rate_limit_burst,
        max_concurrent=local_policy.max_concurrent_requests,
    )
    if isinstance(admitted, local_limits.Refused):
        log.info("gateway limited local agent %s: %s", agent_id, admitted.code)
        return None, _local_limited(admitted)
    lease.slot = admitted

    token_hash = token_svc.touch_due(credential)
    if token_hash is not None:
        await _record_token_use(token_hash)

    if service_slug not in local_policy.allowed_services:
        log.warning("gateway refused local agent %s: service %s is not allowed",
                    agent_id, service_slug)
        await record_usage(
            agent_id=agent_id, service_slug=service_slug, billable=False,
            key_id=None, status_code=403, input_tokens=0, output_tokens=0,
        )
        return None, _local_forbidden(
            "local_service_not_allowed",
            f"Service '{service_slug}' is not available for a Luna running on a Mac.",
        )
    return local_policy, None


def _requested_model(body: bytes) -> str | None:
    """Pull the `model` field from a JSON request body. None if not present /
    not JSON — non-LLM paths (e.g. /v1/models GET) are not gated."""
    if not body:
        return None
    try:
        data = json.loads(body)
    except (ValueError, TypeError):
        return None
    if isinstance(data, dict):
        model = data.get("model")
        if isinstance(model, str) and model:
            return model
    return None


def _strip_tenant_body_api_key(body: bytes, credential: str) -> bytes:
    """Drop a JSON-body ``api_key`` that is the managed tenant token.

    Tavily (and similar body-auth APIs) prefer ``api_key`` in the JSON body over
    ``Authorization``. Older plugin-web-access clients put the ``lsv1-`` device
    token in the body while the proxy injects the real pool key as Bearer —
    upstream then 401s on the body token. Strip that body field so the injected
    header wins. BYOK bodies (real provider keys) are left untouched.
    """
    if not body or not token_svc.is_tenant_token(credential):
        return body
    try:
        data = json.loads(body)
    except (ValueError, TypeError):
        return body
    if not isinstance(data, dict):
        return body
    body_key = data.get("api_key")
    if not isinstance(body_key, str):
        return body
    if body_key == credential or token_svc.is_tenant_token(body_key):
        data = {k: v for k, v in data.items() if k != "api_key"}
        return json.dumps(data, separators=(",", ":")).encode()
    return body


def _upstream_headers(request: Request, auth: AuthStyle, credential: str) -> dict[str, str]:
    # X-Luna-* headers are internal correlation metadata (039/004) — they
    # must never reach a provider, managed or BYOK.
    headers = {
        k: v for k, v in request.headers.items()
        if k.lower() not in _DROP_REQUEST_HEADERS
        and k.lower() != auth.header.lower()
        and not k.lower().startswith("x-luna-")
    }
    if not auth.is_query:
        headers[auth.header] = auth.render(credential)
    return headers


def _upstream_url(request: Request, service: GatewayService, path: str,
                  auth: AuthStyle, credential: str) -> str:
    # Clients built on provider SDKs often send the API version prefix in the
    # path (e.g. /proxy/openai/v1/...) even though the service's upstream_url
    # already ends with it — dedupe so both spellings reach the same upstream.
    base = service.upstream_url.rstrip("/")
    first, _, rest = path.partition("/")
    if rest and base.endswith(f"/{first}"):
        path = rest
    url = f"{base}/{path}"
    if auth.is_query:
        # Key-in-query APIs (plan 026): swap the inbound token param for the real
        # key; preserve every other query param.
        from urllib.parse import urlencode
        params = [(k, v) for k, v in request.query_params.multi_items() if k != auth.header]
        params.append((auth.header, credential))
        return f"{url}?{urlencode(params)}"
    if request.url.query:
        url += f"?{request.url.query}"
    return url


async def _send_upstream(
    request: Request,
    service: GatewayService,
    path: str,
    auth: AuthStyle,
    credential: str,
    body: bytes,
) -> httpx.Response:
    req = _get_client().build_request(
        method=request.method,
        url=_upstream_url(request, service, path, auth, credential),
        headers=_upstream_headers(request, auth, credential),
        content=body or None,
    )
    return await _get_client().send(req, stream=True)


# Plan 066: upstream error bodies are small JSON; the cap is a safety rail.
_ERROR_CAPTURE_BYTES = 2048


def _stream_response(
    resp: httpx.Response,
    *,
    service_slug: str,
    agent_id: uuid.UUID | None,
    billable: bool,
    key_id: uuid.UUID | None,
    billing: enforcement.BillingContext | None = None,
    attempts: list[AttemptFacts] | None = None,
    attempt_number: int = 1,
    model: str | None = None,
    on_close: Callable[[], None] | None = None,
) -> StreamingResponse:
    """``on_close`` is set only for a request that holds a limiter slot (a
    local agent's); it is called once the response is over, whatever way it
    ends. None leaves the response exactly as it always was."""
    content_type = resp.headers.get("content-type", "")
    scanner = UsageScanner(content_type)
    # 039/004: billing-grade usage collection for metered routes. The legacy
    # UsageScanner dual-write above stays as telemetry only.
    collector = None
    if billing is not None and billing.active:
        collector = usage_adapters.make_collector(billing.adapter, content_type)
    # Plan 018: a failed upstream call (4xx/5xx) is recorded for visibility but is
    # never billable — kills the phantom input-only rows.
    billable = billable and resp.status_code < 400
    response_headers = {
        k: v for k, v in resp.headers.items() if k.lower() not in _DROP_RESPONSE_HEADERS
    }
    if "text/event-stream" in content_type:
        response_headers["cache-control"] = "no-cache"
        response_headers["x-accel-buffering"] = "no"

    # Plan 015: harvest connected-account ids from Composio responses so the
    # trigger relay can route webhook events to this agent.
    capture_composio = (
        service_slug == "composio" and agent_id is not None and resp.status_code < 400
    )
    capture_buf = bytearray()

    # Plan 066: an upstream 4xx/5xx that reaches a managed client is a defect
    # worth a fingerprint (e.g. a provider rejecting every turn of an agent).
    # Managed traffic only — BYOK is "never billed, never logged" by contract.
    capture_error = agent_id is not None and resp.status_code >= 400
    error_buf = bytearray()

    async def stream():
        try:
            async for chunk in resp.aiter_bytes():
                scanner.feed(chunk)
                if collector is not None:
                    collector.feed(chunk)
                if capture_composio and len(capture_buf) <= composio_capture.MAX_CAPTURE_BYTES:
                    capture_buf.extend(chunk)
                if capture_error and len(error_buf) < _ERROR_CAPTURE_BYTES:
                    error_buf.extend(chunk)
                yield chunk
        finally:
            if on_close is not None:
                on_close()
            await resp.aclose()
            try:
                await record_usage(
                    agent_id=agent_id,
                    service_slug=service_slug,
                    billable=billable,
                    key_id=key_id,
                    status_code=resp.status_code,
                    input_tokens=scanner.input_tokens,
                    output_tokens=scanner.output_tokens,
                )
            except Exception:  # noqa: BLE001 — metering must never break the response
                log.exception("usage_event write failed for %s", service_slug)
            if capture_error:
                # record_error_event never raises; the guard is for the
                # decode/format code around it (same rule as metering).
                try:
                    excerpt = " ".join(
                        bytes(error_buf).decode("utf-8", errors="replace").split()
                    )
                    await record_error_event(
                        kind="upstream_4xx" if resp.status_code < 500 else "http_5xx",
                        severity="warning" if resp.status_code == 429 else "error",
                        source="service",
                        message=(
                            f"{service_slug} upstream {resp.status_code} for model "
                            f"{model or '-'}: {excerpt[:300]}"
                        ),
                        route=f"/proxy/{service_slug}",
                        agent_id=agent_id,
                        context={
                            "service": service_slug,
                            "model": model,
                            "status_code": resp.status_code,
                            "attempt_number": attempt_number,
                            "body": excerpt[:_ERROR_CAPTURE_BYTES],
                        },
                    )
                except Exception:  # noqa: BLE001
                    log.exception("upstream error event write failed for %s", service_slug)
            if collector is not None:
                # Financial settlement: persist attempt facts + rated charge
                # and enqueue the durable settle/release job. Shielded so a
                # client disconnect cannot cancel the write mid-flight; if the
                # process dies first, the stale-hold reaper reconciles.
                facts = collector.finish(resp.status_code, resp.headers)
                attempts.append(AttemptFacts(
                    provider=billing.provider,
                    model=facts.model or billing.canonical_model,
                    dimensions=facts.dimensions,
                    billable=resp.status_code < 400,
                    attempt_number=attempt_number,
                    cost_source="provider_usage" if facts.usage_seen else "estimated",
                    provider_request_id=facts.provider_request_id,
                    provider_response_id=facts.provider_response_id,
                ))
                try:
                    await asyncio.shield(
                        enforcement.finalize(billing, attempts, resp.status_code)
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 — reaper is the backstop
                    log.exception("billing finalize failed for %s", service_slug)
            if capture_composio:
                # Best-effort; never breaks the response (same rule as metering).
                await composio_capture.capture_from_gateway_response(
                    agent_id, content_type, bytes(capture_buf),
                )

    if on_close is not None:
        return _ReleasingStreamingResponse(
            stream(),
            status_code=resp.status_code,
            headers=response_headers,
            media_type=content_type or None,
            on_close=on_close,
        )
    return StreamingResponse(
        stream(),
        status_code=resp.status_code,
        headers=response_headers,
        media_type=content_type or None,
    )


@router.api_route(
    "/proxy/{service_slug}/{path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
)
async def gateway_proxy(request: Request, service_slug: str, path: str = ""):
    # A local agent's request holds a limiter slot from the moment it is
    # admitted. It is given back here on every path that ends without a
    # streamed response (a refusal, an error, a cancelled request); a
    # streamed response gives it back itself. For every other request the
    # lease stays empty and this wrapper does nothing.
    lease = _LocalLease()
    try:
        response = await _proxy_request(request, service_slug, path, lease)
    except BaseException:
        lease.release()
        raise
    if not lease.streaming:
        lease.release()
    return response


async def _proxy_request(
    request: Request, service_slug: str, path: str, lease: _LocalLease,
):
    body = await request.body()

    # One DB session covers the entire pre-flight (service, token, policy,
    # keys, catalog) — this used to be 2-3 sessions per request.
    async with db_session.get_session() as db:
        service = await get_service_cached(db, service_slug)
        if service is None or not service.enabled:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown service")

        # A row created without a template can have a blank upstream/auth_style;
        # fail loud with a 502 instead of crashing mid-forward.
        if not (service.upstream_url or "").strip():
            log.error("gateway service %s has no upstream_url", service_slug)
            raise HTTPException(
                status.HTTP_502_BAD_GATEWAY,
                f"Service '{service_slug}' is misconfigured: no upstream URL",
            )
        try:
            auth = parse_auth_style(service.auth_style)
        except ValueError:
            log.error("gateway service %s has invalid auth_style %r",
                      service_slug, service.auth_style)
            raise HTTPException(
                status.HTTP_502_BAD_GATEWAY,
                f"Service '{service_slug}' is misconfigured: invalid auth style",
            )
        if auth.is_query:
            credential = request.query_params.get(auth.header, "").strip()
        else:
            raw_header = request.headers.get(auth.header, "")
            credential = auth.extract(raw_header) if raw_header else ""
        if not credential:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Missing credential")

        if token_svc.is_tenant_token(credential):
            agent_id = await token_svc.verify_token(db, credential)
            if agent_id is None:
                # A Mac whose token was revoked or has expired is expected to
                # keep asking until its user signs in again: it is told why
                # and raises no critical event. Any other token: as before.
                dead_local = await _dead_local_token(db, credential)
                if dead_local is not None:
                    return _local_unauthorized(dead_local)
                # A machine holding a revoked/unknown token means every LLM call
                # it makes is failing — this must be visible in Error Tracking.
                from cloud.observability.error_sink import record_error_event
                await record_error_event(
                    kind="gateway_auth",
                    severity="critical",
                    message=f"Invalid tenant token on gateway service '{service_slug}' "
                            "(machine token revoked or unknown — agent LLM calls are failing)",
                    route=f"/proxy/{service_slug}",
                )
                raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid tenant token")
            # A local agent (a Luna on a user's Mac) passes further checks and
            # is limited per device; a hosted agent pays one cached lookup
            # here and goes on exactly as before, with local_policy None.
            local_policy = None
            if (await local_agents.agent_kind_cached(db, agent_id)).is_local:
                local_policy, refusal = await _admit_local(
                    db, agent_id=agent_id, service_slug=service_slug,
                    credential=credential, lease=lease,
                )
                if refusal is not None:
                    return refusal
            # Plan 026.1 guardrails: per-agent allow/deny + budget. Default = allow.
            denied = await policy.deny_reason(db, agent_id, service_slug)
            if denied:
                log.warning("gateway policy blocked agent=%s service=%s: %s",
                            agent_id, service_slug, denied)
                await record_usage(
                    agent_id=agent_id, service_slug=service_slug, billable=False,
                    key_id=None, status_code=403, input_tokens=0, output_tokens=0,
                )
                return JSONResponse(
                    status_code=status.HTTP_403_FORBIDDEN,
                    content={"error": {"type": "forbidden", "message": denied}},
                )
            pool = await key_pool.resolve_keys(db, service_slug, agent_id)
            if not pool:
                raise HTTPException(
                    status.HTTP_502_BAD_GATEWAY,
                    f"No active key available for service '{service_slug}'",
                )
            # Decrypt before leaving the session; never log these.
            candidates = [(k.id, decrypt_key(k.api_key_enc)) for k in pool[:2]]

            # ── Catalog enforcement (managed flow only, Plan 018) ────────
            # Off-catalog model → 404 BEFORE spending a pool key. Aliases
            # resolve. Only LLM providers are gated; non-LLM services and
            # bodyless/GET paths skip.
            catalog = None
            if service_slug in _SINGLE_MODEL_PROVIDERS and request.method.upper() == "POST":
                reason = _unpinned_model_reason(body)
                if reason is not None:
                    await record_usage(
                        agent_id=agent_id, service_slug=service_slug, billable=False,
                        key_id=None, status_code=400, input_tokens=0, output_tokens=0,
                    )
                    return JSONResponse(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        content={"error": {"type": "invalid_request", "message": reason}},
                    )
            if service_slug in _MODEL_GATED_PROVIDERS:
                model = _requested_model(body)
                if model is not None:
                    catalog = await cached_system_catalog(db)
                    if not catalog_has(catalog, service_slug, model):
                        log.warning(
                            "gateway off-catalog model rejected: service=%s model=%s agent=%s",
                            service_slug, model, agent_id,
                        )
                        await record_usage(
                            agent_id=agent_id,
                            service_slug=service_slug,
                            billable=False,
                            key_id=None,
                            status_code=404,
                            input_tokens=0,
                            output_tokens=0,
                        )
                        return JSONResponse(
                            status_code=status.HTTP_404_NOT_FOUND,
                            content={"error": {
                                "type": "not_found",
                                "message": (
                                    f"Model '{model}' is not in this workspace's catalog. "
                                    "Ask your admin to enable it."
                                ),
                            }},
                        )

            # ── Billing pre-flight (039/004, managed flow only) ───────────
            # Classify the route, snapshot pricing versions, and in enforce
            # mode open the ledger hold BEFORE any provider contact. BYOK
            # traffic never reaches this point.
            try:
                body_json = json.loads(body) if body else None
            except (ValueError, TypeError):
                body_json = None
            if not isinstance(body_json, dict):
                body_json = None
            billing = await enforcement.prepare(
                db,
                request=request,
                service_slug=service_slug,
                method=request.method,
                path=path,
                body=body,
                body_json=body_json,
                agent_id=agent_id,
                catalog=catalog,
                local_policy=local_policy,
            )
            if billing.block is not None:
                await record_usage(
                    agent_id=agent_id, service_slug=service_slug, billable=False,
                    key_id=None, status_code=402, input_tokens=0, output_tokens=0,
                )
                return enforcement.block_response(
                    billing.block, billing.block_message, agent_id=agent_id,
                )
            body = billing.body or body
            # After billing may have rewritten the body, still strip a tenant
            # token mistakenly sent as JSON api_key (Tavily 401 class of bug).
            body = _strip_tenant_body_api_key(body, credential)
        else:
            agent_id = None
            candidates = None
            billing = None

    # ── BYOK passthrough ─────────────────────────────────────────────────
    if candidates is None:
        try:
            resp = await _send_upstream(request, service, path, auth, credential, body)
        except httpx.HTTPError as exc:
            raise HTTPException(
                status.HTTP_502_BAD_GATEWAY,
                f"Upstream '{service_slug}' unreachable: {type(exc).__name__}",
            )
        return _stream_response(
            resp,
            service_slug=service_slug,
            agent_id=None,
            billable=False,
            key_id=None,
        )

    # ── Managed flow with one fallback retry ─────────────────────────────
    billing_attempts: list[AttemptFacts] = []

    def _failed_attempt(attempt_number: int) -> None:
        """Record a provider attempt that produced no usable result — its
        cost (if any usage ever surfaces) is Luna-absorbed, never charged."""
        if billing is not None and billing.active:
            billing_attempts.append(AttemptFacts(
                provider=billing.provider,
                model=billing.canonical_model,
                dimensions={},
                billable=False,
                attempt_number=attempt_number,
            ))

    for attempt, (key_id, real_key) in enumerate(candidates):
        try:
            resp = await _send_upstream(request, service, path, auth, real_key, body)
        except httpx.HTTPError as exc:
            # No provider result at all — release the hold (nothing accepted).
            if billing is not None and billing.active:
                _failed_attempt(attempt + 1)
                await enforcement.finalize(billing, billing_attempts, status_code=502)
            raise HTTPException(
                status.HTTP_502_BAD_GATEWAY,
                f"Upstream '{service_slug}' unreachable: {type(exc).__name__}",
            )
        if resp.status_code in _FALLBACK_STATUSES and attempt + 1 < len(candidates):
            await resp.aread()
            await resp.aclose()
            _failed_attempt(attempt + 1)
            async with db_session.get_session() as db:
                await key_pool.mark_key_failure(db, key_id, resp.status_code)
                await db.commit()
            log.warning(
                "gateway key fallback: service=%s key=%s status=%s",
                service_slug, key_id, resp.status_code,
            )
            continue
        if resp.status_code in _FALLBACK_STATUSES:
            # Last candidate also failed — cooldown it and return the error.
            async with db_session.get_session() as db:
                await key_pool.mark_key_failure(db, key_id, resp.status_code)
                await db.commit()
        else:
            # Fire-and-forget: don't hold up first-byte on a bookkeeping write.
            asyncio.create_task(_mark_key_used_bg(key_id))
        return _stream_response(
            resp,
            service_slug=service_slug,
            agent_id=agent_id,
            billable=True,
            key_id=key_id,
            billing=billing,
            attempts=billing_attempts,
            attempt_number=attempt + 1,
            model=(
                billing.canonical_model
                if billing is not None and billing.active and billing.canonical_model
                else _requested_model(body)
            ),
            on_close=lease.hand_over(),
        )

    # Unreachable in practice (loop always returns), kept for type-safety.
    raise HTTPException(status.HTTP_502_BAD_GATEWAY, "All keys failed")
