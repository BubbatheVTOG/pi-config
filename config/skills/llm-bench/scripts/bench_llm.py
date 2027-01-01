#!/usr/bin/env python3
"""Benchmark an OpenAI-compatible local LLM server across context sizes.

Measures TTFT, prefill tok/s, decode tok/s, and thinking tokens/time before
the first action token. Results are saved under <cwd>/results/YYYY-MM-DD/ and
compared against the previous run for the same host name and model.
"""
from __future__ import annotations

import argparse
import json
import math
import random
import re
import statistics
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_CONTEXTS = [1024, 2048, 4096, 8192, 16384, 32768]
OPTIONAL_64K = 65536
DEFAULT_TASK = (
    "A store sells notebooks in packs of 3 for $4.50. If you buy 17 packs "
    "and use a $5 coupon, what is the total? Think briefly, then give only "
    "the final answer."
)
WORDS = [
    "system", "cache", "river", "packet", "lantern", "orbit", "ledger",
    "copper", "signal", "harbor", "matrix", "glacier", "thread", "beacon",
    "vector", "meadow", "kernel", "summit", "parcel", "quartz",
]
SERVER_MARKERS = (
    "compose.yaml",
    "docker-compose.yml",
    "docker-compose.base.yml",
    "Dockerfile",
)
METRIC_KEYS = (
    "ttft_ms", "prefill_tps", "decode_tps", "ttfa_ms", "think_tokens",
    "think_tok_pct", "think_wall_pct", "total_s", "prompt_tokens",
    "completion_tokens",
)
NUMERIC_ROUNDING = {
    "ttft_ms": 1, "prefill_tps": 1, "decode_tps": 1, "ttfa_ms": 1,
    "think_tokens": 1, "think_tok_pct": 1, "think_wall_pct": 1,
    "total_s": 3, "prompt_tokens": 0, "completion_tokens": 0,
}


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Benchmark a local OpenAI-compatible LLM server.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  %(prog)s --host 'name=muse,url=http://localhost:8001,model=bubba,key=bubba'\n"
            "  %(prog)s --hosts-file hosts.json --include-64k\n"
        ),
    )
    parser.add_argument(
        "--host", action="append", default=[],
        help="Host spec: name=...,url=...,model=...[,key=...]; repeatable",
    )
    parser.add_argument("--hosts-file", help="JSON file with hosts/contexts/settings")
    parser.add_argument("--contexts", help="Comma-separated token sizes")
    parser.add_argument("--include-64k", action="store_true", default=None)
    parser.add_argument("--runs", type=int)
    parser.add_argument("--max-tokens", type=int)
    parser.add_argument("--temperature", type=float)
    parser.add_argument("--timeout", type=float)
    parser.add_argument("--reasoning-effort")
    parser.add_argument("--task-prompt")
    parser.add_argument("--baseline", help="Previous result JSON to compare against")
    parser.add_argument("--no-compare", action="store_true")
    parser.add_argument("--label", default="")
    return parser.parse_args(argv)


def load_config(path: str | None) -> dict:
    if not path:
        return {}
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"cannot read hosts file {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise SystemExit(f"hosts file {path} must contain a JSON object")
    return data


def validate_host(name: str, url: str, model: str, api_key: str) -> dict:
    if not url.startswith(("http://", "https://")):
        raise SystemExit(f"host {name!r} url must start with http:// or https://: {url!r}")
    return {
        "name": name,
        "url": url.rstrip("/"),
        "model": model,
        "api_key": api_key,
    }


def parse_host_spec(spec: str) -> dict:
    fields = {}
    for part in spec.split(","):
        if "=" not in part:
            raise SystemExit(f"host spec {spec!r} has a part without '=': {part!r}")
        key, value = part.split("=", 1)
        fields[key.strip()] = value.strip()
    for required in ("name", "url", "model"):
        if not fields.get(required):
            raise SystemExit(f"host spec {spec!r} is missing {required!r}")
    return validate_host(
        fields["name"], fields["url"], fields["model"], fields.get("key", "")
    )


