"""安全状态服务历史的线性化对账（两个整数槽：SET / READ / CAS）。

模块组成：

* :mod:`registrar.model`       —— 历史格式、解析与实时先后约束；
* :mod:`registrar.interpreter` —— 独立的规范串行解释器与见证验证器；
* :mod:`registrar.solver`      —— 线性化裁决、规范化见证搜索与前缀诊断；
* :mod:`registrar.cli`         —— 命令行入口。
"""

__version__ = "1.0.0"
