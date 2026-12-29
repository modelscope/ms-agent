"""Agent-settings adapter — default model (ModelSettingsManager) + memory
defaults (PersonalizationSettings) + auto-attach masters (sidecar)."""
from __future__ import annotations

from app.backends.ms_agent import model_link, sidecar
from app.backends.ms_agent.common import home
from app.backends.ms_agent.mapping import decode_model_id, encode_model_id
from app.backends.ms_agent.settings_store import settings_lock
from app.schemas.agent_settings import AgentSettings
from ms_agent.config.interaction_settings import InteractionSettings


def _ps():
    from ms_agent.personalization import PersonalizationSettings

    return PersonalizationSettings(global_dir=home())


async def test_decision_connection(provider: str, model: str, protocol: str = 'systemone') -> dict:
    """Explicit, tiny paid probe; never changes defaults or session profiles."""
    from app.backends.errors import BadRequest
    from ms_agent.config.decision import DecisionSettings
    from ms_agent.decision.types import DecisionError, DecisionRequest
    client = None
    try:
        settings = DecisionSettings(home())
        cfg = settings.snapshot(value={'provider': provider, 'model': model, 'protocol': protocol})
        client = settings.client(cfg)
        response = await client.decide(DecisionRequest(
            {'value': 2}, {'valid': {'type': 'noul', 'instructions': 'Is value equal to two?'}}), timeout=5)
        return {'ok': True, 'elapsed_ms': round(response.elapsed_ms), 'model': response.model or model}
    except (ValueError, DecisionError) as exc:
        raise BadRequest(str(exc)) from None
    finally:
        if client is not None:
            await client.aclose()


def get_settings() -> AgentSettings:
    # default_model_id is a base64 Model.id (provider+name), matching /api/models
    # so the frontend can highlight the selected model.
    with settings_lock():
        provider, model = model_link.active_model()
        default_model_id = encode_model_id(provider, model) if (provider and model) else None
        cfg = _ps().load()
    backend = cfg.memory_backend if cfg.memory_backend in ("file", "vector") else "file"
    mem_cfg = sidecar.get("agent_settings", "memory_models", {}) or {}
    embed_mode = mem_cfg.get("embed_mode")
    from ms_agent.config.decision import DecisionSettings
    decisions = DecisionSettings(home())
    selection = decisions.get()
    decision = selection['decision']
    try:
        decisions.snapshot()
        available = True
    except ValueError:
        available = False
    return AgentSettings(
        default_execution_mode=selection['default_execution_mode'],
        decision_provider_id=decision.get('provider'),
        decision_model=decision.get('model'),
        decision_protocol=decision.get('protocol', 'systemone'),
        decision_available=available,
        # Only an empty WebUI profile defaults to enabled. Existing SDK v1
        # profiles have no retrieval section and must remain opt-in.
        decision_tools_enabled=not decision or (
            decision.get('policy_version') == 'v2' and decision.get('retrieval', {}).get('enabled', True)),
        follow_up_behavior=InteractionSettings(home()).get(),
        default_provider_id=provider,
        default_model_id=default_model_id,
        default_memory_enabled=bool(cfg.memory_enabled),
        default_memory_backend=backend,
        memory_llm_provider_id=mem_cfg.get("llm_provider_id"),
        memory_llm_model=mem_cfg.get("llm_model"),
        memory_embed_mode=embed_mode if embed_mode in ("provider", "local") else "provider",
        memory_embed_provider_id=mem_cfg.get("embed_provider_id"),
        memory_embed_model=mem_cfg.get("embed_model"),
        memory_recall_top_k=mem_cfg.get("recall_top_k"),
        global_mcp_auto_attach=sidecar.get("agent_settings", "global_mcp_auto_attach", True),
        global_skill_auto_attach=sidecar.get("agent_settings", "global_skill_auto_attach", True),
    )