def resolve_config(args: argparse.Namespace, cfg: dict) -> dict:
    hosts = [parse_host_spec(spec) for spec in args.host]
    if not hosts:
        hosts = [normalise_host(h) for h in cfg.get("hosts", [])]
    if not hosts:
        raise SystemExit("no hosts configured; pass --host or --hosts-file")

    if args.contexts is not None:
        contexts = parse_contexts(args.contexts)
    elif cfg.get("contexts"):
        contexts = [int(x) for x in cfg["contexts"]]
    else:
        contexts = list(DEFAULT_CONTEXTS)
    include_64k = pick(args.include_64k, cfg.get("include_64k"), False)
    if include_64k and OPTIONAL_64K not in contexts:
        contexts.append(OPTIONAL_64K)
    contexts = sorted(set(contexts))

    return {
        "hosts": hosts,
        "contexts": contexts,
        "runs": max(1, pick(args.runs, cfg.get("runs"), 1)),
        "max_tokens": max(1, pick(args.max_tokens, cfg.get("max_tokens"), 512)),
        "temperature": float(pick(args.temperature, cfg.get("temperature"), 0.0)),
        "timeout": float(pick(args.timeout, cfg.get("timeout"), 1800.0)),
        "reasoning_effort": pick(
            args.reasoning_effort, cfg.get("reasoning_effort"), None
        ),
        "task_prompt": pick(args.task_prompt, cfg.get("task_prompt"), DEFAULT_TASK),
        "baseline": args.baseline,
        "no_compare": args.no_compare,
        "label": args.label or cfg.get("label", ""),
    }


def pick(cli_value, config_value, default):
    if cli_value is not None:
        return cli_value
    if config_value is not None:
        return config_value
    return default


def normalise_host(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise SystemExit(f"invalid host entry: {raw!r}")
    for required in ("name", "url", "model"):
        if not raw.get(required):
            raise SystemExit(f"host entry missing {required!r}: {raw!r}")
    return validate_host(
        str(raw["name"]), str(raw["url"]), str(raw["model"]),
        str(raw.get("api_key") or raw.get("key") or ""),
    )


def parse_contexts(text: str) -> list[int]:
    values = []
    for part in text.split(","):
        token = part.strip().lower()
        if not token:
            continue
        if token == "server":
            continue
        if token.endswith("k"):
            values.append(int(float(token[:-1]) * 1024))
        else:
            values.append(int(token))
    if not values:
        raise SystemExit("--contexts must include at least one token count")
    return sorted(set(values))


def looks_like_server_dir(path: Path) -> bool:
    if any((path / marker).exists() for marker in SERVER_MARKERS):
        return True
    if (path / "scripts" / "start.sh").exists():
        return True
    for child in path.iterdir():
        if not child.is_dir():
            continue
        if any((child / marker).exists() for marker in SERVER_MARKERS):
            return True
        if (child / "scripts" / "start.sh").exists():
            return True
    return False


def http_headers(api_key: str) -> dict:
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def post_json(url: str, body: dict, api_key: str, timeout: float) -> dict:
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers=http_headers(api_key),
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read())


class Tokenizer:
    """Best-effort token counting via the server's /tokenize endpoint."""

    def __init__(self, host: dict, timeout: float):
        self.host = host
        self.timeout = timeout
        self.disabled = False

    def count_text(self, text: str) -> int | None:
        if not text:
            return 0
        if self.disabled:
            return None
        candidates = [
            {"model": self.host["model"], "prompt": text, "add_special_tokens": False},
            {"model": self.host["model"], "prompt": text},
        ]
        for body in candidates:
            try:
                data = post_json(
                    f"{self.host['url']}/tokenize", body,
                    self.host["api_key"], self.timeout,
                )
            except urllib.error.HTTPError as exc:
                if exc.code in (400, 404, 405, 422):
                    continue
                self.disabled = True
                return None
            except Exception:
                self.disabled = True
                return None
            count = extract_token_count(data)
            if count is not None:
                return count
        self.disabled = True
        return None


