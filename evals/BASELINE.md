# Baseline: first eval, 2026-12-16

Before any tuning from eval results. Commit `9306e43` plus the demo fixes in this PR.
qwen3:8b and llama3.1:8b on Ollama, RTX 4060 laptop (8 GB VRAM), 8K context, one repeat.
inc-001 and inc-002 come from run 20261216-183342; inc-003 and inc-004 from run
20261216-222153 (the first inc-003 hit a GPU error before the retry existed, and the
first inc-004 never fired because the leak fault did not use real memory).

| | qwen3:8b | llama3.1:8b |
|---|---|---|
| Runs | 4 | 4 |
| Crashed runs | 0 | 0 |
| Root-cause service correct | 3/4 (75%) | 2/4 (50%) |
| Category correct | 3/4 (75%) | 3/4 (75%) |
| Fix correct | 3/4 (75%) | 2/4 (50%) |
| Fully correct | 2/4 (50%) | 1/4 (25%) |
| Median seconds | 46.3 | 29.8 |
| Max seconds | 66.4 | 32.4 |
| Mean tokens | 24330 | 11110 |
| Tool call failures | 0/28 (0%) | 0/15 (0%) |
| Evidence cites a tool it called | 23/23 (100%) | 11/12 (92%) |
| Numbers found in tool output | 31/31 (100%) | 12/12 (100%) |

## Per incident

| Incident | Model | Root cause | Fix | Result | s |
|---|---|---|---|---|---|
| inc-001 | qwen3:8b | payments/error_rate (want payments/error_rate) | restart payments | correct | 46.3 |
| inc-001 | llama3.1:8b | orders/error_rate (want payments/error_rate) | restart orders | wrong service, fix | 32.4 |
| inc-002 | llama3.1:8b | orders/latency (want inventory/latency) | scale orders | wrong service, fix | 29.1 |
| inc-002 | qwen3:8b | gateway/latency (want inventory/latency) | restart gateway | wrong service, fix | 66.4 |
| inc-003 | qwen3:8b | payments/latency (want payments/cpu_saturation) | restart payments | wrong category | 46.4 |
| inc-003 | llama3.1:8b | payments/error_rate (want payments/cpu_saturation) | restart payments | wrong category | 30.4 |
| inc-004 | llama3.1:8b | orders/memory_leak (want orders/memory_leak) | restart orders | correct | 28.1 |
| inc-004 | qwen3:8b | orders/memory_leak (want orders/memory_leak) | restart orders | correct | 36.7 |

## Claims not found in any tool output

- inc-004 / llama3.1:8b: cites 'red_timeline', which was not called

## What failed, and why

- **inc-002 (latency in inventory): both models blamed a caller.** When inventory is
  slow, orders and gateway are slow too. Errors have `upstream_errors` with
  `likely_origins`; latency has no such tool, so the models guessed. qwen3 also cited
  `WARNING: request handled` lines, which the demo writes for every slow request, and
  `error_summary` groups them under one message without their durations.
- **inc-003 (CPU burn in payments): right service, wrong category.** Neither model called
  `resource_usage`; `compare_services` shows errors and latency but not CPU, so the
  saturation was never seen.
- **inc-001 (errors in payments): llama3.1 misread `likely_origins`** and blamed orders,
  and its logs finding was rejected twice for naming no service.
- **Grounding was near perfect and the answers were still wrong.** The models quoted the
  tools faithfully and drew the wrong conclusion: correctness and faithfulness are
  separate properties, and both need measuring.

## Decisions

- Keep **qwen3:8b**: 2/4 fully correct against 1/4, and 3/4 on service against 2/4.
  llama3.1:8b is faster (median 30 s against 46 s, half the tokens) but less accurate.
- Next: tools that make latency origins and CPU saturation visible, and less noisy
  `error_summary` counts; then rerun this eval and compare against this file.
