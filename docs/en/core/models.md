# Models and providers

A model ID selects the model, a provider defines the connection, and a protocol defines request/response formats. An OpenAI-compatible endpoint does not automatically support every model capability.

## Registered providers

These entries come from `ProviderRegistry` with the bundled catalog. Use model IDs actually served by your endpoint.

| service | Key environment variables | Default endpoint |
| --- | --- | --- |
| modelscope | MODELSCOPE_API_KEY | https://api-inference.modelscope.cn/v1 |
| openai | OPENAI_API_KEY | https://api.openai.com/v1 |
| anthropic | ANTHROPIC_API_KEY | https://api.anthropic.com |
| google | GOOGLE_API_KEY / GEMINI_API_KEY | https://generativelanguage.googleapis.com/v1beta/openai/ |
| zhipu | GLM_API_KEY / ZHIPU_API_KEY / ZHIPUAI_API_KEY | https://open.bigmodel.cn/api/paas/v4 |
| kimi | KIMI_API_KEY / MOONSHOT_API_KEY | https://api.moonshot.cn/v1 |
| deepseek | DEEPSEEK_API_KEY | https://api.deepseek.com/v1 |
| dashscope | DASHSCOPE_API_KEY | https://dashscope.aliyuncs.com/compatible-mode/v1 |
| minimax | MINIMAX_API_KEY | https://api.minimaxi.com/v1 |
| openrouter | OPENROUTER_API_KEY | https://openrouter.ai/api/v1 |
| alibaba | DASHSCOPE_API_KEY | https://dashscope-intl.aliyuncs.com/compatible-mode/v1 |
| zai | ZHIPU_API_KEY | https://api.z.ai/api/paas/v4 |
| moonshotai | MOONSHOT_API_KEY | https://api.moonshot.ai/v1 |
| longcat | LONGCAT_API_KEY | https://api.longcat.chat/openai |
| xiaomi | XIAOMI_API_KEY | https://api.xiaomimimo.com/v1 |
| stepfun | STEPFUN_API_KEY | https://api.stepfun.com/v1 |
| stepfun-ai | STEPFUN_API_KEY | https://api.stepfun.ai/v1 |
| siliconflow-cn | SILICONFLOW_CN_API_KEY | https://api.siliconflow.cn/v1 |
| siliconflow | SILICONFLOW_API_KEY | https://api.siliconflow.com/v1 |

Provider registration checks chat model compatibility separately from TTS and ASR adapters. StepFun remains built in: existing API-key-only settings keep their default endpoints, and explicit endpoint overrides remain in effect. Audio metadata in the catalog does not imply support for those audio APIs.

`glm/bigmodel` alias zhipu; `moonshot` aliases kimi. Explicit configuration and corresponding environment variables also affect URL/key resolution.

## Provider and legacy routes

`modelscope/openai/anthropic/dashscope` retain legacy implementations by default. Other registered providers use the provider layer automatically; `llm.use_provider_router` overrides the selection. Check tool calling, streaming, images, reasoning, and error handling before switching. The paths are not byte-for-byte equivalents.

```yaml
llm:
  service: openai
  model: your-served-model
  openai_base_url: http://127.0.0.1:8000/v1
  openai_api_key: EMPTY
  use_provider_router: true
generation_config:
  stream: false
```

This connects to a local service you have already started. `EMPTY` is only appropriate for test endpoints that do not require authentication; configure actual credentials for production.

In the Provider router, `llm.protocol` can select `openai` or `anthropic`; the wire format must match the endpoint. `dashscope_supplier` is specific to the legacy Anthropic implementation's DashScope bridge, not a universal provider selector.

## Match capabilities, not just names

- Local model metadata matches provider, model ID, and endpoint to determine reasoning options, image input, and context budgets. Unknown models can still be configured manually; catalog presence does not grant account access.
- `llm.supports_vision` overrides image capability. When unset, model metadata applies; unknown models default to disabled. Native reasoning parameters in advanced JSON take precedence over shortcuts. See [Multimodal](multimodal.md).
- Generation parameters depend on the protocol/service. Unknown parameters may be filtered; do not copy another provider's entire parameter set.
- Caching, reasoning budgets, continuation, and rate limiting differ. Anthropic protocol support does not imply that every caching control is implemented.
- For 401/403, check keys/access; for 404, URL/model ID; for 400, parameters, tools, and content types; for timeouts, connectivity and budgets.

