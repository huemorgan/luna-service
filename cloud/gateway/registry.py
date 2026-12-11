"""Service registry — seeding, lookup, auth-style parsing."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from cloud.db.models import GatewayService

# Seeded once at startup; everything else is data entered via the admin UI.
SEED_SERVICES: list[dict] = [
    {
        "slug": "anthropic",
        "display_name": "Anthropic",
        "upstream_url": "https://api.anthropic.com",
        "auth_style": "header:x-api-key",
        "enabled": True,
        "provision_by_default": True,
    },
    {
        "slug": "openai",
        "display_name": "OpenAI",
        # The OpenAI SDK's default base is .../v1, so with a base_url override
        # it appends bare paths (/embeddings, /chat/completions) — the /v1
        # must live here.
        "upstream_url": "https://api.openai.com/v1",
        "auth_style": "header:Authorization:Bearer",
        "enabled": True,
        "provision_by_default": True,
    },
    {
        # xAI (Grok) — OpenAI-compatible API. Same /v1-in-upstream trick as
        # OpenAI: Luna's XAIProvider appends bare paths (/chat/completions).
        "slug": "xai",
        "display_name": "xAI",
        "upstream_url": "https://api.x.ai/v1",
        "auth_style": "header:Authorization:Bearer",
        "enabled": True,
        "provision_by_default": True,
    },
    {
        # Moonshot AI (Kimi) — OpenAI-compatible API. Same /v1-in-upstream trick
        # as OpenAI: Luna's MoonshotProvider appends bare paths (/chat/completions).
        "slug": "moonshot",
        "display_name": "Moonshot AI",
        "upstream_url": "https://api.moonshot.ai/v1",
        "auth_style": "header:Authorization:Bearer",
        "enabled": True,
        "provision_by_default": True,
    },
    {
        # Qwen (Alibaba DashScope, international) — OpenAI-compatible
        # "compatible-mode" surface; the /compatible-mode/v1 prefix lives in
        # the upstream so tenant providers append bare paths, same trick as
        # OpenAI/xAI/Moonshot above.
        "slug": "qwen",
        "display_name": "Qwen (Alibaba)",
        "upstream_url": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
        "auth_style": "header:Authorization:Bearer",
        "enabled": True,
        "provision_by_default": True,
    },
    {
        # OpenRouter (086) — open models only (Inkling, Qwen 4). OpenAI-chat
        # API under /api/v1, so the prefix lives in the upstream like OpenAI.
        # Catalog-gated at the proxy: Claude and any model not in the catalog
        # are refused. Not pushed to hosted machines; a Mac gets it in its
        # local bundle (local_agents.DEFAULT_ALLOWED_SERVICES).
        "slug": "openrouter",
        "display_name": "OpenRouter",
        "upstream_url": "https://openrouter.ai/api/v1",
        "auth_style": "header:Authorization:Bearer",
        "enabled": True,
        "provision_by_default": False,
    },
    {
        # plugin-web-access honors LUNA_TAVILY_BASE_URL (007.001) and vault.connect
        # (008.991). Not provisioned by default — tenants opt in via connect /
        # plugin binding. Auth is Bearer; the proxy strips a mistaken body
        # api_key when it is the managed lsv1- token (Tavily prefers body).
        "slug": "tavily",
        "display_name": "Tavily",
        "upstream_url": "https://api.tavily.com",
        "auth_style": "header:Authorization:Bearer",
        "enabled": True,
        "provision_by_default": False,
    },
    {
        # Browser Use Cloud — managed AI browser automation. v4 REST API lives
        # under /api/v4, so the gateway supplies that prefix (same trick as
        # OpenAI's /v1). Auth is a bare custom header (no scheme); keys are bu_…
        "slug": "browser-use",
        "display_name": "Browser Use",
        "upstream_url": "https://api.browser-use.com/api/v4",
        "auth_style": "header:X-Browser-Use-API-Key",
        "enabled": True,
        "provision_by_default": True,
    },
    {
        # TypeSafe System One (plugin-typesafe, luna-plugins plans/018). The
        # plugin calls /v1/systemone, so the upstream is the bare host.
        # Bound per plugin via the catalog (proxy mode), not pushed to every
        # tenant by default.
        "slug": "typesafe",
        "display_name": "TypeSafe",
        "upstream_url": "https://api.typesafe.ai",
        "auth_style": "header:Authorization:Bearer",
        "enabled": True,
        "provision_by_default": False,
    },
    {
        # Composio's REST API lives under /api/v3 — when Luna calls
        # LUNA_COMPOSIO_BASE_URL/toolkits in proxy mode the gateway has to
        # supply the /api/v3 prefix itself (same trick as OpenAI's /v1 above).
        "slug": "composio",
        "display_name": "Composio",
        "upstream_url": "https://backend.composio.dev/api/v3",
        "auth_style": "header:x-api-key",
        "luna_credential_name": "plugin_connectors.composio.api_key",  # legacy name
        "enabled": False,
        "provision_by_default": False,
    },
]


def default_names(slug: str) -> dict[str, str]:
    upper = slug.upper().replace("-", "_")
    return {
        "luna_credential_name": f"{slug}_api_key",
        "luna_env_key_var": f"LUNA_{upper}_API_KEY",
        "luna_env_base_url_var": f"LUNA_{upper}_BASE_URL",
    }


async def seed_services(db: AsyncSession) -> None:
    """Insert missing seed rows. Never overwrites admin edits."""
    existing = set((await db.execute(select(GatewayService.slug))).scalars().all())
    for spec in SEED_SERVICES:
        if spec["slug"] in existing:
            continue
        row = {**default_names(spec["slug"]), **spec}
        db.add(GatewayService(**row))
    await db.flush()


async def get_service(db: AsyncSession, slug: str) -> GatewayService | None:
    return (await db.execute(
        select(GatewayService).where(GatewayService.slug == slug)
    )).scalar_one_or_none()


# Hot-path TTL cache (plan 037-SPEED101): the gateway proxy resolves the same
# handful of services on every tenant LLM call. Admin edits take effect within
# SERVICE_CACHE_TTL seconds. Rows are expunged so they outlive their session
# (read-only use).
SERVICE_CACHE_TTL = 30.0
_service_cache: dict[str, tuple[float, GatewayService | None]] = {}


async def get_service_cached(db: AsyncSession, slug: str) -> GatewayService | None:
    import time

    now = time.monotonic()
    hit = _service_cache.get(slug)
    if hit is not None and now - hit[0] < SERVICE_CACHE_TTL:
        return hit[1]
    service = await get_service(db, slug)
    if service is not None:
        db.expunge(service)
    _service_cache[slug] = (now, service)
    return service


def invalidate_service_cache(slug: str | None = None) -> None:
    if slug is None:
        _service_cache.clear()
    else:
        _service_cache.pop(slug, None)


@dataclass
class AuthStyle:
    header: str          # header name, or (when location=="query") the query-param name
    scheme: str | None   # e.g. "Bearer" or None
    location: str = "header"  # "header" | "query"

    @property
    def is_query(self) -> bool:
        return self.location == "query"

    def render(self, key: str) -> str:
        return f"{self.scheme} {key}" if self.scheme else key

    def extract(self, header_value: str) -> str:
        """Pull the bare credential out of an incoming header value."""
        if self.scheme and header_value.lower().startswith(self.scheme.lower() + " "):
            return header_value[len(self.scheme) + 1:].strip()
        return header_value.strip()


def parse_auth_style(style: str) -> AuthStyle:
    """Parse an auth_style string.

    - ``header:x-api-key``              → header ``x-api-key``, no scheme
    - ``header:Authorization:Bearer``  → header ``Authorization``, scheme ``Bearer``
    - ``query:api_key``                → key passed as the ``api_key`` query param
      (plan 026 — for key-in-query APIs like GIPHY)
    """
    parts = style.split(":")
    if len(parts) < 2:
        raise ValueError(f"Unsupported auth_style: {style}")
    if parts[0] == "header":
        return AuthStyle(header=parts[1], scheme=parts[2] if len(parts) > 2 else None)
    if parts[0] == "query":
        return AuthStyle(header=parts[1], scheme=None, location="query")
    raise ValueError(f"Unsupported auth_style: {style}")


# ── Smart key suggestion (plan 026) ──────────────────────────────────────────
#
# Pre-fill a GatewayService proposal per plugin so an admin clicks "use
# suggestion" instead of typing upstream URLs. Keyed by the service slug derived
# from the plugin name (strip the "plugin-" prefix). Grows as plugins are added.
#   slug -> (upstream_url, auth_style, display_name)
KNOWN_SERVICES: dict[str, tuple[str, str, str]] = {
    "funnelfighters": ("https://api.funnelfighters.io", "header:Authorization:Bearer", "FunnelFighters"),
    "monday":         ("https://api.monday.com/v2",      "header:Authorization",        "monday.com"),
    "render":         ("https://api.render.com/v1",       "header:Authorization:Bearer", "Render"),
    "giphy":          ("https://api.giphy.com/v1",        "query:api_key",               "GIPHY"),
    "browser-use":    ("https://api.browser-use.com/api/v4", "header:X-Browser-Use-API-Key", "Browser Use"),
    "composio":       ("https://backend.composio.dev/api/v3", "header:x-api-key",         "Composio"),
    "tavily":         ("https://api.tavily.com",           "header:Authorization:Bearer", "Tavily"),
    "typesafe":       ("https://api.typesafe.ai",          "header:Authorization:Bearer", "TypeSafe"),
    "openai":         ("https://api.openai.com/v1",         "header:Authorization:Bearer", "OpenAI"),
    "moonshot":       ("https://api.moonshot.ai/v1",         "header:Authorization:Bearer", "Moonshot AI"),
    "qwen":           ("https://dashscope-intl.aliyuncs.com/compatible-mode/v1", "header:Authorization:Bearer", "Qwen (Alibaba)"),
    "openrouter":     ("https://openrouter.ai/api/v1",      "header:Authorization:Bearer", "OpenRouter"),
    "anthropic":      ("https://api.anthropic.com",         "header:x-api-key",            "Anthropic"),
    "elevenlabs":     ("https://api.elevenlabs.io",          "header:xi-api-key",           "ElevenLabs"),
}


# Plugins that consume an EXTERNAL pooled key, and which gateway service each one
# uses. A plugin absent from this map needs no external key (leaf plugins like
# interview / charts / recall / web-access) — the admin UI hides the key control
# for them entirely, and connector plugins only offer their own service (e.g.
# plugin-browser → browser-use, never Anthropic). Keyed by normalised plugin name
# because the service slug isn't always the suffix (plugin-browser → browser-use).
PLUGIN_KEY_SERVICES: dict[str, str] = {
    "plugin-browser": "browser-use",
    "plugin-giphy": "giphy",
    "plugin-monday": "monday",
    "plugin-render": "render",
    "plugin-funnelfighters": "funnelfighters",
    "plugin-connectors": "composio",
    "plugin-cloudflare": "cloudflare",
    "plugin-web-access": "tavily",
    "plugin-voice": "elevenlabs",
}


def key_service_for_plugin(plugin_name: str) -> str | None:
    """The gateway service a plugin needs a key for, or None if it needs none."""
    return PLUGIN_KEY_SERVICES.get((plugin_name or "").strip().lower().replace("_", "-"))


def service_slug_for_plugin(plugin_name: str) -> str:
    """Derive the gateway service slug from a plugin name ('plugin-monday' → 'monday')."""
    norm = (plugin_name or "").strip().lower().replace("_", "-")
    if norm in PLUGIN_KEY_SERVICES:
        return PLUGIN_KEY_SERVICES[norm]
    return plugin_name.strip().lower().removeprefix("plugin-")


def suggest_service(plugin_name: str, *, display_name: str | None = None) -> dict:
    """Pre-filled GatewayService proposal for a plugin.

    Known slug → correct one-click suggestion. Unknown slug → default names +
    blank upstream/auth_style, flagged ``needs_review`` for the admin to finish.
    """
    slug = service_slug_for_plugin(plugin_name)
    names = default_names(slug)
    if slug in KNOWN_SERVICES:
        upstream, auth_style, disp = KNOWN_SERVICES[slug]
        return {
            "slug": slug,
            "display_name": disp,
            "upstream_url": upstream,
            "auth_style": auth_style,
            "luna_env_key_var": names["luna_env_key_var"],
            "luna_env_base_url_var": names["luna_env_base_url_var"],
            "needs_review": False,
        }
    return {
        "slug": slug,
        "display_name": display_name or slug.replace("-", " ").title(),
        "upstream_url": "",
        "auth_style": "",
        "luna_env_key_var": names["luna_env_key_var"],
        "luna_env_base_url_var": names["luna_env_base_url_var"],
        "needs_review": True,
    }
