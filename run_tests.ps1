# 运行线性化对账项目的全部测试（Windows PowerShell）
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
python -B tests/test_registrar.py
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host ""
Write-Host "== 示例裁决：案例 A（倒换重叠 READ） ==" -ForegroundColor Cyan
python -B solve.py adjudicate histories/case_a_overlapping_reads_reverse.json
Write-Host ""
Write-Host "== 示例裁决：案例 C（片段局部可行、合并不可能） ==" -ForegroundColor Cyan
python -B solve.py adjudicate histories/case_c_conflict.json
