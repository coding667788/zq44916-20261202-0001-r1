# 安全状态服务历史的线性化对账

本地策略登记器维护 **两个整数槽（slot 0 / slot 1，初值可声明，默认 `[0, 0]`）**，
支持三种规范操作：

| 操作 | 语义 | 规范返回 |
| --- | --- | --- |
| `SET(slot, v)` | 把槽写为 `v` | `"ok"`（应答） |
| `READ(slot)` | 返回该槽此刻的值 | 整数 |
| `CAS(slot, expect, new)` | 当前值等于 `expect` 时原子写入 `new`，否则状态不变 | `true` / `false` |

本项目对一份客户端操作历史做**线性化裁决**：判断它能否被某个串行次序解释；
若能，输出一条**规范化（确定性、字典序最小）的可重演顺序**，并由**单独的
串行解释器**复验；若不能，输出**最早无法解释的已返回操作前缀**以及
**阻塞它的返回值**（附逐前缀检查与返回约束松弛分析）。

历史规模上限：**8 项操作、2 个槽**（枚举法完全可行且可审计）。

## 目录结构

```
solve.py                     # 根启动脚本：python solve.py <子命令> ...
src/registrar/
  model.py                   # 历史 JSON 格式、解析校验、(tick,seq) 刻度、HB 约束
  interpreter.py             # 独立串行解释器 + 见证验证器（裁决后复验用）
  solver.py                  # 裁决器：规范化见证搜索、前缀诊断、挂起子集搜索
  cli.py                     # 命令行（adjudicate / verify，人类可读 + --json）
histories/                   # 规定案例与演示夹具（JSON）
  case_a_overlapping_reads_reverse.json      # 案例 A：必须倒换的重叠 READ
  case_b_failed_cas_order.json               # 案例 B：失败 CAS 限制顺序
  case_c_fragment_a.json                    # 案例 C 片段 A（局部可行）
  case_c_fragment_b.json                    # 案例 C 片段 B（局部可行）
  case_c_conflict.json                      # 案例 C 合并历史（不可解释）
  case_d_pending_select.json                # 挂起调用 exclude/select 演示
  case_e_same_tick_seq.json                 # 同刻度 seq 定先后
  demo_two_slots_mixed.json                 # 双槽混合演示
tests/test_registrar.py      # 23 个 unittest 用例（含题目要求的三类案例）
run_tests.ps1                # Windows 一键跑测试
```

只依赖 Python 3.10+ 标准库（开发环境为 Python 3.12）。

## 历史输入格式

```json
{
  "name": "my-history",
  "initial": [0, 0],
  "pending_policy": "exclude",
  "operations": [
    {
      "id": "R1",
      "kind": "READ",
      "slot": 0,
      "call_at":  {"tick": 1, "seq": 1},
      "reply_at": {"tick": 6, "seq": 1},
      "result": 1
    },
    {
      "id": "W1",
      "kind": "SET",
      "slot": 0,
      "value": 1,
      "call_at":  [2, 1],
      "reply_at": {"tick": 5, "seq": 1},
      "result": "ok"
    },
    {
      "id": "C1",
      "kind": "CAS",
      "slot": 0,
      "expect": 0,
      "value": 7,
      "call_at": {"tick": 3, "seq": 1},
      "reply_at": {"tick": 6, "seq": 2},
      "result": false
    },
    {
      "id": "P1",
      "kind": "CAS",
      "slot": 1,
      "expect": 0,
      "value": 5,
      "call_at": {"tick": 7, "seq": 1}
    }
  ]
}
```

约定：

- 事件全序键为 `(tick, seq)` 字典序：**同一 tick 的事件按输入规定的 `seq`
  先后排序**；所有事件的 `(tick, seq)` 必须唯一，已返回操作要求
  `reply_at > call_at`。刻度也接受裸整数（视为 `seq=0`）或 `[tick, seq]`。
- `kind` 接受 `SET/READ/CAS`（及 `op/type` 字段、大小写不敏感、
  `WRITE/GET/COMPARE_AND_SWAP` 别名）；`slot` 接受 `0/1` 或 `"s0"/"slot0"`。
- `result` 是**记录的返回值**：READ 为整数、CAS 为布尔（严格区分
  `true` 与 `1`）、SET 可省略（规范应答 `"ok"`）。
- **没有 `reply_at`（也没有返回刻度）的操作即未返回的挂起调用**：
  它没有记录返回值；是否纳入裁决由挂起策略决定。
- 根级 `pending_policy`：`"exclude"`（默认，挂起调用不纳入）或
  `"select"`（显式允许择一纳入挂起调用）。命令行 `--pending` 可覆盖。

