# Context management

Context is the message window sent to the model for the current call, not the complete session record or long-term memory. `ContextAssembler` builds a visible window from `SessionLog` and applies strategies in order. Original messages remain in the log.

## How compaction works

```{mermaid}
flowchart TD
  A[Complete session log] --> B[Select visible window]
  B --> C[Optional tool-output pruning]
  C --> D[Summarize history]
  D --> E{Compaction occurred?}
  E -->|Yes| F[Append view and event]
  F --> G[Advance visible boundary]
  E -->|No| H[Convert to model messages]
  G --> H
```

Pruning reduces older large tool results; summarization uses a model to condense history. Compacted views and metadata are appended to the log and survive restarts. Summaries can lose detail: an intact log does not mean the model sees everything in every call.

## Configure built-in strategies

```yaml
session_log:
  enabled: true
compaction:
  enabled: true
  context_limit: 128000
  compression_ratio: 0.85
  strategies:
    - name: tool_output_pruner
      enabled: true
      prune_protect: 40000
    - name: summary_compactor
      enabled: true
```

Summarization is the default strategy. Tool-output pruning is opt-in because it can remove unique evidence. Automatic compaction normally starts at 85% of the effective window; input limits and output reservation can trigger it earlier. `compaction.enabled: false` disables automatic maintenance, not recording, hard-budget checks, or explicit manual compaction.

The SDK checks the budget before each model request, including after a tool returns. For tables, it accounts for short fields and numbers in the new result. The same turn may trigger compaction more than once. The latest tool call and its results stay together. If there is no eligible history or summarization fails, the turn continues with the original context when it still fits. Otherwise the turn stops before the next model request.

## Input and output budgets

The effective window takes the smallest valid cap from model metadata, `llm.context_limit`, and legacy `compaction.context_limit` / `session_log.context_limit`. When none is known, it falls back to 128000. A manual cap can tighten a known window, not enlarge what the service supports.

Output reservation follows the final request's `max_tokens`, `max_completion_tokens`, or `max_output_tokens`. Without an explicit value, the default is bounded by 8192, the model's output limit, and one eighth of the window. The hard input limit is the smaller of the model input limit and the window minus the reserve, floored at zero. Automatic compaction starts at or above the threshold, which cannot exceed this limit. A legacy `reserved_buffer` between zero and the window size (exclusive of the latter) replaces the ratio threshold with the window minus that buffer. Out-of-range buffers fall back to the ratio.

For example, a 2,000-token window normally reserves 250 tokens for output, leaving at most 1,750 for input. Automatic compaction starts at 1,700 by default. If the system prompt and tool definitions alone exceed 1,750 tokens, even a greeting will fail. Increase the window, disable unused tools or shorten the system prompt.

## Context estimates

Session compaction and legacy `ContextCompressor` share local budget estimates. Without a usable usage anchor, they estimate readable text, tool schemas, and media references. Images use a media allowance, not base64 string length; an attachment and its inline representation are not counted twice.

API usage anchors apply to the historical request they describe; later messages and images still add to the estimate. Replaced prompts, media, or pruned outputs cannot reuse invalidated usage as the new window size. Original usage remains available for cost records. The ring uses the input and output counts from the current model’s latest complete response. Cache and reasoning tokens are counted once. After a model switch, settings change or compression, the percentage stays blank until a new request reports usage. For continuations the ring uses the final call only. If no complete usage is reported, the ring stays blank. The SDK still checks the cost of new input and protected content before sending.

The SDK distributes the reported input count in proportion to local estimates and counts output as conversation. It lists custom instructions and the skill catalog separately only when they match the system prompt for that request. For continuations, only the total is shown. These display estimates do not affect billing or compression decisions.

Text summaries omit image pixels and explicitly note the omission. They are not substitutes for image evidence; protected latest-image inputs must remain intact.

## Implement a strategy object

A strategy follows the `ViewStrategy` contract: `name` and `apply()`. This minimal example preserves the window and tests the extension contract without model calls:

```python
from copy import deepcopy
from ms_agent.session.context_assembler import ViewStrategy

class KeepWindow:
    name = 'keep_window'

    def apply(self, visible, all_msgs, config):
        return deepcopy(visible), None

assert isinstance(KeepWindow(), ViewStrategy)
```

Pass objects to `ContextAssembler(session_log, strategies=[...])`. Returning compaction metadata asks the assembler to record the event and persist the new window. Do not mutate `all_msgs` or remove tool calls while leaving orphaned results.

**The YAML factory currently recognizes only `tool_output_pruner` and `summary_compactor`.** A new name does not automatically import an implementation. Custom objects must be connected at a programming integration point.

## Memory and manual compaction

Automatic compaction, SDK `/compact`, and the WebUI button share `LLMAgent.compact_context()`. Manual compaction runs at an input boundary without adding a user message or invoking the main conversation response. The WebUI context menu and backend require all of the following. The SDK command remains available for explicit requests.

- The session is idle and usage reaches 20% of the window, rounded up. Without reported usage, the SDK uses the current budget internally to decide whether to allow compaction. A lower hard input limit or enabled automatic threshold takes precedence.
- At least 128 tokens of earlier messages are eligible. This excludes system instructions, media, the latest input, protected tool exchanges, previous summaries and error placeholders.
- More than 64 input tokens remain after tools and required content, leaving space for the summary and its instructions.

Summarization protects system messages, the latest input, and complete protected tool-call groups. A complete window and completion event are appended together; replay accepts only validated windows. Original history stays intact. Summary input can be split to fit the budget, and empty, truncated, or non-shrinking results do not replace the window.

With [memory](memory.md) enabled, long-term facts are extracted before committing compaction. Ordinary extraction failure retains old memory and retry sources while allowing a valid summary to commit. When transient input such as recalled memory pushes a previously small window over the threshold, the SDK counts the added cost and makes at most one additional automatic pass. Cancellation before commit keeps the previous window. A committed window survives interruptions during usage refresh.

## Failure and continuation

A failed summary preserves the original context. A strategy instance suppresses automatic retries of the same failure until the input or budget changes. You can retry explicitly. WebUI keeps compression results in the conversation. If the request exceeds the input limit, increase the window, disable unused tools or shorten the message, then send it again. Neither changing settings nor compressing context resends a message. SDK clients can still explicitly resume a pending request with `ResumeContext`.

Next: [Sessions](sessions.md), [Prompt assembly](prompts.md), [Storage](../development/storage.md). Implementation: `session/context_assembler.py`, `session/strategies/`, `llm/token_budget.py`, `LLMAgent._build_compaction_strategies()`.
