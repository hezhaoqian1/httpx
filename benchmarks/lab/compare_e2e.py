from __future__ import annotations

import argparse
import json
import pathlib
import sys
import typing


def _load_json(path: pathlib.Path) -> dict[str, typing.Any]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Expected JSON object in {path}, got {type(raw).__name__}.")
    return raw


def _fmt_delta_pct(before: float, after: float) -> str:
    if before <= 0.0:
        return "n/a"
    pct = ((after - before) / before) * 100.0
    return f"{pct:+.1f}%"


def _fmt_saved(before_ms: float, after_ms: float) -> str:
    saved_ms = before_ms - after_ms
    if before_ms <= 0.0:
        return f"{saved_ms:+.3f} ms (n/a)"
    saved_pct = (saved_ms / before_ms) * 100.0
    return f"{saved_ms:+.3f} ms ({saved_pct:+.1f}%)"


def _fmt_mb(value: typing.Any) -> str:
    if value is None:
        return "-"
    return f"{float(value):.2f}"


def compare_benchmarks(
    before: dict[str, typing.Any],
    after: dict[str, typing.Any],
    *,
    title: str | None = None,
) -> str:
    b_list: list[dict[str, typing.Any]] = list(before["benchmarks"])
    a_map: dict[str, dict[str, typing.Any]] = {
        str(item["name"]): item for item in after["benchmarks"]
    }

    b_meta = before.get("metadata", {})
    a_meta = after.get("metadata", {})
    heading = title or "HTTPX E2E Loopback Benchmark Comparison"
    lines = [
        f"## {heading}",
        "",
        (
            f"- **Before**: Python {b_meta.get('python_version', '?')}, "
            f"httpx {b_meta.get('httpx_version', '?')}, "
            f"rounds={b_meta.get('rounds', '?')}, scale={b_meta.get('scale', '?')}"
        ),
        (
            f"- **After**: Python {a_meta.get('python_version', '?')}, "
            f"httpx {a_meta.get('httpx_version', '?')}, "
            f"rounds={a_meta.get('rounds', '?')}, scale={a_meta.get('scale', '?')}"
        ),
        "",
        (
            "| Benchmark | Before (us/req) | After (us/req) | Delta (%) | "
            "Before req/s | After req/s | Before MB/s | After MB/s |"
        ),
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]

    for b_item in b_list:
        name = str(b_item["name"])
        a_item = a_map.get(name)
        if a_item is None:
            continue
        b_us = float(b_item["median_us"])
        a_us = float(a_item["median_us"])
        b_rps = float(b_item.get("req_per_sec", b_item.get("ops_per_sec", 0.0)))
        a_rps = float(a_item.get("req_per_sec", a_item.get("ops_per_sec", 0.0)))
        b_mb = _fmt_mb(b_item.get("mb_per_sec"))
        a_mb = _fmt_mb(a_item.get("mb_per_sec"))
        delta = _fmt_delta_pct(b_us, a_us)
        lines.append(
            f"| `{name}` | {b_us:,.3f} | {a_us:,.3f} | {delta} | "
            f"{b_rps:,.1f} | {a_rps:,.1f} | {b_mb} | {a_mb} |"
        )

    return "\n".join(lines)


def compare_profiles(
    before: dict[str, typing.Any],
    after: dict[str, typing.Any],
    *,
    title: str | None = None,
) -> str:
    b_profiles: list[dict[str, typing.Any]] = list(before["profiles"])
    a_map: dict[str, dict[str, typing.Any]] = {
        str(item["workload"]): item for item in after["profiles"]
    }

    b_meta = before.get("metadata", {})
    a_meta = after.get("metadata", {})
    heading = title or "HTTPX Lifecycle Profile Comparison"
    lines = [
        f"## {heading}",
        "",
        (
            f"- **Before**: Python {b_meta.get('python_version', '?')}, "
            f"httpx {b_meta.get('httpx_version', '?')}, "
            f"scale={b_meta.get('scale', '?')}"
        ),
        (
            f"- **After**: Python {a_meta.get('python_version', '?')}, "
            f"httpx {a_meta.get('httpx_version', '?')}, "
            f"scale={a_meta.get('scale', '?')}"
        ),
    ]

    for b_prof in b_profiles:
        workload = str(b_prof["workload"])
        a_prof = a_map.get(workload)
        if a_prof is None:
            continue

        b_wall = float(b_prof["total_wall_ms"])
        a_wall = float(a_prof["total_wall_ms"])
        b_self = float(b_prof["httpx_self_ms"])
        a_self = float(a_prof["httpx_self_ms"])

        lines.extend(
            [
                "",
                f"### `{workload}` ({b_prof['requests']} reqs)",
                (
                    f"- **Wall**: {b_wall:.2f} ms -> {a_wall:.2f} ms "
                    f"(saved {_fmt_saved(b_wall, a_wall)}) | "
                    f"**`httpx/` self**: {b_self:.2f} ms -> {a_self:.2f} ms "
                    f"(saved {_fmt_saved(b_self, a_self)})"
                ),
                "",
                "| Stage | Before (ms / %) | After (ms / %) | Saved (ms / %) |",
                "|---|---:|---:|---:|",
            ]
        )

        b_stages: list[dict[str, typing.Any]] = list(b_prof.get("stage_breakdown", []))
        a_stage_map: dict[str, dict[str, typing.Any]] = {
            str(st["stage"]): st for st in a_prof.get("stage_breakdown", [])
        }
        b_total_ms = 0.0
        a_total_ms = 0.0
        for b_st in b_stages:
            stage = str(b_st["stage"])
            a_st = a_stage_map.get(stage, {"self_ms": 0.0, "self_pct": 0.0})
            b_ms = float(b_st["self_ms"])
            b_pct = float(b_st["self_pct"])
            a_ms = float(a_st["self_ms"])
            a_pct = float(a_st["self_pct"])
            b_total_ms += b_ms
            a_total_ms += a_ms
            lines.append(
                f"| `{stage}` | {b_ms:.3f} ms ({b_pct:.1f}%) | "
                f"{a_ms:.3f} ms ({a_pct:.1f}%) | {_fmt_saved(b_ms, a_ms)} |"
            )

        lines.append(
            f"| **TOTAL (profiled self)** | {b_total_ms:.3f} ms (100.0%) | "
            f"{a_total_ms:.3f} ms (100.0%) | {_fmt_saved(b_total_ms, a_total_ms)} |"
        )

    return "\n".join(lines)


