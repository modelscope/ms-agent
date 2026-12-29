# Decision mode (experimental)

Decision mode uses a separate model to check for stalled work, verify claims against tool results and decide which outputs to keep as the context window fills up. The chat model still calls tools and writes the reply. Existing tool permissions still apply.

For example, an agent might run the tests successfully, then edit the code again. If the draft reply says the latest version passed, MS-Agent can use the order of those events to ask the chat model to check again.

Short conversations usually need no decision calls. On longer tasks, extra calls, summaries and reads can affect latency and prefix cache reuse. To compare modes, use the same task and chat model and record accuracy, elapsed time and cost separately.

## Enable Decision mode in WebUI

1. In **Settings → Models**, [configure a provider](../user-guide/model-settings.md) that offers a decision endpoint.
2. Open **Settings → Personalization → Decision model**. Select the provider and protocol, then enter the model name and press Enter. For Bailian, choose **System One** and enter `decision-model`.
3. Start a new chat and select **Decision** above the composer before sending your first message. Use the model selector in the composer to choose the chat model.

WebUI remembers your choice for new chats. Opening a past chat leaves this default unchanged. Clearing the decision provider resets the default to **Standard**.

The server locks the mode and decision settings when it accepts the first run, even if the run fails or you cancel it. Forks inherit the original chat's settings. To switch modes, start a new chat.

### What the decision provider receives

MS-Agent may send task instructions, tool arguments, tool results and draft replies to the decision provider. During compaction, a request can include a tool's entire output.

WebUI enables semantic tools on first setup. These tools also send queries, file paths and candidate content. Turning off **Enable semantic search and material selection** still allows calls for execution checks and compaction. **Choose Standard if you cannot share task data with the decision provider.**

The built-in client blocks text requests when it detects credentials. Semantic tools exclude common credential files and skip files that appear to contain secrets. Remove sensitive information from your inputs, especially images. Session logs and result files in the workspace can retain source text.

## SDK configuration

Configure a provider in WebUI or through `ModelSettingsManager`. Add the following to your agent's YAML file, replacing `my-provider` with the provider ID in `MS_AGENT_HOME/settings.json`. Keep your existing `llm` settings and make sure session logging is enabled (`session_log.enabled: true`).

```yaml
execution:
  mode: decision
decision:
  provider: my-provider
  model: decision-model
  protocol: systemone
  policy_version: v2
```

Policy `v2` enables execution checks, context screening and semantic tools by default. If you omit `policy_version`, the SDK uses `v1`, which supports only the first two features. Changing the model name does not upgrade the policy.

You can turn off individual features.

- `decision.retrieval.enabled: false` disables semantic tools (v2 only).
- `decision.supervision.enabled: false` disables execution checks.
- `decision.context.enabled: false` skips screening and goes straight to summarization during automatic compaction.
- `compaction.enabled: false` disables automatic compaction. You can still compact a conversation manually.

The CLI and TUI ignore the WebUI default. The TUI runs a resumed chat in Standard mode without changing its saved decision settings. If the first turn runs in the TUI before the chat has saved any decision settings, that chat and its forks resume in Standard mode.

## Execution checks

MS-Agent only checks tasks that use tools. When it asks the chat model to verify a claim or reconsider an action, it includes references to tool results or short excerpts.

**During execution**, two consecutive rounds with the same failure can trigger a check. So can three rounds with the same action, identical results or consecutive errors. Parallel calls count as one round. By default, MS-Agent runs up to six checks per task and sends up to two reminders at least three rounds apart.

**Before replying**, MS-Agent asks the decision model whether the draft contradicts tool results, claims that unfinished work is complete or cites a check that predates a later edit. MS-Agent skips this check if there is too little evidence or the draft exceeds 10,000 characters. By default, it checks up to two drafts per task and can request one correction.

At least one issue must score at or above `decision.supervision.intervention_threshold` (default 0.95) to trigger a reminder. A timeout (two seconds by default) counts against the check limit only. MS-Agent discards stale results if you cancel the task or change the instructions.

