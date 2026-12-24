"""重建本地索引，并离线重跑两套固定检索题集。"""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import codegraph_agent as cg


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", type=Path, default=ROOT.parent / "deepwiki-open")
    parser.add_argument("--rebuild", action="store_true", help="强制重新解析源码并建立索引")
    parser.add_argument("--k", type=int, default=5)
    args = parser.parse_args()
    artifacts = ROOT / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)
    index_path = artifacts / "deepwiki-index.json"
    if args.rebuild or not index_path.exists():
        index = cg.build_index(args.repo)
        cg.save_index(index, index_path)
    else:
        index = cg.load_index(index_path)
        if not cg.index_is_fresh(index):
            index = cg.build_index(args.repo)
            cg.save_index(index, index_path)
    ids = {s["id"] for s in index["symbols"]}
    benchmark_rows = {}
    for task_file, result_file in (("repository_eval_v1.jsonl", "repository_eval_v1_results.json"),
                                  ("codemap_tasks.jsonl", "codemap_eval_results.json")):
        task_path = ROOT / "benchmarks" / task_file
        tasks = read_jsonl(task_path)
        missing = []
        for task in tasks:
            targets = task.get("targets")
            targets = targets if isinstance(targets, list) else [targets]
            missing.extend((task.get("id"), target) for target in targets if target not in ids)
        if missing:
            raise SystemExit(f"Benchmark targets missing from index: {missing[:10]}")
        result = cg.evaluate(index, tasks, k=args.k)
        result["index_fingerprint"] = index["fingerprint"]
        result_path = artifacts / result_file
        result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        benchmark_rows[task_file] = {
            "sha256": sha256(task_path), "question_count": len(tasks),
            "labeling": "manually authored with source knowledge; not blinded; exact symbol targets",
            "k": args.k,
            "results": {mode: {k: row[k] for k in ("hits", "denominator", "hit_at_k", "mrr_at_k")}
                        for mode, row in result["modes"].items()}}
    try:
        commit = subprocess.check_output(["git", "-C", str(args.repo.resolve()), "rev-parse", "HEAD"],
                                         text=True, stderr=subprocess.DEVNULL).strip()
    except (OSError, subprocess.CalledProcessError):
        commit = None
    manifest = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "upstream": {"name": "DeepWiki-Open", "url": "https://github.com/AsyncFuncAI/deepwiki-open",
                     "commit": commit, "license": "MIT"},
        "index": {"format_version": index["version"], "fingerprint_sha256": index["fingerprint"],
                  "python_files": index["file_count"], "indexed_modules": index["indexed_module_count"],
                  "symbols": index["symbol_count"], "parse_errors": len(index["errors"]),
                  "resolved_call_edges": sum(len(s["calls"]) for s in index["symbols"]),
                  "resolution_counts": {mode: sum(1 for s in index["symbols"] for e in s["calls"]
                                                   if e["resolution"] == mode)
                                        for mode in sorted({e["resolution"] for s in index["symbols"] for e in s["calls"]})}},
        "benchmarks": benchmark_rows,
        "limitations": ["Small hand-authored single-repository benchmarks; not blinded.",
                        "Explicit synonym map and known target set may bias retrieval results.",
                        "No latency, provider API cost, or generalization claim is measured."]}
    manifest_path = artifacts / "benchmark_manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"index": manifest["index"],
                      "benchmarks": {name: spec["results"] for name, spec in benchmark_rows.items()},
                      "manifest": str(manifest_path)}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
