"""线性化裁决器。

对至多 8 项操作的历史，直接枚举所有满足实时先后约束的串行次序，
用 :mod:`registrar.interpreter` 的规范语义逐操作试演并比对记录返回。

规范化（唯一、确定）的见证选择规则：

* DFS 按操作在传入列表中的位置（即输入 ``operations`` 下标）升序
  选择下一个可放置的操作，并只在 HB 前驱全部就位时展开，因此第一个
  满足全部返回值的完整次序，就是所有可行次序中“输入下标元组”
  字典序最小的一条；
* 挂起模式 ``select`` 下再在所有“已返回 + 挂起子集”的可行组合中，
  优先纳入尽可能多的挂起调用，其次取输入下标元组字典序最小者。

失败诊断沿“输入顺序中已返回操作”的前缀逐段推进，找到最短的不可解释
前缀，并通过逐操作松弛其记录返回约束给出阻塞返回的责任分析。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional, Sequence

from .interpreter import SerialInterpreter
from .model import History, Op, happens_before_pairs, json_equal


# ---------------------------------------------------------------------------
# 核心搜索
# ---------------------------------------------------------------------------

def find_witness(
    ops: Sequence[Op],
    initial: Sequence[int],
    unconstrained_ids: Optional[set[str]] = None,
) -> Optional[list[Op]]:
    """在给定操作集合上寻找一条规范化可重演次序。

    成功返回按串行次序排列的 :class:`Op` 列表（字典序最小见证）；
    不存在返回 ``None``。``unconstrained_ids`` 中的操作仍参与执行，
    但不比对其记录返回（诊断松弛用）。
    """
    ops = list(ops)
    n = len(ops)
    if n == 0:
        return []

    unconstrained_ids = unconstrained_ids or set()
    edges = happens_before_pairs(ops)

    # pred[j]：必须排在位置 j 之前的位置集合
    pred: list[set[int]] = [set() for _ in range(n)]
    for i, j in edges:
        pred[j].add(i)

    interp = SerialInterpreter(initial)
    used = [False] * n
    order: list[Op] = []
    chosen_positions: list[int] = []

    def dfs() -> bool:
        if len(order) == n:
            return True
        placed = {p for p, flag in enumerate(used) if flag}
        # 候选按位置升序 => 首个成功叶子即字典序最小规范化次序
        for i in range(n):
            if used[i]:
                continue
            if not pred[i].issubset(placed):
                continue
            op = ops[i]
            saved_state = interp.snapshot()
            canonical = interp.execute(op)

            if (
                op.has_return
                and op.id not in unconstrained_ids
                and not json_equal(canonical, op.recorded_return)
            ):
                # 该返回在当前状态下无法成立：剪枝并回滚状态
                interp.restore(saved_state)
                continue

            used[i] = True
            order.append(op)
            chosen_positions.append(i)

            if dfs():
                return True

            chosen_positions.pop()
            order.pop()
            used[i] = False
            interp.restore(saved_state)
        return False

    if dfs():
        return order
    return None


# ---------------------------------------------------------------------------
# 诊断结构
# ---------------------------------------------------------------------------

@dataclass
class PrefixCheck:
    rank: int                       # 已返回操作前缀长度（输入顺序）
    ids: list[str]
    explainable: bool
    witness_ids: Optional[list[str]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "prefix_length": self.rank,
            "operation_ids": self.ids,
            "explainable": self.explainable,
            "normalized_witness": self.witness_ids,
        }


@dataclass
class BlockingReturn:
    id: str
    kind: str
    slot: int
    recorded_return: Any
    call_at: str
    reply_at: Optional[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "slot": self.slot,
            "recorded_return": self.recorded_return,
            "call_at": self.call_at,
            "reply_at": self.reply_at,
        }


@dataclass
class Diagnosis:
    earliest_prefix: list[str]                 # 最短不可解释已返回前缀的 id
    prefix_length: int
    trigger: BlockingReturn                    # 使前缀首次不可解释的新返回
    blocking_returns: list[BlockingReturn]     # 松弛后可恢复可行性的关键返回
    prefix_checks: list[PrefixCheck] = field(default_factory=list)
    explanation: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "earliest_unexplainable_prefix": self.earliest_prefix,
            "prefix_length": self.prefix_length,
            "blocking_return": self.trigger.to_dict(),
            "essential_return_constraints": [b.to_dict() for b in self.blocking_returns],
            "prefix_checks": [c.to_dict() for c in self.prefix_checks],
            "explanation": self.explanation,
        }


def _blocking_of(op: Op) -> BlockingReturn:
    return BlockingReturn(
        id=op.id, kind=op.kind, slot=op.slot,
        recorded_return=op.recorded_return,
        call_at=str(op.call), reply_at=str(op.reply) if op.reply else None,
    )


def diagnose(history: History) -> Diagnosis:
    """求最短不可解释的已返回操作前缀并定位阻塞返回。"""
    returned = history.returned_ops  # 输入数组顺序
    checks: list[PrefixCheck] = []

    fail_index: Optional[int] = None  # 在 returned 列表中的下标（含）
    for k in range(1, len(returned) + 1):
        prefix = returned[:k]
        witness = find_witness(prefix, history.initial)
        checks.append(PrefixCheck(
            rank=k,
            ids=[op.id for op in prefix],
            explainable=witness is not None,
            witness_ids=[op.id for op in witness] if witness else None,
        ))
        if witness is None:
            fail_index = k - 1
            break

    if fail_index is None:
        # 全部可解释（不应在 not_linearizable 路径上调用）
        raise RuntimeError("diagnose() 被调用时历史实际上是可线性化的")

    prefix = returned[: fail_index + 1]
    trigger_op = prefix[-1]

    # 松弛分析：逐个放弃某条记录返回的匹配（操作本身仍执行），
    # 若前缀随之可解释，则该返回约束是不可解释性的必要环节。
    essential: list[BlockingReturn] = []
    for op in prefix:
        if find_witness(prefix, history.initial, unconstrained_ids={op.id}) is not None:
            essential.append(_blocking_of(op))

    initial_text = f"[{history.initial[0]}, {history.initial[1]}]"
    prefix_ids = ", ".join(op.id for op in prefix)
    essential_text = "、".join(
        f"{b.id}({b.kind} slot{b.slot} 记录返回 {b.recorded_return!r})"
        for b in essential
    ) or "（无法通过松弛单条返回恢复）"

    explanation = (
        f"初始槽状态 {initial_text} 下，按输入顺序取已返回操作前缀 "
        f"[{prefix_ids}]（共 {len(prefix)} 项）时，不存在同时满足实时先后约束"
        f"与全部记录返回的串行次序；第 {len(prefix)} 项 {trigger_op.id} 的返回 "
        f"{trigger_op.recorded_return!r} 使该前缀首次不可解释。"
        f"逐约束松弛分析表明关键阻塞返回为：{essential_text}。"
    )

    return Diagnosis(
        earliest_prefix=[op.id for op in prefix],
        prefix_length=len(prefix),
        trigger=_blocking_of(trigger_op),
        blocking_returns=essential,
        prefix_checks=checks,
        explanation=explanation,
    )


# ---------------------------------------------------------------------------
# 顶层裁决
# ---------------------------------------------------------------------------

@dataclass
class Adjudication:
    history: History
    status: str                        # "linearizable" | "not_linearizable"
    pending_policy: str
    witness_ids: list[str] = field(default_factory=list)
    witness_ops: list[Op] = field(default_factory=list, repr=False)
    included_pending: list[str] = field(default_factory=list)
    excluded_pending: list[str] = field(default_factory=list)
    diagnosis: Optional[Diagnosis] = None

    def to_dict(self) -> dict[str, Any]:
        if self.status == "linearizable":
            return {
                "verdict": "linearizable",
                "name": self.history.name,
                "pending_policy": self.pending_policy,
                "initial": list(self.history.initial),
                "normalized_order": self.witness_ids,
                "included_pending": self.included_pending,
                "excluded_pending": self.excluded_pending,
                "witness_replay": [
                    {
                        "id": op.id, "kind": op.kind, "slot": op.slot,
                        "note": "见验证报告",
                    }
                    for op in self.witness_ops
                ],
            }
        return {
            "verdict": "not_linearizable",
            "name": self.history.name,
            "pending_policy": self.pending_policy,
            "initial": list(self.history.initial),
            "diagnosis": self.diagnosis.to_dict() if self.diagnosis else None,
        }


def adjudicate(history: History, pending_policy: Optional[str] = None) -> Adjudication:
    """对历史作出线性化裁决。

    * ``exclude``（默认）：只裁决全部已返回操作，挂起调用不纳入；
    * ``select``：枚举“全部已返回操作 + 任意挂起子集”，允许择一纳入
      未返回调用以求得见证；规范化偏好优先纳入更多挂起调用。

    返回语义说明：挂起调用没有记录返回，但若被纳入见证，它仍会按规范
    语义执行并产生状态变更——因此一个“已返回操作单独看不可解释”的历史
    （例如某个 READ 的值来自一次尚未返回的 SET/CAS），在显式 select
    模式下可以通过择一纳入挂起调用而得到见证。exclude 模式则严格只
    裁决已返回操作。失败诊断始终只针对“已返回操作前缀”，与挂起策略无关。
    """
    policy = (pending_policy or history.pending_policy or "exclude").strip().lower()
    if policy in ("off", "none", "default"):
        policy = "exclude"
    elif policy in ("on", "auto", "include"):
        policy = "select"
    elif policy not in ("exclude", "select"):
        raise ValueError(f"未知 pending_policy: {pending_policy!r}")

    returned = history.returned_ops
    pending = history.pending_ops
    all_pending_ids = [op.id for op in pending]

    if policy == "exclude":
        base_witness = find_witness(returned, history.initial)
        if base_witness is None:
            return Adjudication(
                history=history, status="not_linearizable", pending_policy=policy,
                excluded_pending=all_pending_ids,
                diagnosis=diagnose(history),
            )
        return Adjudication(
            history=history, status="linearizable", pending_policy=policy,
            witness_ids=[op.id for op in base_witness],
            witness_ops=base_witness,
            excluded_pending=all_pending_ids,
        )

    # select 模式：枚举“全部已返回 + 任意挂起子集”的所有可行组合。
    # 规范化偏好：优先纳入尽可能多的挂起调用（最强地对账整段记录），
    # 其次取见证的全局输入下标元组字典序最小者。
    best_key: Optional[tuple[Any, ...]] = None
    best_witness: Optional[list[Op]] = None
    best_included: list[Op] = []

    for mask in range(1 << len(pending)):
        included = [pending[i] for i in range(len(pending)) if (mask >> i) & 1]
        candidate_ops = sorted(returned + included, key=lambda op: op.idx)
        witness = find_witness(candidate_ops, history.initial)
        if witness is None:
            continue
        key = (-len(included), tuple(op.idx for op in witness))
        if best_key is None or key < best_key:
            best_key = key
            best_witness = witness
            best_included = included

    if best_witness is not None:
        included_ids = {op.id for op in best_included}
        return Adjudication(
            history=history, status="linearizable", pending_policy=policy,
            witness_ids=[op.id for op in best_witness],
            witness_ops=best_witness,
            included_pending=[op.id for op in best_included],
            excluded_pending=[op.id for op in pending if op.id not in included_ids],
        )

    # 任何挂起子集都无法挽救：给出已返回前缀的最早不可解释诊断。
    return Adjudication(
        history=history, status="not_linearizable", pending_policy=policy,
        excluded_pending=all_pending_ids,
        diagnosis=diagnose(history),
    )
