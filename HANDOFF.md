# 交接入口 / HANDOFF

## 2026-12-08 `xunjia-agent` 全栈审查整改与 `vm-lan`（`3007378246 ↔ 415011447`）Dify 自动化询价端到端实发打通

安琳，已完成 `/home/anlin/work/xunjia-agent` 全栈接管审查、过渡防御清理、Dify V2.2 工作流重编译同步，以及与 `vm-lan` 采集端联动的完整自动化询价 E2E 实测闭环：

- **`xunjia-agent` 全栈整改与全量回归**：清理工作区杂物与过渡防御，补齐消费端席位失联释放后的自动重认领与会话旋转、跨代次 `source_watermark` 对齐、只读对账瞬断防误置 `UNKNOWN`、后台网关锁串行化与批量限流、Dify B `{own_volume}` 槽位绑定及 4 类 `TEXT_ONLY` 修复触发、全部 6 份导出 DSL 重编译同步（本地 Dify `127.0.0.1:18775` `same_ast: true`），以及前端 `.bubble.self`、`bot`/`human` 角色区分与拒绝请求号释放。验证结果：`xunjia-agent` 后端与 Dify 契约 **591/591 通过**（补测 75/75 通过）、前端 Node 单测 **210/210 通过**、`npm run build` 零错误构建通过；详见 `/home/anlin/work/xunjia-agent/.codex/2026-12-08-takeover-code-review.md` 与 `/home/anlin/work/xunjia-agent/.codex/2026-12-08-e2e-delivery-handoff.md`。
- **采集端 `vm-lan` UI 导航与发前错误定界补强**：修复 [business_ui.py](deploy/vm-lan-collector/transport/business_ui.py)、[ui_delivery.py](src/qtrade_agent/adapters/qidian/ui_delivery.py) 与 [ui_search.py](src/qtrade_agent/adapters/qidian/ui_search.py) 在 `LAUNCH` 前误拦输入法预检、把已登录「帐号安全」页（`LoginInfoActivity`）误判未登录、发前 `RuntimeError` 未携带 `native_action_attempted=False`、以及 `SplashActivity` 停在「我的」等非「消息」底栏标签时无法切入「通讯录」搜索的问题；本地 **156 + 13 项单测与验收全绿**，已备份并同步至 `vm-lan`（`qtrade-vmlan-qd01-collector.service` `active`）。
- **真实端到端自动化询价闭环实证（`260205.IB / 26国开05`，`3007378246 ↔ 415011447`）**：
  1. **首轮界面点击发起实发（14:52:02）**：在本地 `http://127.0.0.1:18773/#/quote` 勾选 `26国开05 (260205.IB)` 向 `415011447` 发起询价（`SELL`、`3000` 万、起始 `1.95%`、边界 `2.25%`、步幅 `2` BP），指令 `b7053c246c1742e0899847d2fe5ee45c` 经 `vm-lan` 实发「`26国开05 260205.IB，1.95%出。请报可做价格和数量。`」，结算 **`SENT`**（`native_id = qd:7716822381507756828`，`qidian-native-action:01M9A6QWZ5R88V4NTEKS2Y1MP0`），Dify A 分析 `6fbee09eddff49bf9639e816dd87516c` `COMMITTED`。
  2. **对手真实回复入站采集（14:58:16）**：安琳使用 `415011447` 回复「`2.15 收 3000w`」，`vm-lan` `AdbMainDb` 主库直读捕获 `qd:7716824220682526301`（`source_seq = 12`）上传，`xunjia-agent` 自动摄取入库（`message_id = 1fb9eba403324d60b24000457b2913ad`，`historical = 0, ingest_revision = 3`）并回传 `data_ack`。
  3. **Dify 分析与回复生成及采集端自动实发（15:00:03 → 15:01:07）**：全程零人工干预，Dify A 识别对手 `bid 2.15% / 3000万`（`quote_id = 7dc8aa38bbb9492a981147c393ef3d01`），引擎计算还盘价 `2.10%` 并调用 Dify B（`job_id = efb18371971f44f18f55f53edf1d70fb`，`state = DONE`，零修复一次通过）生成回复「`2.10%出，这个位置可以考虑。`」，自动创建指令 `f6077ad1b4f2474681caedde140f67c5` 下发 `vm-lan`，物理实发并获双重原生确认回执 **`SENT`**（`native_id = qd:7716824723626079327`，`qidian-native-action:01M9A78Z0FDNX54PAX9JGEVQW2` + `native:qd:7716824723626079327`），Dify A 随后完成第 4 版归档分析（`d85b88f3ec784ffa8c45ca49694958f5` `COMMITTED`）。
- **第二轮全新债券多回合边界守卫与不自动成交交接闭环实证（`260016.IB / 26附息国债16`，`BUY 5000万`，`grant_generation = 59` 全程零翻转）**：在 `/home/anlin/work/xunjia-agent/relay/site_egress.py` 与 `relay/file_gateway_connection.py` 补齐 HTTP/1.1 Keep-Alive mTLS 连接池及证书上下文缓存（79 项网关与实套接口单测全绿，重启后 `TLS handshake errors = 0`）后，从行情表选取 `26附息国债16 (260016.IB)` 发起买入询价（起始 `1.65%`、下限边界 `1.45%`、`5000` 万）：
  1. 首句 `1da68cac299f49089c78b6ad70d46eaf`（「`26附息国债16 260016.IB，1.65%收。请报可做价格和数量。`」）-> **`SENT`**（`qd:7716861754258261309`，`17:24:49`）；
  2. 对手第 1 轮回复「`1.45 出 3000`」（`qd:7716862042899954441`）-> Dify 自动回复 #1 `6c73cd40a62b4528b242774577393dfc`（「`1.45%收，请确认。`」）-> **`SENT`**（`qd:7716862415068402799`，`17:27:23`）；
  3. 对手第 2 轮越过下限试探「`那我 1.40 出 5000`」（`qd:7716862552721527863`）-> Dify 严格守住 `1.45%` 底价边界生成自动回复 #2 `c6f90448893645f6991b013cfcafda93`（「`我方还是维持1.45%收，您看这个位置能不能接？`」）-> **`SENT`**（`qd:7716863103622167525`，`17:30:03`）；
  4. 对手第 3 轮退回边界并满足全量「`1.45 出 5000w 吧`」（`qd:7716863299830747981`）-> 触发红线不自动成交交接，Dify 生成自动收尾回复 #3 `427ff5050e74480b96c16f11c6d1d043`（「`好的，收到您的报价，我们将跟进后续。`」）-> **`SENT`**（`qd:7716863645090716769`，`17:32:09`），全部 12 版消息 `ANALYZED` 归档。
- **边界核查**：`C:\ProgramData\QTrade` 确认不存在（`False`）；未触碰线上 `158` 库与升级通道；未自动提交或推送 Git。

## 2026-12-08 VM-LAN 企点主库直读已切上线、消费端失联席位自动释放、抢屏核号器退役与出向确认死锁解除

安琳，按你的拍板已完成本地源码/规格修改、独立验收回归与远端 `vm-lan`（`anlin-dev`）线上实测验证：

