# AGENTS.md —— `console/` Vue 3 + Electron 桌面控制台前端

## 1. 目录结构
- **`src/api/`**：类型化后端 REST 客户端与 WebSocket 实时事件流封装（含令牌刷新与 `401` 门禁联动）。
- **`src/stores/`**：Pinia 状态仓库（`accounts`、`messages`、`events`、`resources`、`mail`、`settings`）。
- **`src/pages/`**：
  - `dash/`：总览仪表盘（账号在线状态、保留期内收发消息计数、系统资源水位与实时告警抽屉）。
  - `acct/`：企点 / QQ / 微信多账号生命周期管理、登录引导、画面流查看与微信上行暂停开关。
  - `msg/`：统一消息中心（会话检索、延迟/外部来源标记与受控发信）。
  - `mail/`：邮件摆渡路由配置与连通性测试。
  - `res/`：CPU/内存/磁盘遥测趋势与主动资源校准（`ResourceCalibration.vue`）。
  - `log/`：审计日志与告警事件检索。
- **`electron/`**：Electron 主进程窗口外壳与本地环境桥接。
- **`tests/unit/` + `tests/e2e-pw/`**：Vitest 单元测试与 Playwright 端到端测试。

## 2. 构建与环境铁律
- **严禁在 `/mnt/c/...`（Windows 挂载盘）内直接执行 `npm install` 或生成 `node_modules`**：DrvFS 文件锁与海量小文件会导致极端卡死并污染打包工作树；如需在 WSL 跑前端单测或构建，必须在 Linux 原生文件系统（如 `/tmp/console-build`）复制源码副本安装依赖后执行。
- 修改前端错误码、测试锚点（`data-testid="qt-..."`）或接口 DTO 时，必须与 `docs/01-控制台前端设计.md` 保持一致并通过 `docs/check-truth-tables.py`。