## Context compaction

Compaction changes what the chat model sees on its next call. The full tool output stays in the session log. The chat model can use `context---context_read` with a reference of the form `ctx:<original sequence>:<tool call ID>` to read up to 8,000 characters per page.

### When compaction starts

By default, MS-Agent attempts automatic compaction at 85% of the context window. For a 256,000-token window, that is 217,600 tokens. A lower session threshold or a smaller input budget after reserving output space takes precedence. See [Context management](context.md) for the calculation.

`decision.context.trigger_ratio` controls when to start. `decision.context.target_ratio` sets the target size after compaction, normally 65% of the available input budget. An earlier session threshold can also lower the target.

### When the chat model generates a summary

MS-Agent keeps system instructions, user requirements, the two most recent rounds of tool calls, unresolved errors, images and signed messages. The decision model evaluates which of the remaining tool outputs the chat model still needs in full.

If an output's retention score is at or below `decision.context.keep_probability_max` (default 0.05), MS-Agent replaces it with a preview and a source reference. For example, if a log contains hundreds of heartbeat entries in the same numeric format and one error, the preview shows the error first, followed by the first and last heartbeat entries. If a judgment fails, that output stays intact during screening.

If the result fits the target, MS-Agent skips summarization. Otherwise the chat model summarizes the original material with the current task in mind, using up to four calls by default. If the input still exceeds its limit after all eligible outputs have been checked, the summary may include a few lines from the original sources. Manual compaction goes straight to summarization.

### Looking up records by ID or symbol

If you need the quantities for two orders in reports the agent has already read, MS-Agent can look up the order IDs locally and ask the decision model whether the matching rows answer the question. It falls back to regular screening if an ID is missing, appears more than once or occurs in another record, or if the request requires a calculation across the table.

MS-Agent only tries this before the first tool call of a new turn. At least 100,000 characters of older output must be eligible for replacement, and the estimated context with excerpts must fit within 65% of the compaction target. Excerpt checks and screening share one five-second deadline by default, with at most 12 requests and up to five in flight.

### Failed or cancelled compaction

MS-Agent uses the new context only if it is shorter, tool calls still match their results and the conversation has not changed in the meantime. Cancelling compaction leaves the previous context intact. If memory extraction fails, MS-Agent can retry it during a later compaction.

Pages retrieved from the log normally stay visible. If the input limit leaves no room for even a minimal summary, MS-Agent can verify the source of an older page and fold it again. If the protected content still exceeds the input limit, the task stops and reports the reason.

## Semantic search and material selection

The choice of tool depends on whether you already know which records to examine.

- `semantic_find` locates code or documents by description. For example, set `path` to `src` and ask where the application limits request body size. The tool ranks passages by file path and keywords, then checks their relevance. Use grep when you know the function name.
- `select_materials` checks each record in a collection. For example, set `source` to `tickets.jsonl` and `instruction` to “Find tickets still awaiting a refund.” Supply `labels` to classify tickets by refund reason. Use a script for exact counts or date comparisons.

Both tools require the local filesystem tool and respect workspace boundaries and read permissions. Directory searches use ripgrep (`rg`) and its ignore rules. If you specify a file directly, MS-Agent checks the path, permissions and contents. Do not rely on `.gitignore` for access control.

### Inspect results

Expand the tool card and select **View details** or **View all** to check the source file and line numbers. For large results, `artifact_path` points to the full JSON file under `.ms_agent/artifacts/semantic/` in the workspace. Older text results require Web Crypto for verification. If the browser cannot verify a file, WebUI shows only the preview.

| Status | Default interpretation |
| --- | --- |
| `matched` | The score is at least 0.65. For classification, the tool assigned a label. |
| `not_matched` | The score is below 0.10. |
| `uncertain` | The score is at least 0.10 but below 0.65, or the record was truncated. Review the source. |
| `unprocessed` | The tool could not evaluate the item, for example because a request timed out or the item limit was reached. |