# Bool / enum switches have no separate "clear" value. JSON null is the same
# as omitting the field: leave the stored setting alone. Optional string pins
# (memory_llm_model and the other memory_* fields) still treat null as clear.
_NULL_MEANS_UNCHANGED = frozenset({
    "follow_up_behavior",
    "default_memory_enabled",
    "default_memory_backend",
    "global_mcp_auto_attach",
    "global_skill_auto_attach",
})


def update_settings(body: AgentSettings) -> AgentSettings:
    from app.backends.errors import BadRequest
    from ms_agent.utils.json_store import json_transaction
    from pathlib import Path

    patch = body.model_dump(exclude_unset=True)
    for key in list(patch):
        if key in _NULL_MEANS_UNCHANGED and patch[key] is None:
            del patch[key]
    with settings_lock():
        from ms_agent.config.decision import DecisionSettings
        decisions = DecisionSettings(home())
        decision_keys = ('decision_provider_id', 'decision_model', 'decision_protocol',
                         'decision_tools_enabled')
        if any(key in patch for key in ('default_execution_mode', *decision_keys)):
            cfg = decisions.get()['decision']
            first_setup = not cfg
            if 'decision_provider_id' in patch:
                cfg['provider'] = patch['decision_provider_id']
                cfg.pop('base_url', None)
            if 'decision_model' in patch:
                cfg['model'] = patch['decision_model']
            if 'decision_protocol' in patch:
                cfg['protocol'] = patch['decision_protocol']
            if any(key in patch for key in decision_keys):
                if not cfg.get('model'):
                    cfg['model'] = {'openai_decisions': 'gpt-6-luna',
                                    'gemini_decisions': 'gemini-decision-2'}.get(
                                        cfg.get('protocol'), 'decision-model')
                enabled = patch.get('decision_tools_enabled')
                if first_setup or enabled is not None:
                    cfg['policy_version'] = 'v2'
                    cfg.setdefault('retrieval', {})['enabled'] = (
                        True if enabled is None else enabled)
            try:
                decisions.update(default_execution_mode=patch.get('default_execution_mode'),
                                 decision=cfg if any(k in patch for k in decision_keys) else None,
                                 allow_unconfigured=True)
            except ValueError as exc:
                raise BadRequest(str(exc)) from None
        if 'follow_up_behavior' in patch:
            InteractionSettings(home()).update(patch['follow_up_behavior'])
        if "default_model_id" in patch:
            if body.default_model_id:
                try:
                    provider, model = decode_model_id(body.default_model_id)
                except (ValueError, TypeError):
                    raise BadRequest("Invalid model selection.") from None
                from app.backends.ms_agent.session_models import validate_selection
                if "default_provider_id" in patch and body.default_provider_id not in (None, provider):
                    raise BadRequest("The selected model belongs to a different provider.")
                validate_selection(provider, model)
                model_link.set_active_model(provider, model)
            else:
                from functools import partial
                from ms_agent.config.secrets import write_managed_config
                with json_transaction(Path(home()) / "settings.json",
                                      writer=partial(write_managed_config, home=home())) as data:
                    model_link.preserve_legacy_credentials(data)
                    data.pop("default_model", None)
                    data["llm"] = {}
        elif "default_provider_id" in patch:
            provider, _ = model_link.active_model()
            if body.default_provider_id != provider:
                raise BadRequest("Select a model together with its provider.")

        personalization = {
            key.removeprefix("default_"): value
            for key, value in patch.items()
            if key in ("default_memory_enabled", "default_memory_backend")
        }
        if personalization:
            _ps().update(**personalization)
        for key in ("global_mcp_auto_attach", "global_skill_auto_attach"):
            if key in patch:
                sidecar.put("agent_settings", key, patch[key])
        memory = {key.removeprefix("memory_"): value for key, value in patch.items()
                  if key.startswith("memory_")}
        if memory:
            sidecar.merge("agent_settings", "memory_models", memory)
        return get_settings()
