from examples.capability.decision_model.summarize_eval import estimate_cost


def test_cached_input_and_reasoning_are_not_double_counted():
    record = {'model': 'test', 'protocol': 'openai', 'usage_available': True,
              'usage': {'prompt_tokens': 1000, 'cached_tokens': 800,
                        'completion_tokens': 100, 'reasoning_tokens': 80}}
    prices = {'currency': 'CNY', 'models': {'test': {
        'input': 2, 'cache_read': .04, 'output': 8}}}
    assert estimate_cost([record], prices)['total'] == .001232


def test_unknown_prices_and_missing_usage_are_not_free():
    record = {'model': 'test', 'protocol': 'openai', 'usage_available': True,
              'usage': {'prompt_tokens': 1000}}
    assert estimate_cost([record], {})['total'] is None
    record['usage_available'] = False
    assert estimate_cost([record], {'models': {'test': {
        'input': 0, 'output': 0}}})['total'] is None


def test_explicit_zero_price_and_unsupported_cache_creation():
    record = {'model': 'test', 'protocol': 'systemone', 'usage_available': True,
              'usage': {'prompt_tokens': 1000}}
    prices = {'models': {'test': {'input': 0, 'output': 0}}}
    assert estimate_cost([record], prices)['total'] == 0
    record['usage']['cache_creation_input_tokens'] = 500
    assert estimate_cost([record], prices)['total'] is None
