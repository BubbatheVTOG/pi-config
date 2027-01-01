---
name: llm-bench
description: Benchmark a local OpenAI-compatible LLM server across context sizes. Measures TTFT, prefill speed, decode speed, and thinking tokens/time before the agent acts, compares against the previous run with deltas, and saves dated results. Use when asked to benchmark local LLM inference, measure context scaling, or compare server tweaks.
---

# Local LLM Benchmark

Measures an OpenAI-compatible chat server at a baseline short prompt plus
1k, 2k, 4k, 8k, 16k, and 32k token contexts; 64k is opt-in. For each row it
reports:

| Metric | Definition |
| --- | --- |
| TTFT | Time from request start to the first streamed token of any kind |
| Prefill tok/s | `prompt_tokens / TTFT` (fresh nonce defeats prefix cache) |
| Decode tok/s | `(completion_tokens - 1) / (last_token - first_token)` |
| Think tokens | Reasoning tokens emitted before the first content/tool-call token |
| Think tok % | Thinking tokens as a percentage of all completion tokens |
| Think wall % | Time to first action as a percentage of whole request time |
| Act ms | Time to first action (content or tool call) |

Every cell in the comparison tables is `current (delta value, delta %)`
against the previous run for the same host name and model.

## Preconditions

- Run from the server deployment directory (a directory containing
  `compose.yaml`, `docker-compose*.yml`, `Dockerfile`, or `scripts/start.sh`,
  or a workspace whose immediate children contain one). The script refuses to
  run elsewhere.
- Results are written to `<cwd>/results/YYYY-MM-DD/<host>-<timestamp>.json`.
- The target server must already be running. There is no default host; derive
  the URL and model from the user's request or from the directory's
  `compose.yaml` / `scripts/start.sh`, never guess.

## Run

```bash
python3 ~/.pi/agent/skills/llm-bench/scripts/bench_llm.py \
  --host "name=muse,url=http://localhost:8001,model=bubba,key=bubba"
```

Multiple hosts repeat `--host`. A JSON hosts file is also accepted; copy
`scripts/hosts.example.json` and edit it:

```bash
python3 .../bench_llm.py --hosts-file hosts.json --include-64k
```

Useful tunables: `--contexts 1024,2048,4096`, `--include-64k`, `--runs 3`,
`--max-tokens 512`, `--temperature 0`, `--timeout 1800`,
`--reasoning-effort low`, `--task-prompt "..."`, `--baseline <previous.json>`,
`--no-compare`.

The script selects the latest prior result for the same host name and model
automatically. Pass `--baseline` to compare against a specific run instead.
Do not commit credentials in hosts files.
