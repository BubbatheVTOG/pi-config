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
import unicodedata
import urllib.error
from concurrent.futures import ThreadPoolExecutor
import urllib.request

API = "https://openrouter.ai/api/v1"
UA = "pi-speed-floor-bench/1.0"
PROMPT = "Count 1 to 60 separated by spaces."
BASE_PROVIDER = {"zdr": True, "data_collection": "deny"}
# Typical coding-agent month: cache-heavy prompts, small output share. Override with --mix.
DEFAULT_MIX = (18_500_000.0, 676_000_000.0, 4_500_000.0)
DEFAULT_TOTAL = sum(DEFAULT_MIX)


LADDER = [(None, None), (150, 100), (200, 130), (230, 145), (240, 148), (250, 150), (300, 180)]


def slice_ladder(target):
    """Evenly pick `target` entries from LADDER, keeping the ends (best fit to the range)."""
    n = len(LADDER)
    picks = sorted({round(i * (n - 1) / (target - 1)) for i in range(target)}) if target > 1 else [0]
    return [LADDER[i] for i in picks]


def auto_floor_spec(rows):
    """Row count scales with the model's provider count: more providers, more floor slices.

    Distinct providers P -> rows = clamp(round(sqrt(P)), 3, 7), then the full ladder is
    sliced evenly to that many rows so the same floor range is covered with fewer points.
    """
    providers = len({r.get("provider") for r in rows})
    target = max(3, min(len(LADDER), int(round(math.sqrt(providers)))))
    floors = slice_ladder(target)
    spec = ",".join("baseline" if f[0] is None else "%d:%d" % f for f in floors)
    return spec, providers


def probe_cost_estimate(rows, max_tokens, prompt_tokens=20):
    """Per-probe $ using each endpoint's list price; returns (median, min, max)."""
    costs = [(prompt_tokens * (r.get("in") or 0) + max_tokens * (r.get("out") or 0)) / 1e6 for r in rows]
    costs = [c for c in costs if c > 0]
    if not costs:
        return 0.0, 0.0, 0.0
    return statistics.median(costs), min(costs), max(costs)


def parse_floors(spec, parser):
    """'baseline,150:100' -> [None, (150, 100)]; malformed input or duplicates are handled here."""
    floors = []
    for part in spec.split(","):
        part = part.strip()
        if part == "baseline":
            floor = None
        else:
            try:
                p50, p90 = (int(v) for v in part.split(":"))
            except ValueError:
                parser.error("--floors: expected 'baseline' or 'p50:p90', got %r" % part)
            if p50 <= 0 or p90 <= 0:
                parser.error("--floors: values must be positive, got %r" % part)
            if p90 > p50:
                parser.error("--floors: p90 must be <= p50, got %r" % part)
            floor = (p50, p90)
        if floor not in floors:
            floors.append(floor)
    return floors


def floor_label(floor):
    return "baseline" if floor is None else "p50=%d,p90=%d" % floor


def parse_current(spec, parser):
    """'200:130' or 'baseline' -> canonical floor label, else usage error."""
    if not spec:
        return None
    floors = parse_floors(spec, parser)
    if len(floors) != 1:
        parser.error("--current-floor takes a single floor, got %r" % spec)
    return floor_label(floors[0])


def check_output_path(path):
    """Create the parent directory if needed and report a problem writing `path`, else None."""
    directory = os.path.dirname(os.path.abspath(path))
    try:
        os.makedirs(directory, exist_ok=True)
    except OSError as exc:
        return "cannot create output directory %s: %s" % (directory, exc)
    if os.path.isdir(path):
        return "output path %s is a directory" % path
    if not os.access(directory, os.W_OK):
        return "output directory %s is not writable" % directory
    return None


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
    rows = [endpoint_row(ep) for ep in endpoints]
    return sorted(rows, key=lambda r: (r["in"] + r["out"], r["tag"] or ""))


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


