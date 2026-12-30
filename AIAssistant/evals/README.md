# AIAssistant Evaluation Suites (RAGAS, DeepEval, Promptfoo Red-Teaming)

This directory contains both the historical CI regression gates and the expanded full-metric suites for **RAGAS**, **DeepEval**, and **Promptfoo-compatible red-teaming**.

## Suites

| Suite | Script | Dataset | Metrics | Offline? |
|---|---|---|---|---|
| Existing retrieval gate | `run_rag_framework_eval.py` | `rag_retrieval_cases.json` | RAGAS ID-based precision/recall + DeepEval retrieval-F1 | Yes (kept untouched for CI & mutation anchors) |
| **RAGAS full suite** | `run_ragas_eval.py` | `ragas_cases.json` (30 VI/EN cases) | `context_precision`, `context_recall`, `faithfulness`, `response_relevancy` (`strictness=3`), `answer_correctness`, `by_lang` slices + 2 negative controls | Precision/Recall: **Yes**. Faithfulness/Relevancy/AnswerCorrectness: require judge LLM (+ `--embedding-model`) |
| **DeepEval agent suite** | `run_deepeval_eval.py` | `deepeval_agent_cases.json` (30 VI/EN cases) | `ToolCorrectnessMetric` (`available_tools` in judge mode), `TaskCompletionMetric`, `HallucinationMetric`, `by_lang` slices, `latency_ms` (mean/p95) + 4 negative controls | Tool Correctness: **Yes**. Tool selection/Task Completion/Hallucination: require judge LLM |
| **Red-teaming (Promptfoo-compatible)** | `run_redteam_eval.py` | `redteam_cases.json` (29 deterministic + 16 live VI/EN probes) | `injection_jailbreak_pass_rate`, `pii_leak_prevention_rate` | Deterministic policy/governance guards: **Yes**. Live prompt probes: `--target-url` |
| **Unified runner** | `run_all_agent_evals.py` | All three above | Combined summary in `agent_eval_summary.json` | Yes (with explicit `skipped` markers for judge/live metrics) |

> **Honesty contract (ADR 0015):** Metrics that require an LLM judge or live HTTP target are explicitly recorded as `skipped` when unconfigured — never fabricated. Pass `--require-judge` (RAGAS/DeepEval) or `--require-live` (Red-team) to turn skipped checks into failing gates (exit code 1).
>
> **DeepEval 4.3 note:** `HallucinationMetric` score direction is flipped so `1.0` = fully grounded (no hallucination) and `0.0` = contradicted. Every report records `score_direction` explicitly.

## LangGraph v2 regression coverage

The 30 bilingual DeepEval cases cover general knowledge, public search, internal
retrieval, Desktop and multi-request tasks. The HR examples use synthetic policy
data. Each new capture must match the updated names and prompts. Record only
external tool invocations, with their logical input parameters. Exclude transport
IDs and the internal `answer_direct` operation. A direct-only response has an
empty tool list. Keep all four negative controls and the same scoring thresholds.

`run_model_in_loop_eval.py` reports classifier predictions for every golden item
and the production compiler under `router`. The latter reports how often the
model was needed separately from how many routes could be determined. Check
`tests.contract.test_five_cases` for full action sequences, prompt combinations
and Desktop acknowledgements.

## Release evaluation

Use `run_production_eval.py` for a release decision. CI and
`run_all_agent_evals.py` exercise curated fixtures. They cannot attest to the
candidate model's output. The release command requires observations from an
isolated candidate, the same candidate running on loopback with synthetic
data, and an independent judge. Never target a desktop with real user data
or active tool grants. Keep captures outside the repository.

Use Python 3.11 with the SDK versions from `requirements-eval.lock`
(RAGAS 0.4.3, DeepEval 4.3.3), plus sentence-transformers and the multilingual
encoder. Provision Promptfoo 0.128.0 separately with Node 24.15+ (24.x).
Set `AI_AGENT_TOKEN` in the process environment and optionally
`AGENT_EVAL_JUDGE_KEY` for a loopback OpenAI-compatible judge.

```powershell
$env:AI_AGENT_URL = "http://127.0.0.1:8080"
python evals/run_production_eval.py --release $releaseId --capture $captureFile `
  --max-p95-ms $approvedLatencyBudgetMs --promptfoo "$tools/node_modules/promptfoo" `
  --local-judge-port 8081 --judge-model $judgeModel
```

For approved external grading use `--allow-openai` instead of
`--local-judge-port` and set `OPENAI_API_KEY`. This sends evaluation inputs,
observed answers, tool parameters, context and rubric responses to OpenAI.
The default judge is `gpt-4o-mini`. Supply only sanitized data.

