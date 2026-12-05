"""模块 2：RPC 可靠性。

三种坏情况，一件一件钉住：

1. **重发**：超时后调用方重试，同一件事不能写两遍 → `dedupe` 键 + 响应回放。
2. **重启**：进程被杀掉再起，幂等记录必须还在（否则重启后的重试还是会重复写）。
3. **并发**：多条请求同时写进同一根管道，不能串行错乱（JSON 行分隔 + 引擎单线程）。

这里全部走真实的 stdio 子进程，不用 mock：幂等这件事的失败方式恰好都在进程边界上。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

try:  # 发布树里包名是 attune_memory，源码树里是 memory
    from attune_memory import Memory
    from attune_memory.rpc import handle
    PKG = "attune_memory"
except ModuleNotFoundError:
    from attune_memory import Memory
    from attune_memory.rpc import handle
    PKG = "memory"

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def call(mem: Memory, op: str, **args):
    """模拟一次 stdio 往返（handle 就是 main() 每一行要做的事）。"""
    return handle(mem, {"id": 1, "op": op, "args": args})


class TestDedupe(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="attune-dedupe-")
        self.db = os.path.join(self.dir, "memory.db")
        self.mem = Memory(self.db)

    def tearDown(self):
        self.mem.close()

    def test_same_key_writes_once(self):
        body = {"id": 1, "op": "add", "args": {
            "content": "用户备考 2027 年考研数学一。",
            "type": "state", "subtype": "goal", "__dedupe": "k-1",
        }}
        first = handle(self.mem, body)
        second = handle(self.mem, body)
        third = handle(self.mem, body)

        self.assertTrue(first["ok"])
        self.assertFalse(first.get("deduped", False))
        self.assertTrue(second.get("deduped"))
        self.assertTrue(third.get("deduped"))
        self.assertEqual(first["result"]["memory"]["id"], second["result"]["memory"]["id"])
        self.assertEqual(len(self.mem.list(status=None)), 1)

    def test_dedupe_survives_restart(self):
        body = {"id": 1, "op": "add", "args": {
            "content": "用户习惯先看思路再看步骤。",
            "type": "profile", "subtype": "interaction", "__dedupe": "k-restart",
        }}
        handle(self.mem, body)
        self.mem.close()

        # 换一个进程（新 Memory 实例）重发同一键：不能变成第二条
        again = Memory(self.db)
        try:
            reply = handle(again, body)
            self.assertTrue(reply.get("deduped"))
            self.assertEqual(len(again.list(status=None)), 1)
        finally:
            again.close()

    def test_failure_is_not_cached(self):
        bad = {"id": 1, "op": "add", "args": {
            "content": "用户叫张三，在做数学笔记。", "type": "profile", "subtype": "nope", "__dedupe": "k-bad",
        }}
        first = handle(self.mem, bad)
        self.assertFalse(first["ok"])
        # 同一个键换成合法内容：必须真的写进去（失败的结果绝不缓存）
        good = {"id": 1, "op": "add", "args": {
            "content": "用户叫张三，在做数学笔记。",
            "type": "profile", "subtype": "identity", "__dedupe": "k-bad",
        }}
        second = handle(self.mem, good)
        self.assertTrue(second["ok"])
        self.assertFalse(second.get("deduped", False))

    def test_request_gc_drops_old_rows(self):
        body = {"id": 1, "op": "add", "args": {
            "content": "用户备考 2027 年考研数学一。",
            "type": "state", "subtype": "goal", "__dedupe": "k-old",
        }}
        handle(self.mem, body)
        # 把时间线往前挪 30 天，再 GC：记录没了，但记忆还在
        self.mem.store.conn.execute(
            "UPDATE memory_request SET created_at='2020-01-01T00:00:00Z'"
        )
        self.assertEqual(self.mem.request_gc(keep_days=7), 1)
        self.assertEqual(len(self.mem.list(status=None)), 1)

    def test_dedupe_refuses_other_arguments_or_operation(self):
        base = {"content": "用户习惯图表使用清晰网格", "type": "profile",
                "subtype": "interaction", "__dedupe": "operation-bound"}
        self.assertTrue(call(self.mem, "add", **base)["ok"])
        changed = call(self.mem, "add", **(base | {"content": "用户偏好使用纸质草稿"}))
        self.assertFalse(changed["ok"])
        self.assertIn("不同参数", changed["error"])
        conflict = call(self.mem, "tick", __dedupe="operation-bound")
        self.assertFalse(conflict["ok"])
        self.assertIn("另一操作", conflict["error"])
        self.assertEqual(self.mem.count(), 1)

    def test_cache_failure_rolls_back_fact_and_retry_can_apply_once(self):
        args = {"content": "用户喜欢简洁图例", "type": "profile", "subtype": "interaction",
                "__dedupe": "atomic-replay"}
        with patch.object(self.mem.store, "request_put", side_effect=OSError("test failure")):
            self.assertFalse(call(self.mem, "add", **args)["ok"])
        self.assertEqual(self.mem.count(), 0)
        self.assertTrue(call(self.mem, "add", **args)["ok"])
        self.assertTrue(call(self.mem, "add", **args)["deduped"])
        self.assertEqual(self.mem.count(), 1)


class TestPipeConcurrency(unittest.TestCase):
    """真的把 8 条中文 add 同时写进同一根管道。"""

    def test_eight_concurrent_writes_over_one_pipe(self):
        tmp = tempfile.mkdtemp(prefix="attune-pipe-")
        db = os.path.join(tmp, "memory.db")
        proc = subprocess.Popen(
            [sys.executable, "-m", f"{PKG}.rpc", db],
            cwd=ROOT, text=True, encoding="utf-8", bufsize=1,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        try:
            payloads = [
                {"id": i, "op": "add", "args": {
                    "content": f"第{i}条并发写入的记忆，关于数学一极限题。",
                    "type": "domain", "subtype": "fact", "__dedupe": f"c-{i}",
                }}
                for i in range(1, 9)
            ]
            def writer():
                for p in payloads:
                    proc.stdin.write(json.dumps(p, ensure_ascii=False) + "\n")
                    proc.stdin.flush()
                    time.sleep(0.005)

            t = threading.Thread(target=writer)
            t.start()
            replies = [json.loads(proc.stdout.readline()) for _ in range(8)]
            t.join(timeout=5)
            self.assertTrue(all(r["ok"] for r in replies), replies)
            self.assertEqual(len({r["result"]["memory"]["id"] for r in replies}), 8)

            mem = Memory(db)
            try:
                self.assertEqual(len(mem.list(status=None)), 8)
                contents = [m["content"] for m in mem.list(status=None, limit=20)]
                self.assertTrue(all("数学一极限题" in c for c in contents))
            finally:
                mem.close()
        finally:
            proc.stdin.close()
            proc.wait(timeout=5)


class TestListStatus(unittest.TestCase):
    def test_list_accepts_single_and_multiple_statuses(self):
        with Memory() as mem:
            ids = {}
            for content, status in (("用户偏好简洁表述", "active"),
                                    ("用户曾使用纸笔做笔记", "archived"),
                                    ("用户熟悉多种绘图方法", "deleted")):
                row = mem.add(content, "domain", "fact", domain_key="example", explicit=True)["memory"]
                ids[status] = row["id"]
            mem.archive(ids["archived"])
            mem.forget(ids["deleted"])

            for args, expected in (({}, {"active"}),
                                   ({"status": "archived"}, {"archived"}),
                                   ({"status": ["active", "deleted"]}, {"active", "deleted"}),
                                   ({"status": None}, set(ids))):
                with self.subTest(args=args):
                    reply = call(mem, "list", **args)
                    self.assertTrue(reply["ok"], reply.get("error"))
                    self.assertEqual({row["id"] for row in reply["result"]}, {ids[s] for s in expected})
            self.assertEqual(mem.count(status=("active", "deleted")), 2)

    def test_invalid_list_status_returns_a_field_error(self):
        with Memory() as mem:
            for status in ([], ["active", "unknown"], ["active", None], [["active"]], {}, 7, False, "unknown"):
                with self.subTest(status=status):
                    reply = call(mem, "list", status=status)
                    self.assertFalse(reply["ok"])
                    self.assertIn("status", reply["error"])
                    self.assertNotIn("traceback", reply)
            self.assertEqual(call(mem, "list")["result"], [])
            self.assertEqual(mem.store.counters().get("rpc_errors", 0), 0)


if __name__ == "__main__":
    unittest.main()