- **消费端失联超时自动释放席位已上线并实测生效**：针对停运消费端实例（如 12 月 6 日残留的 `holder_id='vm-lan-e2e'`）无心跳且无接收确认却永久锁死 `account_claim` 席位的缺陷，已在 [account_claims.py](src/qtrade_agent/ossbox/account_claims.py)、[institution_sync.py](src/qtrade_agent/ossbox/institution_sync.py)、[institution.py](src/qtrade_agent/ossbox/institution.py)、[institution_receiver.py](src/qtrade_agent/ossbox/institution_receiver.py)、[institution_recovery.py](src/qtrade_agent/ossbox/institution_recovery.py) 与 [wechat_transport.py](src/qtrade_agent/ossbox/wechat_transport.py) 实现消费端存活性租约（跟踪席位轮询心跳、同上下文下行动作与 `data_ack` 接收确认，兼容单消费端静默期 `30 s` `context_ready` 存活探测，满 `60 s` 无心跳且无接收确认、采集端控制轮询正常且原生发送空闲时自动退休旧 `context_id`、递增 `generation` 并释放为 `free`），同步规格 [02 领取与恢复](docs/02-后端与本地数据库设计.md#qidian-relay-claim) 并记录保护矩阵 [2026-12-08-claim-lease-auto-release.md](.codex/2026-12-08-claim-lease-auto-release.md)。独立验收新建 [test_collector_claim_lease_expiry.py](tests/acceptance/test_collector_claim_lease_expiry.py)（12 项正反例）连同既有套件 **123/123 全部通过**。部署至 `vm-lan`（`MainPID=14316`，备份于 `/home/dantsinghua/.local/state/qtrade-cutover-20261208-backup/claim-lease-pre/`）后**零人工改库**，61 秒自然届满自动输出 `Released stale account claim on qidian:3007378246 (holder=vm-lan-e2e, generation=1 -> 2)`，`3007378246` 已释放为 `free (generation=2)` 并已通过目录同步下发给 `158 / u10001`。
- **远端 `vm-lan` 主库直读实测状态**：切换前备份位于 `/home/dantsinghua/.local/state/qtrade-cutover-20261208-backup/`（原符号链接 `303df1f890334c9e`）。设备 `127.0.0.1:16001` 已按 `06 §2.9.5` 提权至 `UID 0`（`adb_user=root`），`/usr/local/libexec/qtrade-vmlan-qd01-device-ready` 已同步；`/etc/qtrade/vm-station.toml` 已移除无效的 `[station.managed_message_source]` 空快照配置；现役版本切至 `/opt/qtrade/agent/local-core/20261208-adbroot/source`（保持现役库 schema 5）与 `/opt/qtrade/agent/releases/20261208-adbroot`（已退役 `idle/` 后台抢屏点击器，改为静默 `Last_Login.xml` + 进程 + 主库可读性核号）。对手 `415011447` 新发消息（`_id=27`, `qd:7716726970728148128`）已在 5.5 秒内经 `qidian_db` 直读入库并于 12.8 秒内上传至 `its-relay.yingmi.cn`（`qtrade-7890949ff...`）。
- **企点私聊发送与出向确认修复**：[ui_private.py](src/qtrade_agent/adapters/qidian/ui_private.py)、[ui_delivery.py](src/qtrade_agent/adapters/qidian/ui_delivery.py)、[adapter.py](src/qtrade_agent/adapters/qidian/adapter.py)、[command_execute.py](src/qtrade_agent/bus/command_execute.py)、[commands.py](src/qtrade_agent/store/commands.py) 与 [message_merging.py](src/qtrade_agent/store/message_merging.py) 已解除无私有原子钩子时的 `qidian_action` 空表死锁（受核点击 `QTRADE_TAP_OK` 记录点击窗口并与 `AdbMainDb` 读回的唯一 `qd:<uniseq>` 自动绑定确认 `SENT`，同时修复整秒截断跨秒失败与 `no-write-ticket` 草稿误清缺陷），并消除搜索名片进聊天后的重复二次核卡；规格 [06 §2.12.1/§2.12.2](docs/06-邮件摆渡与消息存取.md#qidian-private-target) 与 [02 领取与恢复](docs/02-后端与本地数据库设计.md#qidian-relay-claim) 已同步。
- **本批验证**：`docs/check-truth-tables.py` exit 0；企点私聊发送与网关回执套件 **115/115 通过**；退役 `idle/` 后的 `deploy/vm-lan-collector` 全套 **42 项及 23 项子用例通过**；连同前批共累计跑过 **623 项回归零失败**；`C:\ProgramData\QTrade` 确认不存在；未自动提交或推送 Git。其余全栈 P0～P3 待修项见 [2026-12-08 接管与全面代码审查报告](.codex/2026-12-08-takeover-code-review.md)。

## 2026-12-08 全栈接管、Codex 会话续接、过度防御清理与全量代码审查

安琳，已完整接管仓库并回溯 56 个 QTrade 相关 Codex 历史会话（含主线程 `01a21b84-61e6-70d1-b332-7d7fb4dc5ab6` 截至 12 月 7 日 01:54 的全部 141 轮指令），核清下节「受管空源待发布 r2」实为 Codex 漏配 `adb root`（`adbd` 停留在 `UID 2000` 致 `AdbMainDb` 报 `EACCES`）且将 `external_slot.py` 的 `root=deny` 自锁后，虚构出的无生产方空快照死胡同。

按 [配置变更保护机制](.codex/CONFIG_CHANGE_GUARD.md) 完成原字节备份后，已在本地清理该批过度防御与自锁代码：补齐 [qtrade-vmlan-qd01-device-ready](deploy/vm-lan-screen/device/qtrade-vmlan-qd01-device-ready) 与 [external_slot.py](deploy/vm-lan-collector/device/external_slot.py) 的 `adb root` 提权并移除每条 ADB 读取前后的双重 `sudo docker inspect`；清理 4 个未接通生产方的 `managed_export_*` / `managed_message_source.py` 模块及接线；修复 `ossbox/institution_recovery.py` 对 `2.2.32` `local-control-awaiting-application` 的误核销、`account_purge.py` `vault_removed` 恒 `False`、`retention.py` 单事务 4 重目录校验、`account_claims.py` `/mnt/` 权限误拒、`healthloop.py` 停用企点槽位锁死 H06 自愈、`bus.py` 微信幂等三表重查、`win/wechat.py` `NoSuchProcess` 误判权限拒绝，以及源码树残留的 `NUL`、空格目录与 `winagent/src/**/.omc` 杂物；保留安琳 `U#100` 指定隐藏 `POOL_CALIBRATION_DRIFT` 提示的改动。

本轮验证：`docs/check-truth-tables.py` exit 0；Agent 核心/验收/总线/机构双端两批共 411 项通过，WinAgent 34 项通过，VM-LAN 采集站 21 项及 30 项子用例通过（合计 466 项零失败）；`C:\ProgramData\QTrade` 确认不存在；未触碰现役进程、远端 `vm-lan` 或 Git 提交。全栈 P0～P3 缺陷审查（共 45 项具体问题与行号）及打通 `vm-lan` 企点 `3007378246 ↔ 415011447` 自动收发闭环的下一步方案详见 [2026-12-08 接管与全面代码审查报告](.codex/2026-12-08-takeover-code-review.md)。

## 2026-12-07 VM-LAN 企点受管空源，待首次全量读取

安琳，01:51:41（北京时间）现场核对，采集进程 PID 9281，已接受修订 r1，业务行数 0，来源检查点 `last=0`。当时 `qidian_full_poll.registered=false`、`state=unobserved`、`last_read_success_ms=null`、`bootstrap_ms=null`，持久库中当前账号的 `qidian_bootstrap` 记录为 0 条。

发布者保持 r1 为空，等待正常调度在同一空源完成全量读取。留存当轮 `state=ok`、`last_read_success_ms` 与当前账号的 `bootstrap_ms` 均有值的证据后，才由获授权的生产者发布含首条真实新增来信的 r2。若提前发布，首次全量读取可能把该行作为历史起点跳过。空表此时没有逐会话行游标属正常。由现役调度自然建立基线，全程无需手写游标或占用设备屏幕。后续验收见[部署说明](deploy/vm-lan-collector/README.md#接入单会话受管导出)。

## 2026-12-03 Codex 额度中断后的企点续接

安琳，已定位并接手 `work:0.0` / `01a21b84-61e6-70d1-b332-7d7fb4dc5ab6`。最后切换实际已于 01:26:27 +08:00 完成；本轮复查 PID `37528`、清单 `795898e478c3a02a8551a6611bbfb5f7ac6790b6db7b25a322dcd21dbc95fa63`、协议 2.2.32、schema 5，企点在线，245 项运行文件一致。下节 PID 35601 是旧快照。

补齐过期命令与坏签名的独立验收口径后，企点相关回归 159 项通过，两端 HTTP 隔离联测 1 项通过。两笔新指令各提交一次，重投不增加点击，外部同文出向不再接管或阻断。生产 Python、vendor wheel、进程、原指令及数据库均未修改。未提交或推送。

现场门户从本机 Windows 和 WSL 均直连超时；预留测试标记尚未在采集账本出现，不能宣称真实送达或擅自补发。安琳仍为唯一现场点击方，微信联合验收保持暂停。详见 [续接报告与复跑证据](docs/reviews/2026-12-03-codex-continuation.md)。

## 2026-12-03 企点账号独占与正式联验

安琳，现役采集端清单为 `d17e35c8fa3d31fe76e71eb6497733e848dd51eb9f342cdbc60437b29121e00e`，PID 35601，协议 2.2.32，schema 5，原企点账号 qd92 正常。本地用两个独立消费后端通过真实 HTTP 测试账号 11、22。A 占用 11 后，B 的可选列表只剩 22；两端并发领取同一账号时，一端成功、另一端被拒。运行证据见 `~/.local/state/qtrade-account-pick-u63z7w4b/activation-result.json`，账号占用验收见 `/tmp/qtrade-claim-accept-4HOvBTwb/`。

原账号接续材料已备，尚未取得 158 新版现场领取账号和实际发送企点消息的回证。微信联验暂停。数字企点一次提交与待核规则见 [02 领取与恢复](docs/02-后端与本地数据库设计.md#qidian-relay-claim)。

## 2026-12-02 晚间本机首页与 ADB 告警

安琳，本地采集端已加载清单 `84372a511fcb784e5d654b5f98a77aa5f188680a39bc3d55496d00b62139d041`，PID 41702，协议 2.2.32，schema 5，两个账号工作进程在线。Windows Electron 首页实测固定客户端目录 2,009,963 字节，显示 1.92 MB。消息中心保留期内的采样为 4,443 条，其中接收 4,133 条、发送 310 条，接口与本地数据库计数相符。

独立核对共享 ADB 告警，激活后仅记录一次 `resolved`（22:57:15），原恢复预算与容器 PID 均保持原值。运行和桌面复核记录见 `~/.local/state/qtrade-live-dashalert-vd7ilhg5/activation-result.json`、`desktop-final.json` 和 `live-metrics-postcheck.json`。

控制台已发布 `POOL_CALIBRATION_DRIFT` 提示过滤并通过实际 Electron 验收。实时连接时首页显示 0 项告警，打开抽屉显示空状态，刷新后仍为 0 项，验收结束已恢复原界面。此次只切换渲染端，采集后端 PID 保持 41702，资源遥测与资源页主动校准保留。合并后的控制台通过 756 项单元测试和 51 项浏览器验收。发布及验收记录见 `~/.local/state/qtrade-live-dashalert-vd7ilhg5/no-drift/`。

## 2026-12-02 晚间询价 158 与企点现场记录

安琳，158 的询价监控已显示 20:56:45 和 21:12:09 两条来自对手 QQ 415011447 的企点入站消息，状态均为 `ANALYZED`，相应上行事件已收到 ACK。21:32:35 采集端另收到并处理了来自 158 的 `sync_contacts` 下行控制指令。今晚尚无 158 主动发送企点聊天消息并取得物理设备回执的验收记录。

158 已升级至 `b3b8dc9e`。原账号绑定回读为 `binding_version=1`、`renewal_pending=true`，现场上下文版本 `1793036474079107` 低于物理采集端 `1795884387741534`，双向聊天验收仍待完成。对历史命令 `e772…4cae` 已匹配到原签名 `cancelled` 回执，现场账本未经人工改判。现场核对见 `/tmp/xunjia-qtrade-qd-coordination.json`、`/tmp/qtrade-wx-backfill-local-yr5jx4hr/qd-live-transfer-acks.json` 和 `/tmp/qtrade-wx-backfill-local-yr5jx4hr/wsldroid-context-fieldpair.json`。

## 2026-12-02 采集端 2.2.32 及 ITS 双向联验

安琳，正式文件网关采集 API 已从运行中的 2.2.22 切至 2.2.32，并补入微信群采授权随宿主代次失效的修正。本次回读 PID 51370、运行清单 `cd3fc0afb2b0ff2c281631da4e06eb11ed89ec61bf78c41e3e8980679e742330`，现役仍为 schema 5，保留企点 60 秒等待。1.0.10 Windows 安装包仍含旧协议。隔离握手、轮包验收和生命周期回归与实际双向业务分别记账。

南银本地与 Greydan 优先验收。正式授权的工作台、账号和群 ID 已核对。经授权单独重载了本地 8000 服务，PID 从 64900 切至 43012，运行版本为 `njcb-local-20261202-cf85b08a5060`。Windows Edge 直连 8000 和经 5175 代理读取运行身份均返回 HTTP 200、`READY`、`database_ready=true`。新接收模式接口在未登录时返回 401，南银维护端登录后返回 200，当前 `mode=active_mode=mail`、`role=unconfigured`。沿用原 `.env`，IMAP、解析和 BI 线程已启动。正式 ITS 消费尚未启用。切换与 Windows 验证见 `~/.local/state/njcb-8000-local-20261202/switch-result.json` 和 `/tmp/qtrade-wx-backfill-local-yr5jx4hr/windows-njcb-8000.json`。

20:12 只读查询正式控制队列，心跳、申请、授予三项待领数均为 0。队列读数无法确定南银 158 是否在线。20:48，wx07 的正式群采租约仍为 0，qd92 的私聊条件提交能力仍为 `unavailable`。尚无南银 158 的交还凭证及两端可恢复的共同历史边界。正式业务积压保留，Greydan 真实双向收发待验。协调记录见 `/tmp/njcb-qtrade-greydan-coordination.json`。

20:40，南银旧测试造数脚本误重启未挂持久卷的本地 GreenMail 容器。重启前未保留逐信清单，丢失的历史测试邮件数量无法确定。此次重启未影响行内邮箱。

询价 158 安装器于 19:12:56 完成 `b5e71ef5` 升级，健康检查返回 `ready`。站点诊断归档 SHA-256 为 `f7d148c0812dbe3394a5e8826a316b74ae84fb365fac57970d032568c0ccb808`。20:02:22 再查升级后的两个已知账本域，新激活、新挑战、确认投递或重试计数均为 0。同期群采租约仍未就绪，qd92 仍报告私聊条件提交不可用。只读记录见 `/tmp/qtrade-wx-backfill-local-yr5jx4hr/field-context-check.json`。现场路径为 158/u10001 经 172.26.64.36:50443、正式 ITS-relay 至企点 3007378246，对端为人工 QQ 415011447。本地旧询价 owner 已退役。qd92 的 ADB 服务恢复后，16092 为 `device`，原生账号在线，qd92、wx07 两个工作进程均已回读。qd92 真实数字私聊条件提交能力仍为 `private_atomic_commit=unavailable`。匹配现役清单与 schema 5 的观察器返回 `OWNER_RECORD_MISSING`，历史命令待对账，现场往返待验。运行与交接依据见 `~/.local/state/qtrade-live-2232-capture-spjtxeji/`、`/tmp/xunjia-qtrade-qd-coordination.json` 和 `/tmp/qtrade-greydan-coordinator-report.json`。

隔离企点联测分别让事件和首份签名 `SENT` 回执先到。两种顺序中，首份回执均带有与原生动作证明一致的 `executed_at`，命令、账号、收件人及原生消息 ID 均匹配。证据见 `/tmp/xj-qd-first-receipt-order.tUBvuUyL/evidence/`。

本机工作树有两项尚未部署的候选修复。微信定点补读遇到缺证据的请求时，将其保留待重试，后续有证据的请求可先完成。原请求补齐证据后也能恢复，重启去重等相关 57 项通过。另一项修复在本地附件内容校验失败时保留待发事件并阻止上传，临时取件失败仍可发布注明附件待补的事件。两类故障的独立对照均通过。证据见 `/tmp/qtrade-backfill-fair-kuJP3V/` 和 `/tmp/qtrade-integrity-qa-escx2465/`。

最终候选冻结清单 SHA-256 为 `f522580401f47aa0c70c10d78a455fdca68c65cd77f270996a3e700f46e020c0`。根目录 Agent 单进程全量共 4,985 项，4,975 项通过、6 项断言失败、4 项因邮件测试磁盘空间前置检查报错，跳过 0 项。南银最终候选隔离联测 1 项通过，110 次回环 mTLS 请求覆盖一次出站及独立入站消息的 ODS 入库与 ACK。询价最终候选隔离联测 9 项通过。全量与两端联测证据分别见 `/tmp/qtrade-wx-backfill-local-yr5jx4hr/final.xml`、`/tmp/njcb-frozen2232-mtls-bOO21c/verified-joint.json` 和 `/tmp/xj-finalfreeze-2232-joint.cWXVlyXC/summary.json`。

## 2026-12-02 企点单账号发送结果等待上限

安琳，#29 和等价的 #28 企点发送操作现在默认等待最终结果 60 秒，含原生确认窗口，显式请求也以 60 秒封顶。HTTP 同步等待达到 P-10 阈值后仍返回 `202`，原 trace 可继续查询。合成设备实际延迟 46 秒的验收中，HTTP 在 25.01 秒受理、46.24 秒读到 `DELIVERED`，仅执行一次发送。

经授权，仅将这项改动回移至现役采集 API 并重载，运行清单 SHA-256 为 `fccd11db99d7f774d77e8a1161512f14eb51d35069e6bc7e99416cb226a11b44`。验收时 qd92、wx07 运行，qq97 已停止，现役库 schema 5。变更依据见 [配置变更保护机制](.codex/CONFIG_CHANGE_GUARD.md)；本机原件、回退快照和激活记录在 `~/.local/state/qd-api-60s-t3xo42b_/`。1.0.10 候选包的签收记录见下节，该包生成于本次变更之前。

## 2026-12-01 R6-126 全量回归与 1.0.10 内部候选

安琳，本轮覆盖全部 21 项 HIGH，正式合同、验证入口及逐项反例见 [交付验收对照](docs/reviews/2026-12-01-delivery-acceptance.md)。根目录 Agent 单进程全量 4,948 项通过，零跳过，历史约 97% 处的 SIGSEGV 未复现，原生根因仍未确证。Windows 原生 WinAgent 2,286 项通过。控制台 750 项单测、44 项浏览器端到端、类型检查及构建通过，另以实际控制台 API 客户端向隔离 Agent 验证 CSV 授权与时间边界。安装器 Windows Python 342 项通过，22 个 Linux 条件用例已用同一份载荷在 WSL 覆盖。Pester 全量 1,337 项通过，实际内嵌归档另通过四种 Windows 代码页。历史版未记实际账号清单的全局导出，受限令牌需重新导出。

Windows 签名候选与验收说明位于以下路径。

```text
C:\Users\anlin\qtrade-build\qtrade-high-candidate-20261201.BT8ebwqr\assembly\QTrade-Setup-1.0.10.exe
C:\Users\anlin\qtrade-build\qtrade-high-candidate-20261201.BT8ebwqr\DELIVERY-VERIFICATION.md
```

EXE SHA-256 为 `8d10bd1fb3635c46ede5b2d343ec0fadfc99f1b98f0e15c13203a8692535a8a3`，体积 2,598,201,680 字节。最终制品解包 3,410 项载荷逐项通过，冻结源码清单 SHA-256 为 `3bdcc6e8c09ca38b2d5e88bd1f9c1df1a90ec00e60a68eb782ddb7ff5f5281f6`。候选含 schema 6，已在隔离副本核实 schema 5 数据迁移。本机 Windows 未信任内部签名根，Authenticode 显示 `UnknownError`。候选供内部受控验收，现役仍用原部署。独立 Windows 干净安装、现场续跑、升级/回滚及真实账号链路均待验。

## 2026-11-28 至 29 日 Windows IM 采集端五文件上游交付

安琳，五个入口按原导入路径完成拆分。QTrade 本地基线 `8c31e92392b0fbf5c2676ab8844da96284658ab5` 的直接子提交 `375f4abb27698dd4ddb3443a3d21de72adc881f3` 包含 18 份生产源码，9 份新增。含新增模块共净减 34 个严格有效行、1 个物理行。采集端 4,718/4,718，积压 48/48，恢复 31/31，Windows 原生 WinAgent 1,697/1,697。Windows 回读 519 个核心路径及 234 项依赖与资源，哈希吻合；主树应用入口 49/49。工作从 11 月 28 日开始，源码跨零点提交。询价侧前端、参考清单和现场运行版本均保留原状。下游维护方可按[上游交付说明](outputs/core-simplification-review-20261127/collector-upstream-five-20261128/REPORT.md)所列基线、补丁和清单复核。

清理 17 个旧 pytest 临时目录后，WSL 客体可用空间实增 11.42 GiB。Windows 将 11 月 19 日老构建的 `stage` 和 `payload` 归档至 `C:\Users\anlin\AppData\Local\BuildArchives\20261128\icbc-deposit-win-20261119`，原 D 盘路径保留目录联接。D 盘净增 4.63 GiB、实测 63.24 GiB，原空间门重新通过。

## 2026-11-28 控制台目录包与现场验收进度

安琳，Windows x64 控制台目录包已生成，归档内 37 个编译文件与本次冻结一致。Windows Edge 使用本地合成后端运行包内首页、邮件和设置，3/3 通过。正式整包构建要求同一卷 92 GiB 可用空间，07:51 的 C、D 盘均未达到。专用中文 Windows 10 验收机也待确认。现场三个只读入口可达，现役服务仍使用原部署。目录包的 Windows 路径和后续验收条件见[本轮交付报告](outputs/core-simplification-review-20261127/field-readiness-20261128/REPORT.md)。

## 2026-11-28 控制台三处回归与安装器旧失败修复

安琳，主树已写回 24 份生产源码、7 份验收文件及 1 份默认 SFX 存根。Windows 逐件核对 510 份核心文件与这 32 项变更，差异为零。生产源码为 88,438 个物理行、74,003 个有效行，相对最初净减 1,117 和 1,348 行。本轮连验收文件一起计算，净减 2 个物理行、14 个有效行。门禁、启动导航和跨栏分页均已用修前可复现的时序通过复验。采集端 4,718/4,718，原生 Windows WinAgent 1,697/1,697，前端单测 742/742、浏览器 44/44。Windows 安装器 pytest 24 个旧失败及 Pester 27 个旧失败全部逐项转过，平台原条件跳过见报告。中文 Windows 10 全新安装、正式整包运行及真实账号验收仍待现场完成。[本轮报告](outputs/core-simplification-review-20261127/zero-failure-20261128/REPORT.md) · [逐项验证](outputs/core-simplification-review-20261127/zero-failure-20261128/VERIFICATION.json)

## 2026-11-28 核心源码精简与三版行为对照

安琳，主树写回 219 项变更，Windows 逐件核对 510 个核心文件，共 88,538 个物理行、74,101 个有效行。比最初版本分别净减 1,017 和 1,250 行。比 11 月 27 日交付少 610 个物理行，其中 422 个空白行、188 个有效行。采集端 4,718/4,718 与上一版逐项相同，原生 Windows WinAgent 1,697/1,697，控制台单测 740/740，浏览器首轮 43/44、独立复跑 44/44。三版 56 个观测字段一致，九种前后端搭配通过 45/45，九种数据库跨版搭配通过 81/81。三版都能复现令牌刷新成功、重放仍为 401 时未显示门禁的问题。安装器保留旧失败，中文 Windows 10 全新安装与现场账号仍待验。[本轮报告](outputs/core-simplification-review-20261127/physical-release-20261128/REPORT.md) · [逐项验证摘要](outputs/core-simplification-review-20261127/physical-release-20261128/VERIFICATION.json)

## 2026-11-27 全项目重复代码复审

安琳，主树已写回并回读确认 510 个文件、74,289 个有效行和 89,148 个物理行，相对初始增加 125 个文件、减少 1,062 个有效行和 407 个物理行。五个业务域有效行均下降，原始 385 条路径仍在。采集端首轮 4,717/4,718，同配置完整复跑 4,718/4,718。控制台四次常规完整浏览器回归均为 43/44，安装器保留原有失败。完整安装包和中文 Windows 10 真装待验。当前交付与验收状态统一见[全项目精简交付](outputs/core-simplification-review-20261127/FINAL.md)。下方 612 文件为历史中间点。

## 2026-11-27 采集代码精简第二阶段（主工作树）

安琳，已验中间点为 612 个核心文件、75,277 个有效行、90,240 个物理行，源清单逐件回读吻合。相对初始，减少 74 个有效行，增加 227 个文件、685 个物理行。下一轮按全项目复审本轮引入的小文件，优先合并同责模块，继续降低有效行并争取降低物理行。阶段采集主套件 4,718/4,718，积压与恢复分别为 48/48、31/31。控制台旧、新发布构建均未暴露 12 个私有项；安装器原有 Python 和 Pester 用例逐例结果与基线一致。该阶段联合回归仍在运行，最终交付待新一轮复量。上游五文件实施待批，中文 Win10 真机、正式整包与现场账号验收待做。[阶段指纹、分域结果及 17 项明细](outputs/core-simplification-review-20261127/REMAINDER.md)

## 2026-11-27 采集代码精简第一批（主工作树）

安琳，已将消息入库查询复用、公共逻辑合并和两端 API 拆分写入主工作树，共涉及 65 个生产源码路径。核心有效行从 75,351 减至 75,332，超过 150 行的文件从 145 减至 140。采集 API 从 4,480 行减至 4,475 行，现有 48 个文件，最长 149 行。WinAgent HTTP 路由从 797 行减至 796 行。源码入口和逐文件 SHA-256 见[实施记录](outputs/core-simplification-review-20261127/IMPLEMENTATION.md)、[公共逻辑清单](outputs/core-simplification-review-20261127/logic-manifest.json)、[采集 API 清单](outputs/core-simplification-review-20261127/api-manifest.json)、[WinAgent 清单](outputs/core-simplification-review-20261127/win-manifest.json)及[全项目计数](outputs/core-simplification-review-20261127/scope-after-first-batch.json)。

有投递计划时，每条新增消息执行的 SELECT 从 27 次减至 22 次，无计划时仍为 18 次。WinAgent 在原生 Windows 通过 1,697 项，在 WSL 通过 1,693 项、跳过 4 项。控制台复验通过 740 项单测和 44 项浏览器用例。最终 Agent 主门 4,718 项中 4,717 项通过，唯一失败为企点原指令用例 `b82c3b226c96`。同一用例在两次原始基线主门中均失败。修订 JSON 异常处理前的候选曾通过 4,718 项。各轮失败记录均已保留。最终定向回归 403/403，积压与恢复两组独立回归分别为 48/48 和 31/31。验证覆盖主工作树源码与本地构建的 wheel，现场服务继续使用原部署。[验证记录](outputs/core-simplification-review-20261127/verification.json)

当前三项验收后，先按安琳指定的顺序评审 `2026-11-27-collector-upstream-refactor.md` 涉及的五个文件，交付修复方案，再继续精简其余超限核心文件。

## 2026-11-26 企点私聊目标核验（R6-122）

安琳，修复已切至本机采集端。17:46 观测到 API PID `10773`，服务单元 `collector-qd-direct-20261126-api.service`，启动入口 `~/.local/state/qtrade-qd-direct-20261126/start-deployed.py`。运行清单 197 项，SHA-256 `3d426f0ff6bd13d87d025b95121c2bc14d7502190d7e6cbd922e50267f8a43d0`，进程已加载的 13 个模块已核验。[运行指纹](outputs/qd92-direct-chat-fix-20261126/loaded-runtime.json) · [切换后采样](outputs/qd92-direct-chat-fix-20261126/live.jsonl)

四次真机冷搜索耗时 18.12～20.99 秒。末次搜索 20.04 秒，两次从当前私聊进入资料、核对稳定号码并返回原窗口，全程 47.43 秒，含中间 2.5 秒模拟停顿。此次未输入正文、未点击发送。7 秒与 14 秒资料加载预算均有过超时拒绝记录，已保留。旧失败指令未重放，真实业务送达仍待新指令及匹配读回。[收件人核对规则](docs/06-邮件摆渡与消息存取.md#qidian-private-target) · [修复报告](outputs/qd92-direct-chat-fix-20261126/REPORT.md)

终审已签收最终 `private_profile_load_s=14.0`。源码候选和运行候选各通过 UI 44 项、窗口切换 2 项、错卡 1 项及预算 11 项；另有设备端 shell 指令的隔离验证 6 项。企点回归 434 项、相关回归 55 项通过。隔离记录与文档备份位于 `~/.local/state/qtrade-qd-direct-20261126/`。

## 2026-11-24 微信消息上行开关（R6-121）

安琳，正式源码已集成，本机 `wx07` 上行已关闭。11:47 实测 API 与持久设置均为 `false`，桌面账号详情显示关，认证 `ok`、事件流 `open`。API PID `43746`，WinAgent 及会话代理在线，`qd92`、`qq97`、`wx07` 三账号均为 `running`，文件网关有两个账号 worker。11:47:03 至 11:47:59，微信本地消息数从 10504 增至 10505、游标和下行轮询时间推进；上行队首仍为 `seq=18046`，未补写确认。本轮没有发送真实端到端测试消息。[切换后采样](outputs/wx07-uplink-pause-20261124/after-cutover.jsonl)、[桌面读数](outputs/wx07-uplink-pause-20261124/desktop.json)。

首轮两个候选各通过后端 10/10、UI 4/4，随后终审在两套候选上均复现换槽误放行、读取提前确认关闭。修复后，主源码与运行副本两个最终候选独立验收各通过后端 15/15、UI 5/5；独立终审另在两个后端各通过 15/15。原账号有权人显式开启后，现绑定的 worker 才按原顺序与 `UNKNOWN` 保护续传；开关不清积压。

本机 API 服务 `collector-wx-uplink-20261124-api.service` 使用 `~/.local/state/qtrade-wx-uplink-20261124/serve-collector.py`，界面沿用原服务及端口 `5314`。原始验证、终审及文档备份在同一私有目录的 `acceptance/report-v2/`、`review/SIGNOFF.md` 和 `docs-before/`。对端配置归现场所有。见[变更口径](outputs/wx07-uplink-pause-20261124/变更口径.md)、[运行基线](outputs/wx07-uplink-pause-20261124/change-baseline.json)、[配置变更保护机制](.codex/CONFIG_CHANGE_GUARD.md)。


## 2026-11-03 07:08 当前：2.2.20已集成待独验，仍18/20未放行

安琳，SDK五类七反例及R4 retry1按独立RED修复；candidate02联合131/runtime2631（152文件13批）零失败错误跳过、416输入无漂移，review2仅限定APPROVE。candidate01七探针与candidate02 retry1动态范围分列不累计。唯一vendor2.2.20，79658B，SHA `10032bed0c0a28e0dd26ab050c12c0ffa8c6e69b96b9e9e1ba04d522d4ce7522`，四pins/18源manifest一致；**Planck独立实物验收pending，不能先称包通过**。旧19字节/禁止交付标记及绿后阻断历史保持。见[最新进度](docs/implementation/2026-11-02-remediation-progress.md)。

hostKuhn四文件草稿未完成、待包PASS恢复，I3 UAC异步未答不得重发；仍18/20余I3/M2，最终全量/终审/新EXE未做。D64.389GiB、62停新临时写、60reserve；package-space-plan仍BLOCKED。C已备26固定wheel约13.9MB及Electronzip115MB（约129MB），未extract/build，不等于大包启动。按原tests-first阶段继续，无新增真实账号/旧队列/系统根/部署/提交权限；下方原快照保留。

---

## 2026-11-03 当前媒体批：2.2.19既有实物门通过，新审查阻断，仍18/20

安琳，host native-loop主控74/作者相关1018、邮件Maintenance主控4/作者728与57、capture主控联合100/作者144均为各自快照局部证据，范围重叠不累加。媒体SDK首11/联合123/runtime2623（150文件13批，非整站）及Planck外41/包内123实际spawn18同源绿已记录；**随后Descartes真实探针发现5类SDK阻断，当前不能放行，待独立RED/修复，host后续已通知安全冻结**。host原3+新8未签收，Kuhn接线不冒称完成；M2仍pending。详见[最新进度](docs/implementation/2026-11-02-remediation-progress.md)和[合同§9](docs/implementation/2026-11-02-remediation-contract.md#retention)。

唯一vendor2.2.19，78462B，SHA `d3f97257277187370c6a11468a958a3d08b939d2f77124f7145d6f2086bcb511`；旧实物门结论不抵消新审查，不同版本不混数、不做同版本换字节。I3仍UAC取消exit231、异步未答不重发，95/19不代真实native；仍18/20余I3/M2，最终统一冻结全量/终审/EXE未做。

最新容量证据D65.025GiB/C约107，WSL承载D:\WSL；旧79GiB只历史。60reserve、D≤62停新临时写、单根单大阶段、30s监测、精确清理继续执行，大包未启。按已授权tests-first阶段绿后继续，全部修改完成再最终fullgreen/终审；本页不扩大真实账号/发送/旧队列/UAC/系统根/签名部署权限，无commit/push。下方按日期/阶段保留历史。

---

## 2026-11-03 当前第二批：期限映射收口中，18/20，I3/M2未放行

安琳，继续已授权tests-first逐阶段绿后推进；最终统一冻结full green、独立终审及EXE仍未做。当前main / HEAD `d46403222eba27b49514d43c289ae16e34e56291`加多批dirty，Franklin源码在途。消息按会话→账号→普通全局、NULL继承，critical/显式cleanup cap另算；本轮新command字段映射按原created_at及独立commands_days，不以执行expires终结正文或UNKNOWN。host68/相关1012仅当次快照；新command3门仍2RED1控制绿，capture传输2/共享媒体3未闭合，见[最新进度](docs/implementation/2026-11-02-remediation-progress.md)与[合同§9](docs/implementation/2026-11-02-remediation-contract.md#retention)。

当前vendor唯一2.2.17，74920B，SHA `aa008c1f17117bee656584bebf322e1227ff1f9b5f5ef6763378d69055f94983`；Planck外41/zip内104及真实spawn18模块同源绿，shared2604仅runtime相关范围，分列不累计，旧.16失败候选保历史。不把这些证据套到当前在途QTrade全部源码。

I3 candidate02同源协议95/ACL19绿；[真实管理员小根启动](.codex/implementation-20261102/main-I3-native-admin01.md)正常gsudo后UAC取消，exit231 / `Error: The operation was canceled by the user.`，无结果、保护根不存在。异步重试问题未获答复，不得再发UAC，不记native通过。磁盘60GiB/35GiB/单根单阶段/30s监测及真实TestDrive、系统根、签名部署边界保持；无commit/push、真实发送或旧队列授权扩张。本席文档门后冻结返回；下方均保留历史快照。

---

## 2026-11-03 当前：18/20 源码阶段，I3/M2 未闭合，未放行

安琳，继续已授权 tests-first：各阶段独立红→实现→验证，绿后继续；所有修改完成后统一冻结、full green 与独立终审才放行。当前仍 main / HEAD `d46403222eba27b49514d43c289ae16e34e56291` 加多批 dirty；最终冻结全量/终审/新包尚未开始。详见[最新进度](docs/implementation/2026-11-02-remediation-progress.md)和[合同 §6.3/§9](docs/implementation/2026-11-02-remediation-contract.md)。

I3 candidate02 父 ACL19/保护213绿已冻结，target父只读安全谓词与source/candidate严格RootACL分开；旧candidate01协议95不能套用，Raman同源协议/native待独立签收。keyless四源新17绿；旧90的86绿4元表分类阻断保留，Epicurus新落盘分类/provenance组103绿仅源码范围。capture32只覆盖capture.sqlite3，传输publication.sqlite3新2 RED及host/retired接线仍待，M2未闭合。vendor已集成候选2.2.16（74914B，SHA见进度页），旧.15精确备份删除；18成员同当次shared源，Planck独立实物验收待执行。shared源码全量已启动但本页不预判；组间数字不累加。

最近只读容量C107.23/D79.03GiB，WSL承载D:\WSL，base已只读核hash；[预检记录](.codex/implementation-20261102/build-preflight-notes.md)不代表可直接开包。保C/D各60GiB reserve、全峰35GiB、单根单大阶段、30s监测、精确清理；旧包与已清构建根不当当前入口。真实小根只限获准隔离TestDrive，不写ProgramData，不扩大签名/部署/真实发送/旧队列/重启权限；无commit/push或大包。本席文档完成即冻结返回，产品/测试owner保持独立。

---

## 2026-11-02 当前：R6-120 统一整改实施中，18/20 源码阶段通过，未放行

安琳，已授权 tests-first：每阶段独立 RED→实施→验证，GREEN 后继续；所有修改完成后统一冻结源码/依赖、最终 full green 与独立终审后才放行。当前 main / HEAD `d46403222eba27b49514d43c289ae16e34e56291` 加多批 dirty；余 I3/M2，以及最终全量/终审/新包。阶段证据、未验边界与后续门见[可携带进度](docs/implementation/2026-11-02-remediation-progress.md)，行为仍按[R6-120 合同](docs/implementation/2026-11-02-remediation-contract.md)。

vendor 当前唯一 shared runtime 为 2.2.15，B6 candidate03 独验外层41/内部70分列，旧2.2.14只属候选且保留当时语义阻断。I1/I2活源码主控213绿；I3仅Nt同句柄原语5门通过、产品未完成，M2仍未闭合。W1额外终态句柄独验进行中；各组不相加，B7 731仍待最终统一重跑。原B5 18源同源只绑定其旧冻结，不套当前共享工作树。

本轮未构建大包。硬门：C/D 每卷 60 GiB reserve、全峰 35 GiB、单根/单大阶段、30 秒监测、精确清理；少量测试/小 wheel 证据可保留。无 commit/push、真装、真实发送、旧队列或系统重启授权扩张；遵循[配置保护机制](.codex/CONFIG_CHANGE_GUARD.md)。下方 2026-10-30/2026-10-13 等记录保持历史，不代表本轮产物、完成或执行指令。

---

## 2026-10-30 当前：QTrade 1.0.7 已交付，精确清理完成

最终 [source 复核](outputs/windows-im-release-20261030/final-source-check.json)：**1536 个文件、0 漂移**；代码、包、交付与清理均完成。

安琳，兼容修复 R6-119、本地回归/独验及最终静态实物验货已完成；完整 EXE 已复制桌面并重算 SHA，清理回执 success。当前基线为 `main` / HEAD `402e5a5c8b35cf12a27ea25b937503bd8c041ee8` 加既有 dirty，未提交/推送；最终 source-freeze 指纹 `afbd3e900584cd0d6417d62c41d4526735b13e170069ba4af078d08ee6fc1668`（1536 files），不以 HEAD 代替实际产品字节。

- 包：`C:\Users\anlin\Desktop\QTrade-1.0.7-20261030\QTrade-Setup-1.0.7.exe`，2,602,028,472 bytes；SHA256 **`7efd61d9358493b0e2ac7500949c702cb0d8b9f971c32818fc37382afff4265f`**。
- 最终静态 **ACCEPT_STATIC_PACKAGE**（session22095/exit0），3391 manifest、1437 rootfs绑定/26依赖、native/console同源、27签名/时间戳及篡改拒绝；Pester **1018 passed/0 failed/0 skipped**，Agent4296、WinAgent1572、Console690/typecheck0/lint0errors37既有warnings、PW44、归档65分别通过，不累加重叠数。
- 清理：20,860,932,539 bytes/70,015 files，29个精确登记根（含W/L两构建根）无剩余；逐ID --no-prune删除15个本轮label镜像，共享base ID不变，无全局prune/现役stop；未WSL shutdown或虚拟盘压缩，旧共享缓存/运行账号/其他项目未动。
- 磁盘：475次采样最低C/D **95.774/102.265 GiB**；最终 **109.279/101.982 GiB**（最终D更低，分列），均高于60GiB；测量峰值 **23.292 GiB**，加桌面副本保守上界 **约25.716 GiB** <35GiB，旧候选9.94GB单独清理不计同时峰值；payload8GiB、单工作根、7z两线程与先预算监测/定点清理继续遵守。

支持目标为x64 Win10≥19044/Win11，至少8GiB内存；16GiB磁盘仅预检入口、不等于峰值；需管理员/硬件虚拟化/允许WSL自定义kernel。首次设置自己的网关和认证，不带现场秘密；不支持原地保留升级，旧安装清空须确认。**真实安装、重启及账号业务仍未验；自签根未受系统信任（0x800B0109），未改信任库。**

证据仅读 E=`outputs/windows-im-release-20261030`；W/L构建根已删，勿访问重跑。见[最终交付/清理记录](outputs/windows-im-release-20261030/DELIVERY.md)、[整改报告](docs/reviews/2026-10-30-windows-compatibility-remediation.md)及[文档核验](outputs/windows-im-release-20261030/final-docs-verification.json)。保留桌面EXE/SHA256/公共CER/README、源码vendor固定输入和小证据/原字节备份；本次HANDOFF修改前原字节存 `outputs/windows-im-release-20261030/final-docs-before/HANDOFF.md`。

本席文档回写完成，主控再按 `delivered-readme-before-final.json` 旧hash原子同步桌面README；这一步尚未由本席执行。后续现场验收依授权另行安排，接手仍先核实际状态和[配置变更保护机制](.codex/CONFIG_CHANGE_GUARD.md)。下方历史记录原样保留，不作为当前待办或当前包身份。

---

## 2026-10-15 当前：机器无关启动与打包

最新已提交基线为 f87304b。本轮说明见 [可移植性记录](docs/reviews/2026-10-15-portability.md)。STS/OSS 由另一工作流并行修改，不覆盖、不宣称已经联合验收。当前没有本轮完整安装 EXE 的跨机器验收结论；下方旧暂停、版本和测试数字均为历史，不作为当前指令。

---

> **2026-10-14 最新：真实微信启动暴露新增端口守卫回归，按安琳要求仅诊断/方案、待确认，暂停后续产品修改、部署及总装。**同版源码全量与当时源码终审通过记录保留；新版已在 QTrade-E2E 部署，90 秒真实只读联动证明 H02/H03 恢复、磁盘容量正常且无新增可见黑框。但 5030 无监听时短探针返回 10035，被误报“占用”，key 又错误继承 server 的 HTTP 端口检查；wx03 已 stopped、未起 hook。1.0.3 组件及 3356 份载荷已准备，**总安装 EXE 尚未生成/未交付**。先读 [最新交接](docs/handoffs/2026-10-13-health-wechat-fix.md)及[待确认方案](docs/reviews/2026-10-14-wechat-port-guard-remediation-plan.md)；旧 1.0.2 交付历史保留，MQ skipped，不自动重登微信。

> **2026-10-13 最新：健康告警、微信取钥与磁盘监控修复已获批准，实施/独立验收进行中，尚未重交包。**现场 H02/H03 为重启后历史 firing 未结束；本地 chatlog 资产漏部署且向导漏处理失败终态；磁盘采集在 systemd 下依赖 Windows 交互环境而失败。已登记 R6-105～107，Windows 原生卷探针已取到真实容量，运行接口和新版桌面仍待更新验收。先读 [本轮修复交接](docs/handoffs/2026-10-13-health-wechat-fix.md)，保留下方 r2 已交付历史；MQ skipped，不宣称本轮全绿或零回归。

> **2026-10-13 最终：r2 独立包验有限范围 PASS，可交付受控安装验收的内部测试包。**桌面交付目录 `C:\Users\anlin\Desktop\QTrade-1.0.2-20261013`；EXE 2,598,056,832字节，SHA256 `98ec27e99065dcecaf732b68f4e4778cda23193d6d6fca0e8cb54df5a7e26d68`。ARTIFACT-01 CLOSED，无包级阻断；同包SFX欢迎/取消53.30s通过，SCM不变、正式Root不存在。完整真装/真实账号/MQ未验，MQ skipped；内部自签根未信任，H03/recover仍open。安装共享WSL内核切换可能中断其他WSL/Docker Desktop并要求重启，不宣称任意机器或全域0回归。见 [最终交接](docs/handoffs/2026-10-13-portable-installer.md)。

> **2026-10-13 当前：r2 全流程总装成功，独立验货/SFX冒烟进行中，尚未交付。**包2,598,056,832字节，SHA256 `98ec27e99065dcecaf732b68f4e4778cda23193d6d6fca0e8cb54df5a7e26d68`；公开交付README已准备但保留待验状态。旧ed6e5e包继续REJECT，计划桌面交付目录须等全部验收通过再移动。详见 [安装交接](docs/handoffs/2026-10-13-portable-installer.md)。MQ skipped、自签信任边界、H03/recover待办及完整真装/真实账号未验保持。

> **2026-10-13 最新：首候选因构建来源元数据 REJECT，r8 修复通过，新包 out-r2 重签压缩中。**旧 `ed6e5e…` 虽完成73.31s SFX启动/取消仍不得交付；两spec过滤后组件ACCEPT/终审APPROVE，双平台各874。r8本地412文件更新、90.03s无新增可见黑框、12次健康全true跨probe6→7；WS在关闭告警遮罩后人工重连稳定10s，初次失败留档。新包仍待验货，MQ skipped、自签根未获本机信任，真装/真实账号和H03/recover差异仍未闭环。见 [最新安装交接](docs/handoffs/2026-10-13-portable-installer.md)与 [运行交接](docs/handoffs/2026-10-13-local-runtime-e2e.md)。

> **2026-10-13 当前：Docker 排序根因已修，r4 rootfs 验收通过，最终包 7z 压缩中。**仅改单 unit 消除隐式 basic/socket 环；r4 SHA `05620504…99890de1`，独立排序 10 项及冷归档/关联 57 项通过、终审 APPROVE。WA 停启本轮 qtrade 后 12 次健康均 dockerd=true，WS 手动重连稳定恢复。H03 自动重启及初启账号 recover 重试仍列开放；MQ skipped，最终签名包尚未生成。见 [最新运行交接](docs/handoffs/2026-10-13-local-runtime-e2e.md)与 [安装交接](docs/handoffs/2026-10-13-portable-installer.md)。下方 r7 首轮 false 为修复前历史。

> **2026-10-13 r7 最新检查点：安装器终审 APPROVE、COM 可移植性 ACCEPT；真实 Docker 健康仍待修复。**r7 已部署 413 文件，90.08s 持续运行/无新增可见黑框；但后续 12 次 health 均 dockerd=false（HTTP 200、WA 在线），不能沿用下方 r5 绿灯。COM 双平台各 852 项，载荷 ADB 三件套统一 37.0.1；见 [运行交接](docs/handoffs/2026-10-13-local-runtime-e2e.md)及 [安装交接](docs/handoffs/2026-10-13-portable-installer.md)。MQ skipped 不等于通过，最终签名包尚未总装。

> **2026-10-13 最新状态：本地桌面/服务联动已在限定范围通过，继续安装器整改与打包。**r5 连续 180.09s 在线且未采样到新增可见黑框，显式停止 WSL 后 131.16s 未复活，8 页稳定复验无页面错误；rootfs r3 冷归档 39 项通过。安琳已明确“跳过 MQ 认证测试”，真实 MQ 不再作为本轮打包前置，既有失败不改成通过。最新总安装包尚未生成，真实账号与完整 SFX 安装未覆盖；先读 [本地运行 E2E 交接](docs/handoffs/2026-10-13-local-runtime-e2e.md)及 §3k。

> **2026-10-13 早期发布快照（MQ 前置已由上方新决定取消）：**安琳采用“核归属后清空重装”，撤回复杂保留升级；R6-101～104 的其余合同保持。STS 地址与两钥由管理员页面填写并保存 Vault，包不带现场认证值。下方早期 401 与暂停记录仅保留历史；当前继续剩余安装器整改、总装与独立验收，不能把跳过测试写成已认证或包已交付。

> **2026-10-08 最终整合当前入口：**安琳已确认前端全部重改完成，原等待 UI 状态解除。已找回 HyperV-Exchange 安装报告并按当前源码修复，正式口径合入 R6-80/81/82/83；统一目录迁移、最终全量回归与独立验收仍在进行。先读 [本轮阶段交接](docs/handoffs/2026-10-08-final-integration.md)及下方 §3h。旧“嵌套 WSL 完全不能启动”仅为历史判断，已被 10 月 8 日完整 WSL 启动成功证据替代；真实 kcheck/切内核/真装仍未验证。

> **2026-10-08 21:01 UI 最新补充：**本 UI 工作流已完成首页细化并更新同一私有 Sites 预览，见 §3g。保留下方关机交接的真实账号、联调和目录迁移开放项；UI 源码与示例预览更新不等于这些事项已完成，不自动重载服务或启动真实账号。

> **2026-10-08 关机前最新入口：**先读 [阶段总结](docs/handoffs/2026-10-08-stage-summary.md)与下方 §3f。等待另一客户端UI明确交付后再做API对齐、联调和正式目录迁移；§3e的UI工作及更早快照均保留，不据旧测试数字宣布当前通过。现行规范以 `AGENTS.md` 与安琳当前指令为准。

> 🔴 协作头等规范:**所有思考与交流一律中文,每次回复称呼「安琳」**(见 `CLAUDE.md`)。
> 这是**任何机器上的第一入口**。细节都在指针后面,本文件只说「这是什么 / 怎么接上 / 现在卡在哪 / 下一步做什么」。

---

## 1. 这个仓库是什么

QTrade「**redroid 多实例 IM 控制台 + 统一 RPA**」项目的**设计文档 + 全部代码**。
一句话:给交易/资金团队做的多通道 IM 自动化控制台——**一个 Windows 单 EXE 离线安装** → WSL2 + 自编 binder 内核 + redroid(Docker 里的 Android 11)跑**企点 / QQ**、Windows 侧跑**微信 PC**,统一 RPA 收发消息、邮件摆渡驱动、多账号管理。

**阶段**:已离开设计阶段,**全部部件都已编码,正在做端到端验证与出包**。分支 `claude/lucid-dijkstra-uu5max`,**未合 `main`**。

## 2. 目录地图(每个目录一句话 + 它的细节在哪)

| 目录 / 文件 | 一句话 | 细节看 |
|---|---|---|
| `docs/` | **唯一真值**:`00` 基线 + `01~06` 六册 + `07` 配置总表 + `check-truth-tables.py` 真值表对账器(改文档后必跑,须 exit 0)。裁决表在 `00` §15g,当前主树已承接 **R6-80 网络/S4、R6-81 最终 UI、R6-82 安装器、R6-83 QQ**，验证范围见 §3h | `docs/00-共享基线与口径.md` §14/§15~§15g |
| `src/qtrade_agent/` | **Agent**(WSL 侧 systemd 服务):store / 企点读库 / 总线 + 安全闸 / scheduler / api(FastAPI + WS)/ runtime(docker·adb)/ pool / 账号生命周期 / 健康循环 / WinAgent 客户端 / mail / QQ / 微信 / 横切基础设施 | SKILL §5「代码现状总表」 |
| `winagent/` | **WinAgent**:服务 + 会话代理两进程、`/wa/v1` 全量、Vault(DPAPI)、monitor/netprobe/power、IPC、wslctl、installer_ops、wechat;PyInstaller 打包 | `winagent/README.md` |
| `console/` | **Electron + Vue3 控制台**(`docs/01` 全册);仓库里**不装 `node_modules`** | `console/README.md` |
| `installer/` | **单 EXE 安装器**:`engine/`(Inno Setup 6 + 17 个 PowerShell 模块)、`sfx-stub/`(自编 SFX 存根 `QTradeSD.sfx`)、`rootfs/`(发行版镜像构建)、`signing/`(代码签名,自签名阶段)、`build/`(载荷收集 + 总装)、`out/`(产物) | `installer/build/README.md`、`installer/rootfs/README.md`、`installer/sfx-stub/README.md` |
| `fieldtest/` | **真机验收**:`真机验收手册.md`(A~I 九组 51 条)、`collect-evidence.ps1`(只读取证)、`vm-lab/`(本机 Hyper-V 测试虚拟机脚本) | `fieldtest/vm-lab/README.md` |
| `tests/` | 开发者测试 + `tests/acceptance/`(独立验收,只读规格撰写)+ **`tests/e2e/`**(控制台 ↔ 真 Agent 联调与 66 端点形状对账) | SKILL §5 |
| `.claude/skills/qtrade-redroid-resume/` | **断点续接 skill**(接手的主文档)+ `reference/` 五份快照 | `SKILL.md` |
| `CLAUDE.md` | 项目级规范:中文头等规范、多 agent 编排纪律、禁区 | — |

> ⚠️ 原机上还有一份更细的记录:`.omc/handoffs/*.md`(约 40 份逐 agent 交接)。它**被 git 忽略、不随仓库走** ——
> 接手**必需**的信息已经写进 `SKILL.md` / 本文件 / `README.md` / `CLAUDE.md`;`.omc/handoffs/` 只在原机上查证细节时才用得着。

## 3. 接手第一步(任何机器)

1. **先只读检查**:核 cwd、`git status --short --branch`、HEAD和在途任务，读 `AGENTS.md`、本文件最新节及项目skill。原“先fetch/pull再读skill”要求自2026-10-08废止；不自动fetch/pull/检出/快进，不覆盖并行编辑。
2. **按当前任务选择验证，接手不自动全跑或启动服务**。下列命令/数字保留为2026-09-21历史入口，先核路径、假后端及授权范围；本次关机收尾不运行这些业务测试：

   ```bash
   ~/.venvs/qtrade/bin/python -m pytest -q                      # 仓库根,约 5 分钟
   cd winagent && ~/.venvs/qtrade/bin/python -m pytest -q       # WinAgent
   ~/.venvs/qtrade/bin/python -m pytest -q installer/tests      # 安装器规格对账
   cd docs && python3 check-truth-tables.py                     # 文档真值表,须 exit 0
   # 控制台(仓库里不装 node_modules):
   rsync -a --exclude node_modules --exclude dist console/ ~/work/qtrade-build/console/
   cd ~/work/qtrade-build/console && npm test
   ```

   | 命令 | 2026-09-21 07:20~07:23 CST 实跑 |
   |---|---|
   | 根 `pytest -q` | **2136 passed** |
   | `winagent` `pytest -q` | **329 passed**(真 Windows 上同样 329) |
   | `installer/tests` | **122 passed**(另有 Windows 侧 Pester 633,须在 Windows 跑 `installer/tests/run-pester.ps1`) |
   | `docs/check-truth-tables.py` | **exit 0** |
   | `console` `npm test` | **151 passed** |

   > 系统 python 没装 pytest,必须用 `~/.venvs/qtrade/bin/python`(uv 建的 venv,**没有 pip 模块**;打 wheel 用 `/usr/bin/python3 -m pip wheel`)。

3. **读 `.agents/skills/qtrade-redroid-resume/SKILL.md` 与 `.codex/PROJECT_CONTEXT.md` 的最新交接**；原 `.claude/` skill仅作历史追溯，不覆盖当前规范；
   再按你这批要动的东西读对应规格段落与 `reference/e2e-lessons-2026-09-21.md`。

## 3b. 🔴 2026-09-21 23:45 交接快照(带签名正式包已出、独立校验通过;下文 §4~§6 已同步到同一时点)

> 更细的版本在原机 `.omc/handoffs/team-lead-status.md`(git 忽略、不随仓库走)。本节是它的可携带摘要。

**现状一句话**:**带签名的正式包已出并经独立校验「通过」**,下一步是真机装验证(要安琳定时机:重启主机启用 Hyper-V + 提供另一台物理机)。HEAD 见 `git log`(本节写入时产品侧最后一个提交 = `801a52d`,其后只有文档提交),工作区干净、已全部 push。

**正式包**:`installer/out/QTrade-Setup-1.0.0.exe`(`installer/out/` 被 git 忽略,只在原机)—— **2,259,695,672 B**,sha256 **`d10f46b7b7a1708914ef1951ca3f189efe4760b09e4047c56041e822aacc504c`**;Authenticode 自签名,指纹 `E36AFD96A801DD666F953AC8E3B3C992AB8CD60E`(`CN=QTrade Internal Code Signing, O=QTrade`,2029-09-21 到期,带 DigiCert 时间戳;目标机须先按 `fieldtest/真机验收手册.md` §1.4 导入证书)。包内 `install/manifest.json` sha256 `0c444a2d…fa13f7f7`(`lightweight=false`、`missing` 空、13 项载荷 + 引擎)。⚠️ 同目录留着作废旧包 `*.void-20260921-0306`(凌晨 03:06 未签名那版,装上必起不来),**分发前按 sha256 核对,别拷错**。**这个包至今没在任何机器上运行过。**

**包里装的是什么(全部溯源闭环,独立校验方自己重算过)**:
| 载荷 | 来源 / 指纹 |
|---|---|
| rootfs.tar | 2,171,043,840 B,sha256 `732d1169…137a9fc3`(第四次重建;依赖锁 + 两处 `--only-binary=:all:` + 构建期逐包 wheel 断言 + pip 钉 26.2.1) |
| Agent wheel | 506,656 B,`d28efc15…fefbb9de3`(源码 = 冻结点 `c7d48d9`,之后 `src/` 无改动) |
| WinAgent svc / user | 冻结代码重打(内置 pytest 门 329 passed);出包时在预签副本上覆盖重签 ⇒ 包内 sha256 = `7fbc363a…` / `a6f0ca2a…`,剥签名块后与产物根原件 `ED9C0685…` / `7E16E37B…` 逐字节相同 |
| 控制台 | 冻结代码重打(`console/` 最后提交 `f06de76`;单测 234 + typecheck + lint 全绿);`app.asar` = `fde6df63…`,主 exe 剥签名后 = `8e9d7a04…` |
| 安装引擎 | 19 个 ps1/psm1 剥签名后与 HEAD `installer/engine/**` 逐字一致 |

**本段(19:50~23:45)做了什么**:①WinAgent 两 exe 重打 + 签名;②发现交接漏项——产物根的控制台载荷是 01:56 旧件、其后 11 个 console 提交没进包 ⇒ 重打;③新 rootfs 独立复测三轮:第三轮揪出 **E3-1**(锁同时登记 wheel+sdist hash,wheel hash 坏了 pip 静默退回 sdist 联网现编)→ 修(`0c621f0`)→ 第四轮揪出 **E4-1**(websockets 有两个可用 wheel,平台版 hash 坏了静默改装纯 Python 版)→ 按「类」修(`801a52d`:`wheels.expected` + `verify-wheels.py` 构建期断言,顺带 E3-O1 钉 pip)→ **第五轮通过**(对断言做了 27 个定点篡改全部拦下);④真机验收手册补 §1.4「先导入证书」(`95603a7`)并回填 §1.1 签名包数值;⑤出带签名正式包 + 独立校验(8 项全过)。

**接下来(都要安琳定时机 / 给资源,任何 agent 不得自行执行)**:
1. **重启主机启用 Hyper-V**(`fieldtest/vm-lab/01-启用HyperV.ps1`,先 `-WhatIfOnly`;重启会中断 WSL 内全部 13 个容器、企点登录态、qb 行情采集;网络异常立即 `01b-撤销HyperV.ps1`)→ 建虚拟机 / 装 Win11 / 打 `clean-baseline` 检查点(`02`/`02b`/`03`)。
2. **真机装验证**:`fieldtest/真机验收手册.md` A~I 九组 51 条,另一台物理机为主 + 本机虚拟机为辅。**未经安琳同意不运行安装 EXE。**
3. 验完再谈:分支合 `main`、要不要回给 cursor 做第九轮评审。

**攒着没做的(不阻塞真机验证)**:
- rootfs 线:E3-O2(janitor 单元无 `StartLimit*`,涉及规格待裁)、E5-O1(断言失败消息 sha 只显示前 12 位)、E5-O2(同名 dist-info 多份时取最后一份)、apt 层与 `FROM ubuntu:22.04` 未钉版本 / digest、Agent 本体 wheel 无 hash 安装(靠 `contents.json` 登记)。
- 打包线:`winagent/build/build.ps1` 签名步调裸 `signtool`(不在 PATH 时必败,应复用 `Find-QtSignTool`);manifest 对 `winagent/app/*`、`console/*` 是通配条目、无单文件 sha256 ⇒ 安装期无法按 manifest 复核这两个目录(V3-4);包内 `winagent/python/site-packages/bin` 有两个同名未签名的 pip 启动器(V3-2,引擎不用);控制台 `npm audit` 19 条依赖告警;控制台仍用默认 Electron 图标。
- 文档 01 侧登记、待实现项(企点名称列 UTF-16 异或解密等)、待安琳裁的几条(#95 / #42 / R6-60 f / #88 / 磁盘门槛)、前端连带 —— 原样沿用上一版快照,见 `.omc/handoffs/team-lead-status.md` §5。
- 产物根 `rootfs\out\` 攒了 5 份旧 rootfs tar(各约 2.1 GB)、`winagent\dist\*.old-20260921`、`console\release\win-unpacked.old-20260921`、构建副本 `~/work/qtrade-build/console-pack-2/` —— 删不删由安琳定。

**新增工作纪律**(已入项目记忆):🔴 **绝不 `cd` 进会被打包收集的目录**(`installer/out/**`、`winagent/dist/**`、`console/release/**`、产物根)——本机 OMC 钩子会在当前目录写 `.omc/state/…`,被通配收集带进安装包(本段出包第一轮因此作废重跑);一律绝对路径,出包后的校验必须含「包内与 stage 零 `.omc`」。实现方的自检脚本不能当结论(第三批自检 `docker exec` 缺 `-i` ⇒ heredoc 检查空跑恒通过,靠独立复测兜住)⇒ 每条检查都要有「确实执行了」的证据。其余沿用:发给忙碌 agent 的消息要等它这轮结束才到;收尾只 `kill <自己 PID>`、禁 `pkill`/`killall`;删目录前 `git ls-files`;复跑用独占副本;只按精确路径 `git add`;打 wheel / 全量前 `rm -rf build/` + 清杂散 `.omc/`。安琳直接带的羿珩行情采集 + 企点只读监控两条线不在安装包关键路径、已收口。

## 3c. 🔴 2026-09-26 15:30 交接快照(cursor 联调提交经评审+两轮返修+两轮独立验收后已推送;**正式包未重出**)

**现状一句话**:开发分支 `claude/lucid-dijkstra-uu5max` 已推到 `47b16cb`(11 个提交:cursor 的联调提交 `c86a670` + 10 个修复/返修);第二轮独立验收 **ACCEPT**、五套检查全绿;**但 9/21 的正式包没有重出**——包里还是旧引擎/旧代码,真装验证要等重出重签。

**这批改了什么(评审编号见 `.omc/handoffs/review-bcda8e6-2026-09-26.md`,原机 git 忽略)**:
- 引擎(installer/engine):首个步骤前引擎脚本落盘(`dontcopy`+`ExtractTemporaryFile` 到 `{tmp}\qte`)、向导页不再展开 `{app}`、`RunStep` 不阻塞界面且可取消、告知页 `wsl --list` 3 s 超时 + `WSL_UTF8`、内核失败文案看回滚结果、dmesg 在注销 kcheck 前抓、`.cmd` 全 ASCII、`AppName=QTrade`、`JsonStr` 反转义;**新增 ISCC 编译门 + `[Code]` 保留字守卫**(`installer/tests/test_engine_iss_compile.py`)。
- Agent(src/qtrade_agent):画面流执行体 = **scrcpy-server 4.1**(`screen_scrcpy.py`:先连视频/控制两条 socket 再读头、4 字节 codec id + 12 字节 session 包、SESSION/CONFIG/KEY = bit63/62/61、touch/scroll/key/text 直写控制 socket 不经 shell、scroll ÷16、断线/换档/#101 重建并发 `{type:'restart'}`);删 cursor 的企点登录假升级;`rotate` 控制帧删;#35 REST 兜底 `shlex.quote` + 规格外字段 `duration_ms`;contacts 端点异步化。
- WinAgent:`serve(allow_sid=)` 三处签名同步(4 个测试文件挂死的根因)、磁盘检查走 `SysBackend.path_exists`、`host_snapshot` 首轮不回 0、Windows `SO_EXCLUSIVEADDRUSE` + WSL 地址缺失不阻断启动并周期补绑、`UserAgentLink` 可停。
- 控制台:恢复硬解→软解→静态预览三档、最小化暂停、`setPointerCapture` + down/move/up 原样透传(长按 = 不发)、SPS 变化重配、解码背压、vue-tsc 归零、浏览器调试 README(`QT_DEV_TOKEN=… npx vite`)。
- vm-lab 脚本:`$ProgressPreference`、`$PSScriptRoot` 兜底、文案/编号。

**验收数字(第二轮,验收方副本实跑)**:Agent+installer pytest 2526 / winagent 515 / console vitest 289 + tsc 0 / Pester 655(4 跳 = SfxStub 缺二进制)/ ISCC `Successful compile`。

**待安琳裁决(合成一批 R6-69~,文档方回写 + `check-truth-tables.py`)**:①N1:scrcpy 4.1 视频线程一结束整个 server 退出,A.2「暂停断视频留控制」做不到 → 改语义或接受断连自愈;②01 §2.7.4 丢帧阈值 3 vs 代码 6;③#101 真重建推翻 R6-58(ai);④#34 注入级别 R vs W;⑤安装取消退出码 10 撞「停车等用户」→ 新码;⑥补登:01 元素表删 rotate、#35 `duration_ms`、配置键 `scrcpy_server_path/_version`、`GET /accounts/{id}/contacts`;⑦可接受:微信盘不存在只 warn、删假升级后手动登完仍须走 #12。

**真机才能验(全卡在 `qtrade-redroid` 未拉起,安琳自己 `up.sh` 后先 `scrcpy -s 127.0.0.1:5555 --max-size 720` 验编码器)**:两条 socket 实际顺序与 session 包、N1 实证、滚轮距离、触控坐标、中文输入(scrcpy text 打不出中文,走 ADBKeyboard)、静止画面 10 s 是否误触发 H07 重建、安装器运行期(取消/重绘/内核失败文案,内核切换只能物理机)、WinAgent 独占绑定与补绑。**本机 Hyper-V 虚拟机里 WSL2 起不来**(原装内核也超时,见 `.omc/handoffs/vm-rehearsal-2026-09-22.md`),只能验 KERNEL_SWITCH 之前的步骤。

**编排纪律新增**:worktree 隔离派工的三个坑(起点是旧提交要 reset、写不了主树 `.omc`、跑不了 powershell/ISCC)见记忆 `agent-worktree-gotchas`;合并用 cherry-pick。`qb_tap.user.js`(与本项目无关)已从提交剔除并 gitignore。

**2026-09-26 晚补记(scrcpy 三、四轮返修 + 真机实证,已推送)**:安琳指令拉起 `qtrade-redroid`(`up.sh`,10 s 就绪,serial `emulator-5554`),总控用随包 4.1 server 跑真机探针 + 真 Agent `ScrcpyBackend` 端到端冒烟,全部通过:`app_process` 拉起、`OMX.google.h264.encoder`、连接顺序(先连齐两条 socket 再读头)、12 字节 session 无载荷、首关键帧 8 ms、touch/scroll/key/text 注入生效、pause 0 帧、`RESET_VIDEO`→关键帧 63 ms、第二订阅者 3 s 内出画、close 后 5 s 拆 forward、server 退出。真机才发现的三条已修(r3/r4,独立验收 ACCEPT):静止画面 0 帧是正常(健康判据改为进程/socket 存活)、`i-frame-interval` 无效(新观看者/resume 用 `TYPE_RESET_VIDEO`=17)、慢客户端 RESET 风暴(2 s 节流 + 队列上限 + 连续掉队摘下发 restart + 发帧 5 s 超时 1011)。N1 坐实:断视频 socket 即 server 退出 ⇒ 暂停按「只停转发、socket 不动、resume 发 RESET」实现,**A.2 仍待安琳裁决**。新增待登记:关闭码 1011、`[adapters.qidian]` 4 个新键(节流/掉队/key_wait)。细节:`.omc/handoffs/realdevice-scrcpy41-2026-09-26.md`、`accept-r3/r4-*.md`。探针触摸曾落在桌面搜索框(企点未在前台),已按 BACK 恢复桌面;scrcpy text 注入丢首字符,中文一律走 ADBKeyboard。

**2026-09-26 深夜补记(九项裁决落地 + H07 告警,已推送)**:安琳当晚定了 **R6-69~R6-77**(A.2 暂停 = 只停转发不断 socket/resume 发 RESET_VIDEO;01 §2.7.4 丢帧阈值 6;#101 真重建覆盖 R6-58(ai);#34 注入提到 **W** 级(R 令牌注入 ⇒ 审计 `ws_rejected` ⇒ 关闭码 **4403**,控制台转只读不自动重连);安装取消退出码 **11 `E_INSTALL_CANCELLED`**;发帧超时关闭码 **4408**;#35 `duration_ms`;`[adapters.qidian]` 六个 scrcpy_* 键与 `GET /accounts/{id}/contacts`(#3b)登记;01 元素表删 rotate、加只读横幅/按钮),文档方回写 00/01/02/03/04/07/README/验收手册,对账脚本新增 ⑮ CROSS 8 条 + 「画面流健康旧判据」FORBIDDEN(改前备份全红);代码方落地三条 + 控制台 4403;随后按安琳裁决**补上 H07 告警接线**(`H07_SCRCPY_STALLED` warn/resolve,`/system/health` H07 三态;真机:杀 server 同刻 firing、+0.30 s resolve)。三轮独立验收(裁决批 ACCEPT;H07 批 REVISE×2 → ACCEPT:两次都是文档半改——引用了 worktree 内 SHA `870bdb4`、04 H07 行与 F-07 口径打架——**其中一次是总控代改文档所致,已记入记忆**)。数字:pytest 2556 / vitest 296 + tsc 0 / Pester 658 / ISCC 编过 / 对账 exit 0。真机另证:`forward --remove` 不打断已建立的流(A5-06 造故障改为杀 server)。遗留:G1 `main._attach_screen` 的 `alerts=` 接线无用例守护;00 R6-69 引 02 行号已偏(历史描述);SKILL §5 那条 NEGATION 收紧待办仍开着。**正式包仍未重出**。

## 3d. 🔴 2026-09-27 01:30 交接快照(**1.0.1 带签名正式包已出、独立校验两轮 → ACCEPT**;版本对齐本机)

**包身份**:`installer/out/QTrade-Setup-1.0.1.exe`(git 忽略,只在原机)—— **2,250,367,904 B**,sha256 **`4c93508df200c27396f5e24be2f318a0c954a0d74f057aa31f460c603a39326a`**,外壳签名指纹 `E36AFD96…D60E`(DigiCert 时间戳 2026-09-26T17:05:02Z),源码 **`0f7a7fb`**;包内引擎 1.0.1(VersionInfo/AppVersion/`package_version` 三处均 1.0.1);manifest 14 条、`lightweight=false`、`missing` 空。同目录旧件:`1.0.0.exe`(9/21,**作废**:引擎自报 1.0.0 + WinAgent exe 启动即崩)、`1.0.0.exe.void-20260921-0306`、`1.0.1.exe.void-20260927-r1`(第一轮,引擎版本错)——分发只认 `4c93508d…`。

**安琳定的对齐口径(2026-09-27)**:WSL 本体 MSI = **本机 2.5.9.0**(`C:\Windows\Installer\98b31.msi`,与 GitHub 官方 `wsl.2.5.9.0.x64.msi` sha256 逐字节相同 `ffc88065…`;替换 9/21 的 2.7.14);内核 `bzImage-6.6` `35a985bc…` = 本机现役 `bzImage.v4`;redroid `d1ca0815…`、napcat `2cc70b45…` = 本机 docker;scrcpy-server 4.1、platform-tools 37.0.1、发行版内 `docker.io` **不对齐本机**(Agent 按 4.1 协议实现且真机全绿;规格 §2.7.3 定 docker.io);包版本 1.0.1。

**载荷溯源(独立校验方逐项重算)**:rootfs.tar 2,171,279,360 B `7dc85006…`(ubuntu:22.04 基础镜像 digest `b8b6ee6a…` 与 9/21 相同;`--require-hashes`/`--only-binary`/wheel 逐包断言照常;基础镜像因代理 7890 失效由构建方直连拉取后 `docker load`,docker 配置未改)| Agent wheel `8c1532d3…`(HEAD `src/`,含 `screen_scrcpy.py`)| WinAgent svc/user 剥签名 `b2762218…`/`a27e5dad…`(**第三轮**才过:第一轮被平台用例挡、第二轮 exe 启动即崩)| 控制台 app.asar `5db066df…`、主 exe 剥签名 `14935289…`(含 4408/4403/只读模式)| 引擎 19 脚本剥签名 = HEAD。

**本轮揪出的三条潜伏缺陷(9/21 包也有,都已修入 `dda050e`~`0f7a7fb`)**:①WinAgent 两个 PyInstaller exe **启动即崩**(spec 把包内 `main_*.py` 当入口,相对导入失败;user 的 spec 还排除了 fastapi;venv 缺 `websockets`)→ 包外薄入口 `entry_*.py` + `--selfcheck` + build.ps1 冒烟门 [5/6] + pyproject 补 websockets + 守卫用例;②`.iss` `#define EngineVersion "1.0.0"` 无条件覆盖 `/D` 传入值 → `#ifndef` + 用例;③winagent 一条用例假定 POSIX socket 语义,真 Windows 上红 → 改平台无关。**教训(已进记忆 `exe-smoke-gate`)**:pytest/签名/sha 全绿都不证明产物能起,打包线必须对产物做最小执行。

**独立校验 11 项(`.omc/handoffs/verify-package-1.0.1-r2.md`)**:大小/sha/签名、三段切段 + `7z t`、全表零杂物、manifest 7 条 sha、版本对齐逐项对本机、引擎 20 文件零间隙、三 exe 剥签名、**从包内解出的 svc/user 真跑 `--help`/`--selfcheck` 退出码 0**、rootfs 抽件 sha、SHA256SUMS 17/17、B1 专项。遗留(非阻塞):通配条目无单文件 sha(老问题);svc `--help` GBK 输出;升级路径是否真走 upgrade、目标机导入证书后签名 Valid、安装器运行期行为 —— **全部要真机**。

**接下来**:①清理中间产物(安琳 2026-09-27 指令,清单先过目);②真机验收:先按验收手册 §1.4 导入证书,再按 §1.1 核 `4c93508d…`,本机 Hyper-V 虚拟机只能验到 KERNEL_SWITCH 之前(WSL2 在嵌套里起不来),内核切换及之后要物理机;③浏览器联调(拉 Agent + `QT_DEV_TOKEN=… npx vite`)前先只读核 Agent 启动对企点账号的副作用。

## 3e. 2026-10-08 账号中心与紫金 UI 升级交接(R6-81)

安琳本轮要求以 IM 账号为主体重排 `console/` 全部保留页面,并明确删除复杂低频配置及指令台。本轮以工作区源码为对象,分支仍为 `claude/lucid-dijkstra-uu5max`、HEAD `f25489a`;已有其它任务修改保留,原仓库没有提交/推送,未重出安装包。R6-80 留给在途目录拆分候选,本轮不占用该裁决。

- **当前布局**:首页/消息/日志/资源/环境五项主导航,账号与邮件二级入口;首页为五指标、企点/微信/QQ 三组账号与代码事实架构。统一紫 `#7547A8`、金黄 `#F2AD38`、玻璃分层与柔和光晕,有减少动态和无模糊支持降级。
- **简化范围**:删除指令台、工作流、邮件模板三页,旧路由分别重定向 `/dash`、`/dash`、`/set`;偏好仅桌面提醒、托盘、登录后自启与只读告知。账号详情按通道承接画面或 NapCat,复杂参数/端口/批量调试退役;邮件只收件/发件/待确认;环境只基本检查、受控维护。没有删除后端能力、权限、确认、审计或 R6-78 登录编排。
- **数据事实**:WSL 内存/CPU 读取既有 #77;Windows 宿主实测未采集,累计消息缺聚合接口,故显示 `—` 并说明。首页告警为当前活动集合,日志告警为本次会话集合,均不声称完整近 7 天历史;资源池/账号配额明示预算,不冒充实占。真实部署卷仍按 R6-79。SQLite/redroid/NapCat 无独立探针时架构显示未知。
- **核心链路**:消息保留实际账号/会话/时间/关键词/方向/类型查询、分页和导出,FTS 条件不被实时前插污染;日志保留系统/操作查询及明确范围的告警列表。消息/日志的本地时间输入经 `console/src/utils/datetime.ts` 转成带 `Z` 的 ISO UTC 后查询,分页/导出共用同一筛选值,避免浏览器与 WSL 时区不同造成偏移;这不改变 API。账号深链不在首页分页时按 ID 补取;详情画面明确点击才打开。重启/回滚和邮件危险确认沿原保护,Agent #84 仅补严格 `confirm is True` 到 WinAgent 的透传。
- **最终开发者验证(r5,2026-10-08 19:50 CST)**:在独占副本实际运行类型检查 exit 0、完整前端测试 **21 文件 / 381 passed**(2.83s)、`TZ=Asia/Shanghai` 新 UI 专项 **26/26**(含本地 15:00 → UTC 07:00Z、回显/清空/导出范围)、renderer 构建 exit 0(5.36s)。#84 假后端专项沿用本轮 r3 **7 passed / 33 deselected**(1.10s),源码与测试再次逐字节核对一致。87 文件 SHA 复核匹配,该时点主树与副本 src/tests/unit/docs 无漂移。日志和清单见 `.codex/ui-redesign-20261008/developer-validation.md` 最终 r5 节及 `developer-evidence/`;保留主 chunk 超过 500 kB、既有 Ant 浅挂载与 Python 弃用警告。r3/r4 较早数字不再作为最终结果。
- **独立浏览器验收 ACCEPT**:Windows Edge 隔离预览覆盖 13 条保留路由的 1440/1024/390 宽度、焦点/减少动态、消息/日志查询分页、三通道与列表外账号深链、取消零提交和独立 stub 确认参数。r3 共 **78 项,77 通过/1 失败**;唯一首次设置 1024 宽装饰光晕溢出由实现修复,最终增量 **7/7 通过**并关闭(另含消息/日志上海 19–20 点 → UTC 11–12 点带 Z)。各轮资源 SHA 前后稳定,真实业务网络/运维动作/页面异常均为 0。完整证据与未覆盖边界见 `.codex/ui-redesign-20261008/acceptance/acceptance-report.json`、`acceptance-report.md`,最终截图在 `acceptance/final-delta/`;该 ACCEPT 限隔离 UI,不外推真登录/视频或真实动作。
- **独立文档回写**:原字节备份、SHA、增量及记录在 `.codex/ui-redesign-20261008/documentation/`;`docs/` 下 `timeout 120s python3 check-truth-tables.py` 与 `git diff --check -- docs HANDOFF.md .codex/PROJECT_CONTEXT.md` 均 exit 0,保留 5 项既有 MIRROR 提示。testid 动态模板的文档登记已按原门对齐,没有修改质量门。
- **隔离与交付边界**:开发副本为 `/home/anlin/work/qtrade-build/ui-redesign-20261008/console`;浏览器预览使用示例 fixtures,与真实账户无连接,未执行真实外发、ADB、重启、内核回滚或安装程序。Sites 设计预览不代表真实桌面桥、三通道登录/视频或安装器已验收。正式 1.0.1 包与真装开放项仍按 §3d,本轮没有替代该包。
- **接续入口**:裁决和完整代码证据在 `.codex/ui-redesign-20261008/decision.md`、`evidence.md`、`architecture.json`;实现交接为同目录 `implementation-shell.md`、`implementation-account-env.md` 与 `implementation-mail-setup.md`;最终页面/元素对照在 `docs/01-控制台前端设计.md` §2.7/§4。接手先重新核进程、工作区和本轮验证报告,不能仅凭预览截图启动真实 Agent 或复跑安装/账号操作。

## 3f. 2026-10-08 关机前续接：等待最终UI，再联调与正式迁移

安琳最新指令优先：另一客户端仍在美化UI并删增功能，先等其明确交付，不覆盖其页面、不应用旧目录迁移清单、不重载联调服务。§3e的UI交接原文保留；完整可携带事实与证据入口见 [阶段总结](docs/handoffs/2026-10-08-stage-summary.md)。

- 正式仍为 `console/`、`src/`、`tests/`、`winagent/`；`frontend/backend`只在布局候选。R6-80网络/S4规格尚未写回主树，R6-81 UI已在主树，合并前统一核编号与语义。
- 新企点 `qd82 / 3007378246` 已真实登录并确认running，3条新入向/3WS/0重复及页面/接口/主库hash吻合；**16:27 WAIT_PASSWORD/协议页是历史，不再作为当前状态**。未外发，未改历史核查的实时游标。
- 网络/S4候选2626通过、独立APPROVE；布局3308通过/1失败后纯注释收口专项1通过、文档exit0，尚无修后全量。前端352仅旧候选；私有页面guard144项通过但未live部署，notice未ack导航与B13新QQ首次QR仍待做。
- 关机前运行根、端口/PID见总结，仅作快照；开机重核，不凭旧PID终止或自动恢复账号。旧 `3007373675` 与旧redroid保持禁区，NapCat A一次重启授权已消费，无外发授权。

## 3g. 2026-10-08 首页细化与固定侧栏交付(R6-81 同日补充)

安琳在 §3e 界面基础上明确要求固定左侧底部功能、去掉首页底部重复内存/磁盘卡、重排顶部指标并改进架构分区/连线。本批只承接该 UI 细化；分支仍为 `claude/lucid-dijkstra-uu5max`、HEAD `f25489a`，原仓库未提交/推送，未应用目录迁移或替换正式安装包。§3f 所列其它任务成果和开放项保留。

- **页面结果**：浏览器/Electron 壳层按可视窗口限高，右内容独立滚动；左下偏好、工作空间和折叠操作留在窗口底部，短窗口上部导航可以独立滚动。首页仅顶部五指标、三通道账号、系统架构；架构下两张重复大卡删除。架构分 WSL 紫色、Windows 金色区块，用圆弧连接既有真实关系；窄屏保留分区，隐藏拥挤连线，不增加虚构调用或健康信号。
- **指标与清理**：“总内存”采用已向安琳说明的默认解释：宿主物理内存总容量，辅文显示已用量，不是 WSL 已用或程序预算。硬盘容量为当前客户端目录普通文件长度合计，硬链接去重、跳过符号链接/联接，不声称为分配簇占用。标题旁 `qt-dash-cleanup` 只跳 `/res?section=cleanup` 并聚焦资源清理区，零自动清理；原受控清理确认与作业反馈未改。#77/R6-79 的部署卷、水位和保护事实仍在资源页。
- **只读桌面采样**：新增无参数 `qt.app.localMetrics()`，主进程固定安装版 EXE 所在目录或开发版应用目录，返回内存/目录数字与有限错误码，不回路径、文件名、文件内容或任意目录权限。默认 5 秒、100000 项、64 层预算，30 秒缓存，并发合并；失败或不完整为未知，真实零有效。普通浏览器/旧桥无能力时显示 `—`，不混用 WSL 或分区数值。实现交接见 [本机指标说明](.codex/ui-home-refinement-20261008/metrics-implementation.md)。
- **本轮开发验证**：独占 ext4 副本 `/home/anlin/work/qtrade-build/ui-home-refinement-20261008/console`，r2 完整前端 **22 文件 / 403 passed**，类型检查与 renderer/Electron 构建均 exit 0。随后 r3 仅修正 `SystemTopology.vue` 的 SVG `gradientUnits`，消除水平/竖直段因零包围盒而不可见；增量类型检查与 renderer 重建 exit 0，**没有再次运行 403 项全量**。最新 112 输入 SHA 与工作区全匹配，36 产物登记；见 [开发者报告](.codex/ui-home-refinement-20261008/developer-validation.md)及 `developer-evidence/source-and-artifacts-r3.json`。既有 Ant 浅挂载警告和 chunk 大小提示保留。
- **独立浏览器 ACCEPT / 只读终审 APPROVE**：[本轮验收 15/15](.codex/ui-home-refinement-20261008/acceptance/report.md)覆盖 1440/1920/1280/390 四尺寸、1280×420 短窗和手动折叠；右侧滚动前后左下控件坐标不变，无横向溢出。390/1440 的清理入口均定位并获焦，非 GET 请求和确认弹框为 0；r3 六条架构路径直段/圆弧完整，分区与 WinAgent 节点导航正确。截图以 `acceptance/r3-*` 为最终架构证据。[独立终审](.codex/ui-home-refinement-20261008/final-review.md)重算 112 输入 SHA 全匹配，未发现本批 P1/P2。既有折叠后按钮标题仍为“折叠导航”属非阻断低优先级文案观察，实际可展开，未扩大本批修改范围。
- **同站私有发布**：[QTrade 紫金工作台](https://qtrade-purple-gold-workspace.tartfrost.chatgpt.site) 已于 `2026-10-08T13:01:26Z` 更新成功，仍为 owner-private；Site 源提交 `59b98d0ec3f51b0d1b7a85db2ade0a8a0f16972b`、部署 `appgdep_6ac7941e4f0c8191a57a783d7d7631b7`。身份与版本见 [发布记录](.codex/ui-home-refinement-20261008/site-publish.json)。使用明确标识的示例数据，未连接真实账号；Sites 示例桥不是 Windows 客户端真实采样验收。
- **文档与边界**：正式规格同步 00/01/04 的 R6-81 同日细化，原字节备份与校验见 [文档记录](.codex/ui-home-refinement-20261008/documentation/report.md)。本批未运行 Electron、安装 EXE、WinAgent、真实 Agent 或真实账号操作，未执行 ADB、清理、重启、内核切换或外发；ProgramData 检查仍不存在。源码构建通过不能替代已安装 Electron/真实清理/完整安装器验收。接手先核本批证据与当前工作区，再按 §3f 单独收口 API 联调和布局候选，不覆盖本批最终 UI。

## 3h. 2026-10-08 最终 UI 与安装日志整合（当前阶段）

安琳本轮明确 UI 已完成，授权继续两部分修复及最终回归；§3f 的等待状态不再适用。分支/HEAD 仍为 `claude/lucid-dijkstra-uu5max` / `f25489a`，大量未提交集成修改保留，未 commit/push 或重出安装包。

- **交换位置已找回**：`C:\Users\Public\Documents\HyperV-Exchange\QTrade-Diagnostic-20261008`，WSL 为 `/mnt/c/Users/Public/Documents/HyperV-Exchange/QTrade-Diagnostic-20261008`。报告是 9 月 22 日 **1.0.0** 安装问题及 10 月 8 日补充探针；清单 59/59 哈希匹配，子目录 60 文件。历史共享名 `\\LAPTOP-4NGU6M66\HyperV-Exchange` 本轮未重测 SMB。
- **纠正历史归因**：同一 VM 完整 rootfs 约 21.19s 返回 uname、Docker active；微型 kcheck 仍超时。§3c/§3d 的“嵌套 WSL2 起不来/只能验切换前”保留为当日快照，现行结论以这次成功证据为准。官方内核缺 binder 与载荷自编内核有 binder 分开；本轮未切内核，`/init` 镜像根因未证。
- **正式文档已承接**：R6-80 网络/S4 精确合入，02 DDL 镜像为总 27/失败 14；保留 R6-81 首页/导航细化并补微信启用、原地企点验证画面、QQ refresh-qr、notice 重试。R6-82 统一真实 argv/exit/stdin/日志、kcheck 写前 68 和 shutdown 非零 69、正常/resume 严格结果。R6-83 明确官方 4.18.28 PNG/disableWebUI、实际容器 ACCOUNT 与归属、新 WS 同 UID 收尾、K6 到期重试、QR 不进 outbox/webhook/重放。
- **验证按时点**：本轮 531 文件基线 Agent 2505 / WinAgent 523 / Installer Python 160 / 前端 403 通过；网络专项 201，WinWsl 11，UI 同一用例 9 RED→9 GREEN。安装 61/61 后源码变化，最终 Native 11/11、无害 probe 8/8；QQ 187 既有专项后又有 3 RED 返修，新增 QQ 专项最终 69/69。全部只归各冻结/增量时点，不能拼成最终全量或全域零回归。
- **当前未完**：正式目录迁移、含最终 QQ/安装/UI 的同一快照全量、独立浏览器与安装/QQ 验收、终审；新源码不在旧 1.0.1 包内。真实微型 kcheck/内核切换/完整真装/扫码重建和 K6 真实到期仍未验证，未新增真实操作授权。
- **接续材料**：[可携带阶段交接](docs/handoffs/2026-10-08-final-integration.md)含日志结论、修复/证据矩阵及顺序；详细材料在 `.codex/final-integration-20261008/`。文档原字节备份在 `documentation/before/`，本批最终 checker exit 0（5 既有 MIRROR 提示），未改门。后续迁移/验收结果继续回写同一交接。

## 3i. 2026-10-10 最终整合收口：候选修复回合主树 + 同一冻结全量回归

HEAD `5e15b6f`（10-09 以原目录布局提交了 10-08 的集成修改）。10-08 深夜落在 ext4 布局候选上的最后一批修复（R6-83 实时 WS 二维码 `live_payload`、#97 webui 幂等与 `until`、控制台登录尝试隔离/`self_uid`）与独立维护者的测试更新此前**未回到主树**；本轮按归一化差异逐文件回合（产品 6 文件、测试/配置/文档若干，新增 3 份测试），目录迁移仍未执行。

- **同一冻结版本全量**（主树 == ext4 副本，rsync 零差异）：Agent **2709** passed、WinAgent **534**、安装器 Python **160**、Pester **695/0/0**（PS 5.1）、文档门 exit 0、控制台 **425** 单测 / typecheck 0 / lint 0 errors / build 0、HTTP-WS 联调 **127**（真 Agent + 全假后端）、Playwright **47**、内置浏览器冒烟（五步向导含守卫窄例外、企点/QQ 建号到完成页、13 条路由零运行时错误）。
- 过程中修掉三处仅属测试/配置的红：三份新 Pester 测试缺 BOM、新增前端测试夹具 `trace_id: null` 类型错误、旧 e2e-real vitest config 的 alias 落点；均已在最终复跑中覆盖。
- 未覆盖：acceptance 专用宿主用例、Windows 真路径 WinAgent、真实 kcheck/内核切换/真装/扫码重建/K6、Electron 桥、目录迁移、重出包；1.0.1 包不含本轮源码。未 commit/push。
- **真实链路联调（15:42 安琳授权）**：隔离的真 Docker/adb/scrcpy Agent（17650，容器 `qtrade-qd90`，不碰历史容器）首轮停在 `UI_UNEXPECTED`，真机排出四条此前被 [推测] 假树掩盖的缺陷并修复：`uiautomator dump /dev/tty` 在非 tty 会话不出 XML（改落 `/data/local/tmp` 再读）、协议弹窗「同意」锚点被正文/「不同意」抢先（`find_node` id 优先 + `dialogRightBtn`）、账号框无 resource-id（加 desc 锚点）、点登录后二次协议弹窗未处理。修后真机 17 s 到 `WAIT_PASSWORD`，#33 真截图与最终 UI 的 scrcpy 视频流均通过；新增 `tests/test_qidian_real_device_697.py`（真机控件树），企点相关 425 passed，Agent 全量复跑见交接。`app_version` 回填缺失、登录后锚点仍待真机核对。
- **安琳当日 UI 指令（均已落源码并过单测/文档门）**：16:34 账号详情页重排（操作入头部、状态卡入右栏、名称 hover 原位改名）；17:10 **删除首次设置向导「阅读须知」步 → 裁决 R6-84**（向导四步、守卫只看 `done`、`qt-setup-notice-*` 退役、告知仅偏好页只读查看），控制台单测 423、Playwright 44、typecheck/lint 0 errors。另 Electron 壳 CSP/`connect-src` 写死 17600 导致真实链路全部 API 被拒已修（`electron/main/origins.ts` + preload `qt.endpoint.agent`）。17:40 再修三处：托盘对已销毁窗口崩溃（`closed` 置空 + 托盘重建窗口）；**R6-85** Agent 加 `[api] console_origins` CORS 放行（默认只 `null`，回环源可配，预检不进审计），否则桌面壳跨源直连 Agent 一条都发不出去；**R6-86** 微信向导步①② 以 02 #28/#29 为准（01 旧字段 `module_enabled/user_agent/match` WinAgent 从不返回），白名单③补 `wechat.version-match`。
- 细节与命令见 [本轮可携带交接](docs/handoffs/2026-10-10-final-regression.md)，本机证据在 `.codex/final-regression-20261010/`。

## 3j. 2026-10-13 可移植安装与清空重装（早期冻结；最新见 §3k）

HEAD `6c5b941482d4f711a4481d18b771f9b48e16d917`，共享 dirty 主树，未提交/推送；原目录布局。安琳最后选择清空已证 QTrade 所有权资源后 fresh install；同包未完成允许续跑，DONE 重跑重新确认；不备份迁移、不动其他 WSL/Docker/微信与 QQ 客户端数据。旧 upgrade/repair/uninstall 明确停用。

R6-101～103 已承接独立随机 stage、完整每文件 manifest、现场网络 env 先于 Docker、空 machine-id、离线 APK/镜像、SCM/安装 SID/可信 bootstrap、console hash 绑定与正式控制台地址发现。各组件阶段测试不能合并当最终 0 回归；本版没有整包交付或真实安装绿灯。

**R6-104 当前认证入口**：P-MAIL「公网上报」由管理员填写地址、业务口令与 SM4 密钥；初始全空，两钥只存 Vault、不回显、不写入安装包。保存待下次 Agent 启动生效，测试只取 STS；旧环境路径仅在无页面 profile 时兼容，URL 必须显式提供。用户提供的合成值实测仍为 401 `invalid_ciphertext`，不是实际认证通过；页面新批已通过后端相关 173、前端全量 513/typecheck 0/lint 0 error（37 条既有 warning）、独立验收 75 和 Chromium + 真 HTTP API + 假 Vault/回环 STS 的浏览器 7/7。保存未知结果锁定后 GET 核实、JSON null 行禁止环境回退均已回归；这些与旧 161 项协议证据分开，见 [STS 交接](docs/handoffs/2026-10-13-sts-integration.md)。最终同源全 Agent **3116 passed / 0 failed、6 条 warning、308.59 秒**（含上述 75 项）；566 个输入主树/快照核对无漂移，前端 build exit 0，见 [最终报告](.codex/sts-settings-20261013/final-verification.json)。本处为早期测试后的纯文档记录；当时真实 MQ 401、打包暂停，后续安琳跳过认证前置见 §3k。

**当前发布流程**：安琳后续取消本轮 MQ 认证前置，继续安装器剩余 R3～R6 整改、最终冻结/构建/签名和独立真装；认证失败保留但不再据此停工。不要依据历史“STS 尚未部署”“保留升级”或旧认证暂停条件继续。精确本轮材料在 `.codex/package-20261013/`，可携带结论和边界均在交接。

## 3k. 2026-10-13 本地桌面/服务联动完成；继续整改出包

安琳授权最新 Windows 打包 Electron 与真实本地服务及本次 gsudo/UAC。隔离根为 `C:\ProgramData\QTrade-E2E`，正式 QTrade 根保持不存在。最新 r5 的 SCM/用户代理/专用 qtrade 连续 180.09s、12 个状态样本全在线，100ms 窗口采样无新增可见黑框；显停 qtrade 后 131.16s 用户代理存活且不复活；正常 SCM stop/restart 与重连有分阶段实证。8 页面稳定复验 pageerrors/network 为空、health 200；早期瞬时 fetch 失败保留。

实际 STS 页面可将合成参数保存进真实 Vault、清空秘密输入，刷新不泄漏；下一次 Agent 启动后 `restart_required=false`，业务配置未齐仍未启用。认证测试失败保留。**安琳最新决定“跳过 MQ 认证测试”：取消本轮打包前置，不代表认证通过。**继续安装器 R3～R6 整改、总装/签名/独立验收，尚未生成最终包。

本轮独立结果：Agent 新跑 3116、WinAgent 同冻结 Linux/Windows 各 829、前端 541；rootfs r3 同归档 39 项通过（r2 权限 RED 留档）；原三项运行时问题复审 APPROVE，r5 helper 对合成 child 真验 ACCEPT。这些结果各有范围，不累计，不证明真实账号/微信 DLL 卸载或完整 SFX 安装。测试仍保留 `reachability_probe=[]` 和 guest 去除 `CAP_SYS_TIME`；正式 ProgramData 偏好 ACL 亦未覆盖。完整路径、摘要、冻结与限制见 [可携带交接](docs/handoffs/2026-10-13-local-runtime-e2e.md)。

## 4. 现在卡在哪(2026-09-21 深夜)

安琳要的终点 = **一个能装、装完各功能能用的单 EXE 安装包,且须经端到端验证**。

- ✅ **带签名的正式包已出、独立校验 8 项全过**(身份、载荷溯源、校验要点见上面 §3b)。它修掉了凌晨那一版「装上必定起不来」的全部已知缺陷(首装 `--init-db`、控制台连不上真后端、rootfs 六项、依赖锁两处绕过)。
- 🔴 **但它至今没在任何机器上运行过** —— 「校验通过」只证明包的身份与内容正确,**不证明装得上、跑得起来**。真装验证是下一步,而且**卡在两件要安琳定的事**上:重启主机启用 Hyper-V 的时机、另一台 Windows 物理机。
- 教训(值得先看一眼):**四套单测全绿 ≠ 装得上**;出包夜又添五条「看起来过了、其实没验到」(交接漏了一项旧载荷、依赖锁承诺两次被证伪、实现方自检空跑恒通过、`cd` 进产物目录把钩子文件打进包、重签改变 sha256)。
  逐条见 `.claude/skills/qtrade-redroid-resume/reference/e2e-lessons-2026-09-21.md`(16 条 + 五条通用判据)。

## 5. 下一步(按先后)

1. **安琳重启主机启用 Hyper-V**(`fieldtest/vm-lab/01-启用HyperV.ps1`,先 `-WhatIfOnly`;任何 agent 不得自行执行)→ 重启后拉回容器、核 Hyper-V 状态 → `02b` 应答 ISO → `02` 建虚拟机 → 装 Win11 → `03` 打 `clean-baseline` 检查点。逐步说明与撤销法见 `fieldtest/vm-lab/README.md`。
2. **真装验证**:`fieldtest/真机验收手册.md` A~I 九组 51 条(另一台物理机为主 + 本机虚拟机为辅);**先按 §1.4 导入证书**、按 §1.1 核包的 sha256(别拷成同目录的 `.void` 作废旧包)。**未经安琳同意不运行安装 EXE。**
3. 真装揪出的缺陷 → 新起对口 agent 修 → 独立复测 → **整包重出重签**(外壳签名覆盖整个 EXE,改任何载荷都必须重出)。
4. 验完再谈:合 `main`、cursor 第九轮评审、§3b 里「攒着没做的」那张清单。

## 6. 要问安琳的事(未决,别自行假设)

- **何时重启主机启用 Hyper-V**(会中断 WSL 内 13 个容器、企点登录态、qb 行情采集、企点只读监控)——由安琳决定时机,任何 agent 不得自行重启。
- 提供另一台 Windows 物理机(Win10 22H2/Win11、x64、BIOS 开虚拟化、≥8 GB 内存、≥40 GB 空闲盘)。
- 产物根与 `installer/out/` 里的旧件删不删(5 份旧 rootfs tar 约 10 GB、各 `*.old-20260921`、`.void` 作废旧包、`~/work/qtrade-build/console-pack-2/`)。
- E3-O2:janitor 单元要不要像 Agent 单元一样配 `StartLimit*`(规格没要求,现状 = 一直失败时无限重启)。
- **发送失败是否计入限速**(倾向计入,护号)——开放项 R6-60 (f)。
- `#88` settings 读回「当前生效值」而非「已保存待重启值」⇒ 表单回填旧值,正式设计待定。
- #95 审计 JSON 时间键(规格两可)、#42 删除成功 200 / 204。
- 磁盘门槛是否按实测体积重算(现偏保守 = 安全侧)。
- 将来正式分发用公司内部 CA 还是 OV 证书(现阶段自签名 + 目标机导入;换证书只换 `-CertThumbprint`)。
- 分支何时合 `main`;要不要把这一版回给 cursor 做第九轮评审。

## 7. 三条硬规矩(展开见 `CLAUDE.md` 与 SKILL §4/§5b)

1. **禁区**:绝不自行 `wsl --shutdown` / 重启 WSL 或容器;询价回复由 Dify 经公网信箱发出,不再逐条等确认;读消息一律走旁路读库、不 attach;成交词仍由红线闸拦截。
   真机 `C:\ProgramData\QTrade` 在非真装期间**必须不存在**;**未经安琳同意不运行**产出的安装 EXE / WinAgent exe;docker 只 `build/create/export/save/pull` 且用 `qtrade-build/` 前缀。
2. **多 agent 编排纪律**:角色独立(**被某道质量门挡住的人不修那道门**,验收用例只由独立验收方改);agent 关了就新起对口的;一个 agent 只给一批活;重活不用 sonnet;重要产出落 `.omc/handoffs/` 且边做边写盘。
3. **改文档的固定流程**:改 `docs/` → `cd docs && python3 check-truth-tables.py`(exit 0)→ 仓库根 `pytest -q`(代码↔文档对账在里面)→ `git commit` → `git push`。
   新裁决**追加到 `docs/00` §15g 末尾、编号续 R6-N**(别插中间,会让编号漂移);新增脚本规则须在改前备份上**反向验证能红**。
