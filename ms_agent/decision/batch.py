"""Bounded, cancellable judgments shared by semantic tools.

Every input keeps its position, including failures. Provider errors never become
negative judgments. The owner closes the client after all tool work has stopped.
"""
import asyncio
import time

from .types import DecisionError, DecisionRequest


class DecisionBatchRunner:

    def __init__(self, client, *, concurrency=8, timeout=10, emit=None):
        self.client = client
        self.limiter = asyncio.Semaphore(concurrency)
        self.timeout = timeout
        self.emit = emit

    async def run(self, items, question, *, budget_seconds=45):
        requests = [DecisionRequest(state={'material': item},
                                    questions={'result': question}) for item in items]
        results, usage = await self.run_requests(requests, budget_seconds=budget_seconds)
        for result in results:
            if result['status'] == 'processed':
                result['answer'] = result.pop('answers')['result']
        return results, usage

    async def run_requests(self, requests, *, budget_seconds=45):
        """Multiple questions may concern ONE source; unrelated records stay separate."""
        results = [{'status': 'unprocessed', 'reason': 'budget_exhausted'}
                   for _ in requests]
        usage = []
        attempted = 0
        started = time.monotonic()

        async def judge(index, request):
            nonlocal attempted
            async with self.limiter:
                attempted += 1
                try:
                    response = await self.client.decide(
                        request,
                        timeout=self.timeout)
                    results[index] = {'status': 'processed',
                                      'answers': response.answers}
                    usage.append(response.usage)
                    if self.emit:
                        self.emit({'phase': 'retrieval', 'action': 'judged',
                                   'model': response.model,
                                   'elapsed_ms': response.elapsed_ms,
                                   'usage': response.usage})
                except DecisionError:
                    results[index] = {'status': 'unprocessed',
                                      'reason': 'decision_unavailable'}

        tasks = [asyncio.create_task(judge(i, request)) for i, request in enumerate(requests)] if budget_seconds > 0 else []
        try:
            if tasks:
                _, pending = await asyncio.wait(tasks, timeout=budget_seconds)
                for task in pending:
                    task.cancel()
                # Retrieve exceptions and wait for transports to cancel before
                # the caller can close the shared client.
                completed = await asyncio.gather(*tasks, return_exceptions=True)
                for outcome in completed:
                    if isinstance(outcome, Exception):
                        raise outcome
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        return results, {'requests': attempted, 'completed_requests': len(usage),
                         'unprocessed': sum(r['status'] == 'unprocessed'
                                            for r in results),
                         'input_tokens': sum(u.get('input_tokens', 0)
                                             for u in usage),
                         'usage_complete': len(usage) == attempted and all(
                             'input_tokens' in u for u in usage),
                         'elapsed_ms': round((time.monotonic() - started) * 1000)}
