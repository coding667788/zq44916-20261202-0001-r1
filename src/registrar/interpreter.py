"""独立的串行解释器与见证验证器。

本模块不参与裁决搜索的决策逻辑之外的任何推断：它只回答一个问题——
给定一条确定的串行操作次序，把两个整数槽从初值开始逐操作执行，
规范返回值是什么，是否与历史记录的返回值逐一吻合，以及次序是否
满足实时先后（happens-before）约束。

裁决器（solver.py）找到候选次序后，CLI 与测试都会再次调用
:func:`verify_witness`，用这里的解释器独立复验见证。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional, Sequence

from .model import (
    SET_ACK,
    History,
    Op,
    happens_before_pairs,
    json_equal,
)


@dataclass
class StepTrace:
    """单步重演记录。"""

    id: str
    kind: str
    slot: int
    canonical_return: Any
    recorded_return: Any
    matched: Optional[bool]   # 挂起操作无记录返回时为 None
    state_after: tuple[int, int]
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "slot": self.slot,
            "canonical_return": self.canonical_return,
            "recorded_return": self.recorded_return,
            "matched": self.matched,
            "state_after": list(self.state_after),
            "note": self.note,
        }


class SerialInterpreter:
    """两个整数槽的规范串行解释器。

    语义（与任务规范逐条对应）：

    * ``SET(slot, v)``：把该槽写为 ``v``，规范应答为 ``"ok"``；
    * ``READ(slot)``：返回该槽此刻的整数值；
    * ``CAS(slot, expect, new)``：当前值等于 ``expect`` 时原子写入
      ``new`` 并返回 ``true``，否则状态不变并返回 ``false``。
    """

    def __init__(self, initial: Sequence[int] = (0, 0)) -> None:
        if len(initial) != 2:
            raise ValueError("解释器需要恰好两个槽的初值")
        self.state: list[int] = [int(initial[0]), int(initial[1])]

    def execute(self, op: Op) -> Any:
        """执行一条操作并返回规范返回值（就地修改状态）。"""
        s = op.slot
        if op.kind == "SET":
            assert op.value is not None
            self.state[s] = op.value
            return SET_ACK
        if op.kind == "READ":
            return self.state[s]
        if op.kind == "CAS":
            assert op.expect is not None and op.value is not None
            if self.state[s] == op.expect:
                self.state[s] = op.value
                return True
            return False
        raise ValueError(f"未知操作类型: {op.kind!r}")

    def snapshot(self) -> tuple[int, int]:
        return (self.state[0], self.state[1])

    def restore(self, state: Sequence[int]) -> None:
        self.state = [int(state[0]), int(state[1])]


@dataclass
class ReplayReport:
    order_ids: list[str]
    steps: list[StepTrace] = field(default_factory=list)
    final_state: tuple[int, int] = (0, 0)
    all_recorded_match: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "order": self.order_ids,
            "steps": [s.to_dict() for s in self.steps],
            "final_state": list(self.final_state),
            "all_recorded_match": self.all_recorded_match,
        }


def replay_order(
    ordered_ops: Sequence[Op],
    initial: Sequence[int],
    unconstrained_ids: Optional[set[str]] = None,
) -> ReplayReport:
    """按给定次序串行重演，返回逐步轨迹与匹配情况。

    ``unconstrained_ids`` 中的操作即使有记录返回也不做匹配（仅用于
    诊断阶段的返回约束松弛分析）；挂起操作天然没有记录返回。
    """
    unconstrained_ids = unconstrained_ids or set()
    interp = SerialInterpreter(initial)
    steps: list[StepTrace] = []
    all_match = True

    for op in ordered_ops:
        canonical = interp.execute(op)
        note = ""
        matched: Optional[bool]
        if not op.has_return:
            matched = None
            note = "挂起调用：无记录返回，规范返回由重演给出"
        elif op.id in unconstrained_ids:
            matched = None
            note = "诊断松弛：忽略该操作的记录返回约束"
        else:
            matched = json_equal(canonical, op.recorded_return)
            if not matched:
                all_match = False
                if op.kind == "CAS":
                    note = (
                        f"CAS 期望当前值 {op.expect} 后写入 {op.value}；"
                        f"本次序下规范结果为 {canonical!r}，记录为 "
                        f"{op.recorded_return!r}"
                    )
                else:
                    note = (
                        f"规范返回 {canonical!r} 与记录返回 "
                        f"{op.recorded_return!r} 不一致"
                    )
        steps.append(StepTrace(
            id=op.id, kind=op.kind, slot=op.slot,
            canonical_return=canonical,
            recorded_return=op.recorded_return if op.has_return else None,
            matched=matched, state_after=interp.snapshot(), note=note,
        ))

    return ReplayReport(
        order_ids=[op.id for op in ordered_ops],
        steps=steps, final_state=interp.snapshot(),
        all_recorded_match=all_match,
    )


@dataclass
class WitnessVerification:
    """对一条候选见证次序的独立验证结论。"""

    ok: bool
    order_ids: list[str]
    hb_violations: list[dict[str, Any]] = field(default_factory=list)
    unknown_ids: list[str] = field(default_factory=list)
    duplicate_ids: list[str] = field(default_factory=list)
    missing_ids: list[str] = field(default_factory=list)
    extra_ids: list[str] = field(default_factory=list)
    replay: Optional[ReplayReport] = None
    problems: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "order": self.order_ids,
            "hb_violations": self.hb_violations,
            "unknown_ids": self.unknown_ids,
            "duplicate_ids": self.duplicate_ids,
            "missing_ids": self.missing_ids,
            "extra_ids": self.extra_ids,
            "problems": self.problems,
            "replay": self.replay.to_dict() if self.replay else None,
        }


def verify_witness(
    history: History,
    order_ids: Sequence[str],
    expect_ids: Optional[Sequence[str]] = None,
) -> WitnessVerification:
    """用独立串行解释器验证一条见证次序。

    检查项：

    1. 次序中的 id 全部存在、无重复，且恰好覆盖 ``expect_ids``
       （默认为全部已返回操作；挂起模式下可传入“已返回 + 选定挂起”）；
    2. 所有 happens-before 约束（返回早于调用）在该次序中方向正确；
    3. 从 ``history.initial`` 起串行重演，每条已返回操作的规范返回
       与记录返回严格一致。
    """
    problems: list[str] = []
    order_ids = list(order_ids)

    by_id = {op.id: op for op in history.ops}
    unknown = [oid for oid in order_ids if oid not in by_id]
    if unknown:
        problems.append(f"次序包含历史中不存在的操作 id: {unknown}")

    seen: set[str] = set()
    duplicates: list[str] = []
    for oid in order_ids:
        if oid in seen and oid not in duplicates:
            duplicates.append(oid)
        seen.add(oid)
    if duplicates:
        problems.append(f"次序中操作 id 重复: {duplicates}")

    if expect_ids is None:
        expect_ids = [op.id for op in history.returned_ops]
    expect_set = list(expect_ids)
    missing = [oid for oid in expect_set if oid not in seen]
    extra = [oid for oid in order_ids if oid not in set(expect_set)]
    if missing:
        problems.append(f"次序缺少应纳入的操作: {missing}")
    if extra:
        problems.append(f"次序包含不应纳入的操作: {extra}")

    verif = WitnessVerification(
        ok=False, order_ids=order_ids, unknown_ids=unknown,
        duplicate_ids=duplicates, missing_ids=missing, extra_ids=extra,
        problems=problems,
    )

    if unknown or duplicates:
        return verif

    ordered_ops = [by_id[oid] for oid in order_ids]

    # --- 实时先后约束检查 ---
    included = [op for op in ordered_ops if op.id in set(expect_set)]
    edges = happens_before_pairs(included)
    position = {op.id: i for i, op in enumerate(included)}
    for i, j in sorted(edges):
        a, b = included[i], included[j]
        if position[a.id] >= position[b.id]:
            verif.hb_violations.append({
                "before": a.id,
                "after": b.id,
                "reason": (
                    f"{a.id} 的返回 {a.reply} 早于 {b.id} 的调用 {b.call}，"
                    f"故 {a.id} 必须排在 {b.id} 之前"
                ),
            })
    if verif.hb_violations:
        problems.append(
            f"存在 {len(verif.hb_violations)} 处 happens-before 次序违例"
        )

    # --- 串行重演与返回值比对（独立解释器） ---
    report = replay_order(ordered_ops, history.initial)
    verif.replay = report
    mismatched = [
        s for s in report.steps
        if s.matched is False
    ]
    if mismatched:
        for s in mismatched:
            problems.append(
                f"操作 {s.id}({s.kind} slot{s.slot}) 返回值不符："
                f"解释器得 {s.canonical_return!r}，记录为 "
                f"{s.recorded_return!r}"
            )

    verif.ok = not problems
    return verif