def compare_competitors(
    before: dict[str, typing.Any],
    after: dict[str, typing.Any],
    *,
    title: str | None = None,
) -> str:
    b_list: list[dict[str, typing.Any]] = list(before["comparisons"])
    a_map: dict[str, dict[str, typing.Any]] = {
        str(item["scenario"]): item for item in after["comparisons"]
    }

    b_meta = before.get("metadata", {})
    a_meta = after.get("metadata", {})
    heading = title or "HTTPX vs Competitors Before/After Comparison"
    lines = [
        f"## {heading}",
        "",
        (
            f"- **Before**: Python {b_meta.get('python_version', '?')}, "
            f"httpx {b_meta.get('httpx_version', '?')}, "
            f"requests {b_meta.get('requests_version', '?')}, "
            f"aiohttp {b_meta.get('aiohttp_version', '?')} "
            f"(rounds={b_meta.get('rounds', '?')}, scale={b_meta.get('scale', '?')})"
        ),
        (
            f"- **After**: Python {a_meta.get('python_version', '?')}, "
            f"httpx {a_meta.get('httpx_version', '?')}, "
            f"requests {a_meta.get('requests_version', '?')}, "
            f"aiohttp {a_meta.get('aiohttp_version', '?')} "
            f"(rounds={a_meta.get('rounds', '?')}, scale={a_meta.get('scale', '?')})"
        ),
        "",
        (
            "| Scenario | Competitor | httpx Before -> After (us/req / Delta %) | "
            "Comp (us/req) | Ratio Before -> After |"
        ),
        "|---|---|---:|---:|---:|",
    ]

    for b_item in b_list:
        scenario = str(b_item["scenario"])
        a_item = a_map.get(scenario)
        if a_item is None:
            continue
        competitor = str(b_item["competitor"])
        b_us = float(b_item["httpx"]["median_us"])
        a_us = float(a_item["httpx"]["median_us"])
        delta = _fmt_delta_pct(b_us, a_us)

        b_other = b_item.get("other")
        a_other = a_item.get("other")
        if b_other is not None and a_other is not None:
            comp_col = (
                f"{float(b_other['median_us']):,.1f} -> "
                f"{float(a_other['median_us']):,.1f}"
            )
        else:
            comp_col = "-"

        b_ratio = b_item.get("latency_ratio")
        a_ratio = a_item.get("latency_ratio")
        if b_ratio is not None and a_ratio is not None:
            ratio_col = f"{float(b_ratio):.2f}x -> **{float(a_ratio):.2f}x**"
        else:
            ratio_col = "-"

        lines.append(
            f"| `{scenario}` | `{competitor}` | "
            f"{b_us:,.1f} -> {a_us:,.1f} ({delta}) | {comp_col} | {ratio_col} |"
        )

    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Compare baseline and after JSON snapshots produced by "
            "bench_e2e_loopback.py (--json / --profile --json) or "
            "bench_vs_competitors.py (--json)."
        )
    )
    parser.add_argument(
        "baseline",
        type=pathlib.Path,
        help="Path to baseline JSON output.",
    )
    parser.add_argument(
        "after",
        type=pathlib.Path,
        help="Path to post-optimization JSON output.",
    )
    parser.add_argument(
        "--title",
        type=str,
        default=None,
        help="Optional custom Markdown section heading.",
    )
    args = parser.parse_args(argv)

    before = _load_json(args.baseline)
    after = _load_json(args.after)

    if "benchmarks" in before and "benchmarks" in after:
        print(compare_benchmarks(before, after, title=args.title))
        return 0
    if "profiles" in before and "profiles" in after:
        print(compare_profiles(before, after, title=args.title))
        return 0
    if "comparisons" in before and "comparisons" in after:
        print(compare_competitors(before, after, title=args.title))
        return 0

    parser.error(
        "Inputs must both contain 'benchmarks', both contain 'profiles', "
        "or both contain 'comparisons'."
    )


if __name__ == "__main__":
    sys.exit(main())
