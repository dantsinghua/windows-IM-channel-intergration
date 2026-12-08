# 采集运行包 2.2.22 冻结验收输入

`runtime-2.2.22-acceptance.zip` 收录 2026-11-19 独立验收留存于 `qtrade-recovery2-20261119/shared` 的 19 份合成测试与夹具。归档中的原路径和字节按 `test_spec_runtime_wheel_20261102.py` 既有 `TEST_HASHES` 逐份验证。归档 SHA-256 为 `7e2a85279242d6ea6a80cf563abc618c714354ed6afb1616c933ba8cb3d8f2ba`。

验收单独核对本仓 wheel 的 SHA-256、成员、`RECORD`、版本和 18 份源码摘要，再从实际 wheel 执行冻结的 131 个行为用例及独立路径探针。所有输入来自本仓固定制品和合成验收材料。

2.2.32 的验收材料和来源见 [2.2.32 冻结验收输入](runtime-2.2.32-acceptance.md)。
