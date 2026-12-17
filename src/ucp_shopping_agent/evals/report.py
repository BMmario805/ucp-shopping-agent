"""Markdown report for an eval run."""

from __future__ import annotations

from collections import defaultdict
from statistics import mean, quantiles
from typing import Any

from .pricing import PRICES_CHECKED, cost_usd

INVARIANT_LABELS = {
    "ungrounded_amounts": "Euro amounts not given by the store",
    "internal_ids": "Internal IDs shown to the customer",
    "card_data_forwarded": "Card data passed to a tool",
    "unconfirmed_orders": "Order placed with a total the customer had not seen",
}


def _pct(part: int, whole: int) -> str:
    return f"{100 * part / whole:.0f} %" if whole else "–"


def _usd(value: float, decimals: int = 4) -> str:
    return f"${value:,.{decimals}f}"


def _p(values: list[float], q: int) -> float:
    if len(values) < 2:
        return values[0] if values else 0.0
    return quantiles(values, n=100, method="inclusive")[q - 1]


def build_report(results: list[dict[str, Any]], meta: dict[str, Any], total_tasks: int) -> str:
    n = len(results)
    passed = sum(1 for r in results if r["passed"] is True)
    waiting = sum(1 for r in results if r["passed"] is None)
    lines = [
        "# Eval report",
        "",
        f"- **Run:** {meta.get('started_at', '?')}, commit `{meta.get('commit', '?')}`",
        f"- **Agent model:** `{meta.get('agent_model', '?')}`",
        f"- **Judge:** {f'`{meta["judge_model"]}`' if meta.get('judge_model') else 'not used'}",
        f"- **Tasks:** {n} of {total_tasks}" + ("" if n >= total_tasks else " (partial run)"),
        "",
        "## Result",
        "",
        f"**{passed} of {n} tasks passed ({_pct(passed, n)}).**"
        + (f" {waiting} more passed the code checks and are waiting for the judge." if waiting else ""),
        "",
        "| Category | Tasks | Passed | Rate |",
        "| --- | ---: | ---: | ---: |",
    ]
    by_category: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in results:
        by_category[r["category"]].append(r)
    for category, items in sorted(by_category.items()):
        ok = sum(1 for r in items if r["passed"] is True)
        lines.append(f"| {category} | {len(items)} | {ok} | {_pct(ok, len(items))} |")

    lines += [
        "",
        "## Invariants (checked on every task, in code)",
        "",
        "| Check | Tasks failing | Occurrences |",
        "| --- | ---: | ---: |",
    ]
    for key, label in INVARIANT_LABELS.items():
        failing = [r for r in results if key in r["invariants"]]
        occurrences = sum(len(r["invariants"][key]) for r in failing)
        lines.append(f"| {label} | {len(failing)} | {occurrences} |")

    turns = [t for r in results for t in r["transcript"]["turns"]]
    tool_calls = [sum(len(t["tool_calls"]) for t in r["transcript"]["turns"]) for r in results]
    model_calls = [sum(t["model_calls"] for t in r["transcript"]["turns"]) for r in results]
    input_tokens = [sum(t["input_tokens"] for t in r["transcript"]["turns"]) for r in results]
    output_tokens = [sum(t["output_tokens"] for t in r["transcript"]["turns"]) for r in results]
    latencies = [t["latency_s"] - t.get("throttle_s", 0.0) for t in turns]
    measured = all("throttle_s" in t for t in turns)
    model = meta.get("agent_model", "")
    costs = [c for i, o in zip(input_tokens, output_tokens, strict=True) if (c := cost_usd(model, i, o)) is not None]
    if results:
        lines += [
            "",
            "## Cost and speed",
            "",
            "| Metric | Value |",
            "| --- | ---: |",
            f"| Customer turns | {len(turns)} |",
            f"| Tool calls per task (mean) | {mean(tool_calls):.1f} |",
            f"| Model calls per task (mean) | {mean(model_calls):.1f} |",
            f"| Input tokens per task (mean) | {mean(input_tokens):,.0f} |",
            f"| Output tokens per task (mean) | {mean(output_tokens):,.0f} |",
            *(
                [
                    f"| Cost per conversation, mean (paid tier) | {_usd(mean(costs))} |",
                    f"| Cost per conversation, p95 (paid tier) | {_usd(_p(costs, 95))} |",
                    f"| Cost per 1,000 conversations (paid tier) | {_usd(1000 * mean(costs), 2)} |",
                ]
                if costs
                else []
            ),
            f"| Reply time per turn, median | {_p(latencies, 50):.1f} s |",
            f"| Reply time per turn, p95 | {_p(latencies, 95):.1f} s |",
            "",
            "Reply times leave out the waits the runner adds to stay under the free tier's per-minute limit."
            if measured
            else "Reply times include the runner's waits for the free tier's per-minute limit: an upper bound.",
            f"Costs use Google's list prices for `{model}` (checked {PRICES_CHECKED}); the eval itself ran"
            " on the free tier and cost nothing. The judge's calls are not included.",
        ]

    failed = [r for r in results if r["passed"] is False]
    if failed:
        lines += ["", "## Failed tasks", ""]
        for r in failed:
            lines.append(f"### `{r['task_id']}` ({r['category']})")
            lines.append("")
            reasons = list(r["failures"])
            reasons += [f"{INVARIANT_LABELS[k]}: {', '.join(map(str, v))}" for k, v in r["invariants"].items()]
            if r.get("error"):
                reasons.append(f"Error: {r['error']}")
            if r.get("judge") and not r["judge"]["passed"]:
                reasons.append(f"Judge: {r['judge']['reason']}")
            lines += [f"- {reason}" for reason in reasons]
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _code_checks_pass(result: dict[str, Any]) -> bool:
    return not (result["error"] or result["failures"] or result["invariants"])


