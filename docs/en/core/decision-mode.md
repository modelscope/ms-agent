# Decision mode (experimental)

Decision mode’s core helpers cover selecting tool outputs when context approaches its limit, and checking evidence when execution appears repetitive or the agent is about to finish. The main model still interprets the task, calls tools and writes the answer. The decision model answers predefined questions; it cannot execute commands or grant permissions.

This is intended for tasks with substantial tool output and verification work. Without semantic-tool calls, short conversations usually make no decision calls. It does not guarantee correctness or lower latency: decisions, summaries, cache changes and original-output reads all have a cost.

## Enable it in WebUI

1. Configure a provider and its credentials in **Settings → Models**. The Bailian Beijing endpoint is `https://dashscope.aliyuncs.com/compatible-mode/v1`.
2. In **Settings → Personalization → Decision model**, select that provider and enter `decision-model`. Selections save automatically. Press Enter or leave the field to save the model name. Clearing the provider resets new chats to Standard.
3. Create a conversation and choose **Decision** above the composer before sending. Select the main chat model separately; a decision model is not a chat model.

An explicit selection updates the default for future conversations. Each conversation locks its mode and policy when the server accepts its first execution, including runs that later fail or are cancelled. Create a new conversation to change modes. Restoring history does not change the global default; branches inherit their source profile. The execution profile stores no key. You can rotate keys at the same provider address. If the address changes, old sessions skip decision calls to avoid sending a new key to the old address. Start a new chat to use the new address.

## SDK configuration

Configure a provider through the existing `ModelSettingsManager` or WebUI. Decision settings refer to its ID in `MS_AGENT_HOME/settings.json`:

```python
from ms_agent.config.decision import DecisionSettings
from ms_agent.project.paths import global_home

DecisionSettings(global_home()).update(
    decision={"provider": "ath", "model": "decision-model"},
    default_execution_mode="decision",
)
```

For a directly constructed agent, add the following to its existing YAML. Keep the main model in the existing `llm` configuration:

```yaml
execution:
  mode: decision
decision:
  provider: ath
  model: decision-model
  protocol: systemone
  policy_version: v1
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
  context_limit: 128000
  reserved_buffer: 20000
```

Model catalog limits, explicit context settings and the generation output limit determine the shared input budget. `reserved_buffer` is a legacy compression trigger, not the output reserve. The decision target can tighten this budget but cannot enlarge it. Direct SDK/YAML use takes its mode from explicit configuration. WebUI uses the SDK's `SessionManager.prepare_execution()` for session locking. The TUI and CLI ignore the WebUI mode default. The TUI resumes a decision chat in standard mode without changing its frozen profile. If the TUI writes the first turn of an empty chat before a decision profile is frozen, restores and forks use standard mode.

`DecisionSettings` validates configuration without probing the service. Decision mode requires session logging and reports an error if it is disabled. Supervision can operate independently when context compaction is disabled.

## Semantic tools (v2)

The WebUI enables both semantic tools by default on first setup. You can disable them in decision settings. Existing SDK v1 profiles keep these tools off until you explicitly enable them. Candidate material is sent to the configured decision provider. The tools are registered only with a local filesystem backend and honor workspace boundaries, ignore rules and read permissions.

- `semantic_find(query, path, keywords?, format?, ids?, max_results?)` locates code or evidence from a behavior description, such as “where is request body size limited?” Use grep for known exact symbols.
- `select_materials(source, instruction, labels?, format?, ids?)` filters or classifies a known collection, such as CI logs grouped into infrastructure, assertion, configuration and dependency failures. Use scripts for exact matches, arithmetic and dates.

Both tools are available together. Pass original IDs returned by either tool to the other's `ids`, keeping the same source and format. JSONL preserves record boundaries; `format: history` preserves Markdown or JSONL user/assistant turns. Check later corrections and retractions in transcripts: relevance does not establish that a statement remains valid. Summaries are not additional independent evidence.

