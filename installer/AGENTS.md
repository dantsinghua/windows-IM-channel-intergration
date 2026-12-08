# AGENTS.md —— `installer/` Windows 离线一键安装器

## 1. 目录职责
负责构建与验证 Windows 10/11 零外网一键安装包（`QTrade-Setup-*.exe`），涵盖宿主机环境预检、WSL2 与 rootfs 离线导入、WinAgent 双进程服务注册、防火墙收敛、升级迁移与失败原子回滚：
- **`scripts/` + `ps/`**：PowerShell 安装、升级、卸载、ACL 权限收敛、防火墙规则与恢复状态机模块。
- **`rootfs/`**：WSL 发行版离线 Python 运行时依赖锁（`requirements.in`、`requirements.lock`、`wheels.expected`，与根 `pyproject.toml` 严格对齐）。
- **`sfx-stub/`**：C# 自解压引导壳源码（验证内嵌载荷完整性并拉起安装主流程）。
- **`build/`**：整包离线组装与载荷校验脚本。
- **`tests/`**：Python 安装器逻辑单测与 PowerShell Pester 测试套件。

## 2. 开发红线
- **严禁在本机直接运行生成的安装包 EXE 或真实管理员提权写系统目录脚本**；所有 ACL 与安装流程测试必须在获批隔离临时目录或纯模拟后端下执行，确保 `C:\ProgramData\QTrade` 始终不存在。
- 修改 `pyproject.toml` 或 `vendor/` 运行期 wheel 时，必须同步更新 `installer/rootfs/requirements.in`、`requirements.lock` 与 `wheels.expected`。
