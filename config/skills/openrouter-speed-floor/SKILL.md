---
name: openrouter-speed-floor
description: Choose a preferred_min_throughput speed floor (p50/p90 tokens/sec) for an OpenRouter model — a soft throughput preference, NOT a single-provider pin — by benchmarking floors for speed vs projected monthly cost and writing the chosen floor into pi's models.json compat.openRouterRouting. Use when the user asks for a speed floor, preferred_min_throughput, p50/p90 throughput thresholds, or wants a model faster without pinning one provider; if the user wants one exact endpoint pinned (only/order), use openrouter-pin instead.
license: MIT
compatibility: Requires Python 3 and OPENROUTER_API_KEY in the environment.

---

# OpenRouter speed floor

A speed floor asks OpenRouter for endpoints that run at least that fast (p50/p90 throughput)
without pinning one provider. This skill measures what each floor costs and buys, then writes
the chosen floor into the model's `compat.openRouterRouting` block in `~/.pi/agent/models.json`.

For a hard pin to one endpoint instead of a floor, use the sibling `openrouter-pin` skill.

```text
model ID ─ bench floors ─ table + chart ─ user picks letter ─ edit models.json ─ verify ─ user reloads
                            ▲ you stop here until the user confirms
```

## 1. Benchmark the floors

```bash
python3 scripts/speed_floor_bench.py --model <author/slug> \
  --floors baseline,150:100,250:150,300:180 --n 20 --plot /tmp/speed-floor.html
```

| Flag | Effect |
| --- | --- |
| `--floors` | comma list of `p50:p90` pairs, plus `baseline` for no floor (default `baseline,150:100,250:150,300:180`) |
| `--n` | probes per floor, default 20 — fewer than ~15 is noise |
| `--mix fresh:cached:out` | override the assumed token mix; default is a cache-heavy coding-agent month (18.5M fresh / 676M cached / 4.5M out) scaled to 699M tokens |
| `--plot PATH` | write a self-contained HTML/SVG scatter plus legend table; the same run saves `PATH.json` |
| `--from-json PATH.json` | re-render the table/chart from a saved run without probing |
| `--json` | machine-readable output |

The table prints, per floor: `id` (A, B, C…), setting, median and p10 tokens/s, billed $/M on the
probe prompt, projected $/month at the token mix, and the top providers. The chart's dots carry
the same IDs, so the user can answer "set it to B".

**How the monthly figure is computed.** Each probe's `usage.cost` is matched against every price
tier the serving provider offers for that model, so a floor that lands on a provider's `/fast`
tier is priced at the fast tier (this is the main pricing trap — list-price ranking understates
fast tiers 5–10×). The matched tiers are then applied to the assumed token mix.

## 2. Pick the floor

Decision rule: the cheapest floor whose median *and* p10 clear the speed the user wants, without
the provider mix collapsing onto one fast tier. Projections swing run to run — read the range bar
(the cheapest-to-priciest tier that served probes), not one dollar figure.

## 3. Write it into models.json

`compat.openRouterRouting` accepts OpenRouter's full routing object, so the floor goes on the
model entry (per-model, not provider-wide):

```json
"models": [{
  "id": "deepseek/deepseek-v4.1-flash-1214",
  "compat": {"openRouterRouting": {
    "zdr": true,
    "data_collection": "deny",
    "preferred_min_throughput": {"p50": 150, "p90": 100}
  }}
}]
```

- Keep the rest of the provider block untouched; merge with `jq`/Python, never blind-edit.
- The floor is soft: endpoints below it stay as fallback, so a model with no fast endpoint still
  routes normally (never a 404).
- `sort: "throughput"` is the harder, pricier alternative; a floor is preferred when cost matters.

## 4. Verify

Ask the user to `/reload`, then confirm the floor is active by checking which upstream serves a
fresh session (a session sticks to one provider while its prompt cache is warm, so compare new
sessions, not mid-session calls).

## Notes

- Re-run the bench when the primary model changes; the best floor depends on that model's
  provider spread and price tiers.
- ZDR + `data_collection: deny` stay in the same routing object; a floor narrows the eligible
  set, it does not replace the ZDR filter.
- Probes cost money: 20 probes × 4 floors is well under a cent on a flash model.

Standalone public copy: https://github.com/BubbatheVTOG/openrouter-zdr-routing
