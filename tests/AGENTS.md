# AGENTS.md —— `tests/` 测试架构与运行规范

## 1. 目录分层
- **`tests/acceptance/`（独立验收质量门，1,920+ 项）**：按 `docs/00~07` 规格编写的黑盒契约与安全边界验收套件（含 `relay_private/` 企点私聊指令与过期回执、账号独占租约释放、宿主媒体代次与保留期、微信群采公平性等）。**严禁为了绕过代码缺陷而篡改或放宽独立验收断言。**
- **`tests/test_*.py`（核心单测与端到端集成套件，3,080+ 项）**：覆盖 API、存储、总线、企点/QQ/微信适配器、微信高清原图采集与双通道投递（`test_wechat_original_image_e2e_20261208.py`）、媒体退避调度、邮件摆渡及机构采集双端模拟。
- **`tests/backlog_recovery/` 与 `tests/recovery2/`**：各自拥有独立的同目录 `conftest.py` 的传输积压与故障恢复专项矩阵（**运行时须各自作为独立 pytest 进程启动，不可与顶层 `tests/test_*.py` 混在同一命令行收集以免同名 `conftest` 冲突**）。
- **`tests/e2e/`**：控制台与假/真后端联调辅助套件。
- **`tests/fixtures/`**：冻结的共享协议轮包验收输入与静态测试夹具。

## 2. 标准运行命令（WSL 环境）
`tests/conftest.py` 会自动将 `vendor/xunjia_collector_runtime-2.2.32-py3-none-any.whl` 注入 `sys.path`；在 `/mnt/c` 下执行时请显式指定 `-o cache_dir=/tmp/...` 避免在 Windows 挂载盘生成 `.pytest_cache`：

```bash
cd /mnt/c/Users/anlin/Desktop/work

# 1. 独立验收全套
env -u PYTHONPATH PYTHONPATH=src /home/anlin/.venvs/qtrade/bin/python -m pytest -o cache_dir=/tmp/qt_acc -q tests/acceptance

# 2. 顶层核心单测全套（可按 test_[a-m]*.py / test_[n-z]*.py 分片并行）
env -u PYTHONPATH PYTHONPATH=src /home/anlin/.venvs/qtrade/bin/python -m pytest -o cache_dir=/tmp/qt_top -q tests/test_*.py tests/e2e/test_admin_line.py

# 3. 微信高清原图专项回归
env -u PYTHONPATH PYTHONPATH=src /home/anlin/.venvs/qtrade/bin/python -m pytest -o cache_dir=/tmp/qt_wx -v tests/test_wechat_original_image_e2e_20261208.py
```
测试运行前后均须确保 `/mnt/c/ProgramData/QTrade` 不存在。
