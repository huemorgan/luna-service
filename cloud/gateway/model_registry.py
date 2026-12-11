"""Plan 018 — seed data for the system model catalog (gateway_models).

This is the authoritative list of models luna-service serves, injected into every
tenant as LUNA_MODEL_CATALOG (Luna 007.016 contract). Kept in lockstep with what
the proxy actually 200s on. Aligned with Luna's baked models_catalog.yaml minus
anything our proxy can't serve (Gemini: no base_url support).

Shape mirrors Luna's ModelCatalogEntry. `enabled` = in/out of the catalog.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from cloud.db.models import GatewayModel

SEED_MODELS: list[dict] = [
    # ---- Anthropic ----
    {
        "provider": "anthropic", "model": "claude-opus-4-6",
        "label": "Claude Opus 4.6", "context_window": 200000,
        "kinds": ["reasoning"], "aliases": ["opus", "opus-4.6", "claude-opus"],
        "input_cost": 5.0, "output_cost": 25.0,
    },
    {
        "provider": "anthropic", "model": "claude-sonnet-4-5-20250929",
        "label": "Claude Sonnet 4.5", "context_window": 200000,
        "kinds": ["reasoning", "summarization"],
        "aliases": ["sonnet", "sonnet-4.5", "claude-sonnet"],
        "input_cost": 3.0, "output_cost": 15.0,
    },
    {
        "provider": "anthropic", "model": "claude-haiku-4-5-20251001",
        "label": "Claude Haiku 4.5", "context_window": 200000,
        "kinds": ["summarization"], "aliases": ["haiku", "claude-haiku"],
        "recommended_default": True, "input_cost": 1.0, "output_cost": 5.0,
    },
    # Claude 5.5 (Luna Local picks these ids directly). The bare opus/sonnet/
    # claude-* aliases stay on the 4.x entries — moving them would change
    # defaults. List prices per Mtok and the 1M context window, as Luna's own
    # shipped catalog has them.
    {
        "provider": "anthropic", "model": "claude-opus-5-5",
        "label": "Claude Opus 5.5", "context_window": 1000000,
        "kinds": ["reasoning"], "aliases": ["opus-5.5"],
        "input_cost": 4.0, "output_cost": 20.0,
    },
    {
        "provider": "anthropic", "model": "claude-sonnet-5-5",
        "label": "Claude Sonnet 5.5", "context_window": 1000000,
        "kinds": ["reasoning", "summarization"], "aliases": ["sonnet-5.5"],
        "input_cost": 2.0, "output_cost": 10.0,
    },
    # claude-sonnet-4-20250514 ("Sonnet 4 legacy") was a transition entry for
    # pre-018 machines; removed 2026-07-22 (053) once no machine pinned it.
    # ---- OpenAI ----
    {
        "provider": "openai", "model": "gpt-5.5",
        "label": "GPT-5.5", "context_window": 1050000,
        "kinds": ["reasoning"], "aliases": ["gpt5.5", "gpt-5.5-latest"],
        "input_cost": 5.0, "output_cost": 30.0,
    },
    {
        "provider": "openai", "model": "gpt-4o",
        "label": "GPT-4o", "context_window": 128000,
        "kinds": ["reasoning", "summarization"], "aliases": ["gpt4o", "4o"],
        "input_cost": 2.5, "output_cost": 10.0,
    },
    {
        "provider": "openai", "model": "gpt-4o-mini",
        "label": "GPT-4o mini", "context_window": 128000,
        "kinds": ["summarization"], "aliases": ["gpt4o-mini", "4o-mini"],
        "input_cost": 0.15, "output_cost": 0.6,
    },
    {
        "provider": "openai", "model": "text-embedding-3-small",
        "label": "Embedding 3 Small", "kinds": ["embedding"],
        "aliases": ["embed-small", "embedding-small"],
        "recommended_default": True, "input_cost": 0.02, "output_cost": 0.0,
    },
    {
        "provider": "openai", "model": "text-embedding-3-large",
        "label": "Embedding 3 Large", "kinds": ["embedding"],
        "aliases": ["embed-large", "embedding-large"],
        "input_cost": 0.13, "output_cost": 0.0,
    },
    # ---- xAI (Grok) ---- prices from GET /v1/language-models, 2026-07-15
    {
        "provider": "xai", "model": "grok-4.5",
        "label": "Grok 4.5", "context_window": 500000,
        "kinds": ["reasoning"], "aliases": ["grok", "grok-4.5-latest"],
        "input_cost": 2.0, "output_cost": 6.0,
    },
    {
        "provider": "xai", "model": "grok-4.3",
        "label": "Grok 4.3", "context_window": 1000000,
        "kinds": ["reasoning", "summarization"], "aliases": ["grok-4.3-latest"],
        "input_cost": 1.25, "output_cost": 2.5,
    },
    {
        "provider": "xai", "model": "grok-build-0.1",
        "label": "Grok Build 0.1", "context_window": 256000,
        "kinds": ["reasoning"], "aliases": ["grok-build", "grok-build-latest"],
        "input_cost": 1.0, "output_cost": 2.0,
    },
    # ---- Moonshot AI (Kimi) ---- prices from platform.kimi.ai/docs/pricing, 2026-07-22
    {
        "provider": "moonshot", "model": "kimi-k3",
        "label": "Kimi K3", "context_window": 1048576,
        "kinds": ["reasoning"], "aliases": ["kimi", "kimi-k3-latest"],
        "input_cost": 3.0, "output_cost": 15.0,
    },
    {
        "provider": "moonshot", "model": "kimi-k2.7-code",
        "label": "Kimi K2.7 Code", "context_window": 262144,
        "kinds": ["reasoning"], "aliases": ["kimi-code", "kimi-k2.7-code-latest"],
        "input_cost": 0.95, "output_cost": 4.0,
    },
    # 063: swarm-native operational workhorse (300 sub-agents / 4,000 steps,
    # native video+document processing). Prices from platform.kimi.ai, 2026-07-31.
    {
        "provider": "moonshot", "model": "kimi-k2.6",
        "label": "Kimi K2.6 Agent Ops", "context_window": 262144,
        "kinds": ["reasoning"], "aliases": ["kimi-agent-ops", "kimi-k2.6-latest"],
        "input_cost": 0.95, "output_cost": 4.0,
    },
    # ---- Qwen (Alibaba DashScope intl) ---- 070. Prices are the only published
    # per-token rates as of 2026-08-03 (3.8-max is preview/credit-billed
    # upstream; rate is the third-party per-token equivalent, estimated).
    {
        "provider": "qwen", "model": "qwen3.8-max",
        "label": "Qwen3.8 Max", "context_window": 1000000,
        "kinds": ["reasoning"], "aliases": ["qwen-max", "qwen3.8-max-latest"],
        "input_cost": 0.17, "output_cost": 0.51,
    },
    {
        "provider": "qwen", "model": "qwen3-coder-next",
        "label": "Qwen3 Coder Next", "context_window": 262144,
        "kinds": ["reasoning"], "aliases": ["qwen-coder", "qwen3-coder-next-latest"],
        "input_cost": 0.11, "output_cost": 0.8,
    },
    {
        "provider": "qwen", "model": "qwen3.7-flash",
        "label": "Qwen3.7 Flash", "context_window": 1000000,
        "kinds": ["reasoning", "summarization"], "aliases": ["qwen-flash", "qwen3.7-flash-latest"],
        "input_cost": 0.03, "output_cost": 0.13,
    },
    # ---- OpenRouter (086) ---- open models only. Ids are OpenRouter's own
    # (vendor/model), sent upstream as is. Not in hosted machines' catalog
    # (model_catalog.hosted_catalog); a Mac gets them once the openrouter
    # service has a key. Costs: list price of the upstream we pin (Mini:
    # io.net), retrieved 2026-12-11.
    {
        "provider": "openrouter", "model": "thinkingmachines/inkling-2-mini",
        "label": "Inkling 2 Mini", "context_window": 1048576,
        "kinds": ["reasoning", "summarization"],
        "input_cost": 0.114, "output_cost": 0.4275,
    },
    {
        "provider": "openrouter", "model": "thinkingmachines/inkling-2-small",
        "label": "Inkling 2 Small", "context_window": 1048576,
        "kinds": ["reasoning", "summarization"],
        "input_cost": 0.15, "output_cost": 0.5,
    },
    {
        "provider": "openrouter", "model": "qwen/qwen4-35b-a3b",
        "label": "Qwen 4 35B-A3B", "context_window": 1000000,
        "kinds": ["reasoning", "summarization"],
        "input_cost": 0.06, "output_cost": 0.36,
    },
]


async def seed_models(db: AsyncSession) -> None:
    """Insert seed rows for any (provider, model) not already present. Never
    overwrites admin edits — additive only."""
    existing = set((await db.execute(
        select(GatewayModel.provider, GatewayModel.model)
    )).all())
    for spec in SEED_MODELS:
        if (spec["provider"], spec["model"]) in existing:
            continue
        db.add(GatewayModel(**spec))
    await db.flush()
