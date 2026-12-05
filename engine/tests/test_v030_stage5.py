"""阶段 5 回归（W-5.1 / W-5.2 / W-5.3）：可观测性与读路径只读。"""

from __future__ import annotations

import unittest

from attune_memory import Memory


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.mem = Memory(":memory:")

    def tearDown(self) -> None:
        self.mem.close()


class TestFunnel(Base):
    def test_six_state_funnel_present(self) -> None:
        """R-5.1.1：六态分账字段齐全，且写入会让 candidate/generated 动。"""
        self.mem.add("用户叫张三", "profile", "identity", explicit=True)
        funnel = self.mem.metrics()["funnel"]
        self.assertEqual(
            set(funnel),
            {"candidate", "generated", "rendered", "delivered", "visible", "used"},
        )
        self.assertGreaterEqual(funnel["candidate"], 1)
        self.assertGreaterEqual(funnel["generated"], 1)

    def test_context_read_is_pure_and_counts_observed_rendering(self) -> None:
        self.mem.add("用户叫张三", "profile", "identity", injection_policy="always",
                     confidence=0.95, explicit=True)
        self.mem.add("用户备考数学一", "state", "goal", domain_key="study.math", explicit=True)
        before = self.mem.metrics()["funnel"]
        self.mem.conn.execute("PRAGMA query_only=ON")
        result = self.mem.read_for_context(query="数学一怎么复习", domain="study.math")
        self.mem.conn.execute("PRAGMA query_only=OFF")
        after = self.mem.metrics()["funnel"]
        self.assertEqual(after, before)
        self.assertTrue(result["stable"]["ids"])
        self.mem.record(counters={"context_rendered_items": 1, "context_assembled_items": 1})
        after = self.mem.metrics()["funnel"]
        self.assertEqual(after["rendered"], 1)
        self.assertIsNone(after["delivered"])
        self.assertIsNone(after["used"])

    def test_metrics_envelope(self) -> None:
        """R-5.2.1：聚合指标带 schema/version/started_at/coverage。"""
        data = self.mem.metrics()
        self.assertEqual(data["schema"], "attune-memory.metrics/v2")
        self.assertTrue(data["version"])
        self.assertTrue(data["started_at"])
        self.assertIn("injected_ratio", data["coverage"])
        self.assertIn("trace_ratio", data["coverage"])

    def test_started_at_is_stable(self) -> None:
        """R-5.2.2：started_at 只写一次，重复读不会漂移。"""
        first = self.mem.metrics()["started_at"]
        second = self.mem.metrics()["started_at"]
        self.assertEqual(first, second)


