# -*- coding: utf-8 -*-
"""安全状态服务历史线性化对账 —— 测试套件。

运行方式（仓库根目录）::

    python -B tests/test_registrar.py
    python -B -m unittest discover -s tests -v

题目硬性要求的三个案例在 :class:`TestRequiredScenarios` 中：

1. ``test_overlapping_reads_must_reverse`` —— 必须倒换的重叠 READ；
2. ``test_failed_cas_constrains_order``     —— 失败 CAS 限制串行顺序；
3. ``test_parallel_fragments_local_ok_joint_conflict``
   —— 每组并行小片段局部可行、放在一起不可解释。

此外覆盖：规范解释器语义、同刻度 seq 先后、挂起调用 exclude/select
两种模式、双槽隔离、规范化字典序 tie-break、输入校验、CLI 子进程冒烟，
并用独立的暴力枚举 + 串行解释器对关键裁决做交叉验证。
"""

from __future__ import annotations

import itertools
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
HIST_DIR = ROOT / "histories"
sys.path.insert(0, str(SRC))

from registrar.interpreter import (  # noqa: E402
    SerialInterpreter,
    replay_order,
    verify_witness,
)
from registrar.model import (  # noqa: E402
    EventKey,
    History,
    HistoryError,
    happens_before_pairs,
    json_equal,
)
from registrar.solver import adjudicate, find_witness  # noqa: E402


def load_fixture(name: str) -> History:
    return History.from_json_file(HIST_DIR / name)


def adjudicate_and_verify(history: History, pending_policy: str | None = None):
    """裁决后立刻用独立串行解释器复验见证（测试共用的收尾步骤）。"""
    result = adjudicate(history, pending_policy=pending_policy)
    verification = None
    if result.status == "linearizable":
        expect_ids = [op.id for op in history.returned_ops]
        if result.pending_policy == "select":
            expect_ids = expect_ids + list(result.included_pending)
        verification = verify_witness(
            history, result.witness_ids, expect_ids=expect_ids
        )
        assert verification.ok, (
            "见证未通过独立解释器验证:\n"
            + "\n".join(verification.problems)
        )
    return result, verification


def brute_force_witnesses(history: History, ops=None):
    """独立暴力预言机：枚举全部排列，按 HB 过滤后交给串行解释器重演。

    与 solver 的 DFS 搜索相互独立（这里用 itertools + replay_order），
    返回所有满足实时约束与记录返回的次序元组列表。
    """
    if ops is None:
        ops = history.returned_ops
    ops = list(ops)
    edges = happens_before_pairs(ops)
    pred = {j: {i for i, jj in edges if jj == j} for j in range(len(ops))}
    witnesses = []
    for perm in itertools.permutations(range(len(ops))):
        pos = {idx: p for p, idx in enumerate(perm)}
        if any(pos[i] >= pos[j] for i, j in edges):
            continue
        ordered = [ops[i] for i in perm]
        report = replay_order(ordered, history.initial)
        if report.all_recorded_match:
            witnesses.append(tuple(op.id for op in ordered))
    return witnesses


# ---------------------------------------------------------------------------
# 独立串行解释器本身的语义测试
# ---------------------------------------------------------------------------

