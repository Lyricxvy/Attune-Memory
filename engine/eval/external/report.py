#!/usr/bin/env python3
"""把 run 产物 + 判分结果渲染成报告（默认 UNVERIFIED）。

这一层刻意很薄：它只做统计汇总和排版，不产生任何"判定"。判定在 score.py，
证据在 predictions.jsonl。报告之所以可被推翻，是因为任何人都能拿同样的输入
重算出同样的数字。
"""
from __future__ import annotations

import argparse
import json
import os

from . import score
from .benchmarks import load_cases
from .fetch import dataset_identity
from .run import evaluation_fingerprint

BANNER = (
    "> **STATUS: UNVERIFIED** —— 本报告由被测方自己生成，**未经第三方审计**。\n"
    "> 在第三方按《外部评价体系-v1.md》§8 清单逐条核验并签字之前，\n"
    "> 这里的任何数字都不构成「通过」或「合格」。\n"
)


def _pct(v) -> str:
    return "—" if v is None else f"{v * 100:.1f}%"


def _warnings(overall: dict, n_cases: int, ks: list[int]) -> list[str]:
    """把"这个数字没法读"明确写进报告，而不是留给读者自己发现。"""
    out = []
    for k in score.diagnostic_ks(overall, ks):
        rnd = overall["random_recall"][str(k)]
        out.append(f"K={k} 的随机基线为 {_pct(rnd)}，达到 20% 诊断阈值。")
    if 0 < n_cases < 50:
        out.append(f"仅 {n_cases} 道计分题，作为诊断样本。")
    return out


def build(run_dir: str, bench: str, data: str, n: int | None, haystack: int | None,
          ks: list[int]) -> tuple[dict, str, list[dict]]:
    with open(os.path.join(run_dir, "run.json"), encoding="utf-8") as fh:
        run = json.load(fh)
    identity = dataset_identity(data, bench)
    if run.get("bench") != bench or any(
        run.get(key) != identity[key] for key in ("dataset_id", "data_sha256", "data_bytes", "revision")
    ):
        raise ValueError("报告输入和运行记录的数据登记不一致")
    if not ks or min(ks) < 1 or max(ks) > run.get("k", max(ks)):
        raise ValueError("评分 K 超出已保存的排名范围")
    ingest = {}
    ip = os.path.join(run_dir, "ingest.json")
    if os.path.exists(ip):
        with open(ip, encoding="utf-8") as fh:
            ingest = json.load(fh)
    predictions = score.load_prediction_rows(os.path.join(run_dir, "predictions.jsonl"))
    preds = score.rankings(predictions)
    # 子集参数以 run.json 为准：CLI 没显式给就用跑的时候那套，否则重建出来的
    # gold / n_units 与预测对不上（曾把 haystack=20 的运行按 haystack=0 判分，
    # recall@5 从 42.5% 被算成 1.7%）。
    if n is None:
        n = run.get("n_requested")
    if haystack is None:
        haystack = run.get("haystack")
    seed = run.get("seed")
    if seed is None:
        cases = load_cases(bench, data, n=n, haystack=haystack)
    else:
        cases = load_cases(bench, data, n=n, haystack=haystack, seed=int(seed))

    score.validate_predictions(cases, preds)
    if run.get("case_ids") is not None and run["case_ids"] != [case.case_id for case in cases]:
        raise ValueError("评分题集和运行记录不一致")
    rows = []
    scores = []
    for c in cases:
        ranked = preds.get(c.case_id, [])
        if not c.gold or getattr(c, "meta", {}).get("abstention"):
            continue
        s = score.score_case(c.case_id, c.category, ranked, c.gold, len(c.unit_ids), ks)
        scores.append(s)
        rows.append({"case_id": c.case_id, "category": c.category,
                     "gold": c.gold, "gold_size": len(c.gold),
                     "ranked_top": score.dedup_units(ranked)[:10],
                     "recall": {str(k): s.recall[k] for k in ks}})
    agg = score.aggregate(scores, ks)
    agg.update({"bench": bench, "status": "UNVERIFIED", "run": run, "ingest": ingest,
                "scorer_sha256": evaluation_fingerprint("scoring"),
                "observations": score.retrieval_observations(cases, predictions),
                "coverage": score.coverage(cases, preds)})
    agg["excluded_no_gold"] = agg["coverage"]["unannotated_questions"]
    return agg, run_dir, rows


