# AGENTS.md —— QTrade 多实例控制台与统一 IM 采集端（`work` 仓库总纲）

## 1. 头等语言与安全规范
- **全程中文**：所有思考、进度说明、回复、代码注释与提交信息一律使用**中文**，每次回复称呼「安琳」。
- **生产与系统红线**：
  - 严禁未经明示许可执行 `wsl --shutdown`、重启 WSL、重启 Docker 容器或杀停现役采集服务。
  - 严禁在自动化测试中运行真实安装的 `QTrade-WinAgent-*.exe`、安装包 EXE、真实微信进程或未经授权的真机 ADB 发送动作。
  - 严禁在宿主机创建或写入 `C:\ProgramData\QTrade`（测试结束必须确认 `/mnt/c/ProgramData/QTrade` 不存在）。
  - 保留 Windows 原生模块的既有 `CRLF` 换行符（如 `winagent/src/qtrade_winagent/win/wechat.py`、`src/qtrade_agent/adapters/wechat/poll.py`），禁止提交密钥、`.pytest_cache`、`node_modules` 或 `.omc` 中间状态。

## 2. 仓库四大子系统与目录导航
| 目录 | 子系统定位 | 详细指南 |
|---|---|---|
| `src/qtrade_agent/` | **WSL Python 核心采集与控制后端**：企点旁路主库直读与受核 UI 发送、微信 `chatlog` 采集与高清原图分级重试、邮件摆渡、`ITS-Relay` 机构采集宿主（`2.2.32`）及 HTTP/WS API | `src/qtrade_agent/AGENTS.md` |
| `winagent/` | **Windows 原生双进程代理（`qtrade_winagent`）**：服务宿主与桌面会话代理、微信客户端自动化、活跃 `wxid_*` WAL 定位与 `.dat`/`_h.dat` 高清原图物理档位门禁、WSL 生命周期管理 | `winagent/AGENTS.md` |
| `console/` | **Vue 3 + TypeScript + Pinia + Electron 桌面控制台前端**：账号管理、画面流、消息中心、邮件摆渡、资源遥测与校准 | `console/AGENTS.md` |
| `installer/` | **Windows 离线一键安装包（PowerShell + C# SFX + WSL rootfs 归档）** | `installer/AGENTS.md` |
| `deploy/` | **远端 `vm-lan` 企点独立采集站（`vm-lan-collector`）与受控远程屏幕服务（`vm-lan-screen`）** | `deploy/AGENTS.md` |
| `docs/` | **唯一设计规格真值（`00`～`08` 分册）与 `check-truth-tables.py` 自动化校验门禁** | `docs/AGENTS.md` |
| `tests/` | **独立验收套件（`acceptance/`）、主功能单测与故障恢复测试（`backlog_recovery/`、`recovery2/`）** | `tests/AGENTS.md` |
| `vendor/` | 冻结的共享协议运行库 wheel（当前 `xunjia_collector_runtime-2.2.32-py3-none-any.whl`）及 `pytwofish` Windows/Linux 预编译轮子 | `vendor/README.md` |

## 3. 跨子系统关键数据流与最新契约
1. **微信清晰原图/高清图全链路**：
   - `winagent` 在 `account_root` 下校验真实物理档位（`.dat` → `"original"`、`_h.dat` → `"hd"`），剥离 `chatlog` 查询路径后缀避免钉死缩略图；仅有 `_t.dat` 时回可重试 `wechat_media_thumbnail_only`，`0` 字节或刚落盘写入中（`<=15s`）解码未竟回可重试 `wechat_media_write_incomplete`，经响应头 `X-WeChat-Image-Quality` 透传给 WSL Agent。
   - `qtrade_agent` 将 `quality`（`thumb < hd < original` 单调升级）持久化于 `media.origin_json` 与 `messages.media_json`；`ITS-Relay` 仅在 `original|hd` 就绪时附带附件（`thumb` 保持 `media_state='pending'`），大原图（`>2MB`）自动走 `CHUNK_BYTES` 分片断点续传；重试耗尽后可通过定点 `backfill` 重置重拉自愈；单会话加速轮询与全量游标 `chatlog_seq_full` 严格隔离；邮件摆渡对首封未就绪纯图发 `图片类型：缩略图`，就绪补发 `高清图`/`原图`。
2. **企点采集与受核私聊发送**：
   - 入站消息一律走 Android 容器内 SQLite 主库旁路直读（`AdbMainDb`，`adb root` `UID 0`），严禁 attach 进程或 Frida 注入。
   - 私聊出向在打开会话阶段核验对方号码身份，点击发送前核对草稿归属同一窗口，记录点击时间窗并由主库读回唯一 `qd:<uniseq>` 闭合确认 `SENT`；成交敏感词由红线闸硬拦截，绝不自动成交。
3. **`ITS-Relay` 2.2.32 机构采集宿主**：
   - 支持消费端账号独占认领（`account_claims.py`）与 `60 s` 无心跳且无 `data_ack` 自动释放过期席位，递增 `generation` 并通过目录快照广播。

## 4. 必跑回归门禁
```bash
# 1. 设计规格真值表门禁（必须 exit 0）
cd /mnt/c/Users/anlin/Desktop/work/docs && python3 check-truth-tables.py

# 2. WinAgent 全量单测（Linux/WSL 兼容集 2,290+ 项）
cd /mnt/c/Users/anlin/Desktop/work/winagent && env -u PYTHONPATH PYTHONPATH=src /home/anlin/.venvs/qtrade/bin/python -m pytest -o cache_dir=/tmp/wa_pytest -q tests

# 3. WSL Agent 验收与核心套件
cd /mnt/c/Users/anlin/Desktop/work && env -u PYTHONPATH PYTHONPATH=src /home/anlin/.venvs/qtrade/bin/python -m pytest -o cache_dir=/tmp/qt_pytest -q tests/acceptance tests/test_wechat_original_image_e2e_20261208.py
```
