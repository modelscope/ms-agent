# Decision mode (experimental)

Decision mode’s core helpers cover selecting tool outputs when context approaches its limit, and checking evidence when execution appears repetitive or the agent is about to finish. The main model still interprets the task, calls tools and writes the answer. The decision model answers predefined questions; it cannot execute commands or grant permissions.

This is intended for tasks with substantial tool output and verification work. Without initial selection or semantic-tool calls, short conversations usually make no decision calls. It does not guarantee correctness or lower latency: decisions, summaries, cache changes and original-output reads all have a cost.

## Enable it in WebUI

1. Configure a provider and its credentials in **Settings → Models**. For example, Bailian Token Plan uses `https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1` as its base URL.
2. In **Settings → Personalization → Decision model**, select that provider, enter `decision-model-preview`, and save. **Test connection** makes one small paid request; saving or selecting a mode does not call the model.
3. Create a conversation and choose **Decision** above the composer before sending. Select the main chat model separately; a decision model is not a chat model.

An explicit selection updates the default for future conversations. Each conversation locks its mode and policy when the server accepts its first execution, including runs that later fail or are cancelled. Create a new conversation to change modes. Restoring history does not change the global default; branches inherit their source profile. Credential rotation uses the provider's current key without copying it into the execution profile.

## SDK configuration

Configure a provider through the existing `ModelSettingsManager` or WebUI. Decision settings refer to its ID in `MS_AGENT_HOME/settings.json`:

```python
from ms_agent.config.decision import DecisionSettings
from ms_agent.project.paths import global_home

DecisionSettings(global_home()).update(
    decision={"provider": "ath", "model": "decision-model-preview"},
    default_execution_mode="decision",
)
```

For a directly constructed agent, add the following to its existing YAML. Keep the main model in the existing `llm` configuration:

```yaml
execution:
  mode: decision
decision:
  provider: ath
  model: decision-model-preview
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

Model catalog limits, explicit context settings and the generation output limit determine the shared input budget. `reserved_buffer` is a legacy compression trigger, not the output reserve. The decision target can tighten this budget but cannot enlarge it. Direct SDK/YAML use takes its mode from explicit configuration. WebUI uses the SDK's `SessionManager.prepare_execution()` for session locking. TUI uses the selected session's mode and freezes its decision profile when starting that session.

`DecisionSettings` validates configuration without probing the service. Decision mode requires session logging and reports an error if it is disabled. Supervision can operate independently when context compaction is disabled.

## Semantic tools and initial model selection (v2)

Enable both semantic tools in decision settings before creating a conversation. Candidate material is sent to the configured decision provider. The tools are registered only with a local filesystem backend and honor workspace boundaries, ignore rules and read permissions.

- `semantic_find(query, path, keywords?, format?, ids?, max_results?)` locates code or evidence from a behavior description, such as “where is request body size limited?” Use grep for known exact symbols.
- `select_materials(source, instruction, labels?, format?, ids?)` filters or classifies a known collection, such as CI logs grouped into infrastructure, assertion, configuration and dependency failures. Use scripts for exact matches, arithmetic and dates.

Both tools are available together. Pass original IDs returned by either tool to the other's `ids`, keeping the same source and format. JSONL preserves record boundaries; `format: history` preserves Markdown or JSONL user/assistant turns. Check later corrections and retractions in transcripts: relevance does not establish that a statement remains valid. Summaries are not additional independent evidence.

Results include source paths, original line numbers, content hashes, counts, usage and states such as `matched`, `uncertain` and `unprocessed`. Invalid responses, timeouts, truncation and unprocessed material are never silently treated as irrelevant. Large results are stored under workspace `.ms_agent/artifacts/` and linked through `artifact_path`. UI cards open the original file and result details. Search covers enumerated candidates; it does not prove repository-wide absence.

Initial selection is off by default. Configure one candidate and its task scope. Catalog metadata supplies known capabilities; unlisted models need verified tool support and context capacity. Missing information, oversized tasks or decision failures retain the current model. Selection occurs before the first generation and is reused for tool loops, follow-ups and restoration. Manual model selection wins. Records contain no credentials. If a pinned candidate becomes unavailable, restoration reports an error instead of silently switching models. A candidate is not inherently cheaper; verify your own provider and plan.

When routing selects a different model, it uses that provider’s default generation settings, preserving only the shared output limit and streaming flag. Reasoning parameters from the default model are not copied. The WebUI model menu shows the actual model; select it manually before customizing its reasoning settings.

Set `decision.policy_version: v2` in the existing YAML and add:

```yaml
  retrieval:
    enabled: true
    search_candidates: 48
    max_candidates: 128
    concurrency: 8
    budget_seconds: 45
  routing:
    enabled: false
    economy_provider: your-chat-provider
    economy_model: your-candidate-model
    economy_description: Bounded lookups, classification and small changes with clear acceptance criteria
    threshold: 0.75
    # Override only verified capabilities; 0/false still consult the catalog.
    context_limit: 0
    supports_tools: false
