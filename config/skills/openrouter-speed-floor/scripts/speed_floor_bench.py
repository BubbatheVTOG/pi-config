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


def _badge_size(text):
    """Letter-badge bounding box (w, h)."""
    return 15.0 + len(text) * 6.6, 19.0


def _badge_candidates(cx, cy, w, h):
    """Top-left positions around a dot, nearest first, then outward."""
    out = []
    for gap in (9, 16, 26, 38, 52):
        out.extend([
            (cx + gap, cy - gap * 0.75 - h),
            (cx + gap, cy + gap * 0.75),
            (cx - gap - w, cy - gap * 0.75 - h),
            (cx - gap - w, cy + gap * 0.75),
            (cx - w / 2, cy - gap - h),
            (cx - w / 2, cy + gap),
            (cx + gap, cy - h / 2),
            (cx - gap - w, cy - h / 2),
        ])
    return out


def _rects_overlap(a, b, pad=0.0):
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    return (ax < bx + bw + pad and bx < ax + aw + pad and ay < by + bh + pad and by < ay + ah + pad)


def _badge_fits(rect, placed, obstacles, bounds):
    bx0, by0, bx1, by1 = bounds
    x, y, w, h = rect
    if x < bx0 or y < by0 or x + w > bx1 or y + h > by1:
        return False
    if any(_rects_overlap(rect, p, 3.0) for p in placed):
        return False
    return not any(_rects_overlap(rect, o, 2.0) for o in obstacles)


def _place_badge(cx, cy, w, h, placed, obstacles, bounds):
    """First free candidate; if none is free, the least-overlapping one."""
    best, best_score = None, None
    for x, y in _badge_candidates(cx, cy, w, h):
        rect = (x, y, w, h)
        if _badge_fits(rect, placed, obstacles, bounds):
            return rect
        score = sum(_rects_overlap(rect, p, 3.0) for p in placed) + sum(_rects_overlap(rect, o, 2.0) for o in obstacles)
        if best_score is None or score < best_score:
            best, best_score = rect, score
    return best


def _log_ticks(lo, hi):
    """1-2-5 ticks inside [lo, hi] for a log axis."""
    ticks = []
    for exp in range(math.floor(math.log10(lo)), math.ceil(math.log10(hi)) + 1):
        for mult in (1, 2, 5):
            val = mult * 10.0 ** exp
            if lo <= val <= hi:
                ticks.append(val)
    return ticks


