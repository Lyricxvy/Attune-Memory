#!/usr/bin/env python3
"""确定性判分器（无 LLM judge）。

职责边界（这是"防自证"的关键）：
  * 输入只有两样：predictions.jsonl（模型/系统的排名）+ 外部数据集文件（标准答案）。
  * 本文件不 import 引擎、不读运行配置、不知道是谁跑的。
  * 同一份 predictions 任何人重跑都应得到同一个分数。

指标定义（写死在文档里，跑之前冻结）：
  Recall@k        = |top-k 去重单元 ∩ 标准答案单元| / |标准答案单元|
  Hit@k           = 1 如果 top-k 里至少有一个标准答案单元
  Random Recall@k = k / n（无放回抽样的期望召回，n=该 case 的候选单元数）
"""
from __future__ import annotations

import argparse
import json
import math
import os
from dataclasses import dataclass
from typing import Iterable


# --------------------------------------------------------------------- 基本指标
def dedup_units(ranked: Iterable[str | None]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for u in ranked:
        if not u or u in seen:
            continue
        seen.add(u)
        out.append(u)
    return out


def recall_at(ranked: list[str], gold: list[str], k: int) -> float:
    if not gold:
        return float("nan")
    top = set(dedup_units(ranked)[:k])
    evidence = set(gold)
    return len(top & evidence) / len(evidence)


def hit_at(ranked: list[str], gold: list[str], k: int) -> float:
    if not gold:
        return float("nan")
    return 1.0 if set(dedup_units(ranked)[:k]) & set(gold) else 0.0


def random_recall(k: int, n_units: int) -> float:
    """无放回抽 k 个单元时，覆盖标准答案比例的期望值 = k/n（截到 1）。"""
    if n_units <= 0:
        return float("nan")
    return min(k, n_units) / n_units


# --------------------------------------------------------------------- 汇总
@dataclass
class CaseScore:
    case_id: str
    category: str
    n_units: int
    n_gold: int
    recall: dict[int, float]
    hit: dict[int, float]
    all_evidence: dict[int, float]
    mrr: dict[int, float]


def score_case(case_id: str, category: str, ranked: list[str], gold: list[str],
               n_units: int, ks: list[int]) -> CaseScore:
    ranked = dedup_units(ranked)
    evidence = set(gold)
    first = next((i for i, unit in enumerate(ranked, 1) if unit in evidence), None)
    recall = {k: recall_at(ranked, gold, k) for k in ks}
    return CaseScore(
        case_id=case_id, category=category, n_units=n_units, n_gold=len(evidence),
        recall=recall,
        hit={k: hit_at(ranked, gold, k) for k in ks},
        all_evidence={k: float(recall[k] == 1) if gold else float("nan") for k in ks},
        mrr={k: (1 / first if first and first <= k else 0.0) if gold else float("nan") for k in ks},
    )


def _mean(vals: list[float]) -> float | None:
    vals = [v for v in vals if v == v]     # 去掉 nan
    return round(sum(vals) / len(vals), 4) if vals else None


def aggregate(scores: list[CaseScore], ks: list[int]) -> dict:
    by_cat: dict[str, list[CaseScore]] = {}
    for s in scores:
        by_cat.setdefault(s.category, []).append(s)

    def block(group: list[CaseScore]) -> dict:
        return {
            "n_cases": len(group),
            "recall": {str(k): _mean([s.recall[k] for s in group]) for k in ks},
            "hit": {str(k): _mean([s.hit[k] for s in group]) for k in ks},
            "all_evidence": {str(k): _mean([s.all_evidence[k] for s in group]) for k in ks},
            "mrr": {str(k): _mean([s.mrr[k] for s in group]) for k in ks},
            "random_recall": {str(k): _mean([random_recall(k, s.n_units) for s in group]) for k in ks},
        }

    return {
        "overall": block(scores),
        "by_category": {c: block(g) for c, g in sorted(by_cat.items())},
        "ks": ks,
    }


# --------------------------------------------------------------------- 载入
def load_prediction_rows(path: str) -> dict[str, dict]:
    rows: dict[str, dict] = {}
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            r = json.loads(line)
            case_id = r["case_id"]
            if case_id in rows:
                raise ValueError(f"预测中题号重复：{case_id}")
            if r.get("status", "ok") != "ok":
                raise ValueError(f"题 {case_id} 的运行状态为 {r['status']!r}，无法判分")
            if not isinstance(r.get("ranked"), list):
                raise ValueError(f"题 {case_id} 缺少排名列表")
            rows[case_id] = r
    return rows


def rankings(rows: dict[str, dict]) -> dict[str, list[str]]:
    return {case_id: [unit for unit in row["ranked"] if unit] for case_id, row in rows.items()}


def load_predictions(path: str) -> dict[str, list[str]]:
    return rankings(load_prediction_rows(path))


def validate_predictions(cases, preds: dict[str, list[str]], *, require_all: bool = True) -> None:
    expected = {case.case_id for case in cases}
    if len(expected) != len(cases):
        raise ValueError("数据集题号重复")
    extra = sorted(set(preds) - expected)
    missing = sorted(expected - set(preds))
    if extra or (require_all and missing):
        raise ValueError(f"预测题集不符：缺少 {len(missing)} 题，额外 {len(extra)} 题")
    for case in cases:
        unknown = set(preds.get(case.case_id, ())) - set(case.unit_ids)
        if unknown:
            raise ValueError(f"题 {case.case_id} 的预测含候选池外单元：{sorted(unknown)[:3]}")


def coverage(cases, preds: dict[str, list[str]]) -> dict:
    no_evidence = sum(not case.gold and not getattr(case, "meta", {}).get("abstention") for case in cases)
    pool_missing = sum(bool(set(case.gold) - set(case.unit_ids)) for case in cases)
    return {
        "questions": len(cases),
        "predictions": len(preds),
        "unannotated_questions": no_evidence,
        "unannotated_empty_rankings": sum(not case.gold and not getattr(case, "meta", {}).get("abstention")
                                           and case.case_id in preds and not preds[case.case_id]
                                           for case in cases),
        "questions_with_out_of_pool_gold": pool_missing,
        "out_of_pool_evidence": sum(len(set(case.gold) - set(case.unit_ids)) for case in cases),
        "abstention_questions": sum(bool(getattr(case, "meta", {}).get("abstention")) for case in cases),
        "empty_rankings": sum(not row for row in preds.values()),
    }


def retrieval_observations(cases, rows: dict[str, dict]) -> dict:
    eligible = [case for case in cases if case.gold and not getattr(case, "meta", {}).get("abstention")]
    ingested = [(len(set(case.gold)), rows[case.case_id]["gold_ingested"])
                for case in eligible if "gold_ingested" in rows.get(case.case_id, {})]
    timings = sorted(row["elapsed_ms"] for row in rows.values() if "elapsed_ms" in row)
    return {
        "ingest_observed_questions": len(ingested),
        "zero_gold_ingested_questions": sum(saved == 0 for _, saved in ingested) if ingested else None,
        "ingested_gold": sum(saved for _, saved in ingested) if ingested else None,
        "annotated_gold": sum(expected for expected, _ in ingested) if ingested else None,
        "search_ms": {
            "observations": len(timings),
            "p50": timings[math.ceil(len(timings) * 0.50) - 1] if timings else None,
            "p95": timings[math.ceil(len(timings) * 0.95) - 1] if timings else None,
        },
    }


def diagnostic_ks(overall: dict, ks: list[int]) -> list[int]:
    random_recalls = overall["random_recall"]
    return [k for k in ks if (random_recalls.get(str(k)) or 0.0) >= 0.20]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="确定性判分：只读 predictions + 数据集")
    ap.add_argument("--bench", required=True, choices=["longmemeval", "locomo"])
    ap.add_argument("--data", required=True, help="数据集文件路径")
    ap.add_argument("--predictions", required=True, help="predictions.jsonl")
    ap.add_argument("--ks", default="5,10,20")
    ap.add_argument("--json-out", default=None)
    ap.add_argument("--n", type=int, default=0, help="仅用于复现子集选择（>=0）")
    ap.add_argument("--haystack", type=int, default=0, help="与 run.py 的 --haystack 保持一致")
    ap.add_argument("--seed", type=int, default=None)
    args = ap.parse_args(argv)

    from .benchmarks import load_cases      # 延迟 import：只有读标准答案时才碰数据集

    ks = [int(x) for x in args.ks.split(",") if x.strip()]
    from .benchmarks import DEFAULT_SEED
    from .fetch import dataset_identity
    try:
        if not ks or min(ks) < 1:
            raise ValueError("评分 K 至少为 1")
        identity = dataset_identity(args.data, args.bench)
        cases = load_cases(args.bench, args.data, n=args.n or None,
                           haystack=args.haystack or None, seed=DEFAULT_SEED if args.seed is None else args.seed)
        preds = load_predictions(args.predictions)
        validate_predictions(cases, preds)
    except (OSError, ValueError) as exc:
        print(f"[判分失败] {exc}")
        return 2

    scores: list[CaseScore] = []
    for c in cases:
        ranked = preds[c.case_id]
        if not c.gold or c.meta.get("abstention"):
            continue          # 没有标准答案的 case（如 LoCoMo 对抗题）不计入召回
        scores.append(score_case(c.case_id, c.category, ranked, c.gold, len(c.unit_ids), ks))

    report = aggregate(scores, ks)
    report["bench"] = args.bench
    report.update(identity)
    report["coverage"] = coverage(cases, preds)
    report["excluded_no_gold"] = report["coverage"]["unannotated_questions"]
    text = json.dumps(report, ensure_ascii=False, indent=2)
    print(text)
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as fh:
            fh.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
