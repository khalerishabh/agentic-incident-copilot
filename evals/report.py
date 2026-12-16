"""Summarise an eval run: python -m evals.report evals/results/<run_id>/rows.jsonl"""

import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any


def load_rows(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _rate(part: int, whole: int) -> str:
    return f"{part}/{whole} ({100 * part / whole:.0f}%)" if whole else "-"


def summarize(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    by_model: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        if row.get("model"):
            by_model[row["model"]].append(row)
    out: dict[str, dict[str, Any]] = {}
    for model, runs in by_model.items():
        ok = [r for r in runs if not r.get("error")]
        seconds = [r["seconds"] for r in ok]
        agents = [a for r in ok for a in r["agents"]]
        calls = sum(a["tool_calls"] for a in agents)
        failures = sum(a["tool_failures"] for a in agents)

        def count(key: str, runs: list[dict[str, Any]] = ok) -> int:
            return sum(1 for r in runs if r["score"][key])

        g = {k: sum(r["grounding"][k] for r in ok) for k in ("evidence", "evidence_tool_called")}
        nums = sum(r["grounding"]["numbers"] + r["rca_grounding"]["numbers"] for r in ok)
        grounded = sum(
            r["grounding"]["numbers_grounded"] + r["rca_grounding"]["numbers_grounded"] for r in ok
        )
        out[model] = {
            "runs": len(runs),
            "errors": len(runs) - len(ok),
            "service": _rate(count("service_correct"), len(ok)),
            "category": _rate(count("category_correct"), len(ok)),
            "fix": _rate(count("fix_correct"), len(ok)),
            "fully_correct": _rate(count("fully_correct"), len(ok)),
            "median_seconds": round(statistics.median(seconds), 1) if seconds else None,
            "max_seconds": max(seconds) if seconds else None,
            "mean_tokens": round(statistics.mean(r["tokens"] for r in ok)) if ok else None,
            "tool_failures": _rate(failures, calls),
            "evidence_cites_called_tool": _rate(g["evidence_tool_called"], g["evidence"]),
            "numbers_grounded": _rate(grounded, nums),
        }
    return out


LABELS = {
    "runs": "Runs",
    "errors": "Crashed runs",
    "service": "Root-cause service correct",
    "category": "Category correct",
    "fix": "Fix correct",
    "fully_correct": "Fully correct",
    "median_seconds": "Median seconds",
    "max_seconds": "Max seconds",
    "mean_tokens": "Mean tokens",
    "tool_failures": "Tool call failures",
    "evidence_cites_called_tool": "Evidence cites a tool it called",
    "numbers_grounded": "Numbers found in tool output",
}


def render(rows: list[dict[str, Any]]) -> str:
    summary = summarize(rows)
    models = list(summary)
    lines = ["# Eval summary", ""]
    if models:
        lines += ["| | " + " | ".join(models) + " |", "|---|" + "---|" * len(models)]
        for key, label in LABELS.items():
            values = " | ".join(str(summary[m][key]) for m in models)
            lines.append(f"| {label} | {values} |")
    else:
        lines.append("No investigation ran: see the errors below.")

    lines += ["", "## Per incident", "", "| Incident | Model | Root cause | Fix | Result | s |"]
    lines.append("|---|---|---|---|---|---|")
    for r in rows:
        if r.get("error"):
            lines.append(f"| {r['incident']} | {r.get('model')} | ERROR: {r['error']} | | | |")
            continue
        rc, fix = r.get("root_cause") or {}, r.get("fix") or {}
        truth = r["truth"]
        verdict = "correct" if r["score"]["fully_correct"] else _what_failed(r["score"])
        lines.append(
            f"| {r['incident']} | {r['model']} | {rc.get('service')}/{rc.get('category')} "
            f"(want {truth['service']}/{truth['category']}) | {fix.get('action')} "
            f"{fix.get('target') or ''} | {verdict} | {r['seconds']} |"
        )

    ungrounded = [
        (r["incident"], r["model"], u)
        for r in rows
        if not r.get("error")
        for u in r["grounding"]["ungrounded"] + r["rca_grounding"]["ungrounded"]
    ]
    if ungrounded:
        lines += ["", "## Claims not found in any tool output", ""]
        lines += [f"- {inc} / {model}: {u}" for inc, model, u in ungrounded]
    return "\n".join(lines) + "\n"


def _what_failed(score: dict[str, bool]) -> str:
    names = {"service_correct": "service", "category_correct": "category", "fix_correct": "fix"}
    return "wrong " + ", ".join(v for k, v in names.items() if not score[k])


def write_summary(rows_path: Path) -> str:
    text = render(load_rows(rows_path)) if rows_path.exists() else "no rows recorded\n"
    rows_path.with_name("summary.md").write_text(text, encoding="utf-8")
    return text


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    print(write_summary(Path(sys.argv[1])))