def extract_token_count(data) -> int | None:
    if isinstance(data, dict):
        if isinstance(data.get("tokens"), list):
            return len(data["tokens"])
        for key in ("count", "n_tokens", "token_count"):
            if isinstance(data.get(key), (int, float)):
                return int(data[key])
    if isinstance(data, list):
        return len(data)
    return None


def estimate_tokens(text: str) -> int:
    return max(1, math.ceil(len(text) / 4)) if text else 0


def build_filler(target_tokens: int, seed: int, tokenizer: Tokenizer) -> str:
    rng = random.Random(seed)
    word_count = max(1, int(target_tokens * 0.77))
    text = self_join_words(rng, word_count)
    counted = tokenizer.count_text(text)
    if counted and counted > 0:
        for _ in range(2):
            if abs(counted - target_tokens) <= max(8, target_tokens * 0.02):
                break
            word_count = max(1, int(word_count * target_tokens / counted))
            rng = random.Random(seed)
            text = self_join_words(rng, word_count)
            counted = tokenizer.count_text(text) or counted
    return text


def self_join_words(rng: random.Random, count: int) -> str:
    return " ".join(rng.choice(WORDS) for _ in range(count))


def build_prompt(
    context: int, run_index: int, tokenizer: Tokenizer, task_prompt: str,
) -> str:
    nonce = f"{time.time_ns() % 0xFFFFFFFF:08x}{random.randrange(1 << 20):05x}"
    if context <= 0:
        return f"[{nonce}]\n{task_prompt}"
    overhead = 48
    filler = build_filler(
        max(1, context - overhead),
        seed=context * 31 + run_index,
        tokenizer=tokenizer,
    )
    return f"[{nonce}]\n{filler}\n\n{task_prompt}"


