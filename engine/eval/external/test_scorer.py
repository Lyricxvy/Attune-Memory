#!/usr/bin/env python3
"""判分器校准 + 变异测试：先证明"判分器会红"，再相信它的绿。

这是整个外部评价体系里唯一由我们自己写的判定逻辑，所以它必须被当成被测对象：
  * 已知答案的输入 → 必须得到已知分数（校准）；
  * 故意给全对/全错/随机/重复的预测 → 分数必须动（变异）；
  * 缺 case / 引用不存在的单元 → 必须报错退出，而不是"没命中就算 0 分"。

用法：cd engine && python -m unittest eval.external.test_scorer -v
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from . import benchmarks, fetch, score
from .harness import Unit, ingest
from .reference import BM25
from .run_lock import EvaluationBusy, evaluation_lock


class TestBasicMetrics(unittest.TestCase):
    def test_perfect(self):
        self.assertEqual(score.recall_at(["a", "b"], ["a", "b"], 5), 1.0)
        self.assertEqual(score.hit_at(["a"], ["a"], 1), 1.0)

    def test_partial(self):
        self.assertAlmostEqual(score.recall_at(["a"], ["a", "b"], 5), 0.5)
        self.assertAlmostEqual(score.recall_at(["a", "b"], ["a", "b", "c", "d"], 2), 0.5)

    def test_zero(self):
        self.assertEqual(score.recall_at(["x", "y"], ["a"], 2), 0.0)
        self.assertEqual(score.hit_at(["x"], ["a"], 50), 0.0)

    def test_k_truncation(self):
        # a 排第 3，k=2 时不应该算命中
        self.assertEqual(score.recall_at(["x", "y", "a"], ["a"], 2), 0.0)
        self.assertEqual(score.recall_at(["x", "y", "a"], ["a"], 3), 1.0)

    def test_duplicates_do_not_inflate(self):
        # 同一个单元重复 10 次，只能算 1 个
        self.assertEqual(score.recall_at(["a"] * 10, ["a", "b"], 10), 0.5)

    def test_rank_metrics_preserve_annotated_evidence_denominator(self):
        result = score.score_case("id", "category", ["wrong", "a", "a"], ["a", "b", "a"], 3, [1, 2])
        self.assertEqual(result.n_gold, 2)
        self.assertEqual(result.recall, {1: 0, 2: 0.5})
        self.assertEqual(result.all_evidence, {1: 0, 2: 0})
        self.assertEqual(result.mrr, {1: 0, 2: 0.5})

    def test_bm25_ranks_matching_units_with_stable_ties(self):
        ranker = BM25([Unit("b", "quartz"), Unit("a", "quartz"), Unit("none", "basalt")])
        self.assertEqual(ranker.rank("Quartz", 20), ["a", "b"])
        self.assertEqual(ranker.rank("granite", 20), [])

    def test_no_gold_is_nan(self):
        v = score.recall_at(["a"], [], 5)
        self.assertNotEqual(v, v)

    def test_random_expectation(self):
        self.assertAlmostEqual(score.random_recall(5, 100), 0.05)
        self.assertAlmostEqual(score.random_recall(200, 100), 1.0)


class TestAggregate(unittest.TestCase):
    def test_macro_average_and_categories(self):
        ks = [1, 5]
        s1 = score.score_case("c1", "catA", ["a"], ["a", "b"], 10, ks)
        s2 = score.score_case("c2", "catA", ["x"], ["a", "b"], 10, ks)
        s3 = score.score_case("c3", "catB", ["a", "b"], ["a", "b"], 10, ks)
        agg = score.aggregate([s1, s2, s3], ks)
        self.assertEqual(agg["overall"]["recall"]["5"], round((0.5 + 0.0 + 1.0) / 3, 4))
        # c3 的 gold 有两个单元，k=1 只覆盖一个 → 0.5
        self.assertEqual(agg["by_category"]["catB"]["recall"]["1"], 0.5)
        self.assertEqual(agg["by_category"]["catB"]["recall"]["5"], 1.0)
        self.assertEqual(agg["by_category"]["catA"]["n_cases"], 2)


class TestRunner(unittest.TestCase):
    def test_lock_recovers_after_release_without_unlinking(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / ".lock"
            with evaluation_lock(path):
                with self.assertRaises(EvaluationBusy):
                    with evaluation_lock(path):
                        self.fail("a second process could acquire the lock")
            self.assertTrue(path.is_file())
            with evaluation_lock(path):
                self.assertTrue(path.is_file())
            self.assertEqual(json.loads(path.read_bytes())["pid"], os.getpid())

    def test_ingest_decisions_account_for_every_chunk(self):
        engine = unittest.mock.Mock()
        actions = ("add", "update", "supersede", "touch", "ignore")
        engine.call.side_effect = [{"action": action, "memory": {"id": "id"}} for action in actions]
        stats, _ = ingest(engine, [Unit(str(index), action) for index, action in enumerate(actions)])
        self.assertEqual(stats.chunks, 5)
        self.assertEqual([stats.added, stats.updated, stats.superseded, stats.touched, stats.ignored],
                         [1, 1, 1, 1, 1])


def _write(path: str, obj) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        if isinstance(obj, str):
            fh.write(obj)
        else:
            json.dump(obj, fh, ensure_ascii=False)


class TestEndToEndScorer(unittest.TestCase):
    """用一份假数据集 + 三种预测，验证 CLI 层面的行为（能红也能绿）。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        # 假 LoCoMo：一个会话 10 轮，2 道题
        conv = {
            "sample_id": "conv-1",
            "conversation": {"session_1": [
                {"speaker": "A", "dia_id": f"D1:{i}", "text": f"turn number {i} about topic {i}"}
                for i in range(1, 11)
            ], "session_1_date_time": "1 Jan 2023"},
            "qa": [
                {"question": "q1", "answer": "a1", "evidence": ["D1:1"], "category": 4},
                {"question": "q2", "answer": "a2", "evidence": ["D1:2", "D1:3"], "category": 2},
            ],
        }
        self.data = os.path.join(self.tmp, "locomo.json")
        _write(self.data, [conv])
        registry = {"datasets": {"fixture": {
            "bench": "locomo", "sha256": benchmarks.sha256_file(self.data),
            "bytes": os.path.getsize(self.data), "url": "",
        }}}
        fixture = patch.object(fetch, "load_registry", return_value=registry)
        fixture.start()
        self.addCleanup(fixture.stop)

    def _predictions(self, name: str, ranked_by_case: dict) -> str:
        p = os.path.join(self.tmp, name)
        lines = [json.dumps({"case_id": cid, "query": "q", "ranked": r}, ensure_ascii=False)
                 for cid, r in ranked_by_case.items()]
        _write(p, "\n".join(lines) + "\n")
        return p

    def _run(self, pred: str) -> dict:
        out = os.path.join(self.tmp, "report.json")
        with contextlib.redirect_stdout(io.StringIO()):
            rc = score.main(["--bench", "locomo", "--data", self.data,
                             "--predictions", pred, "--ks", "5", "--json-out", out])
        self.assertEqual(rc, 0)
        with open(out, encoding="utf-8") as fh:
            return json.load(fh)

    def test_oracle_scores_one(self):
        pred = self._predictions("oracle.jsonl", {
            "conv-1#0": ["D1:1"], "conv-1#1": ["D1:2", "D1:3"]})
        rep = self._run(pred)
        self.assertEqual(rep["overall"]["recall"]["5"], 1.0)

    def test_wrong_scores_zero(self):
        pred = self._predictions("wrong.jsonl", {
            "conv-1#0": ["D1:9"], "conv-1#1": ["D1:8"]})
        rep = self._run(pred)
        self.assertEqual(rep["overall"]["recall"]["5"], 0.0)

    def test_missing_case_fails_loudly(self):
        pred = self._predictions("missing.jsonl", {"conv-1#0": ["D1:1"]})
        with contextlib.redirect_stdout(io.StringIO()):
            rc = score.main(["--bench", "locomo", "--data", self.data,
                             "--predictions", pred, "--ks", "5"])
        self.assertEqual(rc, 2)

    def test_unknown_unit_fails_loudly(self):
        pred = self._predictions("unknown.jsonl", {
            "conv-1#0": ["D9:9"], "conv-1#1": ["D1:2"]})
        with contextlib.redirect_stdout(io.StringIO()):
            rc = score.main(["--bench", "locomo", "--data", self.data,
                             "--predictions", pred, "--ks", "5"])
        self.assertEqual(rc, 2)

    def test_duplicate_question_is_rejected(self):
        path = os.path.join(self.tmp, "duplicate.jsonl")
        row = json.dumps({"case_id": "conv-1#0", "ranked": []})
        _write(path, row + "\n" + row)
        with self.assertRaisesRegex(ValueError, "题号重复"):
            score.load_predictions(path)

    def test_changed_dataset_is_rejected(self):
        expected = benchmarks.sha256_file(self.data)
        with open(self.data, "a", encoding="utf-8") as handle:
            handle.write(" ")
        with self.assertRaisesRegex(ValueError, expected):
            fetch.dataset_identity(self.data, "locomo")

    def test_failed_prediction_is_not_an_empty_ranking(self):
        path = os.path.join(self.tmp, "failed.jsonl")
        _write(path, json.dumps({"case_id": "conv-1#0", "ranked": [], "status": "failed"}))
        with self.assertRaisesRegex(ValueError, "failed"):
            score.load_predictions(path)

    def test_coverage_and_latency_keep_unobserved_values_separate(self):
        cases = benchmarks.load_cases("locomo", self.data)
        rows = {"conv-1#0": {"gold_ingested": 0, "elapsed_ms": 11},
                "conv-1#1": {"gold_ingested": 1, "elapsed_ms": 5}}
        result = score.retrieval_observations(cases, rows)
        self.assertEqual(result["zero_gold_ingested_questions"], 1)
        self.assertEqual(result["ingested_gold"], 1)
        self.assertEqual(result["annotated_gold"], 3)
        self.assertEqual(result["search_ms"], {"observations": 2, "p50": 5, "p95": 11})
        self.assertIsNone(score.retrieval_observations(cases, {})["zero_gold_ingested_questions"])

    def test_locomo_preserves_evidence_missing_from_candidate_pool(self):
        with open(self.data, encoding="utf-8") as handle:
            dataset = json.load(handle)
        dataset[0]["qa"][0]["evidence"].append("D9:9")
        _write(self.data, dataset)
        cases = benchmarks.load_cases("locomo", self.data)
        self.assertEqual(cases[0].gold, ["D1:1", "D9:9"])
        preds = {"conv-1#0": ["D1:1"], "conv-1#1": []}
        score.validate_predictions(cases, preds)
        self.assertEqual(score.coverage(cases, preds)["out_of_pool_evidence"], 1)
        self.assertEqual(score.recall_at(preds["conv-1#0"], cases[0].gold, 5), 0.5)


class TestMutationSelfCheck(unittest.TestCase):
    """变异测试：换一个明显不同的"检索器"，分数必须明显不同。

    这一条是给外部审计看的：它能证明判分器不是在"总是返回漂亮数字"。
    """

    def _score_for(self, ranker) -> float:
        import random
        rng = random.Random(7)
        units = [f"u{i}" for i in range(100)]
        gold = units[:2]
        vals = []
        for _ in range(200):
            ranked = ranker(units, gold, rng)
            vals.append(score.recall_at(ranked, gold, 5))
        return sum(vals) / len(vals)

    def test_random_ranker_matches_expectation(self):
        got = self._score_for(lambda units, gold, rng: rng.sample(units, 5))
        self.assertAlmostEqual(got, 0.05, delta=0.02)      # k/n = 5/100

    def test_oracle_ranker_scores_one(self):
        got = self._score_for(lambda units, gold, rng: gold + rng.sample(units, 5))
        self.assertEqual(got, 1.0)

    def test_reverse_oracle_scores_zero(self):
        got = self._score_for(lambda units, gold, rng: [u for u in units if u not in gold][:5])
        self.assertEqual(got, 0.0)


if __name__ == "__main__":
    unittest.main()
