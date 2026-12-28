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

The SDK checks the budget before each model request, including after a tool returns. For tables, it accounts for short fields and numbers in the new result. The same turn may trigger compaction more than once. The latest tool call and its results stay together. If there is no eligible history or summarization fails, the turn continues with the original context when it still fits. An explicit local limit can stop the turn before sending.

## Input and output budgets

The SDK uses the smallest valid context limit from model metadata, `llm.context_limit`, `compaction.context_limit` and `session_log.context_limit`. With no known limit, it plans compaction against a provisional 200,000 tokens. The WebUI marks this value with `~`. Only an explicit total window in a provider rejection can refine this fallback for the same running agent, deployment and reasoning mode. A successful retry or an input-only limit does not establish the total window.

Explicit `max_tokens`, `max_completion_tokens` and `max_output_tokens` take precedence. Otherwise the SDK uses the model's published output limit, reducing it only when the available space is smaller. When the SDK needs to supply a limit and the model has no published output limit, it uses 32,000 tokens as the fallback. OpenAI-compatible endpoints with unknown context and output limits keep their server defaults.

Compaction planning uses a separate reserve. Without an explicit output limit, the SDK reserves the smallest of 8,192 tokens, the published output limit (if available) and one eighth of the window.

Automatic compaction starts at the earlier of the configured threshold and the input budget. The latter accounts for both the model input limit and the space reserved for output. A valid legacy `reserved_buffer` overrides the ratio. The SDK enforces user limits before sending. With only an estimate and no configured cap, the service can accept long inputs that the local estimate would reject. If the service explicitly rejects the context before returning any output, automatic compaction may retry once after it has shortened the history.

For example, a 2,000-token window normally reserves 250 tokens for output, leaving at most 1,750 for input. Automatic compaction starts at 1,700 by default. If the system prompt and tool definitions alone exceed 1,750 tokens, even a greeting will fail. Increase the window, disable unused tools or shorten the system prompt.

## Context estimates

Session compaction and legacy `ContextCompressor` share local budget estimates. Without a usable usage anchor, they estimate readable text, tool schemas, and media references. Images use a media allowance, not base64 string length; an attachment and its inline representation are not counted twice.

For a matching model, deployment, tool schema and message prefix, the SDK uses the final complete request's input plus output and estimates only subsequent additions. Changed or missing evidence falls back to a local estimate. The WebUI keeps the last completed total while the next turn runs, including after a reload. A new conversation, model switch, settings change or completed manual compaction needs a fresh response. Cache and reasoning tokens count once. For continuations the ring uses the final call only.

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