def safe_call(key, model, floor, max_tokens):
    try:
        return one_call(key, model, floor, max_tokens)
    except Exception as exc:  # one bad probe must not kill the batch
        return {"provider": None, "error": str(exc)[:80], "tps": 0.0, "cost": 0.0,
                "tokens": 0, "prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0}


def sample(key, model, floor, count, max_tokens):
    return [safe_call(key, model, floor, max_tokens) for _ in range(count)]


def shares(calls):
    counts = {}
    for call in calls:
        provider = call.get("provider")
        if not provider:
            continue
        counts[provider] = counts.get(provider, 0) + 1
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


def p90(values):
    ordered = sorted(values)
    return ordered[int((len(ordered) - 1) * 0.90)] if ordered else 0.0


def summarize(calls, mix, variants):
    ok = [c for c in calls if c.get("provider")]
    matched = [(call, match_price(variants, call)) for call in ok]
    priced = [price for _, price in matched if price]
    unmatched = sorted({call["provider"] for call, price in matched if not price})
    tps = [call["tps"] for call in ok]
    tokens = sum(call["tokens"] for call in ok)
    billed = sum(call["cost"] for call in ok)
    row = {"calls": len(calls), "served": len(ok), "failed": len(calls) - len(ok),
           "median_tps": statistics.median(tps) if tps else 0.0,
           "p10_tps": p10(tps),
           "p90_tps": p90(tps),
           "billed_per_m": billed / tokens * 1e6 if tokens else 0.0,
           "providers": shares(ok)}
    if unmatched:
        row["unmatched_providers"] = unmatched
    projected = monthly_at_mix(priced, mix)
    if projected:
        row["monthly_usd"], row["monthly_lo"], row["monthly_hi"] = projected
        row["blended_per_m"] = row["monthly_usd"] / sum(mix) * 1e6
    return row


def _id_letters(index):
    """Spreadsheet-style row id: A..Z, AA, AB, ..."""
    index += 1
    letters = ""
    while index:
        index, rem = divmod(index - 1, 26)
        letters = chr(ord("A") + rem) + letters
    return letters


def assign_ids(results):
    """A, B, C... in floor order so the plot labels and CLI table share the same handles."""
    for index, res in enumerate(results):
        res["id"] = _id_letters(index)
    return results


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


def _label_candidates(cx, cy, w, h):
    """Top-left positions for a small letter label around its dot, nearest first."""
    out = []
    for gap in (9, 15, 24, 36):
        out.extend([
            (cx + gap, cy - h - gap * 0.5),
            (cx + gap, cy + gap * 0.5),
            (cx - gap - w, cy - h - gap * 0.5),
            (cx - gap - w, cy + gap * 0.5),
            (cx - w / 2, cy - gap - h),
            (cx - w / 2, cy + gap),
            (cx + gap, cy - h / 2),
            (cx - gap - w, cy - h / 2),
        ])
    return out


def _overlaps(a, b, pad=0.0):
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    return ax < bx + bw + pad and bx < ax + aw + pad and ay < by + bh + pad and by < ay + ah + pad


def _place_label(cx, cy, w, h, placed, dots, bounds):
    bx0, by0, bx1, by1 = bounds
    best = None
    for x, y in _label_candidates(cx, cy, w, h):
        rect = (x, y, w, h)
        if x < bx0 or y < by0 or x + w > bx1 or y + h > by1:
            continue
        if any(_overlaps(rect, p, 2.5) for p in placed) or any(_overlaps(rect, d, 2.0) for d in dots):
            if best is None:
                best = rect
            continue
        return rect
    return best or (cx + 9, cy - h - 4, w, h)


def _log_ticks(lo, hi):
    """1-2-5 ticks inside [lo, hi] for a log axis."""
    ticks = []
    for exp in range(math.floor(math.log10(lo)), math.ceil(math.log10(hi)) + 1):
        for mult in (1, 2, 5):
            val = mult * 10.0 ** exp
            if lo <= val <= hi:
                ticks.append(val)
    return ticks


def _render_svg(model, points, meta, current=None):
    width, height = 860, 470
    left, right, top, bottom = 70, 28, 74, 58
    xs = [p.get("median_tps") or 0 for p in points]
    x_start, x_end, x_ticks = _nice_ticks(min(xs) * 0.9, max(xs) * 1.08, 4)
    lo_values = [p.get("monthly_lo", p["monthly_usd"]) for p in points]
    hi_values = [p.get("monthly_hi", p["monthly_usd"]) for p in points]
    positive_lo = [v for v in lo_values if v and v > 0]
    positive_hi = [v for v in hi_values if v and v > 0]
    if positive_hi:
        y_min = max((min(positive_lo) if positive_lo else min(positive_hi)) * 0.82, 0.01)
        y_max = max(positive_hi) * 1.12
    else:
        y_min, y_max = 1.0, 2.0
    if y_max <= y_min:
        y_max = y_min * 10
    log_min, log_max = math.log10(y_min), math.log10(y_max)
    y_ticks = _log_ticks(y_min, y_max) or [y_min, y_max]
    plot_w, plot_h = width - left - right, height - top - bottom
    plot_bottom = top + plot_h

    def sx(value):
        return left + (value - x_start) / (x_end - x_start) * plot_w

    def sy(value):
        return top + plot_h - (math.log10(max(value, 1e-9)) - log_min) / (log_max - log_min) * plot_h

    parts = ['<svg viewBox="0 0 %d %d" width="100%%" role="img" xmlns="http://www.w3.org/2000/svg">' % (width, height)]
    parts.append('<style>text{font-family:system-ui,-apple-system,"Segoe UI",sans-serif}</style>')

    for yv in y_ticks:
        parts.append('<line x1="%d" y1="%.1f" x2="%d" y2="%.1f" stroke="var(--border,#444)" stroke-width="1" stroke-dasharray="2 4" opacity="0.5"/>'
                     % (left, sy(yv), left + plot_w, sy(yv)))
        parts.append('<text x="%d" y="%.1f" text-anchor="end" font-size="11" fill="var(--muted-foreground,#9aa)">$%g</text>'
                     % (left - 9, sy(yv) + 4, yv))
    for xv in x_ticks:
        parts.append('<line x1="%.1f" y1="%d" x2="%.1f" y2="%d" stroke="var(--border,#444)" opacity="0.7"/>'
                     % (sx(xv), plot_bottom, sx(xv), plot_bottom + 4))
        parts.append('<text x="%.1f" y="%d" text-anchor="middle" font-size="11" fill="var(--muted-foreground,#9aa)">%g</text>'
                     % (sx(xv), plot_bottom + 18, xv))
    parts.append('<line x1="%d" y1="%d" x2="%d" y2="%d" stroke="var(--border,#555)" stroke-width="1"/>'
                 % (left, top, left, plot_bottom))
    parts.append('<line x1="%d" y1="%d" x2="%d" y2="%d" stroke="var(--border,#555)" stroke-width="1"/>'
                 % (left, plot_bottom, left + plot_w, plot_bottom))
    parts.append('<text x="20" y="24" font-size="14" font-weight="650" fill="var(--foreground,#eee)">%s — speed vs monthly cost</text>'
                 % _esc(model.split("/")[-1]))
    if meta:
        parts.append('<text x="20" y="42" font-size="11" fill="var(--muted-foreground,#9aa)">%s</text>' % _esc(meta))
    if current:
        parts.append('<text x="%d" y="24" text-anchor="end" font-size="11" fill="var(--muted-foreground,#9aa)">◎ ringed dot = live (%s)</text>'
                     % (width - 18, _esc(short_floor(current))))
    parts.append('<text x="%.1f" y="%d" text-anchor="middle" font-size="11.5" fill="var(--foreground,#ddd)">median tokens per second</text>'
                 % (left + plot_w / 2, height - 12))
    parts.append('<text x="16" y="%.1f" text-anchor="middle" font-size="11.5" fill="var(--foreground,#ddd)" transform="rotate(-90 16 %.1f)">projected cost ($/month, log scale)</text>'
                 % (top + plot_h / 2, top + plot_h / 2))

    ordered = sorted(points, key=lambda p: p["median_tps"])
    coords = [(sx(p["median_tps"]), sy(p["monthly_usd"])) for p in ordered]
    bar_rects = []
    dot_rects = []
    for point, (cx, cy) in zip(ordered, coords):
        lo, hi = point.get("monthly_lo", point["monthly_usd"]), point.get("monthly_hi", point["monthly_usd"])
        y_lo, y_hi = sy(lo), sy(hi)
        parts.append('<line x1="%.1f" y1="%.1f" x2="%.1f" y2="%.1f" stroke="var(--muted-foreground,#888)" stroke-width="1.2" opacity="0.6"/>'
                     % (cx, y_hi, cx, y_lo))
        if abs(y_lo - y_hi) > 3:
            for yy in (y_lo, y_hi):
                parts.append('<line x1="%.1f" y1="%.1f" x2="%.1f" y2="%.1f" stroke="var(--muted-foreground,#888)" stroke-width="1.2" opacity="0.6"/>'
                             % (cx - 4, yy, cx + 4, yy))
        dot_rects.append((cx - 9, cy - 9, 18, 18))
        if abs(y_lo - y_hi) > 14:
            bar_rects.append((cx - 4, min(y_lo, y_hi), 8, abs(y_lo - y_hi)))
    if len(coords) > 1:
        path = " ".join("%s%.1f %.1f" % ("M" if i == 0 else "L", cx, cy) for i, (cx, cy) in enumerate(coords))
        parts.append('<path d="%s" fill="none" stroke="var(--accent,#6ea8fe)" stroke-width="1.5" opacity="0.4"/>' % path)
    labels = []
    placed = []
    bounds = (8.0, 50.0, width - 8.0, plot_bottom)
    for idx, (point, (cx, cy)) in enumerate(zip(ordered, coords)):
        text = point.get("id", "")
        lw, lh = max(10.0, len(text) * 7.0 + 2), 14.0
        others = dot_rects[:idx] + dot_rects[idx + 1:]
        strict = _place_label(cx, cy, lw, lh, placed, bar_rects + others, bounds)
        loose = _place_label(cx, cy, lw, lh, placed, others, bounds)

        def _distance(r):
            return ((r[0] + r[2] / 2 - cx) ** 2 + (r[1] + r[3] / 2 - cy) ** 2) ** 0.5

        # keep labels close: sit on a range bar (haloed text) rather than being pushed far away
        rect = strict if _distance(strict) <= 20 else loose
        placed.append(rect)
        labels.append((rect, text))

    for point, (cx, cy) in zip(ordered, coords):
        provs = ", ".join("%s x%d" % (p or "?", k) for p, k in _ranked_providers(point))
        lo, hi = point.get("monthly_lo", point["monthly_usd"]), point.get("monthly_hi", point["monthly_usd"])
        title = "%s — %s | %.0f t/s median (p10 %.0f) | $%.2f/mo (provider range $%.2f-$%.2f) | %s" % (
            point.get("id", ""), short_floor(point["floor"]), point["median_tps"], point["p10_tps"],
            point["monthly_usd"], lo, hi, provs)
        parts.append('<g><title>%s</title><circle cx="%.1f" cy="%.1f" r="5.5" fill="var(--accent,#6ea8fe)" stroke="var(--background,#111)" stroke-width="2"/></g>'
                     % (_esc(title), cx, cy))
        if current and point.get("floor") == current:
            parts.append('<circle cx="%.1f" cy="%.1f" r="10" fill="none" stroke="var(--accent,#6ea8fe)" stroke-width="1.5" opacity="0.9"><title>current floor</title></circle>'
                         % (cx, cy))

    for rect, text in labels:
        x, y, w, h = rect
        parts.append('<text x="%.1f" y="%.1f" text-anchor="middle" font-size="11.5" font-weight="700" fill="var(--foreground,#eee)" paint-order="stroke" stroke="var(--background,#111)" stroke-width="3.5" stroke-linejoin="round">%s</text>'
                     % (x + w / 2, y + h - 3.5, _esc(text)))
    parts.append("</svg>")
    return "".join(parts)


def _vs_live(point, current_point):
    """Speed % delta and monthly-$ delta against the live floor; '—' when not applicable."""
    if not current_point or point is current_point:
        return "—"
    base = current_point.get("median_tps") or 0
    if not base:
        return "—"
    speed = (point["median_tps"] - base) / base * 100
    cost = point["monthly_usd"] - current_point["monthly_usd"]
    if abs(cost) < 0.005:
        money = "$0.00"
    else:
        money = ("+$%.2f" if cost > 0 else "-$%.2f") % abs(cost)
    return "%+.0f%% · %s" % (speed, money)


def _providers_summary(point):
    ranked = _ranked_providers(point)
    if not ranked:
        return "—"
    top, count = ranked[0]
    return "%d · %s×%d" % (len(point["providers"]), top or "?", count)


def _next_lower(point, points):
    """Closest floor that is strictly cheaper than this one."""
    cheaper = [q for q in points if q["monthly_usd"] < point["monthly_usd"] - 0.005]
    if not cheaper:
        return None
    return max(cheaper, key=lambda q: (q["monthly_usd"], _neg_id(q.get("id", ""))))


def _neg_id(ident):
    return tuple(-ord(c) for c in ident)


def _pareto_ids(points):
    """IDs not dominated by another floor (faster or equal speed at no extra cost)."""
    keep = set()
    for p in points:
        dominated = any(
            q is not p and q["median_tps"] >= p["median_tps"] and q["monthly_usd"] <= p["monthly_usd"]
            and (q["median_tps"] > p["median_tps"] or q["monthly_usd"] < p["monthly_usd"])
            for q in points)
        if not dominated:
            keep.add(p.get("id"))
    return keep


def render_plot(model, results, out_path, meta=None, current=None, mix_source=None, calibration=None):
    """Write the speed-vs-cost scatter, legend table and notes as one self-contained HTML file."""
    points = [r for r in results if "monthly_usd" in r]
    if not points:
        return None
    current_point = next((p for p in points if p.get("floor") == current), None)
    pareto = _pareto_ids(points)

    def _speed(point, key):
        value = point.get(key)
        return "%.0f" % value if value not in (None, 0) else "—"

    def _range(point):
        if "monthly_lo" in point and "monthly_hi" in point:
            return "$%.2f-$%.2f" % (point["monthly_lo"], point["monthly_hi"])
        return "—"

    def _next_cheaper(point):
        prev = _next_lower(point, points)
        return "%s · $%.2f" % (prev.get("id", ""), prev["monthly_usd"]) if prev else "—"

    rows = []
    for p in results:
        if "monthly_usd" not in p:
            continue
        ident = "<span class='id'>%s</span>" % _esc(p.get("id", ""))
        if p is current_point:
            ident += " <span class='live'>live</span>"
        cells = [
            ident,
            _esc(_floor_cell(p.get("floor", "?"))),
            _esc(_speed(p, "median_tps")),
            _esc(_speed(p, "p10_tps")),
            _esc(_speed(p, "p90_tps")),
            _esc("$%.2f" % p["monthly_usd"]),
            _esc(_range(p)),
            _esc("$%.2f" % (p["monthly_usd"] / p["median_tps"] * 100 if p.get("median_tps") else 0)),
            _esc(_vs_live(p, current_point)),
            _esc(_providers_summary(p)),
            _esc(_next_cheaper(p)),
            "<span title='not dominated by a cheaper, at-least-as-fast floor'>◆</span>" if p.get("id") in pareto else "",
        ]
        cls = " class='current'" if p is current_point else ""
        rows.append("<tr%s>%s</tr>" % (cls, "".join(
            ("<td>%s</td>" if i != 0 else "<td class='id-cell'>%s</td>") % c for i, c in enumerate(cells))))
    heads = ["ID", "speed-floor setting", "median t/s", "p10 t/s", "p90 t/s", "$/month", "provider range",
             "$/100 t/s", "vs live", "providers", "next cheaper", "◆"]
    head_cells = "".join("<th%s>%s</th>" % (" class='num'" if i in (2, 3, 4, 5, 7) else "", h)
                         for i, h in enumerate(heads))
    legend = "<table class='legend'><thead><tr>%s</tr></thead><tbody>%s</tbody></table>" % (head_cells, "".join(rows))
    if mix_source == "hermes":
        mix_note = "Monthly cost is projected from your Hermes token usage"
    elif mix_source in (None, "default", "manual", "assumed coding-agent", "saved"):
        mix_note = "Monthly cost is projected from the assumed token mix (set --token-mix to override)"
    else:
        mix_note = _esc("Monthly cost is projected from the %s token mix" % mix_source)
    check_note = ""
    if calibration and calibration.get("ratio") is not None:
        check_note = " Billed check: actual = %.2f× the price-table estimate." % calibration["ratio"]
    notes = ("<p class='note'>Each letter is one speed-floor setting (baseline = no floor). Cost is on a log axis. "
             "The bar spans the cheapest to priciest provider that served the probes. ◆ means no cheaper floor is "
             "at least as fast; 'next cheaper' is the closest cheaper row. " + mix_note + "." + check_note +
             " Hover a dot for its provider mix.</p>")
    page = ("<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>%s speed floor</title>"
            "<style>body{margin:0;padding:18px 20px 22px;font-family:system-ui,-apple-system,'Segoe UI',sans-serif;"
            "background:var(--background,#111);color:var(--foreground,#ddd);-webkit-font-smoothing:antialiased}"
            ".wrap{max-width:940px}svg{display:block;width:100%%;max-width:860px;height:auto}"
            "table.legend{border-collapse:collapse;margin-top:14px;font-size:11.5px;width:100%%;max-width:940px}"
            "table.legend td,table.legend th{padding:4px 7px;border-bottom:1px solid var(--border,#333);text-align:left;white-space:nowrap}"
            "table.legend th{color:var(--muted-foreground,#9aa);font-weight:500;font-size:11px}"
            "table.legend .num{text-align:right;font-variant-numeric:tabular-nums}"
            "table.legend .id{color:var(--accent,#6ea8fe);font-weight:700}"
            "table.legend .live{font-size:9px;text-transform:uppercase;letter-spacing:0.04em;color:var(--accent,#6ea8fe);"
            "border:1px solid var(--accent,#6ea8fe);border-radius:4px;padding:0 3px;vertical-align:1px}"
            "table.legend tr.current td{border-bottom-color:var(--accent,#6ea8fe)}"
            ".note{max-width:940px;font-size:12px;line-height:1.55;color:var(--muted-foreground,#9aa);margin:12px 0 0}</style></head>"
            "<body><div class='wrap'>%s%s%s</div></body></html>") % (_esc(model.split("/")[-1]),
                                                                    _render_svg(model, points, meta, current), legend, notes)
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


def _print_report(args, results, mix, mix_source, current=None):
    print("\n%s — speed floor bench" % args.model)
    print("%d probes per floor · ZDR on" % args.probes_per_floor)
    print("Mix: %s, assumed monthly volume — fresh %.2fM, cached %.0fM, out %.2fM" % (
        mix_source, mix[0] / 1e6, mix[1] / 1e6, mix[2] / 1e6))
    print("")
    points = [r for r in results if "monthly_usd" in r]
    current_point = next((r for r in points if current and r.get("floor") == current), None)
    pareto = _pareto_ids(points)

    def _cell(point, key):
        value = point.get(key)
        return "%.0f" % value if value not in (None, 0) else "—"

    def _rng(point):
        if "monthly_lo" in point and "monthly_hi" in point:
            return "$%.2f-$%.2f" % (point["monthly_lo"], point["monthly_hi"])
        return "—"

    heads = ["ID", "speed-floor setting", "median t/s", "p10 t/s", "p90 t/s", "$/month",
             "provider range", "$/100 t/s", "vs live", "providers", "next cheaper", "◆"]
    right = {2, 3, 4, 5, 7}
    rows = []
    for p in points:
        ident = p.get("id", "") + (" live" if p is current_point else "")
        nxt = _next_lower(p, points)
        vs = _vs_live(p, current_point) if current_point else "—"
        rows.append([
            ident, _floor_cell(p["floor"]), _cell(p, "median_tps"), _cell(p, "p10_tps"),
            _cell(p, "p90_tps"), "$%.2f" % p["monthly_usd"], _rng(p),
            "$%.2f" % (p["monthly_usd"] / p["median_tps"] * 100 if p["median_tps"] else 0),
            vs, _providers_summary(p),
            "%s · $%.2f" % (nxt.get("id", ""), nxt["monthly_usd"]) if nxt else "—",
            "◆" if p.get("id") in pareto else ""])
    def _width(text):
        return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 0 if unicodedata.combining(ch) else 1
                   for ch in text)

    widths = [max(_width(heads[i]), max((_width(r[i]) for r in rows), default=0)) for i in range(len(heads))]

    def _pad(text, width, right_align):
        gap = " " * max(0, width - _width(text))
        return (gap + text) if right_align else (text + gap)

    def _line(cells):
        return " " + "  ".join(_pad(cell, widths[i], i in right) for i, cell in enumerate(cells)).rstrip()

    print(_line(heads))
    print(" " + "  ".join("-" * w for w in widths))
    for row in rows:
        print(_line(row))
    print(" live = current floor; ◆ = no cheaper floor is at least as fast")
    print("")
    print(" Probe billing & provider sample (CLI only):")
    print(" ID  billed $/M  top providers")
    for res in results:
        ranked_prov = _ranked_providers(res)
        top = ", ".join("%s %d" % (p or "?", k) for p, k in ranked_prov[:3])
        extra = len(ranked_prov) - 3
        if extra > 0:
            top += ", +%d more" % extra
        print(" %-3s %9.4f   %s" % (res.get("id", ""), res["billed_per_m"], top))
    print("")
    print(" Full provider mix (probes per floor):")
    for res in results:
        print("  %s  %s" % (res.get("id", ""), ", ".join(
            "%s %d" % (p or "?", k) for p, k in _ranked_providers(res))))