def stream_chat(
    host: dict, messages: list[dict], config: dict, max_tokens: int,
    timeout: float,
) -> dict:
    body = {
        "model": host["model"],
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": config["temperature"],
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    if config["reasoning_effort"]:
        body["reasoning_effort"] = config["reasoning_effort"]
    retried_without_usage = False
    start = time.perf_counter()
    while True:
        request = urllib.request.Request(
            f"{host['url']}/v1/chat/completions",
            data=json.dumps(body).encode(),
            headers=http_headers(host["api_key"]),
        )
        try:
            response = urllib.request.urlopen(request, timeout=timeout)
            break
        except urllib.error.HTTPError as exc:
            if retried_without_usage or exc.code != 400:
                text = exc.read().decode("utf-8", "replace")[:300]
                return {"error": f"HTTP {exc.code}: {text}"}
            detail = exc.read().decode("utf-8", "replace")
            if "stream_options" not in detail and "include_usage" not in detail:
                return {"error": f"HTTP {exc.code}: {detail[:300]}"}
            body.pop("stream_options", None)
            retried_without_usage = True
            start = time.perf_counter()
        except Exception as exc:
            return {"error": repr(exc)[:300]}

    first_token = None
    first_action = None
    last_token = None
    think_parts: list[str] = []
    content_parts: list[str] = []
    usage: dict = {}
    try:
        with response:
            for raw in response:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    break
                try:
                    chunk = json.loads(payload)
                except json.JSONDecodeError:
                    continue
                if chunk.get("usage"):
                    usage = chunk["usage"]
                for choice in chunk.get("choices") or []:
                    delta = choice.get("delta") or {}
                    reasoning = (
                        delta.get("reasoning_content")
                        or delta.get("reasoning")
                        or delta.get("thinking")
                        or ""
                    )
                    content = delta.get("content") or ""
                    tool_calls = delta.get("tool_calls")
                    if not (reasoning or content or tool_calls):
                        continue
                    now = time.perf_counter() - start
                    if first_token is None:
                        first_token = now
                    last_token = now
                    if reasoning and first_action is None:
                        think_parts.append(reasoning)
                    if content:
                        content_parts.append(content)
                    if (content or tool_calls) and first_action is None:
                        first_action = now
    except Exception as exc:
        return {"error": repr(exc)[:300]}
    end = time.perf_counter() - start
    return {
        "first_token": first_token,
        "first_action": first_action,
        "last_token": last_token,
        "total_s": end,
        "think_text": "".join(think_parts),
        "content_text": "".join(content_parts),
        "usage": usage,
        "error": None,
    }


def extract_usage_tokens(usage: dict) -> tuple[int, int, int | None]:
    prompt_tokens = int(usage.get("prompt_tokens") or 0)
    completion_tokens = int(usage.get("completion_tokens") or 0)
    details = usage.get("completion_tokens_details") or {}
    think = details.get("reasoning_tokens")
    if think is None:
        think = usage.get("reasoning_tokens")
    return prompt_tokens, completion_tokens, int(think) if think is not None else None


def measure_once(
    host: dict, context: int, run_index: int, tokenizer: Tokenizer,
    config: dict, max_tokens: int,
) -> dict:
    prompt = build_prompt(context, run_index, tokenizer, config["task_prompt"])
    messages = [{"role": "user", "content": prompt}]
    result = stream_chat(host, messages, config, max_tokens, config["timeout"])
    if result.get("error"):
        return {"error": result["error"]}

    prompt_tokens, completion_tokens, think_usage = extract_usage_tokens(
        result["usage"]
    )
    if prompt_tokens == 0:
        prompt_tokens = tokenizer.count_text(prompt) or estimate_tokens(prompt)
    if completion_tokens == 0:
        output = result["think_text"] + result["content_text"]
        completion_tokens = tokenizer.count_text(output) or estimate_tokens(output)

    think_text = result["think_text"]
    if think_usage is not None:
        think_tokens = think_usage
        think_source = "usage"
    elif think_text:
        counted = tokenizer.count_text(think_text)
        think_tokens = counted if counted is not None else estimate_tokens(think_text)
        think_source = "tokenize" if counted is not None else "estimate"
    else:
        think_tokens = 0
        think_source = "none"

    first_token = result["first_token"]
    first_action = result["first_action"]
    last_token = result["last_token"]
    total_s = result["total_s"]
    ttft_ms = first_token * 1000.0 if first_token is not None else None
    ttfa_ms = first_action * 1000.0 if first_action is not None else None
    prefill_tps = (
        prompt_tokens / first_token
        if first_token and first_token > 0 else None
    )
    decode_tps = compute_decode_rate(
        completion_tokens, first_token, last_token, total_s
    )
    think_tok_pct = (
        100.0 * think_tokens / completion_tokens if completion_tokens else None
    )
    think_wall_pct = (
        100.0 * first_action / total_s
        if first_action is not None and total_s > 0 else None
    )
    return {
        "error": None,
        "ttft_ms": ttft_ms,
        "prefill_tps": prefill_tps,
        "decode_tps": decode_tps,
        "ttfa_ms": ttfa_ms,
        "think_tokens": think_tokens,
        "think_tok_pct": think_tok_pct,
        "think_wall_pct": think_wall_pct,
        "total_s": total_s,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "acted": first_action is not None,
        "think_token_source": think_source,
    }


def compute_decode_rate(
    completion_tokens: int, first_token: float | None,
    last_token: float | None, total_s: float,
) -> float | None:
    if completion_tokens <= 0:
        return None
    if first_token is not None and last_token is not None:
        span = last_token - first_token
        if span > 0 and completion_tokens > 1:
            return (completion_tokens - 1) / span
        if span > 0:
            return completion_tokens / span
    if first_token is not None and total_s > first_token:
        return completion_tokens / (total_s - first_token)
    return None


def context_label(context: int) -> str:
    if context <= 0:
        return "server"
    if context % 1024 == 0:
        return f"{context // 1024}k"
    return f"{context}"


def warmup_host(host: dict, config: dict) -> None:
    messages = [{"role": "user", "content": "Reply with OK."}]
    result = stream_chat(
        host, messages, config, 8, min(config["timeout"], 120.0)
    )
    if result.get("error"):
        print(f"[warn] warmup failed for {host['name']}: {result['error']}",
              file=sys.stderr)


def run_host(host: dict, config: dict, tokenizer: Tokenizer) -> list[dict]:
    rows = []
    contexts = [0] + config["contexts"]
    for context in contexts:
        label = context_label(context)
        samples = []
        errors = []
        for run_index in range(config["runs"]):
            sample = measure_once(
                host, context, run_index, tokenizer, config,
                config["max_tokens"],
            )
            if sample.get("error"):
                errors.append(sample["error"])
            else:
                samples.append(sample)
        rows.append(aggregate_row(context, label, samples, errors))
        status = "ok" if samples else f"FAILED: {errors[0] if errors else 'unknown'}"
        print(f"[{host['name']}] {label}: {status}", file=sys.stderr)
    return rows


def aggregate_row(
    context: int, label: str, samples: list[dict], errors: list[str],
) -> dict:
    row = {"context": context, "context_label": label}
    for key in METRIC_KEYS:
        values = [s[key] for s in samples if s.get(key) is not None]
        value = statistics.median(values) if values else None
        if value is not None:
            value = round(value, NUMERIC_ROUNDING[key])
        row[key] = value
    row["acted"] = any(s.get("acted") for s in samples)
    sources = sorted({s.get("think_token_source", "none") for s in samples})
    row["think_token_source"] = ",".join(sources) if sources else "none"
    row["samples"] = len(samples)
    row["errors"] = errors
    return row


def safe_name(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "-", name).strip("-")
    return cleaned or "host"


def write_result(
    servers_dir: Path, host: dict, config: dict, rows: list[dict],
    baseline_path: Path | None,
) -> Path:
    now = time.localtime()
    day_dir = servers_dir / "results" / time.strftime("%Y-%m-%d", now)
    day_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%dT%H%M%S", now)
    path = day_dir / f"{safe_name(host['name'])}-{stamp}.json"
    suffix = 2
    while path.exists():
        path = day_dir / f"{safe_name(host['name'])}-{stamp}-{suffix}.json"
        suffix += 1
    payload = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z", now),
        "label": config["label"],
        "servers_dir": str(servers_dir),
        "host": {
            "name": host["name"],
            "url": host["url"],
            "model": host["model"],
        },
        "config": {
            "contexts": config["contexts"],
            "runs": config["runs"],
            "max_tokens": config["max_tokens"],
            "temperature": config["temperature"],
            "reasoning_effort": config["reasoning_effort"],
            "task_prompt": config["task_prompt"],
        },
        "baseline": str(baseline_path) if baseline_path else None,
        "metrics": rows,
    }
    path.write_text(json.dumps(payload, indent=2) + "\n")
    return path