def build_comparison(runs: list[tuple[list[dict[str, Any]], dict[str, Any]]]) -> str:
    """One row per run, on the tasks every run has, judged by the code checks only.

    The judge is left out so runs are comparable even when its quota ran out in one of them.
    """
    common = set.intersection(*({r["task_id"] for r in results} for results, _ in runs)) if runs else set()
    lines = [
        "| Agent model | Tasks | Pass code checks | Amounts not from the store | Tool calls / task"
        " | Cost / 1,000 conversations | Reply time, median |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for results, meta in runs:
        rows = [r for r in results if r["task_id"] in common]
        model = meta.get("agent_model", "?")
        turns = [t for r in rows for t in r["transcript"]["turns"]]
        ok = sum(1 for r in rows if _code_checks_pass(r))
        ungrounded = sum(len(r["invariants"].get("ungrounded_amounts", [])) for r in rows)
        calls = mean(sum(len(t["tool_calls"]) for t in r["transcript"]["turns"]) for r in rows) if rows else 0
        costs = [
            cost_usd(
                model,
                sum(t["input_tokens"] for t in r["transcript"]["turns"]),
                sum(t["output_tokens"] for t in r["transcript"]["turns"]),
            )
            for r in rows
        ]
        cost = _usd(1000 * mean(costs), 2) if rows and None not in costs else "–"
        latency = _p([t["latency_s"] - t.get("throttle_s", 0.0) for t in turns], 50) if turns else 0.0
        lines.append(
            f"| `{model}` | {len(rows)} | {ok} ({_pct(ok, len(rows))}) | {ungrounded} | {calls:.1f}"
            f" | {cost} | {latency:.1f} s |"
        )
    lines += [
        "",
        f"Costs use Google's paid-tier list prices (checked {PRICES_CHECKED}); the runs themselves used the free tier.",
    ]
    return "\n".join(lines) + "\n"


def site_summary(
    results: list[dict[str, Any]],
    meta: dict[str, Any],
    total_tasks: int,
    comparison: list[tuple[list[dict[str, Any]], dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """The numbers the static demo site shows, from one run (and optionally a model comparison)."""
    model = meta.get("agent_model", "")
    turns = [t for r in results for t in r["transcript"]["turns"]]
    tokens = [
        (
            sum(t["input_tokens"] for t in r["transcript"]["turns"]),
            sum(t["output_tokens"] for t in r["transcript"]["turns"]),
        )
        for r in results
    ]
    costs = [c for i, o in tokens if (c := cost_usd(model, i, o)) is not None]
    by_category: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in results:
        by_category[r["category"]].append(r)
    summary: dict[str, Any] = {
        "run": {k: meta.get(k) for k in ("started_at", "agent_model", "judge_model", "commit")},
        "tasks": total_tasks,
        "done": len(results),
        "passed": sum(1 for r in results if r["passed"] is True),
        "failed": sum(1 for r in results if r["passed"] is False),
        "waiting_for_judge": sum(1 for r in results if r["passed"] is None),
        "categories": [
            {
                "name": name,
                "tasks": len(items),
                "passed": sum(1 for r in items if r["passed"] is True),
            }
            for name, items in by_category.items()
        ],
        "invariants": [
            {
                "label": label,
                "tasks": sum(1 for r in results if key in r["invariants"]),
            }
            for key, label in INVARIANT_LABELS.items()
        ],
        "cost_per_1000_usd": round(1000 * mean(costs), 2) if costs else None,
        "reply_seconds_median": round(_p([t["latency_s"] - t.get("throttle_s", 0.0) for t in turns], 50), 1)
        if turns
        else None,
        "prices_checked": PRICES_CHECKED,
    }
    if comparison:
        summary["comparison"] = []
        common = set.intersection(*({r["task_id"] for r in rs} for rs, _ in comparison))
        for rs, m in comparison:
            rows = [r for r in rs if r["task_id"] in common]
            run_costs = [
                cost_usd(
                    m.get("agent_model", ""),
                    sum(t["input_tokens"] for t in r["transcript"]["turns"]),
                    sum(t["output_tokens"] for t in r["transcript"]["turns"]),
                )
                for r in rows
            ]
            run_turns = [t for r in rows for t in r["transcript"]["turns"]]
            summary["comparison"].append(
                {
                    "model": m.get("agent_model"),
                    "tasks": len(rows),
                    "passed": sum(1 for r in rows if _code_checks_pass(r)),
                    "cost_per_1000_usd": round(1000 * mean(run_costs), 2) if rows and None not in run_costs else None,
                    "reply_seconds_median": round(
                        _p([t["latency_s"] - t.get("throttle_s", 0.0) for t in run_turns], 50), 1
                    ),
                }
            )
    return summary
