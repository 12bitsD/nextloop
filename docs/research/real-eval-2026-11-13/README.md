# Real-model evaluation — 2026-11-13

Evidence source: live hosted model `kimi-k2.8-highspeed` (OpenAI-compatible streaming), recorded by `examples/real_eval.py` and `examples/real_resilience_eval.py`. Raw per-call JSON dumps are disposable scratch output and are written to `.local/eval/` when re-run; this page preserves the verified metrics and outcomes.

## Functional & cache evaluation (`real_eval.py`)

| Metric | Value |
|---|---|
| Cases | 10 (basic-read, read-two, write-read, search-read, math, weather-time, list-read, large-result, long-workflow, mixed-tools) |
| Model calls / Tool calls | 46 / 20 |
| Input tokens / Cached input tokens | 607,308 / 571,392 (**94.09%** cache hit ratio) |
| Output tokens | 3,195 |
| Total elapsed / Cached-call / Uncached-call time | 65.163s / 59.185s / 5.978s |

## Resilience, TTFT & framework overhead (`real_resilience_eval.py`)

| Metric | Value |
|---|---|
| Passed cases | **11 / 11** |
| Model calls / Tool calls / Injected Provider errors | 49 / 27 / 1 |
| Input tokens / Cached input tokens | 639,106 / 626,432 (**98.02%** cache hit ratio) |
| Output tokens | 8,101 |
| Provider time / Wall time | 112.704s / 112.929s |
| Provider latency (median / p95) | 1.395s / 5.994s |
| TTFT (median / p95, 49 samples) | 1.020s / 2.033s |
| Trace-projected TTFT (median / p95, 48 samples) | 1,025.9ms / 2,033.2ms |
| Framework overhead (22 measured Turns) | 0.102s of 100.768s wall (**0.10%**; model 100.667s, tools 0.033ms) |

### Resilience case outcomes

| Case | Turns & terminal statuses | Tool calls | Passed | Key verification |
|---|---|---|---|---|
| `long-single-turn` | T1: succeeded (3 steps, incl. `length` correction) | 8 parallel reads | yes | 8-file parallel batch + consolidated report |
| `long-multi-turn` | T1–T9: all succeeded | 8 sequential reads | yes | Cross-Turn context retention |
| `iterative-calculations` | T1–T5: all succeeded | 4 calculations | yes | Repeated-expression consistency |
| `long-context-reasoning` | T1–T4: all succeeded | 2 reads | yes | Multi-turn reasoning & risk analysis |
| `paged-result` | T1–T2: succeeded | 1 read + 2 `read_tool_result` | yes | 20,000-byte result, 2/2 valid UTF-8 pages (offset 256→640) |
| `compaction` | T1: succeeded | 0 | yes | 1 committed Compaction epoch |
| `provider-retry` | T1: succeeded | 0 | yes | 1 transient error retried, `PROVIDER_RETRY_OK` |
| `delivery-recovery` | T1: delivery_unknown → recovered | 0 | yes | Redelivered same `final_message_id` with **0** model calls |
| `approval-resume` | T1: approval_pending → T2: succeeded | 1 protected write | yes | Durable grant before dispatch |
| `uncertain-reconcile` | T1: blocked → T2: succeeded | 2 (origin + reconcile) | yes | Explicit reconciliation released resource locks |
| `cancellation` | T1: cancelled | 1 read | yes | Cancel accepted, clean teardown |