class TestSerialInterpreterSemantics(unittest.TestCase):
    def test_set_read_cas_basic(self):
        h = History.from_dict({
            "initial": [0, 0],
            "operations": [
                {"id": "s", "kind": "SET", "slot": 0, "value": 3,
                 "call_at": 1, "reply_at": 2, "result": "ok"},
                {"id": "r", "kind": "READ", "slot": 0,
                 "call_at": 3, "reply_at": 4, "result": 3},
                {"id": "cok", "kind": "CAS", "slot": 0, "expect": 3, "value": 9,
                 "call_at": 5, "reply_at": 6, "result": True},
                {"id": "cfail", "kind": "CAS", "slot": 0, "expect": 0, "value": 100,
                 "call_at": 7, "reply_at": 8, "result": False},
                {"id": "r2", "kind": "READ", "slot": 0,
                 "call_at": 9, "reply_at": 10, "result": 9},
            ],
        })
        rep = replay_order(h.ops, h.initial)
        self.assertTrue(rep.all_recorded_match)
        self.assertEqual(rep.final_state, (9, 0))
        canon = {s.id: s.canonical_return for s in rep.steps}
        self.assertEqual(canon["s"], "ok")
        self.assertEqual(canon["r"], 3)
        self.assertIs(canon["cok"], True)
        self.assertIs(canon["cfail"], False)
        self.assertEqual(canon["r2"], 9)

    def test_two_slots_are_independent(self):
        interp = SerialInterpreter([0, 0])
        from registrar.model import Op  # 局部导入保持测试依赖清晰

        def op(kind, slot, **kw):
            return Op(idx=0, id="x", kind=kind, slot=slot,
                      call=EventKey(1), reply=EventKey(2), **kw)

        interp.execute(op("SET", 0, value=7))
        interp.execute(op("SET", 1, value=8))
        self.assertEqual(interp.state, [7, 8])
        self.assertEqual(interp.execute(op("READ", 0)), 7)
        self.assertEqual(interp.execute(op("READ", 1)), 8)
        # slot1 上的 CAS 不影响 slot0
        self.assertFalse(interp.execute(op("CAS", 1, expect=0, value=9)))
        self.assertEqual(interp.state, [7, 8])

    def test_json_equal_distinguishes_bool_and_int(self):
        self.assertTrue(json_equal(True, True))
        self.assertTrue(json_equal(False, False))
        self.assertFalse(json_equal(True, 1))
        self.assertFalse(json_equal(False, 0))
        self.assertTrue(json_equal(5, 5))
        self.assertFalse(json_equal(5, "5"))


# ---------------------------------------------------------------------------
# 题目要求的三个规定案例
# ---------------------------------------------------------------------------