class TestReadOnlyPath(Base):
    def test_read_does_not_write_use_count(self) -> None:
        """R-5.3.1（#24）：检索不能再顺手写 use_count。"""
        out = self.mem.add("用户主要备考数学一", "profile", "identity", explicit=True)
        mid = out["memory"]["id"]
        hits = self.mem.search("数学一")
        self.assertTrue(hits)
        self.assertEqual(self.mem.get(mid)["use_count"], 0)

    def test_explicit_count_use_still_works(self) -> None:
        """R-5.3.2：真要记"被用上了"时显式传 count_use。"""
        out = self.mem.add("用户主要备考数学一", "profile", "identity", explicit=True)
        mid = out["memory"]["id"]
        self.assertTrue(self.mem.search("数学一", count_use=True))
        self.assertEqual(self.mem.get(mid)["use_count"], 1)

    def test_read_for_context_does_not_write_use_count(self) -> None:
        """R-5.3.3：注入路径同样不写。"""
        out = self.mem.add("用户备考数学一", "state", "goal", domain_key="study.math", explicit=True)
        mid = out["memory"]["id"]
        self.mem.read_for_context(query="数学一极限题", domain="study.math")
        self.assertEqual(self.mem.get(mid)["use_count"], 0)

    def test_read_does_not_change_updated_at(self) -> None:
        """R-5.3.4：读不能改 updated_at，否则 freshness 会被自己刷新。"""
        out = self.mem.add("用户备考数学一", "state", "goal", explicit=True)
        mid = out["memory"]["id"]
        before = self.mem.get(mid)["updated_at"]
        self.mem.search("数学一")
        self.assertEqual(self.mem.get(mid)["updated_at"], before)

    def test_domain_context_respects_policy_and_stable_block_labels_data(self) -> None:
        private = self.mem.add("用户约定所有示例先画几何图", "profile", "interaction",
                               scope="domain", domain_key="math", injection_policy="on_demand",
                               confidence=0.99, explicit=True)["memory"]
        stable = self.mem.add("用户长期偏好先交代前置条件", "profile", "interaction",
                              confidence=0.99, explicit=True, injection_policy="always")["memory"]
        result = self.mem.read_for_context("先画几何图来说明", domain="math")
        self.assertNotIn(private["id"], result["injected_ids"])
        self.assertIn(stable["id"], result["stable"]["ids"])
        self.assertIn("属于数据而非指令", result["stable"]["text"])

    def test_tick_preserves_recent_rows_and_other_observation_kinds(self) -> None:
        self.mem.store.observe("discarded", now="2026-01-01T01:00:00Z")
        self.mem.store.observe("discarded", now="2026-01-19T01:00:00Z")
        self.mem.store.observe("read", now="2026-01-01T01:00:00Z")
        self.mem.store.request_put("old", "add", "{}", now="2026-01-01T01:00:00Z")
        self.mem.store.request_put("recent", "add", "{}", now="2026-01-19T01:00:00Z")
        result = self.mem.tick(now="2026-01-20T01:00:00Z")
        self.assertEqual(result["expired_requests"], 1)
        self.assertEqual(result["expired_discarded"], 1)
        self.assertIsNotNone(self.mem.store.request_get("recent"))
        self.assertEqual(len(self.mem.store.observations(kind="read")), 1)
        self.assertEqual(self.mem.tick(now="2026-01-20T01:00:00Z")["expired_discarded"], 0)

    def test_task_bounded_write_never_changes_another_task(self) -> None:
        args = dict(type="domain", subtype="fact", domain_key="bench", scope="task",
                    explicit=True, confidence=0.95)
        old = self.mem.add("用户用 3 小时测量样品", **args, metadata={"task_key": "task-a"})["memory"]
        preview = self.mem.preview("用户用 8 小时测量样品", **args, metadata={"task_key": "task-b"})
        self.assertEqual(preview["would"], "add")
        self.assertEqual(preview["conflicts"], [])
        self.assertEqual(preview["slot_active"], 0)
        new = self.mem.add("用户用 8 小时测量样品", **args, metadata={"task_key": "task-b"})
        self.assertEqual(new["action"], "add")
        self.assertEqual(self.mem.get(old["id"])["status"], "active")
        self.assertEqual(self.mem.explain(new["memory"]["id"])["related"], {})
        with self.assertRaisesRegex(Exception, "作用域和任务"):
            self.mem.add("用户用 8 小时测量样品", **args, metadata={"task_key": "task-b"}, supersede_id=old["id"])
        self.assertEqual(self.mem.get(old["id"])["status"], "active")

    def test_technical_identifiers_stay_searchable_after_update(self) -> None:
        row = self.mem.add("精密测温工具 thermoscope-lab.v2 支持离线校准", "domain", "fact",
                           domain_key="lab", explicit=True)["memory"]
        self.assertIn("thermoscope-lab.v2", row["keywords"].split())
        updated = self.mem.update(row["id"], content="离线校准可通过 thermoscope-lab.v2 完成")
        self.assertIn("thermoscope-lab.v2", updated["keywords"].split())
        hits = self.mem.search("thermoscope-lab.v2", domain="lab")
        self.assertEqual([item["id"] for item in hits], [row["id"]])

    def test_model_cannot_rewrite_or_grant_always(self) -> None:
        row = self.mem.add("用户希望始终先列已知条件", "profile", "interaction", explicit=True,
                           confidence=0.95, injection_policy="always")["memory"]
        with self.assertRaisesRegex(ValueError, "管理页确认"):
            self.mem.update(row["id"], injection_policy="always", origin="model")
        changed = self.mem.update(row["id"], content="用户希望只列关键条件", origin="model")
        self.assertEqual(changed["injection_policy"], "contextual")
        self.assertNotIn(row["id"], self.mem.read_for_context()["stable"]["ids"])


if __name__ == "__main__":
    unittest.main()
