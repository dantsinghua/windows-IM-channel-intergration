# VM-LAN 企点采集站

该服务让本地询价席位通过正式 ITS 文件网关连接 VM 上的独立企点设备。设备的网页入口为 `https://infra.greydan.xin/qtrade/`，采集管理接口仅监听 VM 的 `127.0.0.1:18650`。

## 安装布局

| 位置 | 内容 |
|---|---|
| `/opt/qtrade/agent/{source,vendor,venv}` | 冻结 QTrade 源码、2.2.32 协议轮和按哈希安装的依赖 |
| `/opt/qtrade/agent/vm-station/{device,runtime}` | 外部设备适配和专用服务入口 |
| `/etc/qtrade/agent.toml`、`/etc/qtrade/vm-station.toml` | 回环 API、工作台和本站预期槽位 |
| `/var/lib/qtrade/agent.db` | 本站独立身份、账号和指令记录 |
| `/var/lib/qtrade/institution-path-v1/` | 按机构、工作台和账号分开的网关账本 |
| `/var/lib/qtrade-vmlan-qd01/data` | 当前 Android 设备的持久数据卷，由原设备服务管理 |

`qtrade-vmlan-qd01-collector.service` 使用专用用户 `qtrade-vmlan`。服务通过 systemd `LoadCredential` 使用受管的机构认证文件和 mTLS 证书对。管理员读取状态时使用本站独立的回环 API 凭据。公网视频页面的密码仅用于视频入口。

## 联验

1. 检查新工作台 ID、服务侧实际机构身份和正式 TLS 连接。在 VM 查询账号的上行、下行、通讯录和席位回包队列的待领数。
2. 核实本地询价端收到同一工作台的签名目录。工作台可在设备身份待验证时发布空目录，此时尚无账号可选。
3. 核实已登录设备、唯一槽位、本人账号和实际在线状态，再由本地席位从正常入口选号。核对同一个申请、占用代次及挑战对应的 `context_ready`。
4. 单笔联验由询价端唯一操作方发起。根据原命令号核对采集结果、原生消息和业务回执。现场单据在结果未确认时保持原状态。

设备服务、采集站和询价席位可以分别维护。回滚采集应用时保留工作台数据库和 Android 数据卷。

## 原单对账记录，2026-12-06

本地询价席位通过正式 ITS 发现 VM 账号、取得第一代占用并完成会话挑战。VM 从官方「我的 QQ 好友」核实未筛选的完整名册，通过原 `friends` 协议发布；本地页面收到后选中了测试对手。

唯一原单 `bfb190a63b0b4dc18c33b8d8ba61b104` 在采集端开始处理时，原生账号核验已过期。原账终态为 `failed / collector-account-offline`。Bus 没有执行该单，设备发送动作数为 0。两份原始回执各上传一次并收到 ACK，询价页面及业务库最终显示发送失败。该单已结清。

## 维护后账本核验

原单结清后部署的 `bb874516dc9de654` 保留原工作台、槽位和账本。经过完整校验的原生身份证据如果在进程启动后才到达，采集站可以在同一进程内接管已有设备。属于当前持有人和代次的新认领在本版留存首次签封结果，相同业务申请换外层信封重投时可返回原字节。离线状态仍独立约束业务执行。升级前未留存的旧授权不能反向重建签封原件。

现场升级前后已比对唯一业务行、原审计和两份回执摘要，发送次数及 ACK 均保持一致。空闲原生身份核验和业务动作分别验收，单次发出的目录或授权回执不足以证明企点消息送达。

`9c27be91dcf3db1c` 在上述版本上补充了两类已观测到的同账号双端成功响应。空闲验证必须同时记录观察时长、新鲜原生证据、有效期限、设备是否自动导航，以及是否产生业务动作。短时间内收到一条真回执不能证明长期空闲仍在线。

## VM 空闲核号与业务接纳

本机有人看屏或操作、真实接收或 Bus/设备动作在途时，空闲核号让出设备。屏幕服务和采集服务通过 `qtrade-vm-ui` 组访问 `/run/qtrade-vmlan-ui/` 的同一套前台锁。屏幕服务重启后，新的服务进程须重新登记其参与状态。正式部署用 `systemd-tmpfiles` 按 `idle/qtrade-vmlan-ui.conf` 创建这些锁。

本次启动的交还记录是 `/etc/qtrade/idle-ui-handoff.json`。它由管理员维护，绑定本站设备与操作系统启动代次。处于经核实的空闲消息首页时，工作循环才尝试正常的帐号安全操作并恢复原页。操作后使用本次真实原生回执作核验。可从 `/var/lib/qtrade/idle-verification.json` 回读最近一次查询和证据状态，真正的发送许可仍以采集端的原生证明、席位和业务期限为准。

## 查看 qd01 全量读库状态

用本站具备 `read` 权限的 Bearer 令牌请求 `GET /api/v1/system/health`，查看顶层 `qidian_full_poll`。`registered` 表示任务已注册，`scheduler.qidian_poll_all.runs` 只统计正常返回的调度轮次。表中的 `state` 表示本轮读库进展。

| `state` | 如何判断 |
|---|---|
| `unobserved` / `scheduled` | 当前账号代次尚无轮次记录，或本轮刚在 `round_started_ms` 开始选取账号。 |
| `skipped` | 本轮跳过读库。`skip_reason` 区分宿主不可用 `host_unavailable`、原生在线证明无效或过期 `native_offline`、宿主未确认在线 `host_not_online`、账号不满足条件 `account_not_eligible`。 |
| `reading` / `failed` / `interrupted` | `last_read_attempt_ms` 记录最近进入读库的时间，可与本轮开始时间核对。失败看 `last_failure_ms`、`last_failure_reason` 和可选的 `last_failure_os_error`。轮次取消、缺少最终回报，或进入读取器前账号选择发生异常，均显示 `interrupted`。选择异常使 `scheduler.qidian_poll_all.errors` 加 1，原有读库成功、失败记录及其时间保持不变。 |
| `ok` | 本次全量读取完成，`last_read_success_ms` 更新。同代上次失败记录仍保留。首次可读时已有会话历史建立游标基线，新来信须另核入站事件。 |

`*_ms` 均为 Unix 毫秒，缺少对应记录时为 `null`。轮次、尝试、成功和失败记录随进程重启或账号代次变化清空。`bootstrap_ms` 取当前账号有效持久游标 `qidian_bootstrap` 的更新时间，重启后仍可读。签封目录 `online=false` 可由设备尚未接管、账号不匹配或原生证明失效等情况产生。本站现有配置仅通过该设备的有效原生证据确认当前登录账号。
