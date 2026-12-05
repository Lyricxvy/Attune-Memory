"""Regression tests for the v0.4.0 service boundaries."""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import patch

from attune_memory import Memory
from attune_memory.db import migrate_data
from attune_memory.read import read_for_context, stable_block
from attune_memory.rpc import handle
from attune_memory.search import _slot_key, key_values, search, stage_ranking
from attune_memory.store import InvariantError
from attune_memory.text import auto_keywords


class RankingCost(unittest.TestCase):
    def test_ranking_parses_each_text_once_per_call(self):
        now = "2026-12-05T00:00:00.000Z"
        shared = dict(subject_type="user", subject_name=None, type="profile", subtype="preference",
                      domain_key=None, scope="global", status="active", importance="normal",
                      confidence=0.95, updated_at=now)
        rows = [dict(shared, id=str(i), content=content) for i, content in enumerate((
            "服务端口 8080", "首选服务端口 8080", "另一个服务端口 8081",
        ))]
        eligible = [(row, 0.5, ["端口"]) for row in rows]
        slots = {_slot_key(rows[0]): rows}
        with patch("attune_memory.search.key_values", wraps=key_values) as parse_values:
            first = stage_ranking(eligible, slots, None, now)
            self.assertCountEqual([call.args[0] for call in parse_values.call_args_list],
                                  [row["content"] for row in rows])
            self.assertEqual(stage_ranking(eligible, slots, None, now), first)
            self.assertEqual(parse_values.call_count, 2 * len(rows))
        self.assertEqual([row["factors"]["conflict"] for row in first], [0.7] * 3)
        self.assertEqual([row["memory"]["id"] for row in first], ["0", "1", "2"])

class FactAdmission(unittest.TestCase):
    def test_near_identical_facts_are_preserved_when_the_value_is_unclear(self):
        pairs = (
            ("用户今年全职准备全国硕士研究生入学考试数学一科目", "用户今年全职准备全国硕士研究生入学考试数学二科目"),
            ("用户的蓝晶石样品当前保存在实验室北门旁的金属柜里", "用户的蓝晶石样品当前保存在实验室南门旁的金属柜里"),
            ("I keep the blue lab sample in the locked north cabinet.", "I keep the blue lab sample in the locked south cabinet."),
            ("用户长期用 C++ 开发蓝晶石光谱处理工具", "用户长期用 C 开发蓝晶石光谱处理工具"),
        )
        for before, after in pairs:
            with self.subTest(before=before), Memory() as mem:
                args = dict(type="state", subtype="activity", explicit=True, confidence=0.96)
                old = mem.add(before, keywords=auto_keywords(after), **args)["memory"]
                preview = mem.preview(after, **args)
                self.assertEqual(preview["would"], "add")
                self.assertEqual(preview["duplicates"], [])
                self.assertEqual(mem.add(after, **args)["action"], "add")
                self.assertEqual(mem.get(old["id"])["content"], before)
                self.assertEqual(mem.get(old["id"])["status"], "active")

    def test_durable_constraints_and_confirmed_future_state(self):
        with Memory() as mem:
            for content, typ, sub in (
                ("用户长期不使用云服务", "profile", "preference"),
                ("用户长期不吃晚饭", "profile", "preference"),
                ("仓库约定 PR 必须两人评审", "domain", "convention"),
                ("用户偏好配置文件使用 YAML", "profile", "preference"),
            ):
                with self.subTest(content=content):
                    self.assertEqual(mem.add(content, typ, sub, explicit=True)["action"], "add")

            future = mem.add("用户下个月开始实习", "state", "activity", explicit=True,
                             valid_from="2090-02-01T08:00:00+08:00")["memory"]
            before = search(mem.store, "开始实习", now="2090-01-31T23:59:59.999Z")
            after = search(mem.store, "开始实习", now="2090-02-01T00:00:00.000Z")
            self.assertNotIn(future["id"], [row["memory"]["id"] for row in before])
            self.assertIn(future["id"], [row["memory"]["id"] for row in after])
            self.assertEqual(mem.add("用户下个月参加一次组会", "state", "activity",
                                     explicit=True, valid_from="2090-02-04")["action"], "ignore")

    def test_legacy_always_requires_review_and_keeps_original_fields(self):
        with Memory() as mem:
            row = mem.add("用户偏好使用虚构项目名", "profile", "preference", explicit=True)["memory"]
            mem.conn.execute("UPDATE memories SET injection_policy='always' WHERE id=?", (row["id"],))
            before = mem.get(row["id"])
            self.assertNotIn(row["id"], read_for_context(mem.store, "虚构项目名")["injected_ids"])
            self.assertIn(row["id"], [hit["id"] for hit in mem.search("虚构项目名")])
            self.assertEqual(mem.get(row["id"]), before)
            changed = mem.update(row["id"], origin="model", subtype="interaction")
            self.assertEqual(changed["injection_policy"], "contextual")
            mem.update(row["id"], injection_policy="always", confidence=0.95)
            self.assertIn(row["id"], stable_block(mem.store)["ids"])
            mem.update(row["id"], injection_policy="on_demand")
            self.assertNotIn(row["id"], read_for_context(mem.store, "虚构项目名")["injected_ids"])

    def test_touch_cannot_enable_low_confidence_always(self):
        with Memory() as mem:
            body = "用户是模拟实验的记录员"
            row = mem.add(body, "profile", "identity", explicit=True, confidence=0.79,
                          injection_policy="always")["memory"]
            for _ in range(3):
                result = mem.add(body, "profile", "identity", explicit=True, confidence=0.95)
                self.assertEqual(result["action"], "touch")
                self.assertEqual(result["memory"]["confidence"], row["confidence"])
            self.assertNotIn(row["id"], stable_block(mem.store)["ids"])


