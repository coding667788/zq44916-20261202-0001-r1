"""安全状态服务历史的线性化对账 —— 数据模型与输入解析。

历史格式（JSON，版本 1）::

    {
      "name": "可选名称",
      "initial": [0, 0],                 // 两个整数槽的初值，默认 [0, 0]
      "pending_policy": "exclude",       // exclude(默认) | select
      "operations": [
        {
          "id": "R1",                    // 可选，缺省 op-<输入序号>
          "kind": "READ",                // SET | READ | CAS（也接受 op/type）
          "slot": 0,                     // 0 或 1（也接受 "s0"/"slot0"）
          "call_at":  {"tick": 1, "seq": 1},   // 调用刻度；也接受 [tick, seq] 或整数
          "reply_at": {"tick": 3, "seq": 2},   // 返回刻度；缺省表示未返回(挂起)调用
          "result": 0,                   // 记录的返回值：READ 为整数，CAS 为 true/false，
                                         // SET 可省略（规范应答 "ok"）
          "value": 10                    // SET 写入值 / CAS 成功时写入的新值
          "expect": 0                    // 仅 CAS：比较的当前值
        }
      ]
    }

事件的全序键为 ``(tick, seq)`` 字典序：同一 tick 的事件由输入规定的 ``seq``
先后区分。实时先后约束（happens-before）：若操作 A 的返回事件严格早于操作 B 的
调用事件（``reply(A) < call(B)``），则任何串行解释中 A 必须排在 B 之前。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

SLOT_COUNT = 2
MAX_OPERATIONS = 8
SET_ACK = "ok"

KINDS = ("SET", "READ", "CAS")


class HistoryError(ValueError):
    """历史输入不合法。"""


@dataclass(frozen=True, order=True)
class EventKey:
    """事件刻度键：先比 tick，同 tick 再比输入规定的 seq。"""

    tick: int
    seq: int = 0

    @classmethod
    def parse(cls, value: Any, field_name: str) -> "EventKey":
        if isinstance(value, EventKey):
            return value
        if isinstance(value, bool):
            raise HistoryError(f"{field_name} 刻度不能是布尔值: {value!r}")
        if isinstance(value, int):
            return cls(value, 0)
        if isinstance(value, (list, tuple)):
            if len(value) != 2:
                raise HistoryError(
                    f"{field_name} 数组形式必须是 [tick, seq]，收到 {value!r}"
                )
            tick, seq = value
            return cls(_nonneg_int(tick, f"{field_name}.tick"),
                       _nonneg_int(seq, f"{field_name}.seq"))
        if isinstance(value, dict):
            tick = value.get("tick", value.get("t", value.get("time")))
            seq = value.get("seq", value.get("n", value.get("order", 0)))
            if tick is None:
                raise HistoryError(f"{field_name} 缺少 tick: {value!r}")
            return cls(_nonneg_int(tick, f"{field_name}.tick"),
                       _nonneg_int(seq if seq is not None else 0, f"{field_name}.seq"))
        raise HistoryError(f"{field_name} 刻度格式无法识别: {value!r}")

    def __str__(self) -> str:
        return f"t{self.tick}#s{self.seq}"


def _nonneg_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise HistoryError(f"{name} 必须是整数，收到 {value!r}")
    if value < 0:
        raise HistoryError(f"{name} 不能为负，收到 {value}")
    return value


def _as_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise HistoryError(f"{name} 必须是整数，收到 {value!r}")
    return value


def _norm_slot(value: Any) -> int:
    if isinstance(value, bool):
        raise HistoryError(f"slot 必须是 0/1，收到 {value!r}")
    if isinstance(value, int):
        if value not in (0, 1):
            raise HistoryError(f"只有两个槽(0/1)，收到 slot={value}")
        return value
    if isinstance(value, str):
        s = value.strip().lower().replace("_", "")
        mapping = {
            "0": 0, "s0": 0, "slot0": 0, "slot": 0, "a": 0,
            "1": 1, "s1": 1, "slot1": 1, "b": 1,
        }
        if s in mapping:
            return mapping[s]
    raise HistoryError(f"slot 必须是 0 或 1，收到 {value!r}")


def _pick(d: dict, *keys: str) -> Any:
    for k in keys:
        if k in d and d[k] is not None:
            return d[k]
    return None


@dataclass
class Op:
    """一条客户端操作记录。

    ``idx`` 是它在输入 ``operations`` 数组中的下标，也是规范化顺序的 tie-break
    依据；``recorded_return`` 为客户端记录的返回值；``has_return=False`` 表示
    只有调用、没有返回的挂起调用。
    """

    idx: int
    id: str
    kind: str
    slot: int
    call: EventKey
    reply: Optional[EventKey]
    recorded_return: Any = None
    has_return: bool = True
    value: Optional[int] = None   # SET 写入值 / CAS 新值
    expect: Optional[int] = None  # CAS 期望值
    raw: dict = field(default_factory=dict, repr=False)

    def timing_text(self) -> str:
        if self.reply is None:
            return f"call {self.call} -> 未返回"
        return f"call {self.call} -> reply {self.reply}"


@dataclass
class History:
    name: str
    initial: tuple[int, int]
    ops: list[Op]
    pending_policy: str = "exclude"
    source: Optional[str] = None

    @property
    def returned_ops(self) -> list[Op]:
        """已返回操作，保持输入数组顺序（前缀诊断的主轴）。"""
        return [op for op in self.ops if op.has_return]

    @property
    def pending_ops(self) -> list[Op]:
        """未返回（挂起）调用，保持输入数组顺序。"""
        return [op for op in self.ops if not op.has_return]

    def op_by_id(self, op_id: str) -> Op:
        for op in self.ops:
            if op.id == op_id:
                return op
        raise HistoryError(f"历史中不存在操作 id: {op_id!r}")

    @classmethod
    def from_dict(cls, data: Any, source: Optional[str] = None) -> "History":
        if not isinstance(data, dict):
            raise HistoryError("历史根对象必须是 JSON 对象")
        name = str(data.get("name") or (Path(source).stem if source else "unnamed"))

        initial_raw = data.get("initial", [0, 0])
        if isinstance(initial_raw, dict):
            try:
                initial = (
                    _as_int(_pick(initial_raw, "0", "s0", "slot0", "a"), "initial.0"),
                    _as_int(_pick(initial_raw, "1", "s1", "slot1", "b"), "initial.1"),
                )
            except HistoryError as exc:
                raise HistoryError(f"initial 字典形式无法解析: {exc}") from exc
        elif isinstance(initial_raw, (list, tuple)):
            if len(initial_raw) != SLOT_COUNT:
                raise HistoryError(
                    f"initial 必须恰好包含 {SLOT_COUNT} 个槽初值，收到 {initial_raw!r}"
                )
            initial = (_as_int(initial_raw[0], "initial[0]"),
                       _as_int(initial_raw[1], "initial[1]"))
        else:
            raise HistoryError(f"initial 格式无法识别: {initial_raw!r}")

        policy = str(data.get("pending_policy", "exclude")).strip().lower()
        if policy in ("off", "none", "default", "exclude"):
            policy = "exclude"
        elif policy in ("on", "auto", "select", "include"):
            policy = "select"
        else:
            raise HistoryError(
                f"pending_policy 只能是 exclude 或 select，收到 {data.get('pending_policy')!r}"
            )

        raw_ops = data.get("operations")
        if not isinstance(raw_ops, list) or not raw_ops:
            raise HistoryError("operations 必须是非空数组（至多 8 项操作）")
        if len(raw_ops) > MAX_OPERATIONS:
            raise HistoryError(
                f"历史至多 {MAX_OPERATIONS} 项操作，收到 {len(raw_ops)} 项"
            )

        ops: list[Op] = []
        seen_ids: set[str] = set()
        seen_keys: set[tuple[int, int]] = set()

        for idx, d in enumerate(raw_ops):
            if not isinstance(d, dict):
                raise HistoryError(f"operations[{idx}] 必须是对象，收到 {d!r}")

            op_id = str(_pick(d, "id", "name") or f"op-{idx + 1}")
            if op_id in seen_ids:
                raise HistoryError(f"操作 id 重复: {op_id!r}")
            seen_ids.add(op_id)

            kind_raw = _pick(d, "kind", "op", "type", "operation")
            if kind_raw is None:
                raise HistoryError(f"operations[{idx}] ({op_id}) 缺少 kind/op/type")
            kind = str(kind_raw).strip().upper()
            kind = {"WRITE": "SET", "READ": "READ", "GET": "READ",
                    "CAS": "CAS", "COMPARE_AND_SWAP": "CAS",
                    "SET": "SET"}.get(kind)
            if kind not in KINDS:
                raise HistoryError(
                    f"operations[{idx}] ({op_id}) 未知操作类型 {kind_raw!r}，"
                    f"只支持 SET/READ/CAS"
                )

            slot = _norm_slot(_pick(d, "slot", "槽", "slot_id"))

            call_raw = _pick(d, "call_at", "call", "call_time", "invoke")
            if call_raw is None:
                # 扁平字段兜底
                if "call_tick" in d:
                    call_raw = {"tick": d["call_tick"],
                                "seq": d.get("call_seq", 0)}
                else:
                    raise HistoryError(f"operations[{idx}] ({op_id}) 缺少调用刻度 call_at")
            call = EventKey.parse(call_raw, f"operations[{idx}].call_at")

            reply_raw = _pick(d, "reply_at", "reply", "return_at", "ret_at",
                              "response_at")
            if reply_raw is None:
                ret_like = _pick(d, "return", "ret")
                if isinstance(ret_like, (dict, list, tuple)):
                    reply_raw = ret_like
                elif "ret_tick" in d:
                    reply_raw = {"tick": d["ret_tick"], "seq": d.get("ret_seq", 0)}
            reply: Optional[EventKey] = None
            has_return = True
            if reply_raw is not None:
                reply = EventKey.parse(reply_raw, f"operations[{idx}].reply_at")
                if reply <= call:
                    raise HistoryError(
                        f"操作 {op_id} 的返回刻度 {reply} 必须严格晚于调用刻度 {call}"
                    )
                for key in (call, reply):
                    if (key.tick, key.seq) in seen_keys:
                        raise HistoryError(
                            f"事件刻度键 (tick={key.tick}, seq={key.seq}) 重复；"
                            f"同刻度事件必须用不同 seq 规定先后"
                        )
                    seen_keys.add((key.tick, key.seq))
            else:
                has_return = False
                if "pending" in d and not bool(d["pending"]):
                    raise HistoryError(
                        f"操作 {op_id} 标记 pending=false 但缺少 reply_at"
                    )
                if (call.tick, call.seq) in seen_keys:
                    raise HistoryError(
                        f"调用刻度键 (tick={call.tick}, seq={call.seq}) 重复"
                    )
                seen_keys.add((call.tick, call.seq))

            result = _pick(d, "result", "ret_value", "return_value", "response")
            if result is None:
                ret_scalar = _pick(d, "ret", "return")
                if not isinstance(ret_scalar, (dict, list, tuple)):
                    result = ret_scalar
            if has_return and result is None:
                if kind == "SET":
                    result = SET_ACK
                else:
                    raise HistoryError(
                        f"已返回的 {kind} 操作 {op_id} 缺少记录返回值 result"
                    )

            value = _pick(d, "value", "write", "new_value", "new", "v")
            expect = _pick(d, "expect", "expected", "compare", "cmp")
            if kind == "SET":
                if value is None:
                    raise HistoryError(f"SET 操作 {op_id} 缺少写入值 value")
                value = _as_int(value, f"{op_id}.value")
            elif kind == "CAS":
                if expect is None or value is None:
                    raise HistoryError(
                        f"CAS 操作 {op_id} 需要 expect(比较值) 与 value(新值)"
                    )
                expect = _as_int(expect, f"{op_id}.expect")
                value = _as_int(value, f"{op_id}.value")
            else:  # READ
                pass

            # 仅对已返回操作校验记录返回值的类型；挂起调用没有返回记录。
            if has_return:
                if kind == "CAS" and not isinstance(result, bool):
                    raise HistoryError(
                        f"CAS 操作 {op_id} 的记录返回值必须是布尔 true/false，"
                        f"收到 {result!r}"
                    )
                if kind == "READ" and (
                    not isinstance(result, int) or isinstance(result, bool)
                ):
                    raise HistoryError(
                        f"READ 操作 {op_id} 的记录返回值必须是整数，收到 {result!r}"
                    )

            ops.append(Op(
                idx=idx, id=op_id, kind=kind, slot=slot, call=call, reply=reply,
                recorded_return=result, has_return=has_return,
                value=value, expect=expect, raw=d,
            ))

        return cls(name=name, initial=initial, ops=ops,
                   pending_policy=policy, source=source)

    @classmethod
    def from_json_file(cls, path: str | Path) -> "History":
        p = Path(path)
        try:
            text = p.read_text(encoding="utf-8")
        except OSError as exc:
            raise HistoryError(f"无法读取历史文件 {p}: {exc}") from exc
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise HistoryError(f"历史文件 {p} 不是合法 JSON: {exc}") from exc
        return cls.from_dict(data, source=str(p))

    def to_summary(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "source": self.source,
            "initial": list(self.initial),
            "pending_policy": self.pending_policy,
            "operation_count": len(self.ops),
            "returned_count": len(self.returned_ops),
            "pending_count": len(self.pending_ops),
        }


def happens_before_pairs(ops: list[Op]) -> set[tuple[int, int]]:
    """返回传入操作序列中满足 ``reply(a) < call(b)`` 的位置对 (i, j)。

    位置 i 的操作返回早于位置 j 的操作调用 ⇒ 串行次序中 i 必须在 j 前。
    未返回操作没有 reply，因此不可能作为 HB 源；它仍可以是 HB 目标。
    """
    edges: set[tuple[int, int]] = set()
    for i, a in enumerate(ops):
        if a.reply is None:
            continue
        for j, b in enumerate(ops):
            if i != j and a.reply < b.call:
                edges.add((i, j))
    return edges


def json_equal(a: Any, b: Any) -> bool:
    """JSON 语义相等：严格区分 bool 与 int（Python 中 True == 1 为真）。"""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    return a == b
