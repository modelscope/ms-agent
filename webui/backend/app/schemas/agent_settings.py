from typing import Literal

from pydantic import BaseModel, Field


MemoryBackend = Literal["file", "vector"]

# Where vector-memory embeddings come from:
# - "provider": an OpenAI-compatible /embeddings endpoint. Which one is
#   resolved from memory_embed_provider_id, falling back to the conversation
#   provider when unset (and to the local model when THAT provider serves no
#   embeddings — about half of them don't).
# - "local": fastembed ONNX model on this machine, no network.
MemoryEmbedMode = Literal["provider", "local"]


DecisionProtocol = Literal["systemone", "openai_decisions", "gemini_decisions"]


class DecisionConnectionTest(BaseModel):
    protocol: DecisionProtocol = "systemone"
    provider: str
    model: str


class AgentSettings(BaseModel):
    default_execution_mode: Literal["standard", "decision"] = "standard"
    decision_provider_id: str | None = None
    decision_model: str | None = None
    decision_protocol: DecisionProtocol = "systemone"
    decision_available: bool = False
    decision_tools_enabled: bool | None = None
    decision_routing_enabled: bool | None = None
    decision_economy_model_id: str | None = None
    decision_economy_context_limit: int | None = Field(default=None, ge=0, le=2_000_000)
    decision_economy_supports_tools: bool | None = None
    decision_economy_description: str | None = Field(default=None, max_length=2000)
    decision_routing_threshold: float | None = Field(default=None, ge=0.5, le=1)

    follow_up_behavior: Literal['queue', 'steer'] | None = None
    default_provider_id: str | None = None
    default_model_id: str | None = None

    # Inherited by newly-created projects. An omitted field, and JSON null,
    # leave the stored value unchanged. Only true/false (or file/vector)
    # writes it. A missing bool must not fall back to True and turn memory on.
    default_memory_enabled: bool | None = None
    default_memory_backend: MemoryBackend | None = None

    # Vector-memory model configuration. All None = follow the conversation
    # model/provider — explicit values pin fact extraction / embeddings to a
    # model of the user's choosing, independent of what chat uses.
    memory_llm_provider_id: str | None = None
    memory_llm_model: str | None = None
    memory_embed_mode: MemoryEmbedMode | None = None
    memory_embed_provider_id: str | None = None
    memory_embed_model: str | None = None
    memory_recall_top_k: int | None = None

    # Global auto-attach masters — projects can override per-scope.
    global_mcp_auto_attach: bool | None = None
    global_skill_auto_attach: bool | None = None
