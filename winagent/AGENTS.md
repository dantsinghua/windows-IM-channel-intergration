# AGENTS.md —— `winagent/` Windows 原生服务与桌面会话代理

## 1. 双进程架构与核心模块
`qtrade_winagent` 运行在 Windows 宿主机，采用**系统服务宿主 + 登录用户桌面会话代理**双进程协作架构（通过命名管道通信）：
- **`main_svc.py` + `svc_api.py` + `svc_routes/`**：
  - 系统服务 HTTP 控制面（仅绑定本地/WSL 受控网卡并校验令牌），暴露健康遥测、WSL 发行版控制（`wslctl.py`）、防火墙与端口映射（`net.py`）、保险箱凭据（`vault.py`）及微信控制与媒体读取路由（`svc_routes/wechat_control.py`）。
- **`main_user.py` + `user.py` + `pipe.py`**：
  - 运行在交互式桌面 Session 的用户代理，承接 UI 自动化与微信本地文件/chatlog 读取；`_wechat_media()` 通过魔数嗅探真实图片 MIME 并向上层返回 `(bytes, quality)`，由 `svc_routes/wechat_control.py` 写入 `X-WeChat-Image-Quality: original|hd` 响应头。
- **`wechat.py` + `win/wechat.py`**：
  - `WeChatSession` 与真实 `PyWeixinBackend` 实现（**注意：`win/wechat.py` 必须严格保持 `CRLF` 换行符**）。
  - `current_wxid()`：优先依据活跃数据库/WAL（`db_storage/*.db-wal`、`*.db`、`Msg/*.db*`）最新写入时间定位当前登录 `wxid_*` 根目录，避免文件夹表层访问时间抖动误切历史账号。
  - `_inspect_native_image_tier()` + `media_resource()`：剥离 `_t.dat`/`_h.dat`/`.dat` 后向 `chatlog` 请求解码，并在 `account_root` 下核实物理档位（`.dat` 原图优先，其次 `_h.dat` 高清图）；仅有 `_t.dat` 缩略图抛可重试 `wechat_media_thumbnail_only`；`0` 字节或新鲜写入中（`<=15s` 或读时尺寸/mtime 变化）解码失败抛可重试 `wechat_media_write_incomplete`；严防目录越界与符号链接逃逸。

## 2. 开发与测试红线
1. **协议签名守卫**：`WeChatBackend.media(self, key: str) -> bytes` 签名由 `tests/test_backend_signatures.py` 严格锁定，扩展带质量信息读取一律走 `media_resource(key)`。
2. **禁止触碰真实宿主机状态**：测试严禁读写 `C:\ProgramData\QTrade`、严禁拉起真实微信或修改 Windows 服务/防火墙。
3. **WSL 下全量测试命令**：
   ```bash
   cd /mnt/c/Users/anlin/Desktop/work/winagent && env -u PYTHONPATH PYTHONPATH=src /home/anlin/.venvs/qtrade/bin/python -m pytest -o cache_dir=/tmp/wa_pytest -q tests
   ```