### 实时先后约束（happens-before）

若操作 A 的**返回事件严格早于**操作 B 的**调用事件**，即
`reply(A) < call(B)`（按 `(tick, seq)` 比较），则任何合法串行次序中
**A 必须排在 B 之前**。这正是题目“一次调用在另一次返回之后才发生，
后者必须排在前面”的形式化。重叠区间（含同刻度但 seq 不构成
`reply < call`）的操作之间没有 HB 边，其先后只能由返回值约束决定。

## 裁决算法

操作数 ≤ 8，采用可审计的穷举式搜索：

1. 解析并校验历史，构造 HB 前驱集合。
2. **规范化见证搜索**（`solver.find_witness`）：按操作在输入数组中的
   下标升序做 DFS，只展开“HB 前驱均已就位”的位置；每放置一个操作就
   用串行解释器执行并立即比对其记录返回（不匹配即剪枝并回滚状态）。
   候选按下标升序尝试，所以**第一个完整可行次序就是所有可行次序中
   输入下标元组字典序最小的规范化顺序**，结果确定、可复现。
3. 裁决成功后，CLI/测试调用**独立的 `interpreter.verify_witness`**：
   重新检查 id 覆盖、HB 方向，并从初值全新重演整条次序、逐条比对返回。
4. 裁决失败时做**前缀诊断**：沿输入数组顺序取“已返回操作”序列
   `R₁…Rₘ`，对前缀 `R₁…Rₖ` 逐个搜索，找到最短的不可解释前缀 `P*`
   （其前一个前缀必可解释）。`P*` 的最后一个操作即使前缀首次失败的
   触发操作，其记录返回就是报告的**阻塞返回值**；随后对 `P*` 做
   **返回约束松弛分析**（逐个忽略某条返回比对、操作仍执行），
   凡松弛后恢复可行性的返回约束列为 `essential_return_constraints`。
5. 挂起模式 `select`：枚举“全部已返回操作 + 任意挂起子集”，
   在所有可行组合中优先选择**纳入挂起项最多**者，再取下标元组
   字典序最小的见证；被排除的挂起 id 会显式列出。注意挂起调用的
   写入可以解释已返回 READ 的值（见案例 D），这正是需要显式模式的原因。

> 前缀主轴定义为**输入记录顺序中的已返回操作前缀**（输入的先后序号
> 是题目指定的权威次序）；每个前缀的可解释性与见证都会在输出的
> `prefix_checks` 中完整列出，便于核对“最早”。

## 输出契约

### 成功（退出码 0）

人类可读输出给出编号的规范化顺序、每步操作与记录/规范返回、
独立解释器验证结论与最终槽状态。`--json` 输出：

```json
{
  "adjudication": {
    "verdict": "linearizable",
    "name": "case-a-...",
    "pending_policy": "exclude",
    "normalized_order": ["R2", "W1", "R1"],
    "included_pending": [],
    "excluded_pending": []
  },
  "independent_verification": { "ok": true, "...": "..." }
}
```

### 失败（退出码 2；输入错误/验证异常为 1）

```json
{
  "adjudication": {
    "verdict": "not_linearizable",
    "diagnosis": {
      "earliest_unexplainable_prefix": ["WA", "RB", "WB", "RA"],
      "prefix_length": 4,
      "blocking_return": { "id": "RA", "kind": "READ", "slot": 0,
                          "recorded_return": 0, "...": "..." },
      "essential_return_constraints": [ { "id": "RA", "recorded_return": 0 } ],
      "prefix_checks": [ {"prefix_length": 1, "explainable": true,
                          "normalized_witness": ["WA"]}, "..."],
      "explanation": "..."
    }
  }
}
```

`verify` 子命令可对任意候选次序单独做独立复验：

```bash
python solve.py verify histories/case_a_overlapping_reads_reverse.json --order R2,W1,R1 --json
```

## 题目要求的三个测试案例

### 案例 A —— 必须倒换的重叠 READ（`case_a_*`）

```
t1 call R1(READ s0)
t2 call W1(SET s0 = 1)
t3 call R2(READ s0)
t4 reply R2 -> 0        # R2 读到写前值
t5 reply W1 -> ok
t6 reply R1 -> 1        # R1 读到写后值
```

三个操作区间两两重叠，没有 HB 边；按调用直觉的 `[R1, W1, R2]`
会让 R1 读到 0、R2 读到 1，全部对不上。唯一（且规范化）见证：

```
[R2(READ→0), W1(SET=1), R1(READ→1)]   # 两个重叠 READ 相对调用顺序倒换
```

测试 `test_overlapping_reads_must_reverse` 还用独立暴力枚举确认
6 个排列中仅此一条见证。