A `coverage` value of `complete` applies only to the candidates the tool found. By default, `semantic_find` evaluates up to 48 passages and `select_materials` evaluates up to 128 records.

Adjust the limits under `decision.retrieval`. Search uses the lower of `search_candidates` and `max_candidates`. Selection uses `max_candidates`. By default, each tool call allows up to eight concurrent decision requests (`concurrency`) within 45 seconds (`budget_seconds`).

To investigate refund delays, the agent can first use `select_materials` to find the refund tickets, then search just those tickets with `semantic_find`. Pass the record IDs (such as `tickets.jsonl:T01`) in the `ids` argument. Both calls must use the same source and format.

Use `format="history"` for Markdown transcripts with speaker headings or JSONL files with one message per line. Before relying on an earlier instruction, check whether the user later changed or withdrew it.

### Optional strategies

The following options under `decision.retrieval` default to `legacy`.

- `search_strategy: cascade` narrows large searches using filenames and short excerpts before checking full passages.
- `history_strategy: constraints` lists user instructions in chronological order and flags possible changes. Use `format="history"` and `topics` to check several questions independently.
- `selection_delivery: compact` shows items awaiting review first and saves groups, assignments and sources in the JSON file.

With `compact`, the tool can return original IDs by group in `record_groups`. The input must be one JSONL or NDJSON file with a unique, nonempty string `id` for each record. WebUI shows **Download grouped IDs** only for a nonempty result that passes consistency checks and has no missing or pending records. The download reflects that tool call. Later corrections by the chat model are separate.

`task_hint` is off by default. If you enable it and name one relative directory or JSONL file, MS-Agent may send the current request to the decision model for a tool recommendation. This step does not read files or change permissions.

## Decision APIs

`DecisionHTTPClient` encodes a `DecisionRequest` according to `decision.protocol` and maps answers to a `DecisionResponse` by question ID. The OpenAI and Gemini adapters use the same path suffix but differ in authentication and request format.

- `systemone` sends `state` and `questions` to `/systemone` with a Bearer token.
- `openai_decisions` sends requests to `/decisions` with a Bearer token. The adapter puts the state in `input_json`, converts yes/no questions to `predicate` and supports up to 10 score levels.
- `gemini_decisions` sends requests to `/decisions` with the `x-goog-api-key` header. Text requests carry a serialized JSON string in `input`.

In this simplified System One request, `state` holds the test process exit code. The caller names the question `passed` in `questions`.

```json
{
  "model": "decision-model",
  "state": {"test_result": {"return_code": 1}},
  "questions": {
    "passed": {"type": "noul", "instructions": "Did the test pass?"}
  }
}
```

The response field `answers.passed` corresponds to `questions.passed`. For example, `{"type":"noul","noul":0.01}` gives a low score to the claim that the test passed. This score is uncalibrated. It does not measure the fraction of tests that passed.

A `choice` answer includes an option and a probability distribution. A `score` answer includes the distribution over levels and the expected score. The client treats refusals, missing answers and invalid scores as unavailable judgments.

For providers that support images, pass the bytes of a single PNG up to 4 MiB in the `image_png` field of `DecisionRequest`. The SDK does not capture the screen or operate the UI.

## Check the connection

Send a `POST` request to `/api/agent-settings/decision/test` on the WebUI backend. Substitute your provider ID, model and protocol in the request body.

```json
{
  "provider": "my-provider",
  "model": "decision-model",
  "protocol": "systemone"
}
```

This makes one live call with the saved credentials and may incur a charge. It leaves the defaults unchanged. A response with `data.ok` set to `true` means the provider returned a valid answer to the probe.

If only existing chats fail, check whether the provider address changed. Chats store the address and model settings. The key stays in provider settings. You can rotate the key at the same address. If the address changes, start a new chat. MS-Agent will not send the new key to the old address.

## Offline tests

Install the test dependencies and run these commands from the repository root.

```bash
python -m pytest -q tests/decision/
uv run --project webui/backend pytest -q webui/backend/tests/test_decision_mode.py
```
