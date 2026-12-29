"""Decision profiles and persisted defaults, shared by every SDK interface."""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path

from ms_agent.utils.json_store import json_transaction, read_json

DEFAULTS = {
    'protocol': 'systemone',
    'policy_version': 'v1',
    'context': {
        'enabled': True,
        'trigger_ratio': 0.85,
        'target_ratio': 0.65,
        'keep_probability_max': 0.05,
        'protect_recent_groups': 2,
        'max_decision_requests': 12,
        'decision_timeout_seconds': 5,
        'summary_max_chunks': 4
    },
    'supervision': {
        'enabled': True,
        'intervention_threshold': 0.95,
        'max_process_checks': 6,
        'max_finish_checks': 2,
        'max_reflections': 2,
        'max_finish_corrections': 1,
        'cooldown_tool_rounds': 3,
        'decision_timeout_seconds': 2
    },
}


def mode(value):
    if value not in ('standard', 'decision'):
        raise ValueError('Unknown execution mode')
    return value


def profile(value: dict) -> dict:
    result = deepcopy(DEFAULTS)
    for key in ('provider', 'model', 'base_url', 'protocol', 'policy_version'):
        if key in value:
            result[key] = value[key]
    from ms_agent.decision.protocols import PROTOCOLS
    from ms_agent.decision.types import contains_credential
    for key in ('provider', 'model', 'base_url'):
        field = result.get(key)
        if field is not None and (not isinstance(field, str) or contains_credential(field)):
            raise ValueError(f'Invalid decision {key}')
    if result['protocol'] not in PROTOCOLS or result['policy_version'] not in ('v1', 'v2'):
        raise ValueError('Unsupported decision protocol or policy version')
    if result.get('base_url'):
        from urllib.parse import urlsplit
        parsed = urlsplit(result['base_url'])
        if (parsed.scheme not in ('http', 'https') or not parsed.hostname
                or parsed.username or parsed.password or parsed.query
                or parsed.fragment):
            raise ValueError('Invalid decision endpoint')
    for section in ('context', 'supervision'):
        options = value.get(section) or {}
        if set(options) - set(DEFAULTS[section]):
            raise ValueError(f'Unknown {section} decision option')
        result[section].update(options)
        for key, val in result[section].items():
            if key == 'enabled':
                if not isinstance(val, bool):
                    raise ValueError('Decision enabled must be boolean')
            elif isinstance(val, bool) or not isinstance(
                    val, (float, int)) or not 0 <= val <= 100:
                raise ValueError(f'Invalid decision option: {key}')
        for key, val in result[section].items():
            if key.startswith('max_') or key in ('protect_recent_groups',
                                                 'cooldown_tool_rounds',
                                                 'summary_max_chunks'):
                if not isinstance(val, int) or val < 1:
                    raise ValueError(
                        f'Decision option must be a positive integer: {key}')
    context = result['context']
    if not 0 < context['target_ratio'] < context['trigger_ratio'] < 1:
        raise ValueError('Decision context target must be below its trigger')
    if not 0 <= context['keep_probability_max'] <= 0.5:
        raise ValueError('Invalid keep probability threshold')
    if not 0.5 <= result['supervision']['intervention_threshold'] <= 1:
        raise ValueError('Invalid intervention threshold')
    if result['policy_version'] == 'v2':
        result.update(_v2_options(value))
    elif 'retrieval' in value or 'routing' in value:
        raise ValueError('Semantic tools and routing require policy_version v2')
    if not (context['enabled'] or result['supervision']['enabled']
            or result.get('retrieval', {}).get('enabled')
            or result.get('routing', {}).get('enabled')):
        raise ValueError('Decision mode needs at least one enabled capability')
    return result