### 案例 B —— 失败 CAS 限制顺序（`case_b_*`）

```
R  READ s0 -> 0   (call t1, reply t2)   # R 返回早于 C/W 调用 => HB: R ≺ C, R ≺ W
C  CAS s0 expect=0 new=7 -> false      (call t3, reply t6)
W  SET s0 = 7 -> ok                    (call t4, reply t5，与 C 重叠)
```

`[R, C, W]` 满足 HB，但 C 执行时当前值仍是 0，CAS 会**成功**
（规范返回 `true`），与记录的 `false` 冲突。失败 CAS 强制
`W ≺ C`，规范化见证为 `[R, W, C]`：W 先把槽写成 7，C 比较 0
失败。测试 `test_failed_cas_constrains_order` 断言错误次序被
独立解释器拒绝且 C 的规范/记录返回分别为 `true/false`。

### 案例 C —— 并行小片段局部可行、合在一起不可解释（`case_c_*`）

片段 A（`case_c_fragment_a.json`，内部两操作重叠、无 HB）：

```
WA: SET s0 = 1 ; RB: READ s0 -> 0
```

单独裁决见证 `[RB, WA]`：READ 可线性化在自己配对的 SET 之前，
读到初值 0。

片段 B（`case_c_fragment_b.json`，同理）：

```
WB: SET s0 = 2 ; RA: READ s0 -> 0
```

单独裁决见证 `[RA, WB]`。

合并历史（`case_c_conflict.json`）的事件时序为
`WA call, RB call, WA reply, RB reply,  WB call, RA call, WB reply, RA reply`：
两段各自内部重叠，但**片段 A 的全部返回早于片段 B 的全部调用**，
HB 强制 `{WA, RB} ≺ {WB, RA}`。于是 `WA`（写 1）被强制排在
`RA`（记录返回 0）之前——RA 执行时槽值必为 1 或 2，绝不可能是 0。
全集无任何串行次序可解释；最短失败前缀即全集，阻塞返回为
`RA` 的 `0`，松弛分析中只有 RA 的返回约束是关键。测试
`test_parallel_fragments_local_ok_joint_conflict` 同时校验两个
片段可行、合并不可解释、诊断字段、逐前缀结论，并用独立暴力枚举
确认合并历史的可行排列集合为空。

### 附加案例

- `case_d_pending_select.json`：已返回的 `R0→0`、`R1→5` 之间，
  唯一能写出 5 的 `P1`（CAS）尚未返回。默认 `exclude` 裁决失败
  （前缀 `[R0,R1]`，阻塞 `R1=5`）；`--pending select` 纳入 P1
  后得到见证 `[R0, P1, R1]`，解释器给出 P1 规范返回 `true`。
- `case_e_same_tick_seq.json` + 测试中的 seq 对调变体：验证
  同 tick 时 `seq` 决定 HB 方向，且对调 seq 后验证结论翻转。
- `demo_two_slots_mixed.json`：双槽 SET/READ/成功与失败 CAS 链，
  规范化次序即输入链，最终状态 `[20, 5]`。

## 运行

```powershell
# 全部测试（23 个用例）
python -B tests/test_registrar.py
# 或
python -B -m unittest discover -s tests -v
# Windows 一键脚本
./run_tests.ps1

# 裁决一个历史（人类可读）
python solve.py adjudicate histories/case_c_conflict.json
# 机器可读 JSON；挂起模式
python solve.py adjudicate histories/case_d_pending_select.json --pending select --json
# 单独验证一条次序
python solve.py verify histories/case_a_overlapping_reads_reverse.json --order R2,W1,R1
```

作为库使用：

```python
import sys; sys.path.insert(0, "src")
from registrar.model import History
from registrar.solver import adjudicate
from registrar.interpreter import verify_witness

h = History.from_json_file("histories/case_a_overlapping_reads_reverse.json")
r = adjudicate(h)                      # r.status / r.witness_ids / r.diagnosis
if r.status == "linearizable":
    v = verify_witness(h, r.witness_ids)   # 独立串行解释器复验
    assert v.ok
```

## 正确性保障

- 裁决搜索与见证验证共用同一份三操作规范语义，但验证是裁决后的
  独立步骤（`interpreter.verify_witness` 全新实例重演 + HB 复检），
  测试中另有基于 `itertools` + `replay_order` 的暴力预言机交叉核对。
- `tests/test_registrar.py` 共 23 个用例全部通过；
  `.runtime-tmp/fuzz_diff.py` 的 3000 组随机历史差分对拍中，
  DFS 规范化结果与暴力枚举的字典序最小见证**零不一致**，
  691 个可行见证全部通过独立验证。