class LegacyMigration(unittest.TestCase):
    def test_backfill_failure_rolls_back_columns_and_rows(self):
        with Memory() as mem:
            mem.conn.executescript("""
                DROP TABLE memories;
                CREATE TABLE memories (id TEXT, status TEXT, temporal_kind TEXT);
                INSERT INTO memories VALUES ('legacy', 'superseded', '');
                CREATE TRIGGER fail_backfill BEFORE UPDATE OF invalidation ON memories
                BEGIN SELECT RAISE(ABORT, 'simulate interrupted backfill'); END;
            """)
            with self.assertRaisesRegex(sqlite3.IntegrityError, "interrupted backfill"):
                migrate_data(mem.conn)
            self.assertEqual(tuple(mem.conn.execute("SELECT * FROM memories").fetchone()),
                             ("legacy", "superseded", ""))
            mem.conn.execute("DROP TRIGGER fail_backfill")
            self.assertEqual(migrate_data(mem.conn), {"added_columns": 3, "filled_temporal_kind": 1,
                                                     "filled_invalidation": 1})
            self.assertEqual(migrate_data(mem.conn), {"added_columns": 0, "filled_temporal_kind": 0,
                                                     "filled_invalidation": 0})


class Lifecycle(unittest.TestCase):
    def test_hard_delete_refusal_preserves_row_and_timeline(self):
        with Memory() as mem:
            old = mem.add("用户正在备考数学一", "state", "goal", explicit=True)["memory"]
            active = mem.supersede(old["id"], "用户正在备考数学二")["memory"]
            previous = mem.explain(active["id"])["timeline"]
            reply = handle(mem, {"id": 1, "op": "purge", "args": {
                "id": active["id"], "forget_first": True, "__dedupe": "test-purge",
            }})
            self.assertFalse(reply["ok"])
            self.assertIn("superseded_by", reply["error"])
            self.assertEqual(mem.get(active["id"]), active)
            self.assertEqual(mem.explain(active["id"])["timeline"], previous)
            self.assertIsNone(mem.store.request_get("test-purge"))

    def test_merge_preserves_event_time_and_rejects_mixed_event_dates(self):
        with Memory() as mem:
            def event(content, date):
                return mem.add(content, "episodic", "event", explicit=True,
                               temporal_kind="event", event_date=date)["memory"]["id"]

            left = event("蓝晶石实验记录保存了透射光谱", "2026-01-01")
            right = event("蓝晶石实验记录保存了反射光谱", "2026-01-01")
            other = event("另一批蓝晶石实验记录包含显微图像", "2026-01-02")
            merged_text = "蓝晶石实验同时保存了透射与反射光谱"
            with self.assertRaisesRegex(InvariantError, "事件日期"):
                mem.merge([left, other], merged_text)
            self.assertEqual(mem.get(other)["status"], "active")
            merged = mem.merge([left, right], merged_text)
            self.assertEqual(merged["temporal_kind"], "event")
            self.assertEqual(merged["event_date"], "2026-01-01")


class McpAdapter(unittest.TestCase):
    def test_stdio_initialization_and_read_only_tool(self):
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 2, "method": "initialize",
             "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
             "params": {"name": "memory_search", "arguments": {"query": "光谱样品"}}},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
             "params": {"name": "memory_search", "arguments": {"query": "示例", "include_never": True}}},
        ]
        result = subprocess.run([sys.executable, "-X", "utf8", "-B", "-m", "attune_memory.mcp", ":memory:"],
                                input="\n".join(json.dumps(row) for row in requests),
                                encoding="utf-8", capture_output=True, check=True, timeout=10)
        replies = {row["id"]: row for row in map(json.loads, result.stdout.splitlines())}
        self.assertEqual(sorted(replies), [1, 2, 3, 4, 5])
        self.assertEqual(replies[1]["error"]["code"], -32002)
        self.assertEqual(replies[2]["result"]["protocolVersion"], "2025-11-25")
        self.assertEqual([tool["name"] for tool in replies[3]["result"]["tools"]], ["memory_search"])
        self.assertEqual(replies[4]["result"]["content"][0]["text"], "[]")
        self.assertEqual(replies[5]["error"]["code"], -32602)