def render(agg: dict, rows: list[dict], run_dir: str, ks: list[int]) -> str:
    run = agg["run"]
    ing = agg.get("ingest") or {}
    overall = agg["overall"]
    L = []
    L.append(f"# 外部评测报告 · {agg['bench']}")
    L.append("")
    L.append(BANNER)
    L.append("## 0. 这次跑的是什么")
    L.append("")
    L.append("| 项 | 值 |")
    L.append("|---|---|")
    L.append(f"| 数据集文件 | `{os.path.basename(run.get('data_path',''))}` |")
    L.append(f"| 数据集标识 / revision / 字节 | {run.get('dataset_id')} / {run.get('revision')} / {run.get('data_bytes')} |")
    L.append(f"| 数据集 sha256 | `{run.get('data_sha256','')}` |")
    L.append(f"| 协议 / 检索路径 | {run.get('protocol')} / {run.get('track')} |")
    L.append(f"| 题数 / 库数 | {run.get('n_cases')} / {run.get('n_shards')} |")
    L.append(f"| 子集参数 | n={run.get('n_requested')}  haystack={run.get('haystack')}  seed={run.get('seed')} |")
    L.append(f"| K | {ks} |")
    L.append(f"| 关键词模式 | {run.get('keywords_mode')} |")
    L.append(f"| 引擎代码指纹 | `{run.get('engine_sha256','')[:16]}…` |")
    L.append(f"| 回放指纹 | `{run.get('runner_sha256', run.get('eval_sha256', ''))}` |")
    L.append(f"| 本次评分指纹 | `{agg['scorer_sha256']}` |")
    L.append(f"| 开始时间 | {run.get('started_at')} |")
    L.append("")
    L.append("## 1. 结果（A-R 检索模式）")
    L.append("")
    L.append("| K | Recall | Hit | 全证据覆盖 | MRR | 随机基线 |")
    L.append("|---|---|---|---|---|---|")
    for k in ks:
        kk = str(k)
        L.append(f"| {k} | {_pct(overall['recall'].get(kk))} | {_pct(overall['hit'].get(kk))} | "
                 f"{_pct(overall['all_evidence'].get(kk))} | {_pct(overall['mrr'].get(kk))} | "
                 f"{_pct(overall['random_recall'].get(kk))} |")
    L.append("")
    cover = agg["coverage"]
    L.append(f"记录 {cover['predictions']}/{cover['questions']} 题，空排名 {cover['empty_rankings']} 题，"
             f"无证据标注 {cover['unannotated_questions']} 题，弃答题 {cover['abstention_questions']} 题，"
             f"候选池外证据 {cover['out_of_pool_evidence']} 个。")
    L.append("")
    warns = _warnings(overall, int(overall.get("n_cases") or 0), ks)
    if warns:
        L.append("> **这份数字不能这么读：**")
        for w in warns:
            L.append(f"> - {w}")
        L.append("")
    L.append("## 2. 分类型")
    L.append("")
    L.append("| 类别 | 题数 | " + " | ".join(f"R@{k}" for k in ks) + " | 随机@5 |")
    L.append("|---" * (2 + len(ks) + 1) + "|")
    for cat, b in agg["by_category"].items():
        L.append(f"| {cat} | {b['n_cases']} | " + " | ".join(
            _pct(b['recall'].get(str(k))) for k in ks) + f" | "
                 f"{_pct(b['random_recall'].get('5'))} |")
    L.append("")
    L.append("## 3. 写入覆盖与检索耗时")
    L.append("")
    if ing:
        L.append(f"- 语料单元 {ing.get('units')}，切块 {ing.get('chunks')}，新增 {ing.get('added')}，"
                 f"准入丢弃 {ing.get('ignored')}，重复判定 {ing.get('touched')}")
        if "updated" in ing:
            L.append(f"- 更新 {ing['updated']}，取代 {ing['superseded']}，RPC 失败 {ing['failed']}")
        rate = ing.get("added_rate", ing.get("ingest_ok_rate"))
        if rate is None and ing.get("chunks"):
            rate = (ing.get("added") or 0) / ing["chunks"]
        L.append(f"- 新增比例 **{_pct(rate)}**（新增块 / 切块），"
                 f"整段未入库单元 {ing.get('dropped_units')}")
        L.append(f"- 本次执行耗时 {ing.get('elapsed_s')}s")
    else:
        L.append("- 缺少 ingest.json")
    observed = agg["observations"]
    if observed["ingest_observed_questions"]:
        L.append(f"- {observed['ingest_observed_questions']} 道计分题有入库观测，"
                 f"其中 {observed['zero_gold_ingested_questions']} 题无标准证据入库。"
                 f"已入库证据 {observed['ingested_gold']}/{observed['annotated_gold']}。")
    elapsed = observed["search_ms"]
    if elapsed["observations"]:
        jobs = sorted({run.get("jobs", 1), *(resume["jobs"] for resume in run.get("resumes", []))})
        L.append(f"- {elapsed['observations']} 次检索，回放并发 {jobs}。"
                 f"p50 {elapsed['p50']} ms，p95 {elapsed['p95']} ms。")
    L.append("")
    L.append(f"## 4. 零召回样例（Recall@{max(ks)}，最多 12 条）")
    L.append("")
    fails = [r for r in rows if r["recall"][str(max(ks))] == 0][:12]
    if not fails:
        L.append("（无）")
    for r in fails:
        L.append(f"- `{r['case_id']}`")
        L.append(f"  - 标准答案：{r['gold'][:3]}")
        L.append(f"  - 实际 top-10：{r['ranked_top']}")
    L.append("")
    L.append("## 5. 已知偏差（读数字前必读）")
    L.append("")
    L.append("- 这是 **A-R 检索模式**：只说明「能否捞到」，不说明「写入治理是否正确」。")
    L.append("- 产品检索至多交付 20 个记忆块，按证据单元去重后排名可能更短。")
    L.append("- 产品索引取候选上限为 200 个记忆块。")
    L.append("- LongMemEval 采用完整会话文本口径；缩小候选仅用于诊断。")
    L.append("- LoCoMo 许可为 CC BY-NC 4.0，仅限非商业研究。")
    L.append("")
    L.append("## 6. 审计签字")
    L.append("")
    L.append("按《外部评价体系-v1.md》§8 的 10 条逐项核验后填写：")
    L.append("")
    L.append("- 审计人：____________  日期：__________")
    L.append("- 数据集哈希是否一致：□是 □否")
    L.append("- 是否复算过分数：□是（复算值 ____） □否")
    L.append("- 结论：□ 准予引用 □ 退回")
    L.append("")
    return "\n".join(L)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="渲染外部评测报告（默认 UNVERIFIED）")
    ap.add_argument("--run-dir", required=True)
    ap.add_argument("--bench", required=True, choices=["longmemeval", "locomo"])
    ap.add_argument("--data", required=True)
    ap.add_argument("--n", type=int, default=0)
    ap.add_argument("--haystack", type=int, default=None,
                    help="不传则用 run.json 记录的值")
    ap.add_argument("--ks", default="5,10,20")
    args = ap.parse_args(argv)
    ks = [int(x) for x in args.ks.split(",") if x.strip()]
    agg, run_dir, rows = build(args.run_dir, args.bench, args.data,
                               args.n or None, args.haystack, ks)
    with open(os.path.join(run_dir, "report.json"), "w", encoding="utf-8") as fh:
        json.dump({k: v for k, v in agg.items() if k != "run"} | {"run_summary": {
            "bench": agg["run"].get("bench"), "case_ids": agg["run"].get("case_ids"),
            "data_sha256": agg["run"].get("data_sha256"),
            "engine_sha256": agg["run"].get("engine_sha256")}}, fh, ensure_ascii=False, indent=2)
    md = render(agg, rows, run_dir, ks)
    with open(os.path.join(run_dir, "report.md"), "w", encoding="utf-8") as fh:
        fh.write(md)
    print(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