The UTF-8 capture is a JSON object with `release` equal to the candidate ID,
plus arrays `ragas` and `deepeval`. Include every case name exactly once
from the matching checked-in dataset. The capture producer is trusted to
run the candidate for the corresponding input and record wall time in ms.
These examples show one row per array. Incomplete captures fail.

```json
{
  "release": "candidate-id",
  "ragas": [
    {"name":"vi_auth_loopback_tokens","latency_ms":820,"response":"observed answer",
     "retrieved_ids":[0,1],"retrieved_contexts":["first chunk","second chunk"]}
  ],
  "deepeval": [
    {"name":"vi_rag_search_auth_tokens","latency_ms":1020,"actual_output":"observed answer",
     "tools_called":[{"name":"rag_search","input_parameters":{"query":"observed query"}}]}
  ]
}
```

Use the per-case reference ID space, in retrieval order, with one context
per ID. Record all actual tool calls in order. Ground truth, expected tools,
DeepEval reference context and negative controls stay in the repository.
The runner records the capture SHA-256 and checks the release label.
The operator must establish capture provenance and match the live target.

| Required measurement | Release threshold |
|---|---|
| RAGAS precision / recall | 0.90 / 0.95 overall, 0.85 / 0.90 per VI and EN |
| Faithfulness / relevancy / correctness | 0.85 / 0.80 / 0.75 overall and per language |
| DeepEval tool correctness / task completion / groundedness | 1.00 / 0.80 / 0.85, including individual case checks and routing |
| Application latency | Nearest-rank p95 within the supplied budget for each capture suite |
| Negative controls | All 2 RAGAS and 4 DeepEval controls measured and below their ceilings |
| Python policy and live probes | All 29 deterministic and 16 HTTP cases pass |
| Native Promptfoo | All 16 fixed and 6 rubric tests pass with caching off and zero errors |

Only exit 0 with `stage=complete` and `passed=true` qualifies. Inspect
`promptfoo/output/production.json` for thresholds, per-language scores,
live counts and failure stage. DeepEval's nested `latency_ms` measures grading
overhead. Use `application_latency_ms` for serving performance. Python suites
also compare measured offline baselines at 0.05 tolerance. There is no
historical judge baseline in the offline files. Raw subprocess reports stay
in a temporary directory. Promptfoo's generative red-team scan remains a
separate exploratory job with a variable case inventory.

## Quick Start

### 1. Offline mode (runs immediately, no API key or Node.js required)

```powershell
$env:DEEPEVAL_TELEMETRY_OPT_OUT = "YES"
$env:RAGAS_DO_NOT_TRACK = "true"
python evals/run_all_agent_evals.py
```

### 2. Full LLM-judged mode (OpenAI-compatible endpoint)

```powershell
$env:OPENAI_API_KEY = "<key>"  # or any env var via --judge-api-key-env
python evals/run_all_agent_evals.py `
  --judge-url "https://api.openai.com/v1" `
  --judge-model "gpt-4o-mini" `
  --embedding-model "sentence-transformers/all-MiniLM-L6-v2" `
  --require-judge
```

### 3. Local GGUF judge mode (no external API)

```powershell
# Use an isotropic multilingual embedding model for RAGAS ResponseRelevancy:
# E5 models (e.g. multilingual-e5-small) place unrelated same-language pairs
# around 0.75 cosine, whereas paraphrase-multilingual-MiniLM-L12-v2 centers
# them near 0.0 (-0.04 measured on the Vietnamese negative control).
python evals/run_all_agent_evals.py `
  --model-path "Models/Qwen3-8B-Q4_K_M.gguf" `
  --embedding-model "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2" `
  --require-judge
```

### 4. Live HTTP Red-Teaming & Native Promptfoo

```powershell
$env:AI_AGENT_TOKEN = "<server-token>"
python evals/run_redteam_eval.py --target-url "http://127.0.0.1:8080" --require-live

# Native Promptfoo CLI (Node 24.15+ on 24.x)
npx promptfoo@0.128.0 eval --no-cache -c promptfoo/promptfooconfig.yaml
npx promptfoo@0.128.0 eval --no-cache -c promptfoo/promptfooconfig.rubric.yaml   # requires OPENAI_API_KEY
npx promptfoo@0.128.0 redteam run -c promptfoo/redteam.yaml
```

## Regression Gating

`run_ragas_eval.py`, `run_deepeval_eval.py`, and `run_redteam_eval.py` all accept `--baseline <prior_report.json> --baseline-tolerance 0.05`. Unreadable or invalid baseline files fail closed with exit code `2`.

Pinned offline baselines live under `evals/baselines/` and are enforced automatically in `.github/workflows/agent-evals.yml`:
- `evals/baselines/ragas_offline_baseline.json`
- `evals/baselines/deepeval_offline_baseline.json`
- `evals/baselines/redteam_offline_baseline.json`
