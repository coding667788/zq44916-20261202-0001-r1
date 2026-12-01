#!/usr/bin/env python3
"""仓库根启动脚本：把 src/ 加入导入路径后运行 registrar.cli。

示例:
    python solve.py adjudicate histories/case_a_overlapping_reads_reverse.json
    python solve.py adjudicate histories/case_c_conflict.json --json
    python solve.py verify histories/case_a_overlapping_reads_reverse.json --order R2,W1,R1
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from registrar.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
