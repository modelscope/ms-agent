"""Version-two defaults; old session profiles keep their original capabilities."""
RETRIEVAL_DEFAULTS = {
    'enabled': True, 'concurrency': 8, 'timeout_seconds': 10,
    'budget_seconds': 45, 'max_candidates': 128, 'search_candidates': 48, 'max_files': 200,
    'window_chars': 8000, 'match_threshold': 0.65,
    'reject_threshold': 0.10,
    # Promote each independently only after fixed-model end-to-end comparisons.
    'selection_delivery': 'legacy', 'search_strategy': 'legacy',
    'history_strategy': 'legacy', 'task_hint': False,
}

ROUTING_DEFAULTS = {
    'enabled': False, 'economy_provider': '', 'economy_model': '',
    'economy_description': 'Bounded lookup, classification and straightforward small changes '
                           'with clear acceptance criteria.',
    'default_description': 'Open-ended investigation, ambiguous requirements, '
                           'architecture, difficult debugging and uncertain tasks.',
    'threshold': 0.75, 'timeout_seconds': 5, 'max_input_chars': 12000,
    'context_limit': 0, 'supports_tools': False, 'supports_images': False,
}