When a ModelScope model is missing from the catalog, a reviewed list of 15 models supplies fallback metadata. Fourteen use the `alibaba-cn` records from the active models.dev snapshot. `Qwen/Qwen3.8-Flash-Next` temporarily uses `qwen3.8-flash` as an approximation, not a claim that the models are identical. `deepseek-ai/DeepSeek-V4.1-Flash-1017` uses [Alibaba's official API reference](https://help.aliyun.com/zh/model-studio/deepseek-api) and [upgrade notice](https://www.aliyun.com/notice/118742). `Qwen/Qwen3.8-27B` and `stepfun-ai/Step-5-Preview` have no manual fallback.

These fallbacks supply modalities, reasoning/tool capabilities and token limits while preserving the ModelScope request ID and transport. They do not copy Alibaba prices, deployment status or provider-specific request fields. Limits are reference defaults, not verified ModelScope endpoint guarantees; explicit context settings can tighten them. Native ModelScope catalog records take precedence. The SDK records the reference and mapping revision in `catalog_mapping`, and WebUI metadata identifies the source. Fallbacks are available offline and only apply to the ModelScope identity or its exact official endpoint; an explicit custom endpoint is excluded. The raw models.dev snapshot remains unchanged.

Reasoning descriptors supply per-model controls. Models with effort levels send `reasoning_effort`; `off` sends `none` only when supported. Toggle-only models use `enable_thinking`. `auto` sends neither control and preserves server defaults. Explicit native parameters in advanced JSON still take precedence. Known compatibility aliases retain their documented meaning; for example, `high` selects `xhigh` for the Flash Next approximation.

The reviewed fallback options are listed below. All models also offer `auto`. The four Qwen3.5 overrides record the values validated by ModelScope API Inference on 2026-12-08, including `none`; these are accepted API controls, not a guarantee of distinct compute budgets. Other controls reference the Alibaba China catalog or official DeepSeek documentation. A catalog entry does not guarantee that ModelScope currently has a serving provider.

| ModelScope model | Thinking options |
| --- | --- |
| `MiniMax/MiniMax-M3` | `off`, `on` |
| `Qwen/Qwen3.5-122B-A10B` | `off`, `minimal`, `low`, `medium`, `high`, `xhigh` |
| `Qwen/Qwen3.5-27B` | `off`, `minimal`, `low`, `medium`, `high`, `xhigh` |
| `Qwen/Qwen3.5-35B-A3B` | `off`, `minimal`, `low`, `medium`, `high`, `xhigh` |
| `Qwen/Qwen3.5-397B-A17B` | `off`, `minimal`, `low`, `medium`, `high`, `xhigh` |
| `Qwen/Qwen3.8-Flash-Next` | `off`, `low`, `medium`, `xhigh` |
| `Qwen/Qwen4-35B-A3B` | `off`, `low`, `high`, `xhigh` |
| `ZhipuAI/GLM-5.2` | `off`, `high`, `max` |
| `deepseek-ai/DeepSeek-V4-Flash-0731` | `off`, `low`, `high`, `max` |
| `deepseek-ai/DeepSeek-V4-Pro` | `off`, `high`, `max` |
| `deepseek-ai/DeepSeek-V4-Pro-0813` | `off`, `low`, `high`, `max` |
| `deepseek-ai/DeepSeek-V4.1-Flash` | `off`, `low`, `high`, `max` |
| `deepseek-ai/DeepSeek-V4.1-Flash-1017` | `off`, `low`, `high`, `max` |
| `moonshotai/Kimi-K3.1-Pro` | `off`, `low`, `medium`, `high`, `max` |
| `stepfun-ai/Step-3.7-Flash` | `low`, `medium`, `high` |

Image input capability determines whether the SDK sends images; other modality labels do not automatically enable native audio or video transport.

## Usage and cost

`SessionLog` independently writes per-response usage to `.usage.jsonl`. Later compaction or memory failure does not discard usage already received. Cumulative streaming usage is deduplicated by record ID, while continuation responses are recorded separately.

USD estimates use the model-data revision pinned to the request. Ordinary input, cache reads, and cache writes are priced separately; reasoning tokens are not counted twice in output. Complete fields yield `complete`; missing prices, usage, or a completed response yield `partial` / `unknown`, not zero. Estimates are not provider invoices, and the WebUI does not currently display monetary totals.

See [Model settings](../user-guide/model-settings.md) for controls and [WebUI workspace](../user-guide/webui.md) for capability-data updates. Implementation: `llm/spec.py`, `credentials.py`, `llm.py`, `transport/`.