def find_previous(
    servers_dir: Path, host: dict, current_path: Path | None,
) -> Path | None:
    results_root = servers_dir / "results"
    if not results_root.exists():
        return None
    candidates = []
    for path in results_root.rglob("*.json"):
        if current_path and path.resolve() == current_path.resolve():
            continue
        try:
            data = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        stored_host = data.get("host") or {}
        if (
            stored_host.get("name") == host["name"]
            and stored_host.get("model") == host["model"]
        ):
            candidates.append((data.get("timestamp", ""), path.stat().st_mtime, path))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]))
    return candidates[-1][2]


def load_baseline(path: Path | None) -> dict[int, dict]:
    if not path:
        return {}
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, json.JSONDecodeError) as exc:
        print(f"[warn] cannot read baseline {path}: {exc}", file=sys.stderr)
        return {}
    return {
        int(row["context"]): row
        for row in data.get("metrics", [])
        if isinstance(row, dict) and "context" in row
    }


def format_cell(
    current, baseline, decimals: int, suffix: str = "", integer: bool = False,
) -> str:
    if current is None:
        return "n/a"
    value_text = f"{int(round(current))}{suffix}" if integer else (
        f"{current:.{decimals}f}{suffix}"
    )
    if baseline is None:
        return value_text
    delta = current - baseline
    if baseline == 0:
        delta_text = (
            f"{int(round(delta)):+d}" if integer else f"{delta:+.{decimals}f}"
        )
        return f"{value_text} ({delta_text}, n/a)"
    pct = delta / baseline * 100.0
    if integer:
        delta_text = f"{int(round(delta)):+d}"
    else:
        delta_text = f"{delta:+.{decimals}f}"
    return f"{value_text} ({delta_text}, {pct:+.1f}%)"