def _v2_options(value):
    from ms_agent.decision.policy import RETRIEVAL_DEFAULTS, ROUTING_DEFAULTS
    result = {}
    bounds = {
        'concurrency': (1, 32), 'timeout_seconds': (1, 30),
        'budget_seconds': (1, 120), 'max_candidates': (1, 512),
        'search_candidates': (1, 512),
        'max_files': (1, 2000), 'window_chars': (1000, 20000),
        'max_input_chars': (1000, 40000), 'context_limit': (0, 2_000_000),
    }
    for name, defaults in (('retrieval', RETRIEVAL_DEFAULTS),
                           ('routing', ROUTING_DEFAULTS)):
        options = value.get(name) or {}
        if not isinstance(options, dict) or set(options) - set(defaults):
            raise ValueError(f'Unknown {name} option')
        merged = {**defaults, **options}
        for key, entry in merged.items():
            strategies = {'selection_delivery': ('legacy', 'compact'),
                          'search_strategy': ('legacy', 'cascade'),
                          'history_strategy': ('legacy', 'constraints')}
            if key in strategies:
                valid = entry in strategies[key]
            elif isinstance(defaults[key], bool):
                valid = type(entry) is bool
            elif key in bounds:
                valid = type(entry) is int and bounds[key][0] <= entry <= bounds[key][1]
            elif key.endswith('threshold'):
                valid = type(entry) in (float, int) and 0 <= entry <= 1
            else:
                valid = isinstance(entry, str) and len(entry) <= 2000
            if not valid:
                raise ValueError(f'Invalid {name} option: {key}')
        result[name] = merged
    if result['retrieval']['reject_threshold'] >= result['retrieval']['match_threshold']:
        raise ValueError('Reject threshold must be below match threshold')
    if result['routing']['enabled'] and not all(result['routing'][key]
            for key in ('economy_provider', 'economy_model')):
        raise ValueError('Configure an economy provider and model for routing')
    return result


class DecisionSettings:

    def __init__(self, directory):
        self.path = Path(directory).expanduser() / 'settings.json'

    def get(self):
        data = read_json(self.path)
        return {
            'default_execution_mode':
            mode(data.get('default_execution_mode', 'standard')),
            'decision':
            deepcopy(data.get('decision') or {})
        }

    def update(self, *, default_execution_mode=None, decision=None,
               allow_unconfigured=False):
        from functools import partial
        from ms_agent.config.secrets import write_managed_config
        writer = partial(write_managed_config, home=self.path.parent)
        with json_transaction(self.path, writer=writer) as data:
            if decision is not None:
                candidate = profile(decision)
                if allow_unconfigured and not candidate.get('provider'):
                    # WebUI may save individual fields before picking a provider.
                    # Never leave new sessions pinned to an unusable profile.
                    data['default_execution_mode'] = 'standard'
                else:
                    self.snapshot(data=data, value=candidate)
                data['decision'] = candidate
            if default_execution_mode is not None:
                mode(default_execution_mode)
                if default_execution_mode == 'decision':
                    self.snapshot(data=data)
                data['default_execution_mode'] = default_execution_mode
        return self.get()

    def snapshot(self, *, data=None, value=None):
        from ms_agent.config.model_settings import resolve_model_settings
        data = read_json(self.path) if data is None else data
        cfg = profile(
            value if value is not None else data.get('decision') or {})
        if not cfg.get('provider') or not cfg.get('model'):
            raise ValueError('Configure a decision provider and model first')
        resolved = resolve_model_settings(data, cfg['provider'], cfg['model'])
        cfg['base_url'] = self._provider_endpoint(cfg, resolved)
        return profile(cfg)

    @staticmethod
    def _provider_endpoint(cfg, resolved):
        # Keys rotate independently of session snapshots. Never attach a
        # current key to an old endpoint, even under the same provider ID.
        endpoint = resolved.get('base_url')
        if not resolved.get('api_key') or not endpoint:
            raise ValueError(
                'Configure the decision provider endpoint and credentials first'
            )
        if (cfg.get('base_url') and
                cfg['base_url'].rstrip('/') != endpoint.rstrip('/')):
            raise ValueError('Decision endpoint differs from the current provider')
        return endpoint

    def client(self, snapshot):
        from ms_agent.config.model_settings import resolve_model_settings
        from ms_agent.decision.client import DecisionHTTPClient, SystemOneClient
        from ms_agent.config.secrets import resolve_secret
        cfg = profile(snapshot)
        resolved = resolve_model_settings(
            read_json(self.path), cfg['provider'], cfg['model'])
        kwargs = dict(
            base_url=self._provider_endpoint(cfg, resolved),
            api_key=resolve_secret(resolved.get('api_key', ''), home=self.path.parent),
            model=cfg['model'])
        if cfg['protocol'] == 'systemone':
            return SystemOneClient(**kwargs)
        return DecisionHTTPClient(protocol=cfg['protocol'], **kwargs)
