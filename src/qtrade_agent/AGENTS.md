# AGENTS.md —— `src/qtrade_agent/` WSL 核心采集与控制后端

## 1. 模块分层结构
- **`app.py` + `app_wiring.py` + `app_reporting.py` + `main.py` + `config.py`**：
  - `AgentApp` 生命周期装配、定时任务注册、WinAgent 媒体拉取桥（`_wa_media_resource` 读取 `X-WeChat-Image-Quality`）、微信定点补读媒体自愈（`_capture_wechat_media_refresh`）与机构采集媒体投影（`_xunjia_institution_media`）。
- **`adapters/`**：
  - `qidian/`：企点 Android 容器 `AdbMainDb` 分表旁路直读（`maindb.py`、`poll.py`）、群消息缺口检测、UI 搜索与私聊身份核验发送（`ui_search.py`、`ui_private.py`、`ui_delivery.py`、`adapter.py`）。发前 `RuntimeError` 标记 `native_action_attempted=False` 后上抛，在 `QidianAdapter.send` 转为明确未点击的失败结果。
  - `wechat/`：经 WinAgent `chatlog` HTTP 代理增量拉取微信消息（`poll.py`，**注意保留 CRLF 换行**）；全量游标 `chatlog_seq_full` 与 `only_sessions` 单会话出向确认加速轮询严格隔离。
  - `qq/`：OneBot v11 WebSocket/HTTP 适配器。
- **`media.py` + `media_files.py`**：
  - `MediaStore` 唯一媒体落盘与自动退避重试入口（最多 5 次自动重试，`30s`～`300s` 指数退避）；识别 `wechat_media_thumbnail_only` 与 `wechat_media_write_incomplete` 可重试错误，按 `thumb < hd < original` 单调升级持久化质量标签至 `media.origin_json` 与 `messages.media_json`。
- **`ossbox/`**：
  - `institution.py` + `institution_sync.py` + `institution_native_port.py` + `institution_receiver.py` + `institution_recovery.py` + `institution_snapshots.py`：`ITS-Relay` 2.2.32 机构工作台宿主、目录与好友快照发布、下行指令执行与重启恢复。
  - `account_claims.py` + `claim_wire.py`：消费端账号独占认领与 `60 s` 失联超时自动释放。
  - `xunjia_v22.py` + `xunjia_events.py` + `xunjia_media.py`：单账号事件日志、媒体内联与 `>2MB` 大原图分片断点续传（`_publish_media_chunks` 本地落队异常时不提前置 `published=1`）、企点回复引用组装。
  - `capture.py` + `capture_coordination.py` + `capture_staging.py` + `images.py`：只读微信群采授权生产者（`WechatCaptureProducer`），待补媒体优先刷新、`checked_at` 批量事务更新、单轮 `16` 包排空额度，拒绝 `thumb` 混入正式附件。
  - `retention.py` + `wechat_transport.py` + `history_publish.py`：宿主副本生命周期清理、微信上行暂停门控与历史消息回补。
- **`mail/`**：
  - `delivery_plan.py` + `delivery.py` + `imap_client.py` + `smtp_client.py`：邮件摆渡计划生成（`initial:1` 即刻首封 + `original:<sha256>` 原图补发，填充 `image_kind` 为 `缩略图`/`高清图`/`原图`）与 HMAC 签名邮件指令接收。
- **`bus/`**：账号串行发送队列、成交红线词硬拦截（`redline.py`）、幂等键去重与出向读回合并确认（`command_execute.py`）。
- **`store/`**：SQLite `STRICT` 本地数据库（兼容现役 schema 5 与 schema 6）、消息幂等合并、账号代次游标围栏与审计日志。
- **`api/`**：面向桌面控制台的 FastAPI REST 与 WebSocket 事件流接口。
