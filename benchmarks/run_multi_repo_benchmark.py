"""多仓库检索与无答案阈值曲线。

题目仍是手工编写的开发集，输出分仓库和逐题结果。无答案曲线只评估候选分数阈值，
不代表模型拒答能力；阈值没有在独立留出集校准。
"""
from __future__ import annotations

import hashlib
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = ROOT.parents[1]
sys.path.insert(0, str(ROOT))

import codegraph_agent as cg


def load_tasks(path: Path) -> list[dict[str, Any]]:
    rows = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid JSONL at line {line_number}: {exc}") from exc
        if (not isinstance(row, dict) or not isinstance(row.get("id"), str)
                or not isinstance(row.get("repo"), str)
                or not isinstance(row.get("query"), str)
                or type(row.get("answerable")) is not bool
                or not isinstance(row.get("targets"), list)):
            raise ValueError(f"invalid task schema at line {line_number}")
        if row["answerable"] != bool(row["targets"]):
            raise ValueError(f"answerable and targets disagree at line {line_number}")
        rows.append(row)
    return rows


def evaluate_mode(indices: dict[str, dict[str, Any]], tasks: list[dict[str, Any]],
                  mode: str, k: int, thresholds: list[float]) -> dict[str, Any]:
    rows = []
    for task in tasks:
        index = indices[task["repo"]]
        ranked = cg.search(index, task["query"], mode=mode, limit=max(k, 10))
        rank_by_id = {item["id"]: position for position, item in enumerate(ranked, 1)}
        targets = set(task["targets"])
        target_rank = min((rank_by_id[target] for target in targets if target in rank_by_id),
                          default=None)
        target_score = next((item["score"] for item in ranked
                             if item["id"] in targets), None)
        rows.append({
            "id": task["id"], "repo": task["repo"], "answerable": task["answerable"],
            "query": task["query"], "targets": sorted(targets),
            "target_rank": target_rank, "target_score": target_score,
            "top_score": ranked[0]["score"] if ranked else None,
            "top": [{"id": item["id"], "score": item["score"]} for item in ranked[:k]],
        })

    answerable_rows = [row for row in rows if row["answerable"]]
    no_answer_rows = [row for row in rows if not row["answerable"]]
    retrieval_hits = sum(row["target_rank"] is not None and row["target_rank"] <= k
                         for row in answerable_rows)
    reciprocal = sum(1 / row["target_rank"] for row in answerable_rows
                     if row["target_rank"] is not None and row["target_rank"] <= k)
    threshold_curve = []
    for threshold in thresholds:
        accepted_answerable = sum(
            row["target_rank"] is not None and row["target_rank"] <= k
            and row["target_score"] is not None and row["target_score"] >= threshold
            for row in answerable_rows)
        correctly_abstained = sum(
            row["top_score"] is None or row["top_score"] < threshold
            for row in no_answer_rows)
        wrong_no_answer = len(no_answer_rows) - correctly_abstained
        recall_answerable = accepted_answerable / len(answerable_rows) if answerable_rows else 0.0
        recall_no_answer = correctly_abstained / len(no_answer_rows) if no_answer_rows else 0.0
        threshold_curve.append({
            "min_target_score": threshold,
            "answerable_accepted": accepted_answerable,
            "answerable_total": len(answerable_rows),
            "no_answer_abstained": correctly_abstained,
            "no_answer_total": len(no_answer_rows),
            "false_answer_on_no_answer": wrong_no_answer,
            "balanced_accuracy": round((recall_answerable + recall_no_answer) / 2, 4),
        })
    per_repo = {}
    for repo in sorted({row["repo"] for row in rows}):
        selected = [row for row in answerable_rows if row["repo"] == repo]
        hits = sum(row["target_rank"] is not None and row["target_rank"] <= k for row in selected)
        per_repo[repo] = {"answerable_tasks": len(selected), "hit_at_k": hits,
                          "denominator": len(selected),
                          "hit_rate": round(hits / len(selected), 4) if selected else None}
    return {
        "answerable_retrieval": {
            "hit_at_k": retrieval_hits, "denominator": len(answerable_rows),
            "hit_rate": round(retrieval_hits / len(answerable_rows), 4) if answerable_rows else None,
            "mrr_at_k": round(reciprocal / len(answerable_rows), 4) if answerable_rows else None,
        },
        "no_answer_tasks": len(no_answer_rows),
        "per_repo": per_repo,
        "threshold_curve": threshold_curve,
        "rows": rows,
    }


def main() -> int:
    task_path = ROOT / "benchmarks" / "multi_repo_tasks.jsonl"
    tasks = load_tasks(task_path)
    indices = {}
    repos = sorted({task["repo"] for task in tasks})
    for repo in repos:
        path = (REPO_ROOT / repo).resolve()
        if not path.is_dir():
            raise SystemExit(f"repository not found: {path}")
        indices[repo] = cg.build_index(path)
    thresholds = [0, 20, 40, 60, 80, 100, 120, 150]
    modes = {mode: evaluate_mode(indices, tasks, mode, 5, thresholds)
             for mode in ("lexical", "hybrid", "graph")}
    report = {
        "generated_at_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "task_file": str(task_path.relative_to(REPO_ROOT)),
        "task_sha256": hashlib.sha256(task_path.read_bytes()).hexdigest(),
        "repositories": {repo: {"fingerprint": index["fingerprint"],
                                "file_count": index["file_count"],
                                "symbol_count": index["symbol_count"],
                                "parse_errors": len(index["errors"])}
                          for repo, index in indices.items()},
        "task_count": len(tasks),
        "answerable_count": sum(task["answerable"] for task in tasks),
        "no_answer_count": sum(not task["answerable"] for task in tasks),
        "k": 5, "modes": modes,
        "limitations": [
            "Small hand-written development set. Labels are not blinded.",
            "All indexed repositories are local Python projects. This does not validate other languages.",
            "No-answer threshold curve uses an uncalibrated score sweep. It does not validate model refusal behavior.",
            "This benchmark measures symbol retrieval only. It does not measure LLM repair success, latency, or cost.",
        ],
    }
    output = ROOT / "artifacts" / "multi_repo_evaluation.json"
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    summary = {mode: {"answerable_retrieval": result["answerable_retrieval"],
                      "per_repo": result["per_repo"],
                      "threshold_curve": result["threshold_curve"]}
               for mode, result in modes.items()}
    print(json.dumps({"output": str(output), "task_count": len(tasks),
                      "repositories": list(indices), "results": summary},
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
