# 安琳：采集恢复独立回归

本目录只测试行为，不启动真实 Agent/WinAgent、网关或原生账号。使用临时数据库、假网关和 socket 禁用 fixture；不修改已有生产状态。

## 仓库内运行

从仓库根运行，使用已装项目测试依赖的 Python：

```sh
timeout 180s env PYTHONDONTWRITEBYTECODE=1 python -m pytest -q -p no:cacheprovider --confcutdir=tests/recovery2 tests/recovery2
```

默认实际导入 `src/`、`winagent/src/`，共享 runtime 从 `pyproject.toml` 的精确版本读取对应 `vendor/` wheel。若仓库尚未集成本轮 SDK，该模式出现 UNKNOWN 恢复 RED 是有效缺口，不能跳过或改门。

共享源码候选用 `RECOVERY_RUNTIME_SOURCE`，新 wheel 候选用 `RECOVERY_RUNTIME_WHEEL` 显式选择；导入必须来自选定源。两者只能选一，不能把源码绿等同 wheel 绿。

完整双源候选冻结根通过 `RECOVERY_FIX_ROOT` 指定，结构为 qtrade/src、qtrade/winagent/src、shared 和 live-source、live-winagent/src、live-peer；`RECOVERY_VARIANT=current` 或 `live`。只读 live-before 加 `RECOVERY_BASELINE=1`。没有显式冻结根不执行 live 门。`RECOVERY_IMPORT_REPORT` 可指定输出 JSON，记录真实导入路径和 SHA256，并检查执行期间漂移。

## 合同与边界

- 现场确认的合法读取是页内严格升序、跨页唯一边界重复且完整 row 相同。乱序、回退、篡改和不前进必须拒绝，不能提前返回高 seq 前缀；相同 seq 跨会话不截断。
- 覆盖扫描行数/字节/时间预算、附加一致性复读的预算/续读/停止，以及观察到漂移后拒绝。复读不是原子数据库快照，长跑业务恢复仍须独立验收。
- 首个不可变 event 上传 UNKNOWN 后，匹配 ACK 或有界同 blob 重试可恢复；出站 FIFO 非空不重放，保留原 UNKNOWN 和原 command 身份。
- 本地 intake/identity/replay/legacy/native_fact 未 ready 时零 native、reset、receipt、业务 ACK。允许已冻结 canonical_out event，不把媒体补采失败变为删除原生事实。
- 测试 `native_fact` 的媒体提供边界使用假外部依赖，其余 host/bridge/ledger/transport 为真实类。

31 个 Python 行为用例与 `console/tests/unit/recovery2-progress-20261119.spec.ts` 的 5 个 UI 用例分别计数。UI 在 ext4 控制台运行：

```sh
timeout 180s npm test -- --maxWorkers=1 --minWorkers=1 tests/unit/recovery2-progress-20261119.spec.ts
```

历史首轮把任意乱序当作成功属于扩大范围，已按主控裁决改为拒绝；原 RED 和裁决保留在当轮证据目录，不打包进回归目录。
