#!/usr/bin/env python3
"""Benchmark OpenRouter preferred_min_throughput floors for one model.

For each floor config, sends N tiny ZDR requests, records who served them, measured tokens/s,
billed cost per total token, and the endpoint price tier that matches the billed cost; then
projects the monthly bill at a typical coding-agent token mix (or --mix fresh:cached:out).

stdlib only; needs OPENROUTER_API_KEY in the environment.
"""
import argparse
import html
import json
import math
import os
import statistics
import sys
import time
import urllib.error
import urllib.request

API = "https://openrouter.ai/api/v1"
UA = "pi-speed-floor-bench/1.0"
PROMPT = "Count 1 to 60 separated by spaces."
BASE_PROVIDER = {"zdr": True, "data_collection": "deny"}
# Typical coding-agent month: cache-heavy prompts, small output share. Override with --mix.
DEFAULT_MIX = (18_500_000.0, 676_000_000.0, 4_500_000.0)
DEFAULT_TOTAL = sum(DEFAULT_MIX)


def parse_floors(spec, parser):
    """'baseline,150:100' -> [None, (150, 100)]; malformed input is a usage error."""
    floors = []
    for part in spec.split(","):
        part = part.strip()
        if part == "baseline":
            floors.append(None)
            continue
        try:
            p50, p90 = (int(v) for v in part.split(":"))
        except ValueError:
            parser.error("--floors: expected 'baseline' or 'p50:p90', got %r" % part)
        if p50 <= 0 or p90 <= 0:
            parser.error("--floors: values must be positive, got %r" % part)
        floors.append((p50, p90))
    return floors


def floor_label(floor):
    return "baseline" if floor is None else "p50=%d,p90=%d" % floor


def short_floor(label):
    """'p50=250,p90=150' -> '250/150' for human-readable tables and chart labels."""
    if label == "baseline":
        return "baseline"
    return label.replace("p50=", "").replace("p90=", "").replace(",", "/")


def provider_object(floor):
    prov = dict(BASE_PROVIDER)
    if floor:
        prov["preferred_min_throughput"] = {"p50": floor[0], "p90": floor[1]}
    return prov


def api_key():
    return os.environ.get("OPENROUTER_API_KEY", "").strip()


def get_json(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def _per_million(price, field):
    raw = price.get(field)
    if raw in (None, ""):
        return None
    try:
        return float(raw) * 1e6
    except (TypeError, ValueError):
        return None


def endpoint_row(ep):
    price = ep.get("pricing") or {}
    pin = _per_million(price, "prompt") or 0.0
    pout = _per_million(price, "completion") or 0.0
    cache = _per_million(price, "input_cache_read")
    return {"provider": ep.get("provider_name"), "tag": ep.get("tag"),
            "in": round(pin, 4), "out": round(pout, 4), "cache": round(pin if cache is None else cache, 4)}


def fetch_rows(model):
    data = get_json("%s/models/%s/endpoints" % (API, model))
    endpoints = (data.get("data") or {}).get("endpoints") or []
    if not endpoints:
        raise ValueError("no endpoints returned for %s" % model)
    return [endpoint_row(ep) for ep in endpoints]


def provider_variants(rows):
    """provider name -> list of distinct (in, cache, out) $/M price tiers it serves."""
    variants = {}
    for row in rows:
        tier = (row["in"], row["cache"], row["out"])
        tiers = variants.setdefault(row["provider"], [])
        if tier not in tiers:
            tiers.append(tier)
    return variants


def one_call(key, model, floor, max_tokens, timeout=120):
    body = {"model": model, "messages": [{"role": "user", "content": PROMPT}],
            "max_tokens": max_tokens, "provider": provider_object(floor)}
    req = urllib.request.Request(API + "/chat/completions", data=json.dumps(body).encode(), headers={
        "Authorization": "Bearer " + key, "Content-Type": "application/json", "User-Agent": UA})
    start = time.monotonic()
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode())
    elapsed = time.monotonic() - start
    usage = data.get("usage") or {}
    details = usage.get("prompt_tokens_details") or {}
    return {"provider": data.get("provider"),
            "tps": (usage.get("completion_tokens") or 0) / elapsed,
            "cost": usage.get("cost") or 0.0,
            "tokens": usage.get("total_tokens") or 0,
            "prompt_tokens": usage.get("prompt_tokens") or 0,
            "completion_tokens": usage.get("completion_tokens") or 0,
            "cached_tokens": details.get("cached_tokens") or 0}


