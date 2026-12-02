"""Measure retrieval quality on a fixed question set.

Usage (after `python main.py --ingest`):
    python scripts/evaluate_retrieval.py                       # eval/tuva_questions.yaml, k=5
    python scripts/evaluate_retrieval.py --k 10 --questions eval/tuva_questions.yaml

Metrics (no LLM needed to score, only to retrieve):
    hit_rate@k  share of questions where an expected source is in the top k chunks
    MRR         mean reciprocal rank: 1/rank of the FIRST expected chunk, averaged
                over questions (0 when none is in the top k). 1.0 = always first.

Each run appends one row per metric to logs/retrieval_eval_runs.csv, with a hash
of config.yaml, so runs before and after a change can be compared.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

ROOT = Path(__file__).resolve().parents[1]


def matches(metadata: Dict[str, Any], rule: Dict[str, str]) -> bool:
    """True if a retrieved chunk's metadata satisfies one expected-source rule."""
    name = str(metadata.get("dbt_name") or "")
    if "dbt_name" in rule:
        return name == rule["dbt_name"]
    if "dbt_name_prefix" in rule:
        return name.startswith(rule["dbt_name_prefix"])
    if "path" in rule:
        path = str(metadata.get("path") or "").rstrip("/")
        return path == rule["path"].rstrip("/")
    if "file_path" in rule:
        return str(metadata.get("file_path") or "").lstrip("/") == rule["file_path"].lstrip("/")
    raise ValueError(f"Unknown rule: {rule}")


def first_hit_rank(retrieved: List[Dict[str, Any]], expected: List[Dict[str, str]], k: int) -> Optional[int]:
    """1-based rank of the first retrieved chunk matching any rule, within top k."""
    for rank, metadata in enumerate(retrieved[:k], start=1):
        if any(matches(metadata, rule) for rule in expected):
            return rank
    return None


def score(ranks: List[Optional[int]]) -> Dict[str, float]:
    n = len(ranks) or 1
    return {
        "hit_rate": sum(r is not None for r in ranks) / n,
        "mrr": sum(1.0 / r for r in ranks if r) / n,
    }


def config_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:12] if path.exists() else "none"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--questions", default=str(ROOT / "eval" / "tuva_questions.yaml"))
    parser.add_argument("--config", default=str(ROOT / "config.yaml"))
    parser.add_argument("--k", type=int, default=5)
    parser.add_argument("--out", default=str(ROOT / "logs" / "retrieval_eval_runs.csv"))
    args = parser.parse_args()

    sys.path.insert(0, str(ROOT / "src"))
    from rag_ing.orchestrator import RAGOrchestrator  # imported late: heavy

    questions = yaml.safe_load(Path(args.questions).read_text())["questions"]
    rag = RAGOrchestrator(args.config)

    ranks: List[Optional[int]] = []
    print(f"{'id':32} rank  top source")
    for q in questions:
        result = rag.query_retrieval.process_query(q["question"])
        retrieved = [d.metadata for d in result["documents"]]
        rank = first_hit_rank(retrieved, q["expected"], args.k)
        ranks.append(rank)
        top = retrieved[0].get("dbt_name") or retrieved[0].get("path") or retrieved[0].get("source") if retrieved else "-"
        print(f"{q['id']:32} {rank if rank else '-':>4}  {top}")

    metrics = score(ranks)
    print(f"\nhit_rate@{args.k} = {metrics['hit_rate']:.2f}   MRR@{args.k} = {metrics['mrr']:.3f}   (n={len(ranks)})")

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    new_file = not out.exists()
    run_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with out.open("a", newline="") as f:
        writer = csv.writer(f)
        if new_file:
            writer.writerow(["run_at_utc", "config_hash", "questions", "k", "metric", "value"])
        for name, value in metrics.items():
            writer.writerow([run_at, config_hash(Path(args.config)), Path(args.questions).name, args.k, name, f"{value:.4f}"])
    print(f"Saved to {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