class TestRequiredScenarios(unittest.TestCase):
    def test_overlapping_reads_must_reverse(self):
        """案例 A：先调用的 R1 读到写后值 1，后调用的 R2 读到写前值 0。

        唯一可行串行次序 [R2, W1, R1] 把两个重叠 READ 相对调用顺序倒换。
        """
        h = load_fixture("case_a_overlapping_reads_reverse.json")

        # 时序事实：R1 最先调用，R2 反而最先返回；三者区间全部重叠，
        # 因而不存在任何 HB 边——倒换完全由返回值强制。
        by_id = {op.id: op for op in h.ops}
        self.assertLess(by_id["R1"].call, by_id["W1"].call)
        self.assertLess(by_id["W1"].call, by_id["R2"].call)
        self.assertEqual(happens_before_pairs(h.ops), set())

        result, verification = adjudicate_and_verify(h)
        self.assertEqual(result.status, "linearizable")
        self.assertEqual(result.witness_ids, ["R2", "W1", "R1"])
        self.assertTrue(verification.ok)
        self.assertEqual(verification.replay.final_state, (1, 0))

        # 独立暴力预言机：全部 6 个排列中只有这一条见证
        witnesses = brute_force_witnesses(h)
        self.assertEqual(witnesses, [("R2", "W1", "R1")])

        # 按调用顺序的“直觉次序” [R1,W1,R2] 必须被独立验证器拒绝
        wrong = verify_witness(h, ["R1", "W1", "R2"])
        self.assertFalse(wrong.ok)
        self.assertTrue(any("R1" in p and "返回值不符" in p for p in wrong.problems))
        self.assertTrue(any("R2" in p and "返回值不符" in p for p in wrong.problems))

        # CLI verify 子命令对正确次序应通过（API 已覆盖，这里校验模块入口可调用）
        ok_order = verify_witness(h, ["R2", "W1", "R1"])
        self.assertTrue(ok_order.ok)

    def test_failed_cas_constrains_order(self):
        """案例 B：CAS(0,0,7) 记录失败，强制 SET(7) 排在 CAS 之前。

        HB 只强制 R 最先（R 返回早于 C/W 调用）；C 与 W 重叠，
        失败返回值排除 [R,C,W]，规范化见证为 [R,W,C]。
        """
        h = load_fixture("case_b_failed_cas_order.json")
        result, verification = adjudicate_and_verify(h)
        self.assertEqual(result.status, "linearizable")
        self.assertEqual(result.witness_ids, ["R", "W", "C"])
        self.assertTrue(verification.ok)

        # HB 边：R -> C, R -> W；W 与 C 之间无 HB（重叠）
        edges = happens_before_pairs(h.ops)
        ids_pos = {op.id: i for i, op in enumerate(h.ops)}
        self.assertIn((ids_pos["R"], ids_pos["C"]), edges)
        self.assertIn((ids_pos["R"], ids_pos["W"]), edges)
        self.assertNotIn((ids_pos["W"], ids_pos["C"]), edges)

        # 错误次序 [R,C,W] 满足 HB，但 CAS 会成功（得 true），与记录 false 冲突
        wrong = verify_witness(h, ["R", "C", "W"])
        self.assertFalse(wrong.ok)
        cas_step = next(s for s in wrong.replay.steps if s.id == "C")
        self.assertIs(cas_step.canonical_return, True)
        self.assertIs(cas_step.recorded_return, False)
        self.assertFalse(cas_step.matched)

        # 暴力枚举确认唯一见证
        self.assertEqual(brute_force_witnesses(h), [("R", "W", "C")])

        # 直接断言：把 C 放在 W 前的搜索路径不可能成功
        ops = h.returned_ops
        witness = find_witness(ops, h.initial)
        self.assertEqual([op.id for op in witness], ["R", "W", "C"])

    def test_parallel_fragments_local_ok_joint_conflict(self):
        """案例 C：两个并行小片段各自可解释，合并后不可解释。"""
        fa = load_fixture("case_c_fragment_a.json")
        fb = load_fixture("case_c_fragment_b.json")
        full = load_fixture("case_c_conflict.json")

        # --- 片段 A 局部可行，且内部两操作真正并行（无 HB 边）---
        ra, va = adjudicate_and_verify(fa)
        self.assertEqual(ra.status, "linearizable")
        self.assertEqual(ra.witness_ids, ["RB", "WA"])  # READ 先于自己的 SET
        self.assertEqual(happens_before_pairs(fa.returned_ops), set())
        self.assertEqual(brute_force_witnesses(fa), [("RB", "WA")])

        # --- 片段 B 同理 ---
        rb, vb = adjudicate_and_verify(fb)
        self.assertEqual(rb.status, "linearizable")
        self.assertEqual(rb.witness_ids, ["RA", "WB"])
        self.assertEqual(happens_before_pairs(fb.returned_ops), set())
        self.assertEqual(brute_force_witnesses(fb), [("RA", "WB")])

        # --- 合并历史：操作集合恰为两片之并，刻度键保持一致 ---
        self.assertEqual(
            {op.id for op in full.ops},
            {op.id for op in fa.ops} | {op.id for op in fb.ops},
        )
        key_a = {op.id: (op.call, op.reply) for op in full.ops}
        for op in fa.ops + fb.ops:
            self.assertEqual(key_a[op.id], (op.call, op.reply))

        # --- 全集不可解释，诊断落在完整前缀，阻塞返回是 RA 的 0 ---
        result = adjudicate(full)
        self.assertEqual(result.status, "not_linearizable")
        diag = result.diagnosis
        self.assertIsNotNone(diag)
        self.assertEqual(diag.prefix_length, 4)
        self.assertEqual(diag.earliest_prefix, ["WA", "RB", "WB", "RA"])
        self.assertEqual(diag.trigger.id, "RA")
        self.assertEqual(diag.trigger.kind, "READ")
        self.assertEqual(diag.trigger.slot, 0)
        self.assertEqual(diag.trigger.recorded_return, 0)
        self.assertEqual([b.id for b in diag.blocking_returns], ["RA"])

        # 前缀逐步结论：k=1..3 均可解释，k=4 首次失败
        checks = [(c.rank, c.explainable, c.witness_ids) for c in diag.prefix_checks]
        self.assertEqual(
            checks,
            [
                (1, True, ["WA"]),
                (2, True, ["RB", "WA"]),
                (3, True, ["RB", "WA", "WB"]),
                (4, False, None),
            ],
        )

        # --- 独立暴力预言机：全集不存在任何可行排列（含 HB 过滤）---
        self.assertEqual(brute_force_witnesses(full), [])

        # 机理复核：HB 强制片段 A 的 WA 先于片段 B 的 RA，
        # 而 WA 已把 slot0 写成 1，RA 记录的 0 不可能出现。
        edges = happens_before_pairs(full.ops)
        pos = {op.id: i for i, op in enumerate(full.ops)}
        self.assertIn((pos["WA"], pos["RA"]), edges)
        self.assertIn((pos["RB"], pos["RA"]), edges)


