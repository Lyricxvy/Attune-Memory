"""Deterministic BM25 reference over benchmark evidence units."""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

from . import benchmarks
from .fetch import dataset_identity
from .harness import Unit
from .run import evaluation_fingerprint

WORD_PATTERN = re.compile(r"[^\W_]+", re.UNICODE)


def tokens(text: str) -> list[str]:
    return WORD_PATTERN.findall(text.casefold())


class BM25:
    def __init__(self, units: list[Unit]) -> None:
        self.ids = [unit.unit_id for unit in units]
        self.postings: dict[str, list[tuple[int, int]]] = defaultdict(list)
        self.lengths = []
        for index, unit in enumerate(units):
            terms = tokens(unit.text)
            self.lengths.append(len(terms))
            for term, frequency in Counter(terms).items():
                self.postings[term].append((index, frequency))
        self.mean_length = (sum(self.lengths) / len(units) if units else 0) or 1

    def rank(self, query: str, k: int) -> list[str]:
        scores: Counter[int] = Counter()
        for term in dict.fromkeys(tokens(query)):
            postings = self.postings.get(term, ())
            idf = math.log1p((len(self.ids) - len(postings) + 0.5) / (len(postings) + 0.5))
            for index, frequency in postings:
                norm = 1.2 * (0.25 + 0.75 * self.lengths[index] / self.mean_length)
                scores[index] += idf * (2.2 * frequency) / (frequency + norm)
        ranked = sorted(scores, key=lambda index: (-scores[index], self.ids[index]))
        return list(dict.fromkeys(self.ids[index] for index in ranked))[:k]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bench", required=True, choices=("locomo", "longmemeval"))
    parser.add_argument("--data", required=True)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--n", default=0, type=int)
    parser.add_argument("--seed", default=benchmarks.DEFAULT_SEED, type=int)
    parser.add_argument("--k", default=20, type=int)
    args = parser.parse_args(argv)
    if args.n < 0 or args.k < 1:
        parser.error("n 必须非负，k 至少为 1")
    try:
        identity = dataset_identity(args.data, args.bench)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    args.out.mkdir(parents=True)
    started = datetime.now().isoformat(timespec="seconds")
    load = benchmarks.locomo_shards if args.bench == "locomo" else benchmarks.longmemeval_shards
    shards = load(args.data, n=args.n, seed=args.seed)
    case_ids = [case.case_id for shard in shards for case in shard.cases]
    if len(case_ids) != len(set(case_ids)):
        raise ValueError("数据集中有重复题号")
    meta = {
        "schema_version": 3, "track": "raw-bm25",
        "protocol": "full" if identity["official"] and not args.n else "diagnostic",
        "bench": args.bench, "data_path": Path(args.data).name, **identity,
        "n_requested": args.n, "haystack": 0, "seed": args.seed, "k": args.k,
        "keywords_mode": None, "n_shards": len(shards), "n_cases": len(case_ids),
        "case_ids": case_ids, "candidate_sha256": benchmarks.candidate_fingerprint(shards),
        "runner_sha256": evaluation_fingerprint("raw-bm25"),
        "scorer_sha256_at_run": evaluation_fingerprint("scoring"),
        "started_at": started, "jobs": 1, "python": sys.version.split()[0],
    }
    with (args.out / "predictions.jsonl").open("x", encoding="utf-8") as output:
        for shard in shards:
            index = BM25(shard.units)
            for case in shard.cases:
                t0 = time.perf_counter()
                ranked = index.rank(case.query, args.k)
                output.write(json.dumps({"case_id": case.case_id, "ranked": ranked, "status": "ok",
                                         "units": len(case.unit_ids),
                                         "elapsed_ms": round((time.perf_counter() - t0) * 1000, 3)}) + "\n")
    (args.out / "run.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"{args.bench}: {len(case_ids)} 题，{len(shards)} 个分片")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