def _render_svg(model, points, meta):
    width, height = 880, 540
    left, right, top, bottom = 84, 32, 86, 74
    xs = [p["median_tps"] for p in points]
    x_start, x_end, x_ticks = _nice_ticks(min(xs) * 0.9, max(xs) * 1.08, 4)
    y_min = max(min(p.get("monthly_lo", p["monthly_usd"]) for p in points) * 0.82, 0.01)
    y_max = max(p.get("monthly_hi", p["monthly_usd"]) for p in points) * 1.12
    log_min, log_max = math.log10(y_min), math.log10(y_max)
    y_ticks = _log_ticks(y_min, y_max)
    plot_w, plot_h = width - left - right, height - top - bottom
    plot_bottom = top + plot_h

    def sx(value):
        return left + (value - x_start) / (x_end - x_start) * plot_w

    def sy(value):
        return top + plot_h - (math.log10(max(value, 1e-9)) - log_min) / (log_max - log_min) * plot_h

    parts = ['<svg viewBox="0 0 %d %d" width="100%%" role="img" xmlns="http://www.w3.org/2000/svg">' % (width, height)]
    parts.append('<style>text{font-family:system-ui,-apple-system,"Segoe UI",sans-serif}</style>')

    for yv in y_ticks:
        if yv > y_min:
            parts.append('<line x1="%d" y1="%.1f" x2="%d" y2="%.1f" stroke="var(--border,#444)" stroke-width="1" stroke-dasharray="2 4" opacity="0.7"/>'
                         % (left, sy(yv), left + plot_w, sy(yv)))
        parts.append('<text x="%d" y="%.1f" text-anchor="end" font-size="11" fill="var(--muted-foreground,#9aa)">$%g</text>'
                     % (left - 10, sy(yv) + 4, yv))
    for xv in x_ticks:
        parts.append('<line x1="%.1f" y1="%d" x2="%.1f" y2="%d" stroke="var(--border,#444)" opacity="0.8"/>'
                     % (sx(xv), plot_bottom, sx(xv), plot_bottom + 5))
        parts.append('<text x="%.1f" y="%d" text-anchor="middle" font-size="11" fill="var(--muted-foreground,#9aa)">%g</text>'
                     % (sx(xv), plot_bottom + 20, xv))
    parts.append('<line x1="%d" y1="%d" x2="%d" y2="%d" stroke="var(--border,#555)" stroke-width="1.2"/>'
                 % (left, top, left, plot_bottom))
    parts.append('<line x1="%d" y1="%d" x2="%d" y2="%d" stroke="var(--border,#555)" stroke-width="1.2"/>'
                 % (left, plot_bottom, left + plot_w, plot_bottom))
    parts.append('<text x="24" y="26" font-size="15" font-weight="650" fill="var(--foreground,#eee)">%s — speed vs monthly cost</text>'
                 % _esc(model.split("/")[-1]))
    if meta:
        parts.append('<text x="24" y="46" font-size="11" fill="var(--muted-foreground,#9aa)">%s</text>' % _esc(meta))
    parts.append('<text x="%.1f" y="%d" text-anchor="middle" font-size="12" fill="var(--foreground,#ddd)">median tokens per second</text>'
                 % (left + plot_w / 2, height - 16))
    parts.append('<text x="18" y="%.1f" text-anchor="middle" font-size="12" fill="var(--foreground,#ddd)" transform="rotate(-90 18 %.1f)">projected cost ($/month, log scale)</text>'
                 % (top + plot_h / 2, top + plot_h / 2))

    ordered = sorted(points, key=lambda p: p["median_tps"])
    coords = [(sx(p["median_tps"]), sy(p["monthly_usd"])) for p in ordered]
    obstacles = []
    for point, (cx, cy) in zip(ordered, coords):
        obstacles.append((cx - 8, cy - 8, 16, 16))
        lo, hi = point.get("monthly_lo", point["monthly_usd"]), point.get("monthly_hi", point["monthly_usd"])
        y_lo, y_hi = sy(lo), sy(hi)
        if abs(y_lo - y_hi) > 18:
            obstacles.append((cx - 4, min(y_lo, y_hi), 8, abs(y_lo - y_hi)))

    for point, (cx, cy) in zip(ordered, coords):
        lo, hi = point.get("monthly_lo", point["monthly_usd"]), point.get("monthly_hi", point["monthly_usd"])
        y_lo, y_hi = sy(lo), sy(hi)
        parts.append('<line x1="%.1f" y1="%.1f" x2="%.1f" y2="%.1f" stroke="var(--muted-foreground,#888)" stroke-width="1.2" opacity="0.55"/>'
                     % (cx, y_hi, cx, y_lo))
        if abs(y_lo - y_hi) > 3:
            for yy in (y_lo, y_hi):
                parts.append('<line x1="%.1f" y1="%.1f" x2="%.1f" y2="%.1f" stroke="var(--muted-foreground,#888)" stroke-width="1.2" opacity="0.55"/>'
                             % (cx - 4, yy, cx + 4, yy))

    badge_bounds = (12.0, 56.0, width - 12.0, plot_bottom - 2.0)
    placed = []
    badges = []
    for point, (cx, cy) in zip(ordered, coords):
        label = point.get("id", "")
        bw, bh = _badge_size(label)
        rect = _place_badge(cx, cy, bw, bh, placed, obstacles, badge_bounds)
        placed.append(rect)
        badges.append(rect)

    for rect, (cx, cy) in zip(badges, coords):
        x, y, w, h = rect
        nx = min(max(cx, x), x + w)
        ny = min(max(cy, y), y + h)
        if (nx - cx) ** 2 + (ny - cy) ** 2 > 36:
            parts.append('<line x1="%.1f" y1="%.1f" x2="%.1f" y2="%.1f" stroke="var(--muted-foreground,#888)" stroke-width="1" opacity="0.6"/>'
                         % (cx, cy, nx, ny))

    for point, (cx, cy) in zip(ordered, coords):
        provs = ", ".join("%s x%d" % (p or "?", k) for p, k in _ranked_providers(point))
        lo, hi = point.get("monthly_lo", point["monthly_usd"]), point.get("monthly_hi", point["monthly_usd"])
        title = "%s — %s | %.0f t/s median (p10 %.0f) | $%.2f/mo (provider range $%.2f-$%.2f) | %s" % (
            point.get("id", ""), short_floor(point["floor"]), point["median_tps"], point["p10_tps"],
            point["monthly_usd"], lo, hi, provs)
        parts.append('<g><title>%s</title><circle cx="%.1f" cy="%.1f" r="5.5" fill="var(--accent,#6ea8fe)" stroke="var(--background,#111)" stroke-width="2"/></g>'
                     % (_esc(title), cx, cy))

    for point, rect in zip(ordered, badges):
        x, y, w, h = rect
        parts.append('<g><rect x="%.1f" y="%.1f" width="%.1f" height="%.1f" rx="5" fill="var(--card,#161616)" stroke="var(--accent,#6ea8fe)" stroke-width="1"/>'
                     '<text x="%.1f" y="%.1f" text-anchor="middle" font-size="10.5" font-weight="700" fill="var(--accent,#6ea8fe)">%s</text></g>'
                     % (x, y, w, h, x + w / 2, y + h - 6.5, _esc(point.get("id", ""))))
    parts.append("</svg>")
    return "".join(parts)