# ---------------------------------------------------------------------------
# 同刻度事件的 seq 先后
# ---------------------------------------------------------------------------

class TestSameTickSequence(unittest.TestCase):
    def test_event_key_ordering(self):
        self.assertLess(EventKey(10, 1), EventKey(10, 2))
        self.assertLess(EventKey(9, 99), EventKey(10, 0))
        self.assertEqual(EventKey(3, 2), EventKey(3, 2))

    def test_seq_at_same_tick_drives_happens_before(self):
        h = load_fixture("case_e_same_tick_seq.json")
        # A 的返回 (10,seq=1) 早于 B 的调用 (10,seq=2)
        edges = happens_before_pairs(h.ops)
        self.assertEqual(edges, {(0, 1)})  # A -> B

        # 两种次序的返回都能重演（初值即 1，B 也写 1），
        # 因此 [B,A] 的失败必须来自 seq 规定的 HB 违例。
        wrong = verify_witness(h, ["B", "A"])
        self.assertFalse(wrong.ok)
        self.assertEqual(len(wrong.hb_violations), 1)
        self.assertIn("A", wrong.hb_violations[0]["before"])
        self.assertIn("B", wrong.hb_violations[0]["after"])
        self.assertTrue(all(s.matched is not False for s in wrong.replay.steps))

        # 把同刻度 seq 对调：B 的调用 (10,1) 早于 A 的返回 (10,2)，
        # HB 边消失，[B,A] 在返回值与实时约束下都可验证通过。
        swapped = History.from_dict({
            "initial": [1, 0],
            "operations": [
                {"id": "A", "kind": "READ", "slot": 0, "result": 1,
                 "call_at": {"tick": 1, "seq": 1},
                 "reply_at": {"tick": 10, "seq": 2}},
                {"id": "B", "kind": "SET", "slot": 0, "value": 1, "result": "ok",
                 "call_at": {"tick": 10, "seq": 1},
                 "reply_at": {"tick": 11, "seq": 1}},
            ],
        })
        self.assertEqual(happens_before_pairs(swapped.ops), set())
        self.assertTrue(verify_witness(swapped, ["B", "A"]).ok)
        self.assertTrue(verify_witness(swapped, ["A", "B"]).ok)

    def test_duplicate_event_key_rejected(self):
        with self.assertRaises(HistoryError):
            History.from_dict({
                "operations": [
                    {"id": "A", "kind": "READ", "slot": 0, "result": 0,
                     "call_at": {"tick": 5, "seq": 1},
                     "reply_at": {"tick": 6, "seq": 1}},
                    {"id": "B", "kind": "READ", "slot": 0, "result": 0,
                     "call_at": {"tick": 6, "seq": 1},  # 与 A 的 reply 同键
                     "reply_at": {"tick": 7, "seq": 1}},
                ],
            })


# ---------------------------------------------------------------------------
# 未返回（挂起）调用的显式模式
# ---------------------------------------------------------------------------

