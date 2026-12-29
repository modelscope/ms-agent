"""Bounded semantic checks; never replaces permissions or hard stop rules."""
from __future__ import annotations

from .evidence import digest, evidence
from .review import MAX_DRAFT_CHARS, receipt, review_request
from .types import DecisionError


class DecisionSupervisor:

    def __init__(self, client, options, log, emit=None, is_current=None):
        self.client, self.options, self.log = client, options, log
        self.emit = emit or (lambda event: None)
        self.is_current = is_current or (lambda: True)

    async def check(self,
                    *,
                    finishing: bool,
                    reply: str = '',
                    hard_stop=False,
                    visible_messages=None):
        if hard_stop or not self.options['enabled'] or not self.is_current():
            return None
        snapshot = evidence(self.log.records())
        if not snapshot.tools or not snapshot.covered:
            return None
        phase = 'finish' if finishing else 'process'
        history = [
            r for r in self.log.records()
            if r.get('_type') == 'decision_event' and r.get('task_id') ==
            snapshot.task_id and r.get('phase') == phase
        ]
        checks = [r for r in history if r.get('action') == 'requested']
        interventions = [r for r in history if r.get('action') == 'intervene']
        max_checks = self.options[
            'max_finish_checks' if finishing else 'max_process_checks']
        max_interventions = self.options[
            'max_finish_corrections' if finishing else 'max_reflections']
        if len(checks) >= max_checks:
            return None
        if not finishing:
            if not _stalled(snapshot):
                return None
            if interventions and snapshot.tool_round_count - interventions[
                    -1].get('tool_round_count',
                            0) < self.options['cooldown_tool_rounds']:
                return None
        if finishing and len(reply) > MAX_DRAFT_CHARS:
            if not any(h.get('reason') == 'draft_too_long' for h in history):
                self.log.record_decision({
                    'task_id': snapshot.task_id, 'phase': phase,
                    'action': 'skipped', 'reason': 'draft_too_long'
                })
            return None
        request = review_request(
            snapshot, finishing=finishing, reply=reply)
        if request is None:
            return None
        fingerprint = digest([phase, snapshot.task_id, request.state])
        # All attempts consume the hard request budget. A failed or stale
        # check cannot prove a draft was reviewed or consume a correction.
        if any(r.get('fingerprint') == fingerprint
               and r.get('action') in ('observe', 'intervene') for r in history):
            return None
        common = {
            'task_id': snapshot.task_id,
            'phase': phase,
            'fingerprint': fingerprint,
            'tool_count': len(snapshot.tools),
            'tool_round_count': snapshot.tool_round_count
        }
        self.log.record_decision({**common, 'action': 'requested'})
        try:
            answer = await self.client.decide(
                request,
                timeout=self.options['decision_timeout_seconds'])
        except DecisionError as exc:
            self.log.record_decision({
                **common, 'action': 'degraded',
                'reason': str(exc)
            })
            self.emit({
                'phase': phase,
                'action': 'degraded',
                'reason': str(exc)
            })
            return None
        # User steering, rollback or cancellation must not inject an old verdict.
        if not self.is_current():
            return None
        current = evidence(self.log.records())
        if (current.task_id != snapshot.task_id
                or current.state() != snapshot.state()):
            event = {
                **common, 'action': 'discarded', 'reason': 'state_changed',
                'usage': answer.usage, 'model': answer.model,
                'elapsed_ms': answer.elapsed_ms
            }
            self.log.record_decision(event)
            self.emit(event)
            return None
        scores = {k: v['noul'] for k, v in answer.answers.items()}
        reason = max(scores, key=scores.get)
        probability = scores[reason]
        act = (probability >= self.options['intervention_threshold']
               and len(interventions) < max_interventions)
        feedback = None
        if act:
            visible = None if visible_messages is None else {
                m.tool_call_id: digest(m.content)
                for m in visible_messages if m.role == 'tool'
                and getattr(m, 'tool_call_id', None)
                and isinstance(m.content, str)
            }
            feedback = receipt(request, snapshot, reason, visible)
        ids = [f['id'] for f in request.state['tool_results_in_time_order']]
        event = {
            **common, 'action': 'intervene' if act else 'observe',
            'probability': probability,
            'scores': scores,
            'reason': reason if act else 'no_action',
            'evidence_id': ids[0] if len(ids) == 1 else '',
            'evidence_ids': ids,
            'elapsed_ms': answer.elapsed_ms,
            'model': answer.model,
            'usage': answer.usage
        }
        self.log.record_decision(event)
        self.emit(event)
        return feedback


def _stalled(snapshot):
    # Tools issued together have not had a chance to react to each other.
    # Count independent rounds and avoid intervening on parallel calls.
    if snapshot.tool_round_count < 2:
        return False
    tail = snapshot.tools[-3:]
    if len({e['round_id'] for e in tail}) != len(tail):
        return False
    same_result = len({e['result_hash'] for e in tail}) == 1
    failures = all(e['status'] == 'error' for e in tail)
    if len(tail) == 2:
        return failures and same_result
    return (failures or same_result
            or len({e['action_key'] for e in tail}) == 1)
