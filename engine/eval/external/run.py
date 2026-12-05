#!/usr/bin/env python3
"""跑外部基准，只产出原始产物，不判分。

产物目录（默认 .ext-runs/<bench>-<时间>）：
  run.json            配置 + 数据集 sha256 + 引擎代码指纹 + 耗时
  predictions.jsonl   每个 case 一行：case_id、单元排名、候选覆盖和耗时
  shards/<shard-hash>.json  原子保存该分片的排名、统计和 ID 映射，供续跑
  ingest.json         写入统计（准入丢了多少）
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import shutil
import concurrent.futures
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path

from . import benchmarks
from .fetch import dataset_identity
from .harness import Engine, IngestStats, ingest, ranked_units
from .run_lock import EvaluationBusy, evaluation_lock

ENGINE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def evaluation_fingerprint(track: str) -> str:
    root = Path(__file__).parent
    shared = ("benchmarks.py", "fetch.py", "registry.json")
    inputs = {
        "product": ("harness.py", "run.py", "run_lock.py"),
        "raw-bm25": ("harness.py", "reference.py"),
        "scoring": ("score.py",),
    }
    h = hashlib.sha256()
    for name in sorted((*shared, *inputs[track])):
        h.update(f"{name}:{benchmarks.sha256_file(root / name)}\n".encode())
    return h.hexdigest()


def code_fingerprint(engine_dir: str = ENGINE_DIR) -> dict:
    """引擎代码指纹：让"这份报告对应哪份代码"可查，不依赖 git。"""
    files = []
    for root, _dirs, names in os.walk(engine_dir):
        rel_root = Path(root).relative_to(engine_dir)
        if "__pycache__" in rel_root.parts or "eval" in rel_root.parts:
            continue
        for name in sorted(names):
            if name.endswith(".py"):
                p = os.path.join(root, name)
                files.append((Path(p).relative_to(engine_dir).as_posix(), benchmarks.sha256_file(p)))
    files.sort()
    h = hashlib.sha256()
    for rel, digest in files:
        h.update(f"{rel}:{digest}\n".encode())
    return {"engine_files": len(files), "engine_sha256": h.hexdigest()}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="跑外部基准（A-R），只产生产物不判分")
    ap.add_argument("--bench", required=True, choices=["longmemeval", "locomo"])
    ap.add_argument("--data", required=True)
    ap.add_argument("--engine-dir", default=ENGINE_DIR, help="固定评测代码时可指定被测引擎目录")
    ap.add_argument("--require-engine-sha256", help="仅运行指定指纹的引擎")
    ap.add_argument("--n", type=int, default=0, help="0 = 全量")
    ap.add_argument("--haystack", type=int, default=0,
                    help="每题保留的历史 session 数（0=全量，仅 longmemeval）；证据 session 必留")
    #: 引擎把单次检索硬上限压在 20（const.K_HARD_MAX），超过会被静默截断
    ap.add_argument("--k", type=int, default=20)
    ap.add_argument("--seed", type=int, default=benchmarks.DEFAULT_SEED)
    ap.add_argument("--out", required=True)
    ap.add_argument("--keywords", default="auto", choices=["auto", "bow"],
                    help="写入时给不给 keywords：auto=系统抽取，bow=内容实词（对照）")
    ap.add_argument("--keep-db", action="store_true")
    ap.add_argument("--resume", action="store_true", help="继续兼容的分片检查点")
    ap.add_argument("--jobs", type=int, default=1,
                    help="并行跑几个 shard（每个 shard 独占一个库与 Engine，互不影响）。"
                         "默认 1：串行、日志最好读；真机上 20 题串行要五小时，并行能把"
                         "墙钟压到十几分钟，而**结果与串行完全一致**（shard 之间无共享状态）")
    args = ap.parse_args(argv)
    if args.n < 0 or args.haystack < 0 or not 1 <= args.k <= 20 or args.jobs < 1:
        ap.error("n、haystack 必须非负，k 须在 1 到 20 之间，jobs 至少为 1")
    if args.bench != "longmemeval" and args.haystack:
        ap.error("只有 longmemeval 支持缩小 haystack")
    try:
        identity = dataset_identity(args.data, args.bench)
    except (OSError, ValueError) as exc:
        ap.error(str(exc))
    args.engine_dir = str(Path(args.engine_dir).resolve())
    engine = code_fingerprint(args.engine_dir)
    if not (Path(args.engine_dir) / "attune_memory" / "rpc.py").is_file():
        ap.error("引擎目录缺少 attune_memory/rpc.py")
    if args.require_engine_sha256 and args.require_engine_sha256 != engine["engine_sha256"]:
        ap.error(f"引擎指纹不符，期望 {args.require_engine_sha256}，实际 {engine['engine_sha256']}")

    out = args.out
    os.makedirs(out, exist_ok=True)
    try:
        with evaluation_lock(Path(out) / ".lock"):
            return run_locked(args, identity, out, engine)
    except EvaluationBusy:
        print("已有进程占用这个运行目录。", file=sys.stderr)
        return 4


def run_locked(args: argparse.Namespace, identity: dict, out: str, engine: dict) -> int:
    engine_changed = Path(out) / ".engine-changed"
    if engine_changed.exists():
        print("该目录的引擎曾在运行期间变化，请使用新目录重跑。", file=sys.stderr)
        return 2

    if args.bench == "longmemeval":
        shards = benchmarks.longmemeval_shards(args.data, n=args.n or None,
                                               haystack=args.haystack or None, seed=args.seed)
    else:
        shards = benchmarks.locomo_shards(args.data, n=args.n or None, seed=args.seed)

    run_meta = {
        "bench": args.bench,
        "schema_version": 3, "track": "product",
        "data_path": os.path.basename(args.data),
        **identity,
        "n_requested": args.n, "haystack": args.haystack, "seed": args.seed, "k": args.k,
        "keywords_mode": args.keywords,
        "jobs": max(1, int(args.jobs)),
        "n_shards": len(shards),
        "n_cases": sum(len(s.cases) for s in shards),
        "case_ids": [c.case_id for s in shards for c in s.cases],
        "candidate_sha256": benchmarks.candidate_fingerprint(shards),
        "runner_sha256": evaluation_fingerprint("product"),
        "scorer_sha256_at_run": evaluation_fingerprint("scoring"),
        "protocol": "full" if identity["official"] and not any((args.n, args.haystack, args.keywords != "auto")) else "diagnostic",
        "started_at": datetime.now().isoformat(timespec="seconds"),
        "python": os.sys.version.split()[0],
        **engine,
    }
    run_json_path = os.path.join(out, "run.json")
    if os.path.exists(run_json_path):
        if not args.resume:
            print("运行目录已有结果，请换目录或使用 --resume。", file=sys.stderr)
            return 2
        with open(run_json_path, encoding="utf-8") as fh:
            existing = json.load(fh)
        fields = ("schema_version", "bench", "data_sha256", "n_requested", "haystack", "seed", "k",
                  "keywords_mode", "case_ids", "candidate_sha256", "engine_sha256", "runner_sha256")
        if any(existing.get(key) != run_meta.get(key) for key in fields):
            print("续跑参数、候选池或代码指纹与原运行不一致。", file=sys.stderr)
            return 2
        existing.setdefault("resumes", []).append({
            "at": datetime.now().isoformat(timespec="seconds"),
            "jobs": max(1, int(args.jobs)),
        })
        run_meta = existing
    meta_temporary = Path(run_json_path + ".part")
    meta_temporary.write_text(json.dumps(run_meta, ensure_ascii=False, indent=2), encoding="utf-8")
    meta_temporary.replace(run_json_path)

    pred_path = os.path.join(out, "predictions.jsonl")
    shard_dir = Path(out) / "shards"
    shard_dir.mkdir(exist_ok=True)
    t_all = time.time()
    ingest_total = vars(IngestStats())
    jobs = max(1, int(args.jobs))
    counter = {"done": 0}
    lock = threading.Lock()
    def checkpoint_for(shard) -> Path:
        key = hashlib.sha256(shard.shard_id.encode()).hexdigest()
        return shard_dir / f"{key}.json"

    def run_shard(shard) -> dict:
        """逐 shard 原子保存结果，使续跑能够同时恢复排名和入库统计。"""
        checkpoint = checkpoint_for(shard)
        if args.resume and checkpoint.exists():
            with checkpoint.open(encoding="utf-8") as handle:
                saved = json.load(handle)
            if [row["case_id"] for row in saved["rows"]] != [case.case_id for case in shard.cases]:
                raise ValueError("分片题集与运行元数据不一致")
            return saved
        tmp = tempfile.mkdtemp(prefix="extdb-", dir=os.path.abspath(out))
        db = os.path.join(tmp, "m.db")
        eng = Engine(db, engine_dir=args.engine_dir)
        stats_local = {}
        try:
            stats, ledger = ingest(
                eng, shard.units,
                keywords_mode=args.keywords,
            )
            stats_local = {k_: getattr(stats, k_) for k_ in vars(stats)}
            if stats.failed:
                raise RuntimeError(f"分片 {shard.shard_id} 有 {stats.failed} 个写入 RPC 失败")
            active = eng.call("list", status="active", limit=len(ledger))
            active_units = {ledger[row["id"]] for row in active if row["id"] in ledger}
            lines = []
            for case in shard.cases:
                started = time.perf_counter()
                rank = ranked_units(eng, case.query, ledger, k=args.k)
                ranked = list(dict.fromkeys(row["unit_id"] for row in rank if row["unit_id"]))
                lines.append({"case_id": case.case_id, "ranked": ranked, "status": "ok",
                              "units": len(case.unit_ids), "unique_units_returned": len(ranked),
                              "ingested_units": len(active_units),
                              "gold_ingested": len(set(case.gold) & active_units),
                              "elapsed_ms": round((time.perf_counter() - started) * 1000, 3)})
        finally:
            eng.close()
            if not args.keep_db:
                shutil.rmtree(tmp, ignore_errors=True)
        with lock:
            counter["done"] += 1
            if counter["done"] % 5 == 0 or counter["done"] == len(shards):
                print(f"[{counter['done']}/{len(shards)}] {time.time() - t_all:.0f}s", flush=True)
        result = {"stats": stats_local, "rows": lines, "ledger": ledger}
        part = checkpoint.with_suffix(".part")
        part.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
        part.replace(checkpoint)
        return result

    results: list[dict] = []
    if jobs == 1:
        for shard in shards:
            results.append(run_shard(shard))
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as pool:
            futures = [pool.submit(run_shard, shard) for shard in shards]
            for fut in futures:
                results.append(fut.result())

    if code_fingerprint(args.engine_dir) != engine:
        engine_changed.touch()
        print("运行期间引擎指纹发生变化，分片来自不确定版本，请使用新目录重跑。", file=sys.stderr)
        return 2

    temporary_predictions = Path(pred_path + ".part")
    with temporary_predictions.open("w", encoding="utf-8") as predictions:
        for result in results:
            for row in result["rows"]:
                predictions.write(json.dumps(row, ensure_ascii=False) + "\n")
            for key in ingest_total:
                ingest_total[key] += int(result["stats"].get(key, 0) or 0)
    temporary_predictions.replace(pred_path)

    ingest_total["elapsed_s"] = round(time.time() - t_all, 1)
    with open(os.path.join(out, "ingest.json"), "w", encoding="utf-8") as fh:
        json.dump(ingest_total, fh, ensure_ascii=False, indent=2)
    print(f"done -> {out}  ({ingest_total['elapsed_s']}s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