```

`search_candidates` limits location only; batch selection uses `max_candidates`, with excess records explicitly unprocessed. Each material is judged independently with bounded concurrency; stopping cancels outstanding requests. Default match/reject thresholds are 0.65/0.10; intermediate results require review. Scores are not calibrated correctness probabilities. Set `tools.semantic.include: [semantic_find]` or `[select_materials]` with `mcp: false` to expose only one. Both are exposed by default, without requiring every task to call or compose them.

Existing v1 conversations keep their original behavior. Compare a fixed default model, fixed candidate and initial routing, including decision calls, cache usage, failures and retries. Faster individual tool calls do not establish faster complete tasks.

### Optional tool revisions

The following `decision.retrieval` options can be tried independently. All default to `legacy`; existing conversations are not automatically upgraded. Compare accuracy, complete-task latency and cost on your own tasks and provider before enabling them.

| Option | Trial value | Behavior |
| --- | --- | --- |
| `selection_delivery` | `compact` | Returns `classified` groups, `review_ids` and a complete JSON receipt, showing pending source records first. Successful classification means neither relevance nor guaranteed correctness. |
| `search_strategy` | `cascade` | Uses lexical retrieval, then filename, sketch and full-window judgments as needed. Small scopes go directly to verification. Preview line ranges are distinct from the complete candidate window. |
| `history_strategy` | `constraints` | Preserves user instructions and chronology, recalls records by topic and suggests potentially related pairs of user instructions. It does not declare which instruction applies or whether work is complete. |

Classification receipts contain `assignments` (full source ID to label), `groups`, `review_ids`, source references and all judgments. `ready` means only that enumeration is complete and no items await review. Tool cards show the judgment at that call; later corrections belong to the agent's final deliverable. Even confident labels can be wrong, particularly with ambiguous classes or category descriptions rewritten by the agent.

With `constraints`, call, for example, `select_materials(source="history.jsonl", instruction="Prepare a handoff", format="history", topics={"release": "Which deployment environment is now authorized", "migration": "Are actual database migrations allowed"})`. Topics may overlap; do not replace them with mutually exclusive labels. Results distinguish user instructions from assistant reports. Review original evidence for every relationship, including pairs judged unrelated. When the candidate budget is exceeded, later user instructions take priority and coverage is explicitly partial. Evidence omitted from the preview remains in the JSON receipt. Read truncated originals before concluding; omission does not establish absence.

These options target repeated work within particular steps. They do not guarantee tool adoption, and fewer decision tokens do not establish end-to-end gains. The `legacy` paths remain available for rollback and comparison.

## Input and output

The initial adapter supports Bailian's compatible System One endpoint. It posts JSON to `base_url + /systemone`, without Chat Completions messages, text streaming or tool calls:

```json
{
  "model": "decision-model-preview",
  "state": {"test_result": {"return_code": 1}},
  "questions": {
    "passed": {"type": "noul", "instructions": "Did the test pass?"}
  }
}
```

Answers use the same question IDs, for example `answers.passed = {"type":"noul","noul":0.01}`. `noul` scores a proposition; `choice` returns an option ID and distribution; `score` returns a distribution over ordered criteria and its expected score. These scores have not been calibrated by this project and are not task completion percentages.

`DecisionRequest`, `DecisionResponse` and `DecisionClient` define the shared contract. `SystemOneClient` implements the wire protocol. Future adapters can implement that contract and declare their supported question types and input limits. The current implementation does not emulate this protocol with a chat model.

## Context reduction

The budget covers visible messages, tool definitions, reasoning fields and estimated image input. Without a reliable tokenizer, a conservative estimate is used and checked again before main-model generation. Below the trigger, no decision request is made.

- Preserve system instructions, user requirements, the latest two complete tool groups, unresolved explicit failures, images and signed messages.
- Evaluate the complete contents of other tool outputs. Replace an output with a short preview and source reference only when its full-content retention score is at most 0.05.
- If that candidate meets the target budget, commit it without summarization.
- Otherwise discard the selection candidate and summarize the pre-selection context with the same main model. Invalid answers, timeouts and unavailable services take this path too. Summarization reuses the shared bounded summary engine, with at most four model calls by default and a reasoning setting supported by the provider.
- Commit one transaction only when the candidate reduces context, preserves valid tool exchanges and still matches its source revision. If protected input cannot fit the hard limit, stop explicitly instead of repeatedly compressing the same snapshot or discarding required evidence.

Manual compression uses the same operation as the WebUI context button and `/compact`, preserving decision-mode evidence protection. Memory extraction failures are recorded for retry and do not block a valid context commit; cancellation retains the old window. Steering extends the current task without resetting its review budget.

Original logs remain intact. `context---context_read` reads up to 8,000 characters per page using `ctx:<original seq>:<tool_call_id>`, within the current conversation or its valid branch. Standard mode defaults to bounded summaries. The agent's `/compact` command also summarizes; it does not trim old outputs by age.

## Execution review

Code first detects repeated actions, identical outputs or consecutive failures; a semantic check then decides whether to request reflection. Finish checks apply to tasks with tool execution and look for completion claims contradicted by an explicit failure or unmet requirement. Ordinary conversations without tools are not forced to continue.

A user task allows at most six process checks, two finish checks, two process reflections shared with rule-based checks, and one finish correction. Process reflections have a cooldown of three tool groups. Feedback references actual evidence through a fixed template and does not adopt instructions from tool output. User input, honestly reported blockers, cancellation, permission refusals and hard execution limits must remain effective.

Review precedes completion checkpoints, memory ingestion and waiting for input. Internal feedback does not start a new task or reset its budget. `decision_event` records counts, references and timing without duplicating full decision inputs. Default timeouts are two seconds for supervision and five seconds for context selection, with a short cooldown after repeated failures.

## Validation and limits

Offline tests are in `tests/decision/` and `webui/backend/tests/test_decision_mode.py`. Live checks require explicit opt-in and configured credentials:

```bash
MS_AGENT_HOME=/path/to/test-home python examples/capability/decision_model/sdk_smoke.py \
  --run --provider ath --model deepseek-v4.1-flash --output /tmp/decision-smoke.json
```

The script uses synthetic history to check the real protocol, selection or summarization, original-output recovery and finish supervision. It records actual scores and paths; uncertain selection may correctly fall back to a summary. These small cases do not establish speed, cost or success-rate improvements. Performance claims require a controlled comparison of standard mode, rules alone, summaries alone and full decision mode with fixed main-model and cache conditions.
