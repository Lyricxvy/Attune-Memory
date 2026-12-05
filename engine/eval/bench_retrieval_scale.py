"""固定规模的检索正反例与耗时。"""

from __future__ import annotations

import argparse
import hashlib
import json
import statistics
import time

from attune_memory import Memory
from attune_memory.search import build_candidates
from attune_memory.text import segments


def run(size: int) -> dict:
    with Memory() as memory:
        cases = []
        for index in range(size):
            token = "tag" + hashlib.sha256(str(index).encode()).hexdigest()[:12]
            row = memory.add(f"光谱样品编号 {token}", "domain", "fact", domain_key="lab",
                             keywords=[token], confidence=0.95, explicit=True)["memory"]
            if index < 12:
                cases.append((token, row["id"]))
        if memory.count() != size:
            raise ValueError("规模夹具入库条数不符")
        samples = []
        matches = 0
        candidate_matches = 0
        total_retrieved = 0
        for query, expected in cases:
            candidates = build_candidates(memory.store, domain="lab", terms=segments(query))
            candidate_matches += any(row["id"] == expected for row in candidates)
            started = time.perf_counter()
            results = memory.search(query, domain="lab", limit=5)
            samples.append((time.perf_counter() - started) * 1000)
            matches += any(row["id"] == expected for row in results)
            total_retrieved += len(results)
        negative_hits = len(memory.search("unrelatedmarbles", domain="lab", limit=5))
        return {
            "rows": size, "positive_cases": len(cases),
            "candidate_recall": candidate_matches / len(cases),
            "recall_at_5": matches / len(cases),
            "precision_at_5": matches / total_retrieved if total_retrieved else 0,
            "negative_hits": negative_hits, "median_ms": round(statistics.median(samples), 3),
            "max_ms": round(max(samples), 3),
        }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--n", type=int, nargs="+", default=[500, 2000, 5000])
    args = parser.parse_args(argv)
    if min(args.n) < 12:
        parser.error("每个规模至少包含 12 条正例")
    results = [run(size) for size in args.n]
    print(json.dumps(results, ensure_ascii=False, indent=2))
    return int(any(row["recall_at_5"] != 1 or row["precision_at_5"] != 1
                   or row["negative_hits"] for row in results))


if __name__ == "__main__":
    raise SystemExit(main())