EPILOG = """examples:
  # full bench on the model's provider-count-sliced ladder, marking your live floor
  %(prog)s --model deepseek/deepseek-v4.1-flash-1214 --current-floor 200:130 --output-html bench.html
  # explicit floors, fewer probes, cheap cap, serial
  %(prog)s --model deepseek/deepseek-v4.1-flash-1214 --floors baseline,150:100,250:150 \
      --probes-per-floor 12 --max-concurrency 1 --budget-usd 0.02 --output-html bench.html
  # re-render a saved run without probing
  %(prog)s --replay-json bench.html.json --output-html bench.html
"""


DEFAULT_BUDGET_USD = 0.15


def build_parser():
    ap = argparse.ArgumentParser(
        description="Benchmark OpenRouter preferred_min_throughput speed floors against projected monthly cost (ZDR).",
        epilog=EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--model", help="OpenRouter model id, author/slug (required unless replaying a saved JSON)")
    ap.add_argument("--floors", "--floor-settings", dest="floors", default="auto",
                    help="'auto' (default) or comma list of p50:p90 pairs plus 'baseline', e.g. baseline,150:100,250:150")
    ap.add_argument("--current-floor", "--current", dest="current_floor",
                    help="live floor as p50:p90 (or 'baseline'); marks it and adds vs-live deltas")
    ap.add_argument("--probes-per-floor", "--n", dest="probes_per_floor", type=int, default=20,
                    help="probes per floor (default 20; below ~15 is noise)")
    ap.add_argument("--max-tokens-per-probe", "--max-tokens", dest="max_tokens", type=int, default=160,
                    help="completion budget per probe (default 160)")
    ap.add_argument("--max-concurrency", "--workers", dest="max_concurrency", type=int, default=8,
                    help="probes in flight at once (default 8; 1 = serial)")
    ap.add_argument("--budget-usd", "--max-cost-usd", dest="budget_usd", type=float, default=DEFAULT_BUDGET_USD,
                    help="cap the estimated probe spend in USD at worst-case endpoint prices (default 0.15; "
                         "trims probes per floor, minimum 8; 0 disables)")
    ap.add_argument("--token-mix", "--mix", dest="mix",
                    help="override token mix as fresh:cached:out (scaled to the default monthly volume)")
    ap.add_argument("--output-html", "--plot", dest="plot",
                    help="write the self-contained HTML/SVG chart + table to this path (also saves PATH.json)")
    ap.add_argument("--replay-json", "--from-json", dest="from_json",
                    help="re-render the table/chart from a saved run JSON without probing")
    ap.add_argument("--json", dest="json_output", action="store_true", help="machine-readable JSON output")
    return ap


def main(argv=None):
    ap = build_parser()
    args = ap.parse_args(argv)
    if not args.model and not args.from_json:
        ap.error("--model is required unless --replay-json is used")
    if args.probes_per_floor < 1:
        ap.error("--probes-per-floor must be at least 1")
    if args.max_tokens < 1:
        ap.error("--max-tokens-per-probe must be at least 1")
    if args.max_concurrency < 1:
        ap.error("--max-concurrency must be at least 1")
    if not math.isfinite(args.budget_usd) or args.budget_usd < 0:
        ap.error("--budget-usd must be a finite number >= 0 (0 disables the cap)")

    progress = sys.stderr if args.json_output else sys.stdout

    def say(message):
        print(message, file=progress)

    current = None
    if args.from_json:
        try:
            with open(args.from_json, encoding="utf-8") as fh:
                saved = json.load(fh)
        except (OSError, ValueError) as exc:
            print("cannot read saved bench JSON %s: %s" % (args.from_json, exc), file=sys.stderr)
            return 2
        if not isinstance(saved, dict) or not isinstance(saved.get("floors"), list) or not saved["floors"]:
            print("saved bench JSON %s has no floors list" % args.from_json, file=sys.stderr)
            return 2
        if "model" not in saved:
            print("saved bench JSON %s has no model field" % args.from_json, file=sys.stderr)
            return 2
        saved_model = saved["model"]
        if args.model and args.model != saved_model:
            print("warning: replay keeps the saved model %s (ignoring --model %s)" % (saved_model, args.model), file=sys.stderr)
        args.model = saved_model
        results = [dict(r) for r in saved["floors"] if isinstance(r, dict)]
        if not results:
            print("saved bench JSON %s has no usable floor rows" % args.from_json, file=sys.stderr)
            return 2
        mix = saved.get("mix")
        if not (isinstance(mix, (list, tuple)) and len(mix) == 3):
            mix = None
        mix_source = saved.get("mix_source", "saved")
        args.probes_per_floor = saved.get("n", saved.get("probes_per_floor", args.probes_per_floor))
        current = saved.get("current")
        ids = [r.get("id") for r in results]
        if any(not ident for ident in ids) or len(set(ids)) != len(ids):
            assign_ids(results)
        for res in results:
            res.setdefault("floor", "?")
            res.setdefault("providers", {})
            res.setdefault("billed_per_m", 0.0)
        if args.current_floor:
            current = parse_current(args.current_floor, ap)
        ignored = []
        if args.floors != "auto":
            ignored.append("--floors")
        if args.max_tokens != 160:
            ignored.append("--max-tokens-per-probe")
        if args.max_concurrency != 8:
            ignored.append("--max-concurrency")
        if args.budget_usd != DEFAULT_BUDGET_USD:
            ignored.append("--budget-usd")
        if args.mix is not None:
            ignored.append("--token-mix")
        if ignored:
            print("warning: replay mode ignores %s (data comes from the saved file)" % ", ".join(ignored), file=sys.stderr)
    else:
        key = api_key()
        if not key:
            print("OPENROUTER_API_KEY not set", file=sys.stderr)
            return 2
        if args.plot:
            for target in (args.plot, args.plot + ".json"):
                problem = check_output_path(target)
                if problem:
                    print("error: %s" % problem, file=sys.stderr)
                    return 2
        try:
            rows = fetch_rows(args.model)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            print("endpoint lookup failed: %s" % exc, file=sys.stderr)
            return 1
        current = parse_current(args.current_floor, ap)
        mix, mix_source = resolve_mix(args.mix, ap)
        variants = provider_variants(rows)
        floor_spec = args.floors
        if floor_spec == "auto":
            floor_spec, n_providers = auto_floor_spec(rows)
            say("auto floors: %d providers -> %s" % (n_providers, floor_spec))
        floors = parse_floors(floor_spec, ap)
        mid_cost, lo_cost, hi_cost = probe_cost_estimate(rows, args.max_tokens)
        probes = len(floors) * args.probes_per_floor
        say("estimated probe cost: $%.4f median (range $%.4f-$%.4f; worst case $%.4f) for %d probes" % (
            probes * mid_cost, probes * lo_cost, probes * hi_cost, probes * hi_cost, probes))
        if args.budget_usd > 0 and hi_cost > 0 and probes * hi_cost > args.budget_usd:
            affordable = int(args.budget_usd / (len(floors) * hi_cost))
            if affordable < 8:
                print("error: --budget-usd $%.2f cannot cover 8 probes/floor x %d floors at the worst-case "
                      "endpoint price ($%.4f/probe); raise --budget-usd or set 0 to disable"
                      % (args.budget_usd, len(floors), hi_cost), file=sys.stderr)
                return 2
            if affordable < args.probes_per_floor:
                say("budget $%.2f: probes per floor %d -> %d (capped at worst-case endpoint price)" % (
                    args.budget_usd, args.probes_per_floor, affordable))
                args.probes_per_floor = affordable
        workers = max(1, args.max_concurrency)
        if workers == 1:
            calls_by_floor = [sample(key, args.model, floor, args.probes_per_floor, args.max_tokens)
                              for floor in floors]
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [[pool.submit(safe_call, key, args.model, floor, args.max_tokens)
                            for _ in range(args.probes_per_floor)] for floor in floors]
                calls_by_floor = [[f.result() for f in fs] for fs in futures]
        results = [{"floor": floor_label(floor), **summarize(calls, mix, variants)}
                   for floor, calls in zip(floors, calls_by_floor)]
        assign_ids(results)

    if current and not any(r.get("floor") == current for r in results):
        print("warning: current floor %s is not among the benchmarked floors (%s)" % (
            short_floor(current), ", ".join(short_floor(r.get("floor", "?")) for r in results)), file=sys.stderr)
    for res in results:
        if "monthly_usd" not in res:
            print("warning: floor %s has no monthly projection (served %s/%s probes) — omitted from the table" % (
                res.get("floor", "?"), res.get("served", "?"), res.get("calls", "?")), file=sys.stderr)
        if res.get("unmatched_providers"):
            print("warning: floor %s: providers with no matching price tier: %s" % (
                res.get("floor", "?"), ", ".join(res["unmatched_providers"])), file=sys.stderr)

    meta = None
    if args.plot:
        meta = "Estimated from %d probes per setting · %s token mix" % (
            args.probes_per_floor, "assumed coding-agent" if mix_source in ("default", "saved") else mix_source)

    payload = {"model": args.model, "n": args.probes_per_floor, "mix": mix, "mix_source": mix_source,
               "current": current, "floors": results}

    def write_plot():
        if not args.plot:
            return
        try:
            with open(args.plot + ".json", "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2)
        except OSError as exc:
            print("warning: could not write JSON sidecar %s: %s" % (args.plot + ".json", exc), file=sys.stderr)
        try:
            written = render_plot(args.model, results, args.plot, meta=meta, current=current,
                                  mix_source=mix_source)
        except OSError as exc:
            print("warning: could not write HTML chart %s: %s" % (args.plot, exc), file=sys.stderr)
            written = None
        if written:
            say("\nplot written: %s" % written)
        elif mix is not None:
            print("\nplot skipped: no floor had a monthly projection", file=sys.stderr)

    if args.json_output:
        write_plot()
        print(json.dumps(payload, indent=2))
        return 0
    if mix is None:
        print("saved bench has no token mix; cannot project monthly cost", file=sys.stderr)
        return 1

    _print_report(args, results, mix, mix_source, current)
    write_plot()
    print("\nPick the cheapest floor whose median and p10 clear the speed you want, then put it in")
    print("the request's provider.preferred_min_throughput (or your harness's routing config).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