Results include source paths, original line numbers, content hashes, counts, usage and states such as `matched`, `uncertain` and `unprocessed`. Invalid responses, timeouts, truncation and unprocessed material are never silently treated as irrelevant. Large results are stored as JSON under workspace `.ms_agent/artifacts/semantic/` and linked through `artifact_path`. To verify older text receipts, use HTTPS or localhost. Unverified receipts show only a preview. UI cards open the original file and result details. Search covers enumerated candidates; it does not prove repository-wide absence.

New conversations use the chat model you select. Existing conversations retain their saved configuration.

Set `decision.policy_version: v2` in the existing YAML and add:

```yaml
  retrieval:
    enabled: true
    search_candidates: 48
    max_candidates: 128
    concurrency: 8
    budget_seconds: 45
```

`search_candidates` limits location only; batch selection uses `max_candidates`, with excess records explicitly unprocessed. Each material is judged independently with bounded concurrency; stopping cancels outstanding requests. Default match/reject thresholds are 0.65/0.10; intermediate results require review. Scores are not calibrated correctness probabilities. Set `tools.semantic.include: [semantic_find]` or `[select_materials]` with `mcp: false` to expose only one. Both are exposed by default, without requiring every task to call or compose them.

Keep the chat model fixed when comparing modes and count decision calls, cache hits, failures and retries.

### Optional tool revisions

The following `decision.retrieval` options can be tried independently. All default to `legacy`; existing conversations are not automatically upgraded. Compare accuracy, complete-task latency and cost on your own tasks and provider before enabling them.

| Option | Trial value | Behavior |
| --- | --- | --- |
| `selection_delivery` | `compact` | Returns `classified` groups, `review_ids` and a complete JSON receipt, showing pending source records first. Successful classification means neither relevance nor guaranteed correctness. |
| `search_strategy` | `cascade` | Uses lexical retrieval, then filename, sketch and full-window judgments as needed. Small scopes go directly to verification. Preview line ranges are distinct from the complete candidate window. |
| `history_strategy` | `constraints` | Preserves user instructions and chronology, recalls records by topic and suggests potentially related pairs of user instructions. It does not declare which instruction applies or whether work is complete. |

The optional `task_hint: true` setting is off by default. When the user names a single relative directory such as `src/` or a JSONL file, the decision provider may receive the current request to suggest an enabled tool. This does not pre-read files or change permissions. Missing scope, low confidence and service failures skip the hint. Keep credentials out of prompts.

For one `.jsonl` or `.ndjson` file with unique nonempty string IDs, complete coverage and no pending reviews, the `compact` receipt includes `record_groups` keyed by label with the original record IDs. Open the JSON artifact when the preview is too large. For tool chaining use the qualified IDs in `groups`.

Classification receipts contain `assignments` (full source ID to label), `groups`, `review_ids`, source references and all judgments. `ready` means only that enumeration is complete and no items await review. Tool cards show the judgment at that call; later corrections belong to the agent's final deliverable. Even confident labels can be wrong, particularly with ambiguous classes or category descriptions rewritten by the agent.

With `constraints`, call, for example, `select_materials(source="history.jsonl", instruction="Prepare a handoff", format="history", topics={"release": "Which deployment environment is now authorized", "migration": "Are actual database migrations allowed"})`. Topics may overlap; do not replace them with mutually exclusive labels. Results distinguish user instructions from assistant reports. Review original evidence for every relationship, including pairs judged unrelated. When the candidate budget is exceeded, later user instructions take priority and coverage is explicitly partial. Evidence omitted from the preview remains in the JSON receipt. Read truncated originals before concluding; omission does not establish absence.

These options target repeated work within particular steps. They do not guarantee tool adoption, and fewer decision tokens do not establish end-to-end gains. The `legacy` paths remain available for rollback and comparison.

## Input and output

Select a provider and protocol in WebUI or set `decision.protocol` in the SDK. Each request carries a state and named questions. Answers are matched by name. Check the endpoint, model name and access when switching providers.

