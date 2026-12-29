# Decision mode (experimental)

Decision mode helps with long tasks that produce large tool outputs or require repeated verification. The main model plans the work, calls tools and writes the reply. At specific points, MS-Agent asks a separate decision model focused questions and uses its scores or choices to decide what to do next.

| Situation | How Decision mode helps |
| --- | --- |
| The draft says all tests passed, but the latest run shows failures. | Compare the draft with tool results and prompt the main model to investigate a clear contradiction. |
| After reading several large reports, you need to check two orders. | When context is nearly full, try keeping the matching lines and source references. Fall back to screening or summarization if the evidence is insufficient. |
| You need to locate a request size limit or group support tickets by cause. | The main model can use semantic tools to locate code or screen records. Expand a tool card to inspect the results and sources. |

The decision model cannot run commands or grant tool permissions. Short conversations usually need no decision calls. Extra judgments, reads, summaries and changes in prefix cache reuse can affect cost and latency.

## Enable it in WebUI

1. In **Settings → Models**, configure and enable a provider with a decision endpoint.
2. In **Settings → Personalization → Decision model**, choose the provider, protocol and model. For example, select **System One** and enter `decision-model` for Bailian. Selections save automatically. Press Enter or leave the field to save the model name.
3. Start a new chat and select **Decision** above the composer before sending a message. Choose the chat model separately in the composer.

An explicit mode selection becomes the default for new chats. Clearing the decision provider resets the default to Standard. The server locks the mode and policy when it accepts the first execution, even if that run later fails or is cancelled. Start a new chat to change modes. Restoring history leaves the default unchanged. Forks inherit the saved policy of their source conversation.

The session profile stores the provider address and model configuration. Credentials stay in provider settings. You can rotate keys at the same address. If you change the address, old sessions cannot send the new key to the old address. Start a new chat to use the new address.

### What goes to the decision provider

Execution checks may send the task, tool arguments, result excerpts and a draft reply. Context screening may send complete candidate tool outputs. Semantic tools also send search criteria, source identifiers and candidate content. **Disabling semantic tools still allows decision calls for review and context screening.** Choose Standard if the decision provider must not receive task data.

The built-in decision client checks outgoing text for recognizable credentials. Semantic tools also exclude common credential files and skip a file if its contents appear to contain a secret. These checks cannot detect all sensitive data, especially in images. Sanitize inputs first. Session logs and workspace result files may contain source text.

## SDK configuration

Configure a provider through WebUI or `ModelSettingsManager`. Replace `my-provider` with its ID in `MS_AGENT_HOME/settings.json`. For an agent constructed through the SDK, merge the following into the existing YAML and keep the current `llm` configuration.

```yaml
execution:
  mode: decision
decision:
  provider: my-provider
  model: decision-model
  protocol: systemone
  policy_version: v2
  retrieval:
    enabled: true
    search_candidates: 48
    max_candidates: 128
    concurrency: 8
    budget_seconds: 45
  context:
    enabled: true
    trigger_ratio: 0.85
    target_ratio: 0.65
    keep_probability_max: 0.05
  supervision:
    enabled: true
    intervention_threshold: 0.95
session_log:
  enabled: true
compaction:
  enabled: true
```

- Decision mode requires session logging. Set `compaction.enabled: false` to turn off automatic compaction while keeping execution checks. Setting only `decision.context.enabled: false` disables decision-based screening. Summarization remains available when compaction is enabled.
- WebUI enables both semantic tools on first setup. You can disable them in the same panel. The SDK defaults to `v1` when no policy version is specified. This version does not accept `retrieval` settings. Editing the model name on an existing v1 profile leaves semantic tools off.
- The CLI and TUI ignore the WebUI mode default. The TUI runs a resumed decision chat in Standard mode and preserves its saved profile. If the first turn of an empty chat runs in the TUI before a profile is saved, restores and forks use Standard.

## Semantic tools (v2)

Both tools require the local filesystem tool and respect workspace boundaries and read permissions. Directory discovery requires `rg` (ripgrep) and follows its ignore rules. For a file named explicitly, the tools check its path, permissions and contents directly. Do not rely on `.gitignore` to protect confidential files.

- **Locate code or evidence.** When the location is unknown, the main model can call `semantic_find(query="Where is request body size limited?", path="src")`. It ranks candidates by paths and keywords, then checks the relevance of passages. Prefer grep for exact symbols.
- **Screen a known collection.** The model can call `select_materials(source="tickets.jsonl", instruction="Find tickets still awaiting a refund")`. Supply `labels` to classify items. Use scripts for date comparisons and exact counts.

The model can use either tool alone or pass source-qualified IDs from one tool to the other's `ids` field with the same source and format. When using `format="history"` with role-headed Markdown or one JSONL record per turn, check later corrections, retractions and the user's original words.

By default, search evaluates up to 48 candidates and selection up to 128 items. The `max_candidates` limit also applies to search. The judgment phase of each tool call allows up to eight concurrent requests within a shared 45-second budget. Binary scores of at least 0.65 count as matches, scores below 0.10 count as non-matches and intermediate scores require review. In classification, `matched` means a label was assigned. Items without a valid judgment may be marked `unprocessed`.

Open the tool details to inspect sources, line ranges and judgments. Large results are stored as JSON under `.ms_agent/artifacts/semantic/` in the workspace and linked through `artifact_path`. Older text receipts need Web Crypto for verification. If verification is unavailable, only the preview is shown. Complete coverage applies to the enumerated candidates. Other implementations may still exist elsewhere in the repository.

### Optional tool strategies

Each option under `decision.retrieval` defaults to `legacy` and can be enabled independently.