class TestPendingCalls(unittest.TestCase):
    def test_default_exclude_reports_blocking_return(self):
        h = load_fixture("case_d_pending_select.json")
        result = adjudicate(h)  # 夹具声明 pending_policy=exclude
        self.assertEqual(result.pending_policy, "exclude")
        self.assertEqual(result.status, "not_linearizable")
        self.assertEqual(result.excluded_pending, ["P1"])
        diag = result.diagnosis
        self.assertEqual(diag.earliest_prefix, ["R0", "R1"])
        self.assertEqual(diag.trigger.id, "R1")
        self.assertEqual(diag.trigger.recorded_return, 5)
        self.assertEqual([b.id for b in diag.blocking_returns], ["R1"])

    def test_explicit_select_includes_pending_witness(self):
        h = load_fixture("case_d_pending_select.json")
        result, verification = adjudicate_and_verify(h, pending_policy="select")
        self.assertEqual(result.status, "linearizable")
        self.assertEqual(result.witness_ids, ["R0", "P1", "R1"])
        self.assertEqual(result.included_pending, ["P1"])
        self.assertEqual(result.excluded_pending, [])
        self.assertTrue(verification.ok)
        p1_step = next(s for s in verification.replay.steps if s.id == "P1")
        self.assertIs(p1_step.canonical_return, True)  # CAS(0,5) 成功
        self.assertIsNone(p1_step.matched)             # 挂起项无记录返回
        self.assertEqual(verification.replay.final_state, (5, 0))

    def test_select_prefers_max_pending_inclusion(self):
        # 仅有一个挂起 SET：exclude 给出空见证（无已返回操作），
        # select 规范化选择把挂起调用纳入并给出其规范返回。
        h = History.from_dict({
            "pending_policy": "exclude",
            "operations": [
                {"id": "P", "kind": "SET", "slot": 1, "value": 42,
                 "call_at": {"tick": 1, "seq": 1}},
            ],
        })
        excl = adjudicate(h, pending_policy="exclude")
        self.assertEqual(excl.status, "linearizable")
        self.assertEqual(excl.witness_ids, [])
        sel = adjudicate(h, pending_policy="select")
        self.assertEqual(sel.witness_ids, ["P"])
        self.assertEqual(sel.included_pending, ["P"])
        v = verify_witness(sel.history, sel.witness_ids, expect_ids=["P"])
        self.assertTrue(v.ok)
        self.assertEqual(v.replay.final_state, (0, 42))


# ---------------------------------------------------------------------------
# 规范化顺序的确定性与 HB 优先于输入数组次序
# ---------------------------------------------------------------------------

class TestNormalization(unittest.TestCase):
    def test_deterministic_across_runs(self):
        h = load_fixture("case_a_overlapping_reads_reverse.json")
        w1 = adjudicate(h).witness_ids
        w2 = adjudicate(h).witness_ids
        self.assertEqual(w1, w2)

    def test_lexicographic_smallest_when_multiple_witnesses(self):
        # 两个 READ 都读初值 0，无写操作：两种排列都合法，
        # 规范化必须取输入下标顺序 [R1, R2]。
        h = History.from_dict({
            "initial": [0, 0],
            "operations": [
                {"id": "R1", "kind": "READ", "slot": 0, "result": 0,
                 "call_at": {"tick": 1, "seq": 1},
                 "reply_at": {"tick": 4, "seq": 1}},
                {"id": "R2", "kind": "READ", "slot": 0, "result": 0,
                 "call_at": {"tick": 2, "seq": 1},
                 "reply_at": {"tick": 3, "seq": 1}},
            ],
        })
        result, _ = adjudicate_and_verify(h)
        self.assertEqual(result.witness_ids, ["R1", "R2"])

    def test_hb_forces_order_even_against_array_order(self):
        # 数组里 R1 在前，但 R2 的返回早于 R1 的调用（HB R2 -> R1）；
        # 两个 READ 都返回初值 0，返回值不区分次序，规范化只能是 [R2,R1]。
        h = History.from_dict({
            "initial": [0, 0],
            "operations": [
                {"id": "R1", "kind": "READ", "slot": 0, "result": 0,
                 "call_at": {"tick": 5, "seq": 1},
                 "reply_at": {"tick": 6, "seq": 1}},
                {"id": "R2", "kind": "READ", "slot": 0, "result": 0,
                 "call_at": {"tick": 1, "seq": 1},
                 "reply_at": {"tick": 2, "seq": 1}},
            ],
        })
        result, verification = adjudicate_and_verify(h)
        self.assertEqual(result.witness_ids, ["R2", "R1"])
        self.assertTrue(verification.ok)
        # 反向次序被 HB 验证拒绝
        self.assertFalse(verify_witness(h, ["R1", "R2"]).ok)


# ---------------------------------------------------------------------------
# 输入校验与全部夹具的冒烟
# ---------------------------------------------------------------------------