def render_plot(model, results, out_path, meta=None):
    """Write the speed-vs-cost scatter, legend table and notes as one self-contained HTML file."""
    points = [r for r in results if "monthly_usd" in r]
    if not points:
        return None
    rows = "".join(
        "<tr><td><span class='badge'>%s</span></td><td>%s</td><td class='num'>%.0f</td>"
        "<td class='num'>%.0f</td><td class='num'>$%.2f</td></tr>" % (
            _esc(p.get("id", "")), _esc(_floor_cell(p["floor"])), p["median_tps"], p["p10_tps"], p["monthly_usd"])
        for p in results if "monthly_usd" in p)
    legend = ("<table class='legend'><thead><tr><th>ID</th><th>speed-floor setting</th><th class='num'>median t/s</th>"
              "<th class='num'>p10 t/s</th><th class='num'>$/month</th></tr></thead><tbody>%s</tbody></table>" % rows)
    notes = ("<p class='note'>Each letter is one speed-floor setting (the floor asks OpenRouter for endpoints at least "
             "that fast; baseline = no floor). The letter badge sits beside its dot (hover a dot for the full breakdown). "
             "Vertical bar = monthly cost range between the cheapest and priciest provider that served the probes. "
             "The cost axis is log-scaled so the cheap end stays readable. $/month is estimated from Hermes token usage and checked against OpenRouter billed charges.</p>")
    page = ("<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>%s speed floor</title>"
            "<style>body{margin:0;padding:18px 20px 22px;font-family:system-ui,-apple-system,'Segoe UI',sans-serif;"
            "background:var(--background,#111);color:var(--foreground,#ddd);-webkit-font-smoothing:antialiased}"
            ".wrap{max-width:940px}svg{display:block;width:100%%;max-width:900px;height:auto}"
            "table.legend{border-collapse:collapse;margin-top:16px;font-size:12.5px;width:100%%;max-width:900px}"
            "table.legend td,table.legend th{padding:5px 12px;border-bottom:1px solid var(--border,#333);text-align:left}"
            "table.legend th{color:var(--muted-foreground,#9aa);font-weight:500;font-size:11.5px}"
            "table.legend .num{text-align:right;font-variant-numeric:tabular-nums}"
            ".badge{display:inline-block;min-width:20px;padding:1px 4px;border:1px solid var(--accent,#6ea8fe);border-radius:5px;"
            "color:var(--accent,#6ea8fe);font-size:10.5px;font-weight:700;text-align:center;line-height:15px}"
            ".note{max-width:900px;font-size:12px;line-height:1.55;color:var(--muted-foreground,#9aa);margin:14px 0 0}</style></head>"
            "<body><div class='wrap'>%s%s%s</div></body></html>") % (_esc(model.split("/")[-1]), _render_svg(model, points, meta), legend, notes)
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
    ap.add_argument("--floors", default="baseline,150:100,200:130,230:145,240:148,250:150,300:180",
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
    print("\nPick the cheapest floor whose median and p10 clear the speed you want, then put it in")
    print("the request's provider.preferred_min_throughput (or your harness's routing config).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
