"""v0.3.1 的索引迁移、写入预览、update 与 merge 专项回归。"""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from time import perf_counter
import unittest
from unittest.mock import patch

from attune_memory import Memory
from attune_memory.db import DDL_CHANGE, DDL_MEMORIES, DDL_META, connect
from attune_memory.store import INDEX_BUILD_KEY, INDEX_BUILD_VERSION, InvariantError, Store
from attune_memory.write import CandidateError


def snapshot(conn, *tables):
    return {
        table: [tuple(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]
        for table in tables
    }


def facts(mem):
    return snapshot(mem.conn, "memories", "memory_change", "memory_counter", "memory_observation",
                    "memory_gram", "memory_gram_df")


class IndexMigration(unittest.TestCase):
    fact_columns = DDL_MEMORIES.split("    -- v0.3.0")[0].rstrip().rstrip(",")
    query = "zephyrquark"
    target_id = "legacy-target"

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = str(Path(temp.name) / "memory.db")

    def seed(self, state):
        conn = connect(self.db)
        try:
            # 模拟 schema v4：时态四列与 gram/df 表尚不存在。
            conn.execute(self.fact_columns + "\n)")
            conn.execute(DDL_CHANGE)
            conn.execute(DDL_META)
            conn.execute("INSERT INTO memory_meta VALUES ('schema_version', '4')")
            conn.executemany(
                """INSERT INTO memories (
                     id,type,subtype,subject_type,domain_key,content,keywords,confidence,importance,
                     injection_policy,status,valid_from,created_at,updated_at
                   ) VALUES (?, 'domain', 'fact', 'user', 'legacy', ?, ?, .9, 'normal',
                             'contextual', 'active', ?, ?, ?)""",
                [
                    (
                        self.target_id if i == 0 else f"newer-{i:02}",
                        "Synthetic legacy entry on zephyrquark" if i == 0 else f"Filler note about optics sample {i}",
                        self.query if i == 0 else "optics",
                        *[f"2025-01-01T00:01:{i:02}.000Z"] * 3,
                    )
                    for i in range(56)
                ],
            )
            conn.execute(
                "INSERT INTO memory_change(memory_id,action,reason,actor,at) VALUES (?,?,?,?,?)",
                (self.target_id, "add", "seed legacy fact", "test", "2025-01-01T00:01:00.000Z"),
            )
        finally:
            conn.close()

        if state != "v4-no-tables":
            # 模拟 v5 已有索引表但尚无构建标记的三种状态。
            with Memory(self.db) as mem:
                mem.conn.execute("DELETE FROM memory_meta WHERE k=?", (INDEX_BUILD_KEY,))
                if state == "empty":
                    mem.conn.execute("DELETE FROM memory_gram")
                    mem.conn.execute("DELETE FROM memory_gram_df")
                elif state == "partial":
                    mem.conn.execute("DELETE FROM memory_gram WHERE memory_id=?", (self.target_id,))
                    self.assertGreater(mem.conn.execute("SELECT count(*) FROM memory_gram_df").fetchone()[0], 0)
        conn = connect(self.db)
        try:
            return self.legacy_facts(conn)
        finally:
            conn.close()

    def legacy_facts(self, conn):
        columns = [row["name"] for row in conn.execute("PRAGMA table_info(memories)")
                   if row["name"] not in {"temporal_kind", "invalidation", "event_date", "last_verified"}]
        return (
            [tuple(row) for row in conn.execute(f"SELECT {', '.join(columns)} FROM memories ORDER BY id")],
            snapshot(conn, "memory_change"),
        )

    def assert_index(self, mem):
        self.assertNotIn(self.target_id, {m["id"] for m in mem.list(limit=50)})
        self.assertIn(self.target_id, {m["id"] for m in mem.store.candidates_by_terms([self.query])})
        self.assertIn(self.target_id, {m["id"] for m in mem.search(self.query)})
        self.assertEqual(mem.store.verify_invariants(), [])
        self.assertEqual(
            {tuple(row) for row in mem.conn.execute("SELECT gram, count(*) FROM memory_gram GROUP BY gram")},
            {tuple(row) for row in mem.conn.execute("SELECT gram, df FROM memory_gram_df")},
        )
        self.assertEqual(mem.store.meta_get(INDEX_BUILD_KEY), INDEX_BUILD_VERSION)

    def test_old_layouts_recover_and_reopen_without_rebuild(self):
        for state in ("v4-no-tables", "empty", "partial", "complete"):
            with self.subTest(state=state):
                self.db = str(Path(self.db).with_name(state + ".db"))
                before = self.seed(state)
                started = perf_counter()
                with Memory(self.db) as mem:
                    upgraded_ms = (perf_counter() - started) * 1000
                    self.assert_index(mem)
                    self.assertEqual(self.legacy_facts(mem.conn), before)
                    upgraded = facts(mem)
                started = perf_counter()
                with patch.object(Store, "rebuild_index", side_effect=AssertionError("unexpected rebuild")):
                    with Memory(self.db) as mem:
                        reopened_ms = (perf_counter() - started) * 1000
                        self.assertEqual(facts(mem), upgraded)
                print(f"index {state}: open/upgrade {upgraded_ms:.2f} ms, reopen {reopened_ms:.2f} ms")

    def test_interrupted_rebuild_rolls_back_and_retries(self):
        before = self.seed("partial")
        conn = connect(self.db)
        try:
            postings = snapshot(conn, "memory_gram", "memory_gram_df")
        finally:
            conn.close()

        original_terms = Store._index_terms

        def fail_after_some_postings(store, row):
            if row["id"] == "newer-05":
                raise RuntimeError("interrupted index build")
            return original_terms(store, row)

        with patch.object(Store, "_index_terms", fail_after_some_postings):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                Memory(self.db)
        conn = connect(self.db)
        try:
            self.assertIsNone(Store(conn).meta_get(INDEX_BUILD_KEY))
            self.assertEqual(snapshot(conn, "memory_gram", "memory_gram_df"), postings)
            self.assertEqual(self.legacy_facts(conn), before)
        finally:
            conn.close()
        with Memory(self.db) as mem:
            self.assert_index(mem)

    def test_two_openers_recheck_after_obtaining_write_lock(self):
        before = self.seed("v4-no-tables")
        both_seen_unbuilt = Barrier(2, timeout=5)
        builds = []
        original_meta_get = Store.meta_get
        original_rebuild = Store.rebuild_index

        def meta_get(store, key, default=None):
            value = original_meta_get(store, key, default)
            if key == INDEX_BUILD_KEY and value is None and not store.conn.in_transaction:
                both_seen_unbuilt.wait()
            return value

        def rebuild(store):
            builds.append(True)
            return original_rebuild(store)

        def open_db():
            with Memory(self.db) as mem:
                self.assert_index(mem)
                return self.legacy_facts(mem.conn)

        with patch.object(Store, "meta_get", meta_get), patch.object(Store, "rebuild_index", rebuild):
            with ThreadPoolExecutor(max_workers=2) as pool:
                self.assertEqual(list(pool.map(lambda _: open_db(), range(2))), [before, before])
        self.assertEqual(builds, [True])


class WritePreview(unittest.TestCase):
    def test_action_parity_and_read_only(self):
        base = "用户正在备考数学一"
        correction = "用户不考数学一了，改考计算机 408"
        cases = (
            ("add", None, base, True, .9, False),
            ("touch", base, base, True, .9, False),
            ("update", base, "用户目前正在备考数学一", True, .9, False),
            ("supersede", base, correction, True, .9, False),
            ("add", base, correction, True, .7, False),
            ("add", base, correction, False, .95, False),
            ("ignore", base, correction, True, .4, False),
            ("ignore", None, "用户下个月开始实习", True, .9, False),
            ("supersede", base, base, True, .4, True),
        )
        for action, seed, content, explicit, confidence, target in cases:
            with self.subTest(action=action, content=content, confidence=confidence, target=target):
                with Memory() as mem:
                    args = dict(type="state", subtype="activity" if "实习" in content else "goal")
                    if seed:
                        old = mem.add(seed, explicit=True, **args)["memory"]
                        if target:
                            args["supersede_id"] = old["id"]
                    args.update(content=content, explicit=explicit, confidence=confidence)
                    before = facts(mem)
                    # SQLite 自身拒绝所有写操作；再比较表内容排除副作用。
                    mem.conn.execute("PRAGMA query_only=ON")
                    for _ in range(2):
                        preview = mem.preview(**args)
                        self.assertEqual(preview["would"], action)
                        self.assertEqual(set(preview), {"would", "reason", "duplicates", "conflicts", "slot_active"})
                    mem.conn.execute("PRAGMA query_only=OFF")
                    self.assertEqual(facts(mem), before)
                    result = mem.add(**args)
                    self.assertEqual((result["action"], result["reason"]), (action, preview["reason"]))
                    if not explicit:
                        self.assertEqual(result["memory"]["confidence"], .7)
                        self.assertEqual(result["memory"]["metadata"]["conflict_with"], old["id"])

    def test_inferred_policy_is_normalized_for_both(self):
        with Memory() as mem:
            args = dict(content="用户希望回答时先列具体条件", type="profile", subtype="interaction",
                        injection_policy="always", confidence=.95)
            self.assertEqual(mem.preview(**args)["would"], "add")
            row = mem.add(**args)["memory"]
            self.assertEqual(row["injection_policy"], "on_demand")
            self.assertEqual(row["confidence"], .7)

    def test_non_user_always_fails_at_both_entry_points(self):
        with Memory() as mem:
            args = dict(content="合作者偏好先审阅实验记录", type="profile", subtype="interaction",
                        subject_type="person", subject_name="合作者", injection_policy="always",
                        explicit=True)
            before = facts(mem)
            for operation in (mem.preview, mem.add):
                with self.assertRaisesRegex(InvariantError, "always"):
                    operation(**args)
                self.assertEqual(facts(mem), before)

    def test_add_redecides_after_another_connection_writes(self):
        with TemporaryDirectory() as directory:
            db = str(Path(directory) / "memory.db")
            with Memory(db) as mem, Memory(db) as writer:
                args = dict(content="用户不考数学一了，改考计算机 408", type="state", subtype="goal",
                            confidence=.4, explicit=True)
                self.assertEqual(mem.preview(**args)["would"], "add")
                writer.add("用户正在备考数学一", "state", "goal", explicit=True)
                self.assertEqual(mem.add(**args)["action"], "ignore")
                self.assertEqual(len(mem.list()), 1)


class UpdateAndMerge(unittest.TestCase):
    def setUp(self):
        self.mem = Memory()
        self.addCleanup(self.mem.close)

    def test_update_temporal_fields_and_repair_without_silent_rewrite(self):
        row = self.mem.add("A synthetic historical telescope observation", "episodic", "event")["memory"]
        memory_id = row["id"]
        for fields, name in (
            ({"event_date": "not-a-date"}, "event_date"),
            ({"temporal_kind": "event", "event_date": 20260201}, "event_date"),
            ({"last_verified": "not-a-date"}, "last_verified"),
            ({"temporal_kind": "invalid"}, "temporal_kind"),
            ({"event_date": "2026-01-31"}, "event_date"),
        ):
            with self.subTest(fields=fields):
                before = facts(self.mem)
                with self.assertRaisesRegex(CandidateError, name):
                    self.mem.update(memory_id, **fields)
                self.assertEqual(facts(self.mem), before)
        good = self.mem.update(memory_id, temporal_kind="event", event_date="2026-01-31",
                               last_verified="2026-02-01T00:00:00Z")
        self.assertEqual(good["event_date"], "2026-01-31")
        self.assertEqual(good["last_verified"], "2026-02-01T00:00:00Z")
        self.mem.conn.execute("UPDATE memories SET event_date='old-invalid', last_verified='old-invalid' WHERE id=?",
                              (memory_id,))
        before = facts(self.mem)
        with self.assertRaisesRegex(CandidateError, "event_date"):
            self.mem.update(memory_id, importance="key")
        self.assertEqual(facts(self.mem), before)
        repaired = self.mem.update(memory_id, event_date="2026-01-30", last_verified="2026-02-02")
        self.assertEqual((repaired["event_date"], repaired["last_verified"]), ("2026-01-30", "2026-02-02"))
        cleared = self.mem.update(memory_id, event_date=None, last_verified=None, temporal_kind="current")
        self.assertEqual((cleared["event_date"], cleared["last_verified"]), (None, None))

    def test_original_update_constraints(self):
        profile = self.mem.add("用户喜欢红色", "profile", "preference")["memory"]["id"]
        person = self.mem.add("朋友偏好明亮的颜色", "profile", "preference",
                              subject_type="person", subject_name="朋友")["memory"]["id"]
        for memory_id, fields, reason in (
            (profile, {"valid_until": "2027-01-01"}, "valid_until"),
            (profile, {"scope": "task"}, "task_key"),
            (profile, {"scope": "domain"}, "domain_key"),
            (profile, {"content": "我朋友喜欢绿色"}, "subject_type"),
            (person, {"content": "我喜欢蓝色"}, "subject_type"),
            (person, {"subject_name": ""}, "subject_name"),
            (profile, {"injection_policy": "always"}, "always"),
        ):
            with self.subTest(fields=fields):
                before = facts(self.mem)
                with self.assertRaisesRegex(CandidateError, reason):
                    self.mem.update(memory_id, **fields)
                self.assertEqual(facts(self.mem), before)
        self.assertEqual(self.mem.update(profile, keywords=["颜色", None, "偏好"])["keywords"], "颜色 偏好")
        state = self.mem.add("用户正在学习木工", "state", "activity",
                             valid_from="2001-01-01T00:00:00.000Z")["memory"]["id"]
        self.assertEqual(self.mem.update(state, valid_until="2002-01-01T00:00:00Z")["status"], "archived")
        self.assertEqual([r["action"] for r in self.mem.store.changes(state)], ["add", "update", "archive"])

    def seed_merge(self, label, *, scope="global", key=None, user_id="default"):
        bodies = {
            "spectrometer": "A spectrometer measures wavelengths of emitted light",
            "anemometer": "The airflow sensor responds quickly to turbulent drafts",
            "fluorometer": "Fluorescent samples require a narrow excitation band",
            "interferometer": "Mirror spacing affects the visibility of interference fringes",
            "accelerometer": "A vibration sensor needs a rigid mounting bracket",
        }
        return self.mem.add(
            bodies[label], "domain", "fact", domain_key="lab",
            scope=scope, metadata={"task_key": key} if scope == "task" else {},
            explicit=True, user_id=user_id,
        )["memory"]["id"]

    def test_task_and_global_merge(self):
        for scope, key in (("task", "A"), ("global", None)):
            with self.subTest(scope=scope):
                ids = [self.seed_merge(label, scope=scope, key=key)
                       for label in ("spectrometer", "anemometer")]
                result = self.mem.merge(ids, f"Consolidated {scope} calibration reference for quartzoptic",
                                        keywords=["quartzoptic"])
                self.assertEqual(result["metadata"]["merged_from"], ids)
                self.assertEqual(result["metadata"].get("task_key"), key)
                self.assertEqual([self.mem.get(i)["status"] for i in ids], ["archived", "archived"])
                self.assertIn(result["id"], {r["id"] for r in self.mem.search("quartzoptic", task_key="A")})
                if key:
                    self.assertNotIn(result["id"], {r["id"] for r in self.mem.search("quartzoptic", task_key="B")})

    def test_merge_rejections_keep_rows_history_and_counters(self):
        task_a = self.seed_merge("spectrometer", scope="task", key="A")
        task_b = self.seed_merge("fluorometer", scope="task", key="B")
        task_other_user = self.seed_merge("interferometer", scope="task", key="A", user_id="other")
        global_id = self.seed_merge("anemometer")
        archived = self.seed_merge("accelerometer", scope="task", key="A")
        self.mem.archive(archived)
        for ids, reason in (
            ([task_a, task_b], "task_key"),
            ([task_a, global_id], "scope"),
            ([task_a, task_other_user], "同一用户"),
            ([task_a, "missing"], "不存在"),
            ([task_a, archived], "active"),
            ([task_a, task_a], "重复 ID"),
            ([task_a, task_b, task_a], "重复 ID"),
            ([task_a], "至少需要"),
        ):
            with self.subTest(ids=ids):
                before = facts(self.mem)
                with self.assertRaisesRegex(ValueError, reason):
                    self.mem.merge(ids, "Merged synthetic calibration notes")
                self.assertEqual(facts(self.mem), before)

    def test_merge_rolls_back_if_archiving_second_source_fails(self):
        ids = [self.seed_merge(label) for label in ("spectrometer", "anemometer")]
        before = facts(self.mem)
        real = self.mem.store.set_status

        def interrupt(memory_id, *args, **kwargs):
            if memory_id == ids[1]:
                raise RuntimeError("interrupt second archive")
            return real(memory_id, *args, **kwargs)

        with patch.object(self.mem.store, "set_status", interrupt):
            with self.assertRaisesRegex(RuntimeError, "second archive"):
                self.mem.merge(ids, "Merged synthetic calibration notes")
        self.assertEqual(facts(self.mem), before)


if __name__ == "__main__":
    unittest.main()