| Option | Value | Behavior |
| --- | --- | --- |
| `selection_delivery` | `compact` | Show pending items first and save groups, assignments and sources in a full JSON result. |
| `search_strategy` | `cascade` | Evaluate filenames, short excerpts and full candidate windows in stages as needed. Verify small sets directly. |
| `history_strategy` | `constraints` | Order evidence chronologically and flag user instructions that may change earlier requirements. Use `format="history"` and `topics` to check several questions independently. |

With `compact`, the result file can include `record_groups` using original IDs when a single JSONL or NDJSON file has unique nonempty string IDs and no records are missing or pending review. WebUI offers a download only when it receives complete groups and verifies their consistency. Groups reflect the tool's judgment at the time of the call. The main model may correct the classification later.

The separate `task_hint: true` option lets the decision model suggest a tool when the user names one relative directory or JSONL file. It may send the current request to the decision provider. Hints are off by default and do not read files in advance or change permissions.

## Input and output

`DecisionHTTPClient` encodes a `DecisionRequest` for the selected protocol and maps answers back to a `DecisionResponse` by question ID. The table describes the adapters in MS-Agent. Check your provider's endpoint, model and account access. Identical path suffixes can require different payloads.

| `decision.protocol` | Path suffix | Request format |
| --- | --- | --- |
| `systemone` | `/systemone` | Send `state` and `questions` directly with Bearer authentication. |
| `openai_decisions` | `/decisions` | Use Bearer authentication, send state in `input_json`, map yes/no questions to `predicate` and allow up to 10 score levels. |
| `gemini_decisions` | `/decisions` | Use `x-goog-api-key` and serialize JSON into `input` for text requests. |

For example, a System One request can check a test result.

```json
{
  "model": "decision-model",
  "state": {"test_result": {"return_code": 1}},
  "questions": {
    "passed": {"type": "noul", "instructions": "Did the test pass?"}
  }
}
```

An answer of `answers.passed = {"type":"noul","noul":0.01}` gives a low score to the claim that the test passed. A `choice` answer includes an option and its distribution. A `score` answer includes a distribution over ordered levels and an expected score. These scores have not been calibrated by this project. A refusal, missing answer or invalid score makes the judgment unavailable.

For services that support images, pass one PNG of up to 4 MiB as bytes in `DecisionRequest(image_png=...)`. The SDK does not capture the screen or operate the UI. Check the image for sensitive content before sending it.

## Context reduction

Automatic compaction starts when input reaches the lowest of three thresholds. MS-Agent compares the full window multiplied by `trigger_ratio` with the session threshold and the input limit after reserving output. With a 256,000-token window, 4,096 tokens reserved for output and both ratios at 85%, the trigger is 217,600 tokens. Below that threshold, automatic compaction is skipped. Execution checks and semantic tools can still run.

1. **Protect essential content.** Keep system instructions, user requirements, the latest two tool groups, unresolved explicit failures, images and signed messages.
2. **Try source excerpts.** Before the first tool call of a new request for specific IDs or symbols, MS-Agent can locate original passages in older tool output. This requires at least 100,000 characters of replaceable history and an estimated window after extraction no larger than 65% of the target budget. The decision model checks the scope, then the evidence. Missing IDs, duplicate numeric keys, mentions in other records or cross-record calculations lead back to regular screening.
3. **Screen tool results.** Evaluate eligible outputs in full. By default, replace an output with a preview and reference only when its retention score is at most 0.05. Repetitive log previews prioritize lines outside the dominant pattern, then show the first and last samples. Outputs without a valid judgment remain intact at this stage.
4. **Summarize as needed.** Skip summarization if the result fits the target budget. Otherwise, the main model summarizes the original material with the current objective, using up to four calls by default. If complete screening still leaves the input at its hard limit, the summary can include a few source lines. Manual compaction goes directly to summarization.
5. **Commit or stop.** Save the smaller window only if tool exchanges remain valid and the source has not changed. Report a blocked operation if protected content cannot fit. Cancellation keeps the previous window. Failed memory extraction can be retried after a successful compaction.

Excerpt checks and screening share a default limit of 12 requests with up to five in flight under one five-second deadline. The original log remains available. The main model can use `context---context_read` with `ctx:<original sequence>:<tool call ID>` to recover up to 8,000 characters per page. Recovered pages normally stay visible. Older verified pages may be folded again only when the hard limit leaves no room for a minimum summary.

## Execution review

**During execution**, two independent rounds with the same failure or three rounds with repeated actions, identical results or consecutive errors can trigger review. Parallel calls do not count as consecutive retries.

**Before delivery**, MS-Agent compares the draft with ordered tool evidence to check for contradictions, premature completion claims and verification that predates a later change. Review is skipped when there are no tool records, evidence is insufficient or the draft exceeds 10,000 characters. A correction refers to the original evidence and can include short excerpts missing from the current window.

Each task defaults to at most six process checks, two finish checks, two process reminders and one finish correction. Process reminders are separated by at least three tool groups. Each check times out after two seconds by default. A timeout consumes a check attempt while leaving the correction available. Cancellation or a change in the task prevents stale judgments from affecting the new task.

## Validation and limits

Run the offline tests from the repository root with test dependencies installed.

```bash
python -m pytest -q tests/decision/
uv run --project webui/backend pytest -q webui/backend/tests/test_decision_mode.py
```

To check a configured provider, send `POST /api/agent-settings/decision/test` to the WebUI backend with `{"provider":"my-provider","model":"decision-model","protocol":"systemone"}`. Substitute your provider ID, model and protocol. The request uses saved credentials, may incur charges and leaves defaults unchanged. It checks whether one request returns a valid response. To compare modes, hold the task, main model and cache conditions constant and record accuracy, total latency and cost separately.