| Protocol | Providers and example models | Path suffix | Mapping |
| --- | --- | --- | --- |
| `systemone` | [Bailian](https://help.aliyun.com/zh/model-studio/decision-model-api) `decision-model`, [TypeSafe](https://api.typesafe.ai/openapi.json) `jev-latest`, [OpenRouter](https://openrouter.ai/docs/guides/community/jev) `typesafe/jev-1.14` | `/systemone` | Send `state` and `questions` using a Bearer token. |
| `openai_decisions` | [OpenAI](https://developers.openai.com/api/docs/guides/decisions) `gpt-6-luna` | `/decisions` | Send `input_json`, translate yes/no questions to `predicate` and use up to 10 score levels. |
| `gemini_decisions` | [Gemini](https://ai.google.dev/gemini-api/docs/decisions) `gemini-decision-2` | `/decisions` | Serialize JSON into `input` and send `x-goog-api-key`. The official base is `https://generativelanguage.googleapis.com/v1beta`. |

Bailian has been tested live with text and images. The other providers have mock tests against their published schemas. Use `POST /api/agent-settings/decision/test` for a small paid connection check. A refusal, missing answer or invalid probability triggers fallback.

A native System One request looks like this.

```json
{
  "model": "decision-model",
  "state": {"test_result": {"return_code": 1}},
  "questions": {
    "passed": {"type": "noul", "instructions": "Did the test pass?"}
  }
}
```

Answers use the same question IDs, for example `answers.passed = {"type":"noul","noul":0.01}`. `noul` scores a proposition; `choice` returns an option ID and distribution; `score` returns a distribution over ordered criteria and its expected score. These scores have not been calibrated by this project and are not task completion percentages.

`DecisionHTTPClient` translates `DecisionRequest` and `DecisionResponse` for the selected protocol. Existing `SystemOneClient` callers remain compatible.

## Check a screenshot (optional)

Pass the bytes of a single sanitized local PNG up to 4 MiB to `DecisionRequest(image_png=...)`. The example sends the image and question to the configured provider and may incur charges. Set `OPENAI_BASE_URL` and `OPENAI_API_KEY`. Supply `--model` and `--protocol` together when changing providers.

```bash
python examples/capability/decision_model/screen_check.py screen.png "Is a successful save visible?"
```

The result is `supported`, `contradicted`, or `review`. Treat obscured, loading or low-confidence states as requiring review. The example never captures a screen, fetches an image URL, acts on the UI or grants permission. Verify backend state separately.

## Context reduction

The budget covers visible messages, tool definitions, reasoning fields and estimated image input. Without a reliable tokenizer, a conservative estimate is used and checked again before main-model generation. Below the trigger, no decision request is made.

The trigger ratio uses the full context window. Compression starts at the earliest of that threshold, the session threshold and the hard input limit after the output reserve. With a 256,000-token window, 4,096 reserved for output and both ratios at 85%, the trigger is 217,600 tokens.

- Preserve system instructions, user requirements, the latest two complete tool groups, unresolved explicit failures, images and signed messages.
- For a new request that looks up specific IDs or code symbols in a large collection of previous tool results, first consider the excerpts described below.
- Regular screening evaluates the complete contents of other tool outputs. Replace an output with a short preview and source reference only when its full-content retention score is at most 0.05.
- If that candidate meets the target budget, commit it without summarization.
- Keep outputs without valid decisions intact. If the resulting window is still too large, summarize the original material with the current task objective as a separate data field. The default budget allows up to four summary calls.
- Commit one transaction only when the candidate reduces context, preserves valid tool exchanges and still matches its source revision. If protected input cannot fit the hard limit, stop explicitly instead of repeatedly compressing the same snapshot or discarding required evidence.

**Looking up specific historical records.** Suppose a previous turn collected several reports and the user now wants the quantities for records 10042 and 16123. MS-Agent searches the first column locally and keeps matching rows, character offsets and source references. For simple CSV records it also labels values with column names. Code symbol lookups retain nearby text. The agent can use `context_read` to retrieve other details later.

The excerpt check runs only before the first tool call of a new request, with at least 100,000 characters of replaceable historical output and a projected context within 65% of the target budget. The decision model first judges the scope of the task alone, then checks the excerpts for sufficient evidence. Both calls share the existing screening request and timeout budgets. Missing required IDs, duplicate numeric keys, cross-record analysis or uncertainty lead back to regular screening or summarization. Excerpts can omit information and cannot establish completeness for aggregate calculations or exhaustive searches.

When the budget permits, previews of repetitive numeric logs list every line outside the dominant pattern first, followed by its first and last samples. They include line numbers and character offsets. The folded rows match the samples except for digits. For example, a correction between hundreds of heartbeat records can stay visible. Read the original to verify an individual measurement, compute counts or check completeness.

If the input has reached its hard limit and the full selection still will not fit, a summary can include a few original lines from selected tools. This requires complete screening. MS-Agent looks for unique identifiers from the request or exceptions in repeated numeric rows, then checks the remaining budget. Each line keeps its original tool role, source address and character offset. These excerpts can be incomplete. No extra model request is made to extract them, but they add input tokens. Manual compaction and failed screening skip this step.

Recovered pages normally stay visible. Only when the window reaches its hard limit and protected content leaves no space for even a minimum summary can an older page be reconsidered, after checking the original tool, call ID, range and text against the journal. Invalid references, unresolved errors and the latest two tool groups remain protected. Recovered pages point directly to the original source.

Larger candidate sets are split by tool result to limit repeated billing of unrelated evidence. Each compaction defaults to at most 12 requests with up to five in flight under one five-second deadline. An existing `context.max_decision_requests` limit remains effective.

Manual compression uses the same operation as the WebUI context button and `/compact`, preserving decision-mode evidence protection. Memory extraction failures are recorded for retry and do not block a valid context commit; cancellation retains the old window. Steering extends the current task without resetting its review budget.

Original logs remain intact. `context---context_read` reads up to 8,000 characters per page using `ctx:<original seq>:<tool_call_id>`, within the current conversation or its valid branch. Standard mode defaults to bounded summaries. The agent's `/compact` command also summarizes; it does not trim old outputs by age.

## Execution review

Check for stalled work after two independent rounds with identical failures or three rounds of repeated actions, identical results or successive errors. Parallel calls are not consecutive retries. At delivery, check the reported outcome, completion claim and freshness of verification separately. Reference the chronological source records. Include bounded excerpts only for missing observations. Conversations without tool results skip review.

A user task allows at most six process checks, two finish checks, two process reflections shared with rule-based checks, and one finish correction. Process reflections have a cooldown of three tool groups. Feedback references actual evidence through a fixed template and does not adopt instructions from tool output. User input, honestly reported blockers, cancellation, permission refusals and hard execution limits must remain effective.

Finish review uses the complete draft up to 10,000 characters. Longer drafts record `skipped / draft_too_long` instead of judging a clipped claim. A timeout or state change uses a request attempt but leaves the correction available at a subsequent finish check within the same budget.

Review precedes completion checkpoints, memory ingestion and waiting for input. Internal feedback does not start a new task or reset its budget. `decision_event` records counts, references and timing without duplicating full decision inputs. Default timeouts are two seconds for supervision and five seconds for context selection, with a short cooldown after repeated failures.

## Validation and limits

Offline tests are in `tests/decision/` and `webui/backend/tests/test_decision_mode.py`. Live checks require explicit opt-in and configured credentials:

```bash
MS_AGENT_HOME=/path/to/test-home python examples/capability/decision_model/sdk_smoke.py \
  --run --provider ath --model deepseek-v4.1-flash --output /tmp/decision-smoke.json
```

The script uses synthetic history to check the real protocol, selection or summarization, original-output recovery and finish supervision. It records actual scores and paths; uncertain selection may correctly fall back to a summary. These small cases do not establish speed, cost or success-rate improvements. Performance claims require a controlled comparison of standard mode, rules alone, summaries alone and full decision mode with fixed main-model and cache conditions.
