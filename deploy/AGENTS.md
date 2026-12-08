# AGENTS.md —— `deploy/` 远端企点独立采集站与受控屏幕部署套件

## 1. 子目录分工
- **`vm-lan-collector/`（Linux 独立企点采集站）**：
  - `device/`：外部 Redroid 容器与 ADB 槽位绑定（`external_slot.py`）、`adb root`（`UID 0`）静默 `Last_Login.xml` + 进程 + 主库可读性身份核验（`native_identity.py`）。
  - `transport/business_ui.py`：仅允许带签名私聊指令访问设备 UI 的受限 ADB 命令白名单网关（焦点核验、防误入登录/验证码页、原子焦点检查点击 `FINAL_TAP`）。
  - `runtime/`：采集站装配入口（`station.py`）、准入守卫、容量校准、席位认领协调与全量读库健康监测及 `systemd` 服务单元 `qtrade-vmlan-qd01-collector.service`。
  - `idle/gate.py` + `tools/`：人工运维窗口与自动化发送互斥文件锁（`DeviceGate`）及受监督无发送路由巡检工具。
  - `tests/`：回环 mTLS 网关端到端测试、席位竞争验收与离线 UI 帧回放单测。
- **`vm-lan-screen/`（浏览器受控远程投屏服务）**：
  - 基于 `scrcpy-server` + Python WebSocket 桥接的浏览器远程操控界面，用于人工扫码登录或异常处理，配合 `DeviceGate` 在人工操作期间自动暂停后台 UI 发送。

## 2. 离线回归命令
```bash
cd /mnt/c/Users/anlin/Desktop/work && env -u PYTHONPATH \
  PYTHONPATH=vendor/xunjia_collector_runtime-2.2.32-py3-none-any.whl:src:deploy/vm-lan-collector/device:deploy/vm-lan-collector/transport:deploy/vm-lan-collector/runtime:deploy/vm-lan-collector/tools:deploy/vm-lan-collector/idle \
  /home/anlin/.venvs/qtrade/bin/python -m pytest -o cache_dir=/tmp/deploy_pytest -q deploy/vm-lan-collector/tests
```
