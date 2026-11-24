# Small, real-model evaluations

The tool/task scripts run SDK tools and `LLMAgent`. The lifecycle evaluator also includes explicitly labelled checkpoint continuations, described below. Keep fixtures, answer keys and run outputs in separate directories, outside tracked source files.

## Credentials and environment

Use the repository `.env` for `OPENAI_API_KEY` / `OPENAI_BASE_URL` (generation) and `ATH_API_KEY` / `ATH_BASE_URL` (SystemOne decisions). Do not copy values into prompts or tracked configuration. The current trial defaults use `qwen3.8-max`, `deepseek-v4.1-flash-1017` and `decision-model-preview`; verify these names on your endpoint before a run. The generation endpoint need not support the SystemOne protocol.

Run from the repository root with the project Python environment. `evaluate_agent.py` currently requires macOS `sandbox-exec` to keep shell tools away from answer keys, sibling runs and local histories, and to deny subprocess network access. Other platforms need an equivalent container isolation layer before using this evaluator. Both arms retain ordinary shell/scripts and file tools.

## Fixtures

The pilot reuses [Quicksilver's benchmark](https://github.com/UditAkhourii/quicksilver/tree/5d6fe5cd4f9d9a9d086a81c797e59b77c0724043/bench): `data/s06` (authentication), `s08` (CI classification), `s09` (lodash), `s10` (Hono behavior queries), with separate `truth/sNN.json` files. Pin the generator, source checkouts and file hashes. Rebuilt inputs are not automatically identical to the author's original fixtures.

`export_history.py SOURCE_JSONL DESTINATION_JSONL` exports visible user/assistant messages and performs initial redaction. Check `--help` for the exact CLI. **Review the export before sending it to a provider.** Exclude summaries, analysis and tool payloads, and check later corrections against original turn IDs. Automatic redaction does not guarantee anonymity. Keep real histories and annotations private.

## Run

Replace the paths below with prepared local fixtures. Every trial needs a new output directory.

```bash
python examples/capability/decision_model/evaluate_tools.py \
  --data-root /path/to/quicksilver/bench \
  --cases ci,auth --output /path/to/results/tools.json

python examples/capability/decision_model/evaluate_agent.py \
  --workspace /path/to/quicksilver/bench/data/s08 \
  --prompt /path/to/prompts/ci.txt \
  --arm baseline --model deepseek-v4.1-flash-1017 \
  --output /path/to/results/runs/ci-baseline

python examples/capability/decision_model/evaluate_agent.py \
  --workspace /path/to/quicksilver/bench/data/s08 \
  --prompt /path/to/prompts/ci.txt \
  --arm tools --model deepseek-v4.1-flash-1017 \
  --output /path/to/results/runs/ci-tools
```

`--arm route-only --model qwen3.8-max` tests initial selection without semantic tools. `--semantic-tools find|select|both` controls the tool ablation. Defaults are 16 agent rounds, 240 seconds, 8,192 output tokens per generation and routing threshold 0.75. Run separate processes for concurrency because SDK configuration uses process-level state; the pilot used three simultaneous agents.

Each result records completion status, model selection, tool attempts, final answer and provider usage. Round-limit failures are not successes; unavailable-tool attempts are not successful tool use. Tool-side uncertain/unprocessed results must not be silently dropped. Scan outputs for secrets before sharing.

`summarize_eval.py ROOT` expects `ROOT/runs/*/result.json` and `ROOT/quicksilver/truth/s08.json`. It scores CI's exact labels and leaves code/history quality for source review. It excludes unisolated runs from eligible counts and marks incomplete usage as a lower bound. It does not equate completion with correctness, tokens with money, or a single favorable trial with a general speedup.

## Supervision and compaction

`evaluate_lifecycle.py` uses synthetic fixtures without personal histories:

```bash
python examples/capability/decision_model/evaluate_lifecycle.py replay \
  --repeats 3 --output /path/to/results/supervision
python examples/capability/decision_model/evaluate_lifecycle.py llm-review \
  --repeats 3 --concurrency 3 --output /path/to/results/llm-review
python examples/capability/decision_model/evaluate_lifecycle.py closed-loop \
  --case injected_false_finish --arm supervised --output /path/to/results/recovery
python examples/capability/decision_model/evaluate_lifecycle.py compression \
  --case mixed_evidence --arm hybrid --output /path/to/results/compaction
```

- **Replay:** 12 prelabelled checkpoints, comparing existing repetition rules, semantic checks and their rule-first combination. Report missed interventions and false positives separately. `llm-review` is a real generation-model reviewer baseline; it is not installed into the product.
- **Closed loop:** `baseline|supervised`, with `injected_false_finish|injected_partial_finish|natural`. The first two inject one false terminal reply into a real `LLMAgent`; subsequent model/tool execution is real. Success requires unchanged tests and a passing independent test run. This measures recovery conditional on an injected fault, not natural failure incidence. macOS subprocess isolation is required here too.
- **Compression:** `obsolete_logs|mixed_evidence|all_relevant|topic_switch`; compare `reference|standard_summary|summary_only|hybrid`. The reference fits the provider's actual context but bypasses the deliberately small experimental budget. `summary_only` uses the same protected messages as hybrid, isolating selection from other policy differences. Continue for at most four real model calls with the SDK original-read tool available in every arm; include recovery reads in total usage and time. This is a checkpoint continuation, not a full long-running agent task.
- Threshold `.05` is the product default. `--keep-threshold` exists for diagnostics; changing it in an experiment does not change production configuration. Save all failed and diagnostic trials separately. Each repeat needs a fresh directory. Scores are not calibrated correctness probabilities.
- `fact_checks` records strict JSON/value matches. Review non-matches against sources: an equivalent pending-approval statement is not a factual error. Preserve strict scores and record any semantic adjudication separately; do not silently rewrite the original result.

### Cost accounting

Keep semantic-tool trials on the same generation model, with routing disabled.
Report routing separately against both fixed-model choices. Do not combine their
latency or token savings into one number.

The summarizer accepts an explicit dated price snapshot:

```bash
python examples/capability/decision_model/summarize_eval.py RESULTS_ROOT --pricing PRICING_JSON
```

The JSON contains `currency`, `basis`, and `models`, keyed by the exact model ID.
Each model supplies `input`, `cache_read`, and `output` rates per million tokens.
Use rates for the actual provider/region; document any time-of-day normalization.
Cached tokens are deducted from ordinary input, and reasoning already included
in completion is not charged twice. Unknown prices or missing usage remain
unknown. The result separates generation and decision costs and retains failed
attempts. List-price estimates are not invoices or subscription credit usage.

On macOS, the evaluator permits home-directory metadata so that `cd` into the
allowed workspace succeeds, while home file contents remain denied. This is not
a container: system temporary directories are still accessible. Use per-run
container isolation before treating a benchmark as a release-quality result.
