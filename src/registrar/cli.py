"""命令行入口：裁决历史，并用独立串行解释器验证见证。

用法::

    python solve.py adjudicate histories/case_a.json [--pending exclude|select] [--json]
    python solve.py verify      histories/case_a.json --order R2,W1,R1 [--json]

退出码：0 = 可线性化且见证验证通过；2 = 裁决为不可线性化；
1 = 输入/用法错误或见证验证失败。
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Optional

from .interpreter import verify_witness
from .model import History, HistoryError
from .solver import Adjudication, adjudicate


def _dump_json(obj: Any) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


def _format_return(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "<无记录>"
    return json.dumps(value, ensure_ascii=False)


def _print_human(history: History, result: Adjudication, verification: Optional[Any]) -> None:
    print("=" * 72)
    print(f"历史: {history.name}")
    if history.source:
        print(f"文件: {history.source}")
    print(f"初始槽状态: slot0={history.initial[0]}, slot1={history.initial[1]}")
    print(
        f"操作 {len(history.ops)} 项"
        f"（已返回 {len(history.returned_ops)}，挂起 {len(history.pending_ops)}）"
        f"；挂起策略: {result.pending_policy}"
    )
    if result.excluded_pending and result.pending_policy == "exclude":
        print(f"挂起调用未纳入裁决: {', '.join(result.excluded_pending)}"
              f"（如需择一纳入请加 --pending select）")
    print("=" * 72)

    if result.status == "linearizable":
        print("裁决: 该历史可以被某个串行次序解释 ✅")
        print()
        print("规范化可重演顺序（输入下标字典序最小的可行见证）:")
        id_to_op = {op.id: op for op in history.ops}
        trace_by_id: dict[str, Any] = {}
        if verification is not None and verification.replay is not None:
            trace_by_id = {s.id: s for s in verification.replay.steps}
        for pos, oid in enumerate(result.witness_ids, start=1):
            op = id_to_op[oid]
            trace = trace_by_id.get(oid)
            if op.kind == "SET":
                ret_text = _format_return(op.recorded_return)
                detail = f"slot{op.slot} 写入 {op.value}（记录应答 {ret_text}）"
            elif op.kind == "READ":
                detail = f"slot{op.slot}（记录返回 {_format_return(op.recorded_return)}）"
            else:
                detail = (
                    f"slot{op.slot} 比较 expect={op.expect}，成功则写入 {op.value}"
                    f"（记录返回 {_format_return(op.recorded_return)}）"
                )
            if not op.has_return and trace is not None:
                detail += f"；挂起纳入，解释器规范返回 {_format_return(trace.canonical_return)}"
            pending_tag = "  [挂起纳入]" if oid in result.included_pending else ""
            print(f"  {pos}. {oid:<6} {op.kind:<4} {detail}{pending_tag}")
        if result.included_pending:
            print(f"  本次显式纳入的挂起调用: {', '.join(result.included_pending)}")
        if result.excluded_pending and result.pending_policy == "select":
            print(f"  未纳入的挂起调用: {', '.join(result.excluded_pending)}")

        print()
        if verification is not None:
            if verification.ok:
                final = verification.replay.final_state
                print(f"独立串行解释器验证: 通过 ✅"
                      f"（{len(verification.order_ids)} 步全部匹配，"
                      f"最终状态 slot0={final[0]}, slot1={final[1]}）")
            else:
                print("独立串行解释器验证: 失败 ❌")
                for p in verification.problems:
                    print(f"  - {p}")
        print("=" * 72)
        return

    diag = result.diagnosis
    assert diag is not None
    print("裁决: 该历史无法按任何串行次序解释 ❌")
    print()
    print(f"最早无法解释的已返回操作前缀（按输入顺序，长度 {diag.prefix_length}）:")
    print("  " + " → ".join(diag.earliest_prefix))
    br = diag.trigger
    print()
    print("阻塞它的返回值:")
    print(
        f"  操作 {br.id}（{br.kind} slot{br.slot}，调用 {br.call_at}，"
        f"返回 {br.reply_at}）的记录返回 = {_format_return(br.recorded_return)}"
    )
    if diag.blocking_returns:
        print()
        print("松弛分析（放弃该返回比对后前缀即可解释的关键约束）:")
        for b in diag.blocking_returns:
            print(
                f"  - {b.id} {b.kind} slot{b.slot} "
                f"记录返回 {_format_return(b.recorded_return)}"
            )
    print()
    print("前缀逐步检查:")
    for c in diag.prefix_checks:
        if c.explainable:
            tail = f"  见证: {' → '.join(c.witness_ids or [])}"
            print(f"  k={c.rank} [{', '.join(c.ids)}] -> 可解释 ✅{tail}")
        else:
            print(f"  k={c.rank} [{', '.join(c.ids)}] -> 不可解释 ❌")
    print()
    print("原因:")
    print(f"  {diag.explanation}")
    if history.pending_ops and result.pending_policy == "exclude":
        pend = ", ".join(f"{op.id}({op.kind} slot{op.slot})" for op in history.pending_ops)
        print()
        print(f"挂起提示: 存在未返回调用 {pend}；默认策略不纳入裁决。")
        print("  如需在显式挂起模式下择一纳入（其写入可能解释当前阻塞返回），")
        print("  请加 --pending select，或在历史 JSON 中设置 \"pending_policy\": \"select\"。")
    print("=" * 72)


def _cmd_adjudicate(args: argparse.Namespace) -> int:
    try:
        history = History.from_json_file(args.history)
    except HistoryError as exc:
        print(f"输入错误: {exc}", file=sys.stderr)
        return 1

    result = adjudicate(history, pending_policy=args.pending)

    # 裁决之后，用单独的串行解释器复验见证（失败路径无见证）。
    verification = None
    if result.status == "linearizable":
        expect_ids = [op.id for op in history.returned_ops]
        if result.pending_policy == "select":
            expect_ids = expect_ids + list(result.included_pending)
        verification = verify_witness(history, result.witness_ids, expect_ids=expect_ids)

    if args.json:
        payload: dict[str, Any] = {"adjudication": result.to_dict()}
        if verification is not None:
            payload["independent_verification"] = verification.to_dict()
        _dump_json(payload)
    else:
        _print_human(history, result, verification)

    if result.status == "not_linearizable":
        return 2
    if verification is not None and not verification.ok:
        return 1
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    try:
        history = History.from_json_file(args.history)
    except HistoryError as exc:
        print(f"输入错误: {exc}", file=sys.stderr)
        return 1

    order_ids = [part.strip() for part in args.order.split(",") if part.strip()]
    if args.order_json:
        try:
            parsed = json.loads(args.order_json)
        except json.JSONDecodeError as exc:
            print(f"--order-json 不是合法 JSON: {exc}", file=sys.stderr)
            return 1
        if not isinstance(parsed, list) or not all(isinstance(x, str) for x in parsed):
            print("--order-json 必须是字符串数组", file=sys.stderr)
            return 1
        order_ids = parsed

    verification = verify_witness(history, order_ids)
    if args.json:
        _dump_json(verification.to_dict())
    else:
        if verification.ok:
            print(f"验证通过 ✅ 次序 {' → '.join(order_ids)}")
            rep = verification.replay
            assert rep is not None
            for step in rep.steps:
                print(f"  {step.id:<6} {step.kind:<4} slot{step.slot} "
                      f"规范返回={_format_return(step.canonical_return)} "
                      f"记录={_format_return(step.recorded_return)} "
                      f"匹配={step.matched} 状态后={step.state_after}")
            print(f"最终状态: slot0={rep.final_state[0]}, slot1={rep.final_state[1]}")
        else:
            print("验证失败 ❌")
            for p in verification.problems:
                print(f"  - {p}")
    return 0 if verification.ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="registrar-linearization",
        description="安全状态服务（两个整数槽 SET/READ/CAS）历史的线性化对账",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_adj = sub.add_parser("adjudicate", help="裁决历史并输出规范化顺序或阻塞前缀")
    p_adj.add_argument("history", help="历史 JSON 文件路径")
    p_adj.add_argument(
        "--pending", choices=["exclude", "select"], default=None,
        help="挂起调用策略：exclude=不纳入(默认)；select=显式择一纳入",
    )
    p_adj.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    p_adj.set_defaults(func=_cmd_adjudicate)

    p_ver = sub.add_parser("verify", help="用独立串行解释器验证给定次序")
    p_ver.add_argument("history", help="历史 JSON 文件路径")
    p_ver.add_argument(
        "--order", help="逗号分隔的操作 id 次序，例如 R2,W1,R1"
    )
    p_ver.add_argument("--order-json", help="JSON 字符串数组形式的次序")
    p_ver.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    p_ver.set_defaults(func=_cmd_verify)
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "order", None) is None and getattr(args, "order_json", None) is None and args.command == "verify":
        parser.error("verify 需要 --order 或 --order-json")
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
