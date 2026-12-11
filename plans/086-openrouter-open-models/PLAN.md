# 086 — OpenRouter as a gateway provider for open models

Asked by Roy, 2026-12-11: "lets add only open router to the gateway and in the service UI allow me to add the open router key - in the models".

## Goal

A Luna on a Mac (and later a hosted Luna) can run open models (Inkling 2 Mini, Inkling 2 Small, Qwen 4 35B-A3B) on Luna credits through the gateway, with OpenRouter as the upstream. Roy adds the OpenRouter key himself from Admin → Defaults → Models.

## Rules

- OpenRouter carries open models only. Claude models keep going direct to Anthropic. The gateway gates OpenRouter on the model catalog, so an OpenRouter request for any model not in the catalog (Claude, GPT, anything else) is refused before a key is spent.
- OpenRouter's `models` array (its own model fallback list) could route to a model the catalog does not hold. The proxy refuses a managed OpenRouter request that carries `models`.
- Never commit or print a key. The key lives only in the gateway key pool (encrypted), added through the admin UI.

## Changes

1. `gateway/registry.py`: service `openrouter`, upstream `https://openrouter.ai/api/v1`, `Authorization: Bearer`, enabled, `provision_by_default=False`. Env names `LUNA_OPENROUTER_API_KEY` / `LUNA_OPENROUTER_BASE_URL`, which Luna core already reads (`luna/config/schema.py` openrouter_api_key / openrouter_base_url; `OpenRouterProvider`).
2. `gateway/route_catalog.py`: `POST /chat/completions` billed (`openrouter.chat`, `llm_call`), `GET /models`, `/models/*` free.
3. `gateway/adapters.py`: `openrouter.chat` uses the OpenAI chat collector and is OpenAI-chat compatible (stream usage).
4. `api/gateway_proxy.py`: `openrouter` is catalog-gated; `models` array refused.
5. `gateway/model_registry.py`: seed
   - `thinkingmachines/inkling-2-mini` "Inkling 2 Mini", alias `inkling-2-mini`
   - `thinkingmachines/inkling-2-small` "Inkling 2 Small", alias `inkling-2-small`
   - `qwen/qwen4-35b-a3b` "Qwen 4 35B-A3B", alias `qwen4-35b`
6. `provisioning/model_catalog.py`: `hosted_catalog()` leaves OpenRouter models out of a hosted machine's `LUNA_MODEL_CATALOG` (hosted machines are not given an OpenRouter key; a model they cannot reach must not show in their picker). A Mac gets them through its bundle once `openrouter` has a key.
7. `gateway/local_agents.py`: `openrouter` joins `DEFAULT_ALLOWED_SERVICES`. If prod stores its own `allowed_services`, add `openrouter` there too (admin settings).
8. Billing: provider rates (OpenRouter list prices, the highest upstream we pin, so the margin never goes negative) and mid-tier coverage in `billing/seed.py`. OpenRouter may answer with a dated id (`…-20261120`); rating and canonical model fall back to the undated id for `openrouter` the same way dated Claude ids do.
   - Inkling 2 Mini: $0.114 in / $0.4275 out / $0.018 cached (io.net, the World pin; Darkbloom is cheaper)
   - Inkling 2 Small: $0.15 / $0.50 / cached = input (no cache price published)
   - Qwen 4 35B-A3B: $0.06 / $0.36 / $0.003 (most upstreams)
9. UI `ModelsPage.tsx`: each provider group shows its key count and an "Add key" button (write-only password field, global scope, next free priority). OpenRouter is in the provider picker for new models.

## After merge (prod)

- Render redeploys on merge; seeds add the service and models.
- Publish a new provider-cost version (current + the 9 rates) and a commercial version (current + 3 mid-tier models), roll out to all accounts (without the rollout, accounts stay pinned and calls 402 `sku_unpriced`).
- Roy adds his OpenRouter key in Admin → Defaults → Models.
- Check: a Mac bundle lists `openrouter`; a call to `thinkingmachines/inkling-2-mini` through `/proxy/openrouter/chat/completions` returns 200 and settles credits; a call for `anthropic/claude-sonnet-5.5` through OpenRouter is refused 404.

## Tests

`cloud/tests/test_openrouter_086.py` plus the existing suite (baseline 1587 passed, 25 skipped).