class TestValidationAndFixtures(unittest.TestCase):
    def test_too_many_operations_rejected(self):
        ops = [
            {"id": f"R{i}", "kind": "READ", "slot": 0, "result": 0,
             "call_at": i * 2 + 1, "reply_at": i * 2 + 2}
            for i in range(9)
        ]
        with self.assertRaises(HistoryError):
            History.from_dict({"operations": ops})

    def test_cas_result_must_be_boolean(self):
        with self.assertRaises(HistoryError):
            History.from_dict({
                "operations": [
                    {"id": "C", "kind": "CAS", "slot": 0,
                     "expect": 0, "value": 1, "result": 1,  # 整数而非 bool
                     "call_at": 1, "reply_at": 2},
                ],
            })

    def test_bad_slot_rejected(self):
        with self.assertRaises(HistoryError):
            History.from_dict({
                "operations": [
                    {"id": "R", "kind": "READ", "slot": 2, "result": 0,
                     "call_at": 1, "reply_at": 2},
                ],
            })

    def test_all_shipped_fixtures_load_and_adjudicate(self):
        expected = {
            "case_a_overlapping_reads_reverse.json": "linearizable",
            "case_b_failed_cas_order.json": "linearizable",
            "case_c_fragment_a.json": "linearizable",
            "case_c_fragment_b.json": "linearizable",
            "case_c_conflict.json": "not_linearizable",
            "case_d_pending_select.json": "not_linearizable",  # 默认 exclude
            "case_e_same_tick_seq.json": "linearizable",
            "demo_two_slots_mixed.json": "linearizable",
        }
        for fname, verdict in expected.items():
            with self.subTest(fixture=fname):
                h = load_fixture(fname)
                result = adjudicate(h)
                self.assertEqual(result.status, verdict, msg=fname)
                if result.status == "linearizable":
                    v = verify_witness(
                        h, result.witness_ids,
                        expect_ids=[op.id for op in h.returned_ops],
                    )
                    self.assertTrue(v.ok, msg=f"{fname}: {v.problems}")


# ---------------------------------------------------------------------------
# CLI 子进程冒烟（走真实入口 solve.py）
# ---------------------------------------------------------------------------

class TestCliSmoke(unittest.TestCase):
    def _run_cli(self, *args: str) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        return subprocess.run(
            [sys.executable, "-B", str(ROOT / "solve.py"), *args],
            cwd=str(ROOT), capture_output=True, text=True,
            encoding="utf-8", env=env, timeout=60,
        )

    def test_adjudicate_json_success_and_verification(self):
        proc = self._run_cli(
            "adjudicate",
            str(HIST_DIR / "case_a_overlapping_reads_reverse.json"),
            "--json",
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["adjudication"]["verdict"], "linearizable")
        self.assertEqual(
            payload["adjudication"]["normalized_order"], ["R2", "W1", "R1"]
        )
        self.assertTrue(payload["independent_verification"]["ok"])

    def test_adjudicate_conflict_exit_code_2_and_diagnosis(self):
        proc = self._run_cli(
            "adjudicate", str(HIST_DIR / "case_c_conflict.json"), "--json"
        )
        self.assertEqual(proc.returncode, 2)
        payload = json.loads(proc.stdout)
        diag = payload["adjudication"]["diagnosis"]
        self.assertEqual(diag["earliest_unexplainable_prefix"],
                         ["WA", "RB", "WB", "RA"])
        self.assertEqual(diag["blocking_return"]["id"], "RA")
        self.assertEqual(diag["blocking_return"]["recorded_return"], 0)

    def test_adjudicate_pending_select_flag(self):
        proc = self._run_cli(
            "adjudicate",
            str(HIST_DIR / "case_d_pending_select.json"),
            "--pending", "select", "--json",
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["adjudication"]["normalized_order"],
                         ["R0", "P1", "R1"])
        self.assertTrue(payload["independent_verification"]["ok"])

    def test_verify_subcommand_rejects_wrong_order(self):
        proc = self._run_cli(
            "verify", str(HIST_DIR / "case_b_failed_cas_order.json"),
            "--order", "R,C,W",
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("验证失败", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