def sample(key, model, floor, count, max_tokens):
    calls = []
    for _ in range(count):
        try:
            calls.append(one_call(key, model, floor, max_tokens))
        except (urllib.error.URLError, OSError, ValueError) as exc:
            calls.append({"provider": None, "error": str(exc)[:80], "tps": 0.0, "cost": 0.0,
                          "tokens": 0, "prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0})
    return calls


def shares(calls):
    counts = {}
    for call in calls:
        counts[call["provider"]] = counts.get(call["provider"], 0) + 1
    return counts


def expected_cost(price, prompt, completion, cached):
    pin, pcache, pout = price
    fresh = max(prompt - cached, 0)
    return (fresh * pin + cached * pcache + completion * pout) / 1e6


def match_price(variants, call):
    """Pick the provider's price tier whose expected cost is closest to what OpenRouter billed."""
    tiers = variants.get(call["provider"])
    if not tiers:
        return None
    if len(tiers) == 1:
        return tiers[0]
    return min(tiers, key=lambda tier: abs(
        expected_cost(tier, call["prompt_tokens"], call["completion_tokens"], call["cached_tokens"]) - call["cost"]))


def monthly_at_mix(priced, mix):
    """-> (mean, cheapest, priciest) monthly $ at the mix across the calls' price tiers."""
    if not mix or not priced:
        return None
    fresh, cached, out = mix
    costs = [(fresh * pin + cached * pcache + out * pout) / 1e6 for pin, pcache, pout in priced]
    return statistics.mean(costs), min(costs), max(costs)


def p10(values):
    ordered = sorted(values)
    return ordered[int((len(ordered) - 1) * 0.10)] if ordered else 0.0


def summarize(calls, mix, variants):
    ok = [c for c in calls if c["provider"]]
    priced = [p for p in (match_price(variants, call) for call in ok) if p]
    tps = [call["tps"] for call in ok]
    tokens = sum(call["tokens"] for call in ok)
    billed = sum(call["cost"] for call in ok)
    row = {"calls": len(calls), "served": len(ok),
           "median_tps": statistics.median(tps) if tps else 0.0,
           "p10_tps": p10(tps),
           "billed_per_m": billed / tokens * 1e6 if tokens else 0.0,
           "providers": shares(calls)}
    projected = monthly_at_mix(priced, mix)
    if projected:
        row["monthly_usd"], row["monthly_lo"], row["monthly_hi"] = projected
        row["blended_per_m"] = row["monthly_usd"] / sum(mix) * 1e6
    return row


def assign_ids(results):
    """A, B, C... in floor order so the plot labels and CLI table share the same handles."""
    for index, res in enumerate(results):
        res["id"] = chr(ord("A") + index)
    return results


def _smooth_path(points):
    """Catmull-Rom spline through the points -> SVG cubic path `d`."""
    if len(points) < 2:
        return ""
    d = ["M %.1f %.1f" % points[0]]
    for i in range(len(points) - 1):
        p0 = points[i - 1] if i > 0 else points[i]
        p1, p2 = points[i], points[i + 1]
        p3 = points[i + 2] if i + 2 < len(points) else points[i + 1]
        c1 = (p1[0] + (p2[0] - p0[0]) / 6.0, p1[1] + (p2[1] - p0[1]) / 6.0)
        c2 = (p2[0] - (p3[0] - p1[0]) / 6.0, p2[1] - (p3[1] - p1[1]) / 6.0)
        d.append("C %.1f %.1f %.1f %.1f %.1f %.1f" % (c1[0], c1[1], c2[0], c2[1], p2[0], p2[1]))
    return " ".join(d)


def _nice_ticks(lo, hi, target=4):
    """Round axis ticks: (start, end, [values]) covering [lo, hi] with ~target steps."""
    span = max(hi - lo, 1e-9)
    raw = span / target
    mag = 10 ** math.floor(math.log10(raw))
    step = next(m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw)
    start = math.floor(lo / step) * step
    end = math.ceil(hi / step) * step
    if end <= start:
        end = start + step
    ticks = []
    value = start
    while value <= end + step / 2:
        ticks.append(round(value, 6))
        value += step
    return start, end, ticks


def _esc(text):
    return html.escape(str(text), quote=True)


def _floor_cell(label):
    if label == "baseline":
        return "no floor (baseline)"
    parts = short_floor(label).split("/")
    return "p50 %s · p90 %s" % tuple(parts) if len(parts) == 2 else short_floor(label)


def _ranked_providers(point):
    return sorted(point["providers"].items(), key=lambda kv: (-kv[1], kv[0] or ""))


def _render_svg(model, points, meta):
    width, height = 840, 500
    left, right, top, bottom = 78, 34, 72, 62
    xs = [p["median_tps"] for p in points]
    y_max = max(p.get("monthly_hi", p["monthly_usd"]) for p in points)
    x_start, x_end, x_ticks = _nice_ticks(min(xs) * 0.9, max(xs) * 1.08, 4)
    _, y_end, y_ticks = _nice_ticks(0.0, y_max * 1.15, 4)
    y_end = max(y_end, 1e-6)
    plot_w, plot_h = width - left - right, height - top - bottom

    def sx(value):
        return left + (value - x_start) / (x_end - x_start) * plot_w

    def sy(value):
        return top + plot_h - value / y_end * plot_h

    parts = ['<svg viewBox="0 0 %d %d" width="100%%" role="img">' % (width, height)]
    parts.append('<rect x="%d" y="%d" width="%d" height="%d" fill="none" stroke="var(--border,#444)" stroke-width="1"/>'
                 % (left, top, plot_w, plot_h))
    for yv in y_ticks:
        if yv > 0:
            parts.append('<line x1="%d" y1="%.1f" x2="%d" y2="%.1f" stroke="var(--border,#444)" stroke-dasharray="3 3" opacity="0.5"/>'
                         % (left, sy(yv), left + plot_w, sy(yv)))
        parts.append('<text x="%d" y="%.1f" text-anchor="end" font-size="11" fill="var(--muted-foreground,#aaa)">$%g</text>'
                     % (left - 8, sy(yv) + 4, yv))
    for xv in x_ticks:
        parts.append('<text x="%.1f" y="%d" text-anchor="middle" font-size="11" fill="var(--muted-foreground,#aaa)">%g</text>'
                     % (sx(xv), top + plot_h + 18, xv))
    parts.append('<text x="%d" y="%d" text-anchor="middle" font-size="12" fill="var(--foreground,#ddd)">speed — median tokens/sec</text>'
                 % (left + plot_w // 2, height - 16))
    parts.append('<text x="16" y="%d" text-anchor="middle" font-size="12" fill="var(--foreground,#ddd)" transform="rotate(-90 16 %d)">projected cost — $/month</text>'
                 % (top + plot_h // 2, top + plot_h // 2))
    parts.append('<text x="%d" y="22" font-size="14" font-weight="600" fill="var(--foreground,#eee)">%s — speed vs monthly cost</text>'
                 % (left, _esc(model.split("/")[-1])))
    if meta:
        parts.append('<text x="%d" y="42" font-size="11" fill="var(--muted-foreground,#aaa)">%s</text>'
                     % (left, _esc(meta)))

    ordered = sorted(points, key=lambda p: p["median_tps"])
    curve = _smooth_path([(sx(p["median_tps"]), sy(p["monthly_usd"])) for p in ordered])
    if curve:
        parts.append('<path d="%s" fill="none" stroke="var(--accent,#6ea8fe)" stroke-width="2" opacity="0.55"/>' % curve)
    for index, point in enumerate(ordered):
        cx, cy = sx(point["median_tps"]), sy(point["monthly_usd"])
        provs = ", ".join("%s x%d" % (p or "?", k) for p, k in _ranked_providers(point))
        lo, hi = point.get("monthly_lo", point["monthly_usd"]), point.get("monthly_hi", point["monthly_usd"])
        title = "%s — %s | %.0f t/s median (p10 %.0f) | $%.2f/mo (provider range $%.2f-$%.2f) | %s" % (
            point.get("id", ""), short_floor(point["floor"]), point["median_tps"], point["p10_tps"],
            point["monthly_usd"], lo, hi, provs)
        anchor_end = cx > left + plot_w - 120
        tx = cx - 12 if anchor_end else cx + 12
        ty = cy - 12 if index % 2 == 0 else cy + 24
        parts.append('<g><title>%s</title><line x1="%.1f" y1="%.1f" x2="%.1f" y2="%.1f" stroke="var(--muted-foreground,#888)" stroke-width="2"/>'
                     '<circle cx="%.1f" cy="%.1f" r="8" fill="var(--accent,#6ea8fe)" stroke="var(--foreground,#fff)" stroke-width="1"/>'
                     '<text x="%.1f" y="%.1f" font-size="11" text-anchor="%s" fill="var(--foreground,#ddd)">%s · %s · $%.2f</text></g>'
                     % (_esc(title), cx, sy(hi), cx, sy(lo), cx, cy, tx, ty,
                        "end" if anchor_end else "start", _esc(point.get("id", "")),
                        _esc(short_floor(point["floor"])), point["monthly_usd"]))
    parts.append("</svg>")
    return "".join(parts)


def render_plot(model, results, out_path, meta=None):
    """Write the speed-vs-cost scatter, legend table and notes as one self-contained HTML file."""
    points = [r for r in results if "monthly_usd" in r]
    if not points:
        return None
    rows = "".join(
        "<tr><td><b>%s</b></td><td>%s</td><td>%.0f</td><td>%.0f</td><td>$%.2f</td></tr>" % (
            _esc(p.get("id", "")), _esc(_floor_cell(p["floor"])), p["median_tps"], p["p10_tps"], p["monthly_usd"])
        for p in results if "monthly_usd" in p)
    legend = ("<table><thead><tr><th>ID</th><th>speed-floor setting</th><th>median t/s</th><th>p10 t/s</th>"
              "<th>$/month</th></tr></thead><tbody>%s</tbody></table>" % rows)
    notes = ("<p class='note'>Each letter is one speed-floor setting (the floor asks OpenRouter for endpoints at least "
             "that fast; baseline = no floor). Vertical bar = monthly cost range between the cheapest and priciest "
             "tier that served the probes. Curve joins settings in order of speed. $/month is estimated from the "
             "assumed coding-agent token mix (or --mix).</p>")
    page = ("<!doctype html><html><head><meta charset='utf-8'><title>%s speed floor</title>"
            "<style>body{margin:16px;font-family:system-ui,sans-serif;background:var(--background,#111);color:var(--foreground,#ddd)}"
            "svg{max-width:900px}table{border-collapse:collapse;margin-top:12px;font-size:12px}"
            "td,th{padding:3px 10px;border-bottom:1px solid var(--border,#333);text-align:left}"
            "th{color:var(--muted-foreground,#aaa);font-weight:500}"
            ".note{max-width:880px;font-size:11px;line-height:1.5;color:var(--muted-foreground,#aaa)}</style></head>"
            "<body>%s%s%s</body></html>") % (_esc(model.split("/")[-1]), _render_svg(model, points, meta), legend, notes)
    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write(page)
    return out_path


def resolve_mix(spec, parser):
    """-> (mix, source): explicit ratios scaled to the default monthly volume, else DEFAULT_MIX."""
    if not spec:
        return DEFAULT_MIX, "default"
    parts = spec.split(":")
    try:
        ratios = tuple(float(p) for p in parts) if len(parts) == 3 else None
    except ValueError:
        ratios = None
    if not ratios or any(r < 0 for r in ratios) or sum(ratios) <= 0:
        parser.error("--mix: expected fresh:cached:out with non-negative numbers, got %r" % spec)
    scale = DEFAULT_TOTAL / sum(ratios)
    return tuple(r * scale for r in ratios), "manual"


def _print_report(args, results, mix, mix_source):
    print("\n%s — speed floor bench" % args.model)
    print("%d probes per floor · ZDR on" % args.n)
    print("Mix: %s, assumed monthly volume — fresh %.2fM, cached %.0fM, out %.2fM" % (
        mix_source, mix[0] / 1e6, mix[1] / 1e6, mix[2] / 1e6))
    print("")
    print(" ID  Floor      Speed tok/s     Billed    $/month   Top providers")
    print("               median   p10    $/M")
    print(" " + "-" * 86)
    for res in results:
        monthly = "$%.2f" % res["monthly_usd"] if "monthly_usd" in res else "-"
        ranked_prov = _ranked_providers(res)
        top = ", ".join("%s %d" % (p or "?", k) for p, k in ranked_prov[:3])
        extra = len(ranked_prov) - 3
        if extra > 0:
            top += ", +%d more" % extra
        print(" %-3s %-9s %7.0f %6.0f  %7.4f  %8s   %s" % (
            res.get("id", ""), short_floor(res["floor"]), res["median_tps"], res["p10_tps"],
            res["billed_per_m"], monthly, top))
    print("")
    print(" Full provider mix (probes per floor):")
    for res in results:
        print("  %s  %s" % (res.get("id", ""), ", ".join(
            "%s %d" % (p or "?", k) for p, k in _ranked_providers(res))))


def main():
    ap = argparse.ArgumentParser(description="Benchmark OpenRouter speed floors for one model.")
    ap.add_argument("--model", help="author/slug (required unless --from-json)")
    ap.add_argument("--floors", default="baseline,150:100,250:150,300:180",
                    help="comma list of p50:p90 pairs plus 'baseline'")
    ap.add_argument("--n", type=int, default=20, help="requests per floor (default 20)")
    ap.add_argument("--max-tokens", type=int, default=160, help="completion budget per probe")
    ap.add_argument("--mix", help="override the token mix as fresh:cached:out (scaled to the default monthly volume)")
    ap.add_argument("--plot", help="write a speed-vs-monthly-cost scatter (HTML/SVG) to this path")
    ap.add_argument("--from-json", help="re-plot saved bench JSON (skips probing)")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    if not args.model and not args.from_json:
        ap.error("--model is required unless --from-json is used")

    if args.from_json:
        with open(args.from_json, encoding="utf-8") as fh:
            saved = json.load(fh)
        args.model, results = saved["model"], saved["floors"]
        mix, mix_source = saved.get("mix"), saved.get("mix_source", "saved")
        args.n = saved.get("n", args.n)
    else:
        key = api_key()
        if not key:
            print("OPENROUTER_API_KEY not set", file=sys.stderr)
            return 2
        try:
            rows = fetch_rows(args.model)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            print("endpoint lookup failed: %s" % exc, file=sys.stderr)
            return 1
        mix, mix_source = resolve_mix(args.mix, ap)
        variants = provider_variants(rows)
        results = []
        for floor in parse_floors(args.floors, ap):
            calls = sample(key, args.model, floor, args.n, args.max_tokens)
            results.append({"floor": floor_label(floor), **summarize(calls, mix, variants)})
        assign_ids(results)
        if args.plot:
            with open(args.plot + ".json", "w", encoding="utf-8") as fh:
                json.dump({"model": args.model, "n": args.n, "mix": mix, "mix_source": mix_source,
                           "floors": results}, fh, indent=2)

    if args.json:
        print(json.dumps({"model": args.model, "mix": mix, "mix_source": mix_source, "floors": results}, indent=2))
        return 0
    if mix is None:
        print("saved bench has no token mix; cannot project monthly cost", file=sys.stderr)
        return 1

    _print_report(args, results, mix, mix_source)
    if args.plot:
        meta = "Estimated from %d probes per setting · %s token mix" % (
            args.n, "assumed coding-agent" if mix_source in ("default", "saved") else mix_source)
        written = render_plot(args.model, results, args.plot, meta=meta)
        if written:
            print("\nplot written: %s" % written)
        else:
            print("\nplot skipped: no floor had a monthly projection", file=sys.stderr)
    print("\nPick the cheapest floor whose median and p10 clear the speed you want, then put it in the")
    print("pi provider block as compat.openRouterRouting.preferred_min_throughput.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