def previous_value(previous: dict | None, key: str):
    if not previous:
        return None
    return previous.get(key)


def print_tables(host: dict, rows: list[dict], baseline_path: Path | None) -> None:
    baseline = load_baseline(baseline_path)
    header = f"Host: {host['name']} ({host['url']}, model {host['model']})"
    if baseline_path:
        header += f"  baseline: {baseline_path}"
    else:
        header += "  baseline: none"
    print(header)
    perf_headers = ["context", "TTFT ms", "prefill t/s", "decode t/s", "total s"]
    perf_rows = []
    think_headers = ["context", "think tok", "think tok%", "think wall%", "act ms"]
    think_rows = []
    for row in rows:
        previous = baseline.get(int(row["context"]))
        perf_rows.append([
            row["context_label"],
            format_cell(row["ttft_ms"], previous_value(previous, "ttft_ms"), 0, "ms"),
            format_cell(row["prefill_tps"], previous_value(previous, "prefill_tps"), 1),
            format_cell(row["decode_tps"], previous_value(previous, "decode_tps"), 1),
            format_cell(row["total_s"], previous_value(previous, "total_s"), 2, "s"),
        ])
        think_rows.append([
            row["context_label"],
            format_cell(
                row["think_tokens"], previous_value(previous, "think_tokens"),
                0, "", integer=True,
            ),
            format_cell(
                row["think_tok_pct"], previous_value(previous, "think_tok_pct"),
                1, "%",
            ),
            format_cell(
                row["think_wall_pct"], previous_value(previous, "think_wall_pct"),
                1, "%",
            ),
            format_cell(
                row["ttfa_ms"], previous_value(previous, "ttfa_ms"), 0, "ms",
            ),
        ])
    print_table(perf_headers, perf_rows)
    print_table(think_headers, think_rows)
    print("cells: current (delta value, delta %)")


def print_table(headers: list[str], rows: list[list[str]]) -> None:
    widths = [len(h) for h in headers]
    for row in rows:
        for idx, cell in enumerate(row):
            widths[idx] = max(widths[idx], len(cell))
    print("  ".join(h.ljust(widths[idx]) for idx, h in enumerate(headers)))
    print("  ".join("-" * widths[idx] for idx in range(len(headers))))
    for row in rows:
        print("  ".join(cell.ljust(widths[idx]) for idx, cell in enumerate(row)))


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv if argv is not None else sys.argv[1:])
    servers_dir = Path.cwd().resolve()
    if not looks_like_server_dir(servers_dir):
        print(
            f"refusing to run: {servers_dir} does not look like a server "
            "directory (no compose file, Dockerfile, or scripts/start.sh)",
            file=sys.stderr,
        )
        return 2
    config = resolve_config(args, load_config(args.hosts_file))

    for host in config["hosts"]:
        tokenizer = Tokenizer(host, min(config["timeout"], 120.0))
        previous_path = None
        if not config["no_compare"]:
            if config["baseline"]:
                previous_path = Path(config["baseline"])
            else:
                previous_path = find_previous(servers_dir, host, None)
        if config["runs"]:
            warmup_host(host, config)
        rows = run_host(host, config, tokenizer)
        saved_path = write_result(servers_dir, host, config, rows, previous_path)
        print()
        print_tables(host, rows, previous_path)
        print(f"saved: {saved_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
