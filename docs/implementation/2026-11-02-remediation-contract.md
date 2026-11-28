# R6-120 · 二十项整改最小行为合同（2026-11-02）

**用户已授权实施；实现/验证未完成。** 安琳授权按[统一整改方案](../plans/2026-11-02-unified-remediation-plan.md)逐阶段 tests-first 推进。本合同供独立测试方构造原缺陷及错误修法红例，不是完成报告。本轮 S0 的 I4/P-04 已由主控和独立测试方报告通过；B7 初轮红例已封存、产品实现和后续独验仍在推进；本席不重跑或扩大这些通过范围，其余阶段不能据本文宣称已修复。

## 1. 范围、优先级与原行为对照

本次核对的 QTrade HEAD 为 `d46403222eba27b49514d43c289ae16e34e56291`，工作区另有在途产品/测试修改。设计输入为本轮架构原文、主控覆核裁决及[配置变更保护机制](../../.codex/CONFIG_CHANGE_GUARD.md)；主控覆核优先。架构原文的媒体禁下载及新增设头参数两项不采纳，修正已完整写入下文，不依赖忽略目录才能理解。实施授权不等于打包、部署、运行 EXE、真实账号发送、未知队列恢复或现场系统操作授权。

| 原要求 / 现行 owner | 本轮处置 | 现状及验证边界 |
|---|---|---|
| 20 项整改与逐阶段红例 | 修改本文列出的缺陷行为；批次依赖沿用统一方案 §2 | 实施中；阶段绿只释放该阶段，不合并历史测试数字 |
| 02/05/06 与 R6-114 的配置、账号、工作台、路由所有权 | 保留本地配置、稳定 ID、Vault、首次只读 seed、保存后不回退；名称不替代身份 | 对端未对齐部分继续标待对齐；不把当前 host 绑定当配置仓库 |
| 06 §2.10、§2.13 媒体与正文隐私 | 保留媒体独立策略；校正 §2.11 的联动禁下载旧句 | `capture_text=false` 限正文落库/FTS/出站内容，不删除图片接收、下载及原图补件能力 |
| 02 §3.3 迁移、06 §2.11 寿命 | 新义务表增量迁移；补本地副本期限与事务边界 | 不修改已发布 schema 基线/旧 migration；不清对端历史数据 |
| 03 安装恢复、05 取消/资源归属 | 修改恢复决策与受管收尾；保留身份、ACL、CAS、确认门 | 隔离状态机通过不等于 Windows 行为通过，更不等于现场完成 |
| T01 / P05 / T02 / B01 / E01–E03 | T01 属独立测试维护；P05/T02 不迁入当前 main；B01 单封多图另列待定 | 其余环境运维/旧下行问题不并入本合同的完成数；不操作未知旧队列 |

未变条款直接沿用：配置键与期限 owner 为 [02 §7](../02-后端与本地数据库设计.md)、媒体/邮件 owner 为 [06 §2.6、§2.10–2.15](../06-邮件摆渡与消息存取.md)、网络 owner 为 [04 §2.6](../04-系统监控与本地网络.md)、账号/讲述人 owner 为 [05 §2.4](../05-账号配置与多账号管理.md)。不新增关闭功能的开关、通用重试框架或无依据的时间阈值。

<a id="coverage"></a>
## 2. 二十项覆盖与独立反例入口

| ID | 批次 | 最小结果及独立反例入口 |
|---|---|---|
| M1 | B1 | 消息/游标/规范事件/webhook/邮件义务同库提交；第 N 条失败全回滚，提交后崩溃可恢复，见 §3 |
| P-03 | B1 | 合格消息有持久义务，ready 新版本原子物化；跨事件保留窗、缺图、撤回竞争不漏不误发，见 §3 |
| P-04 | B1/S0 | 持久 RFC-ID 经既有 extra 入口设头，自动重试保持 ID；三类邮件各恰一个头，见 §3 |
| A3 | B2 | 全 owner 停止、真实静默后关闭/退出；失败和取消保 pending/依赖，见 §4 |
| A1 | B2 | host 绑定构造快照及 revision，旧 host 停净后才能替换；save/start/stop 交错不假 applied，见 §4 |
| C1 | B2 | 创建任务前绑定 attempt；晚到获取结果有 owner，旧取消不伤新预约，见 §5 |
| W1 | B2 | 本地及 svc 主动清理，不依赖后续 poll；失败保 target/pending，旧 peer 兼容，见 §5 |
| I1 | B3 | 完整 state+facts resolver 与 Inno 索引一致；断点不重复导入/绑 token，见 §6 |
| I2 | B3 | 目标验证与回滚事实分离，原错误保留；按钮真实回滚，见 §6 |
| I3 | B3 | 可信缺 state 窄恢复、新小根受控发布；未知根拒绝，Windows 行为门独立，见 §6 |
| I4 | B0/S0 | 归档行为门覆盖 CWD、相对成员、缺成员、Unicode/UTF-8/listing 失败；假归档器不证明真实 7z/EXE，见 §6 |
| P-02 | B4 | 同资产能力核验后只选一种 server 子进程依赖定位；无系统 ffmpeg/诱饵/路径差异，见 §7 |
| W2 | B4 | 可信主接口 IPv4，UNKNOWN+UP 不误拒、DOWN/歧义不猜；发现不代表可达，见 §7 |
| W3 | B4 | 全链传播扫描完整性与已知下界；全未知+低空间不盲杀，见 §7 |
| W4 | B4 | 日志故障冻结旧字节、有界丢新/重试、单 writer；各 I/O 失败点与重启，见 §7 |
| A2 | B5 | 永久拒绝原子隔离，暂态不越控制屏障；ACK 三层分开，见 §8 |
| M2 | B6 | 仅自有本地数据副本按原期限清理；有效期内回溯/UNKNOWN/邻 scope 不变，见 §9 |
| M3 | B7 | account/cursor/generation 绑定，旧响应/error/finally 全失效，见 §10 |
| M4 | B7 | 详情/附件/open/generation 归属及 URL 配对回收，预览取消不伤下载，见 §10 |
| M5 | B7 | 详情与回执独立容量、单飞与有界补查；慢回执满载不饿死详情，见 §10 |

<a id="delivery"></a>
## 3. B1：持久投递义务（M1 / P-03 / P-04）

### 3.1 增量迁移与字段矩阵

新增 Agent 同库 `mail_delivery_obligation`，复用 scheduler/sender/mail_outbox。成稿前已核 `src/qtrade_agent/store/migrations/` 只有 0002、0003，`0004_mail_delivery_obligation.sql` 尚未占用；集成前再核，若被占用由迁移责任方顺延。本合同不创建迁移文件，不回放历史消息、不扫描历史发信。**新 DDL、索引及 schema_version 的 version/name/applied_ms/checksum 同事务提交**；版本记录写失败必须回滚结构并拒绝启动。修正迁移器前先由独立测试方证明该断点为红；不修改 `schema_agent.sql`、既有基线或已发布 migration/checksum。

下表是逻辑列合同，非 SQL 示例；采用 STRICT，JSON 有效性受约束，时间为 epoch 毫秒。除标明可空者均非空。

| 列组 | 字段及不变量 |
|---|---|
| 行与业务版本 | `id` 整数主键；`notice_key`；`version_kind` 仅 initial/original/revoke；`version_key` |
| 来源 | `account_id,native_uid,identity_epoch,channel,native_session_id,native_key`；epoch 非负；channel 仅 qidian/qq/wechat |
| 关联 | `local_message_id` 可空；`ext_msg_id`；本地行、业务外发 ID、邮件 RFC-ID 严格分离，无级联删除 |
| 必要事实 | `facts_json,media_json`（后者默认空数组）；执行隐私门后保存，不存原始载荷/凭据 |
| 冻结配置 | 可空的 `route_id,route_revision,route_snapshot_json,template_id,template_version,template_snapshot_json`；可发送项必须具备有效快照，抑制项记录原因 |
| 寿命 | `source_ts_ms,first_seen_ms,expires_ms,evidence_expires_ms`；ready/重试/换 local ID 不延长 |
| 调度与 CAS | `state,next_attempt_ms,attempts,reason,row_revision,updated_ms`；reason 可空，但拒绝/终结必须有原因；初始调度/次数为 0，revision 为 1 |
| 物化 | `outbox_id` 可空，非空唯一；outbox 清理不级联删除义务 |

唯一约束为完整来源六元组加 `version_key`、`notice_key+version_key`、非空 `outbox_id`；支持 `(state,next_attempt_ms,id)`、两种期限各加 id、local 关联检索。`notice_key` 是来源六元组规范 JSON 数组的 SHA256；命中后仍核完整来源，不能把碰撞或其他 IntegrityError 当重复成功。`native_key` 必须取归并后数据库确认的原生身份，QQ 同键族同时限定 UID/epoch；不改既有 anchor/外发 ext_msg_id。

可信入向/确认读回缺 UID 或原生身份时拒绝本批并诊断；未确认出向只保既有消息状态，不生成可发送义务。不以时间、相似正文、随机 suffix 或 local ID 造邮件身份。canonical 合并在删除旧行前原子更新 local 关联，notice/version/outbox/RFC-ID 及已物化内容不变。

### 3.2 版本、原子边界和状态

初始版本为 `initial:1`，撤回为 `revoke:1`，原图为 `original:<附件事实集合SHA256>`。集合按稳定附件序号排序，含原生引用、SHA256、大小、MIME，不含本地路径、ready 时间或重试次数。initial 已覆盖的原图集合及重复 ready 不补发；新集合才建新版本。原图策略不承诺 B01 对端单封多图解析已解决。

一次采集批同连接原子提交：验证身份/配置 revision → session/message/FTS → 游标 → 规范事件及冻结订阅对应的 webhook 行 → 邮件义务。任一点失败全回滚；空消息批仍保留既有合法游标推进语义。事务内只做 SQL、校验和纯转换，不调用自开事务的 emit/enqueue、网络或任意订阅回调。提交后才广播、host.observe 和唤醒，不再用提交后的 webhook 钩子补写消息批义务。

企点表批次、微信 talker/confirmed 绑定、QQ 事件/onebot_seq/确认/撤回/历史补拉均承接相同边界。媒体 ready、去重引用、messages.media_json 与 original 义务同事务，已有 ready 字节复用/首次关联同样检查；不能仅依赖内存通知。

| 状态 | 可观察含义 / 后续边界 |
|---|---|
| PENDING | 合格事实和配置已冻结，等待物化 |
| WAIT_MEDIA | 原图暂缺/不可读，同版本按既有退避；不得发送无附件原图件 |
| BLOCKED | 路由身份变化、确定模板错或指纹冲突；保留原因，不自动改投默认收件人 |
| MATERIALIZED | outbox 与关联检查点已同事务提交；不等于 SMTP 成功 |
| SUPPRESSED | 无路由、通道/会话策略禁发、自发过滤或撤回抑制；保留原因，不自动补发 |
| EXPIRED | 到期，停止物化/重试并清内容；不冒充 SENT |
| FAILED | 确定无法形成版本，或既有配置尝试上限耗尽；不无界重试 |

物化在事务外核附件字节/摘要/大小/MIME并渲染；事务内重验 revision、owner、期限、撤回和路由，原子写 outbox 与 MATERIALIZED 检查点。唯一冲突须核原行内容；DB 失败维持原状态。复用既有调度，设计上限单轮 50 条，不作为新增用户配置键。sender 同样先准备附件字节，再事务内重验并 CAS claim，提交后发送已核字节；原图不能因 MIME 构建跳过附件而假成功。

`expires_ms` 取来源时间加有效消息保留期（不超过既有 30 天上限）；原图再受所需附件实际有效期限制。首次落定后只可缩短。证据到期为来源时间加 30 天；内容到期仅留去重键、版本、状态、原因与投递关联，证据到期再有界删除。事件 72 小时清理不删除独立邮件义务；过期来源不得重建内容。媒体自己的 ref_count/last_ref_ms/重取规则仍归 06 §2.10，不能借邮件期限重置或扩大媒体清理范围。

已物化项沿用 outbox 的 QUEUED/RETRY/SENDING/SENT/DEAD/DISCARDED；中断 SENDING 保留 `smtp_outcome_unknown`，不重新物化或自动重发。撤回事务建 revoke 义务、抑制未物化旧版本，并将旧 QUEUED/RETRY 置 DISCARDED；SENDING 已越过本地取消边界。到期清理与 claim 同库串行；SMTP 在途返回后再清持有内容。本地幂等不承诺 SMTP 物理恰好一次、乱序撤回永不复活或对端已接受。

### 3.3 隐私、路由与唯一邮件头

生成平面模板 ctx 前执行 enabled_channels、only_groups、include_self、出向 DELIVERED、账号/通道/全局路由及会话覆盖。收件人和模板内容冻结；route_revision 仅含非秘密投递语义，密码轮换不产生新版本，路由删除/禁用/语义变化进入 BLOCKED。`capture_text=false` 清理 text/summary/reply 等正文旁路，正文不落库/FTS/出站邮件；保留 06 §2.13 的 `-` 与“正文留痕：关”。媒体仍按独立策略工作。

P-04 沿用 S0 **`build_headers(extra=...)`** 将持久 outbox RFC-ID 写入 MIME；不新增 message_id 参数接口，不在渲染时生成 ID。信息/回执/告警均恰一个 Message-ID。同版自动重试 ID/内容不变；新业务版本及终态人工 resend 新行新 ID，并保留父链。

独立红例至少包含：迁移版本写失败、第 N 消息/webhook/义务失败、提交后广播前断电、outbox 与检查点间中断、三通道 UID/epoch/canonical、跨 72h ready、重复原图、坏/缺附件、正文旁路、路由变更、到期与撤回/claim 竞争、SMTP UNKNOWN。均须使用隔离库与假 SMTP；本合同不授权实发。

<a id="lifecycle"></a>
## 4. A3 / A1：停止静默与配置快照

| 停止阶段 | 推进条件 |
|---|---|
| RUNNING → STOP_REQUESTED | 冻结恢复/重建/新业务；向所有 owner 发停止意图，首项失败不漏后项 |
| DRAINING | 禁新调度轮次；保留 Store/Bus/loop/适配器，等待实际线程、跨线程协程、port、媒体/邮件 I/O、目录发布及确认工作 |
| QUIESCENT | 所有真实执行体结束、每个 port.quiescent 为真、Bus 无在途/确认/待执行工作 |
| CLOSING | 只关闭已静默资源，完成必要落库，最后释放租约并关 Store；失败停在本阶段 |
| STOPPED | 关闭完成；才可正常退出或以新配置替换 host |

每次停止保留唯一受管任务，重复 stop 等待同一任务；调用方取消只取消等待。StopReport 含 phase/quiescent、按 owner/kind/identity 分列的 pending、脱敏 errors 和耗时。登记真实线程 Future/原生 Task/跨线程协程完成回执，不能只留外层 awaiter；Future.cancelled、标 UNKNOWN、stop 返回均不等于静默。

架构给出的单次等待预算 125 秒使用 monotonic，**不是强杀/释放租约/关闭数据库期限**。超时或失败返回 pending，后台继续受管收尾，保留句柄/锁/租约/依赖，不新建替代 worker；重复调用只续未完成阶段。Bus 未执行项明确拒绝/结算，在途保留原生结果或 UNKNOWN，排空后才 close。生产入口只有 STOPPED 才设 server.should_exit，不在 finally 无条件退出；停止中仅开放必要状态/停止控制。既有 systemd 外部终止预算不是排空成功证明，OS 强终止/断电只保证既有持久恢复，不声明静默保证；不擅改部署超时值。

A1 的 host 构造配置和 revision 是同一不可变快照；保存配置不冒充已应用，显示名刷新不替代运行配置切换。失败旧 host 必须先达 STOPPED，再基于最新有效快照重建；旧 start/save 回调不得覆盖新 revision。独立反例覆盖首/中 owner 失败、线程晚退、port 超时但未退出、Bus 确认/目录发布未完、双取消/重复 stop、等待超时后继续完成及 save/start/stop 交错无双 worker。

<a id="cleanup"></a>
## 5. C1 / W1：预约、受管取消与 service 票据

创建获取任务前绑定 `attempt_id=login_session_id`，每次资源获取另带 generation。专属任务收取线程结果、登记完整 target 后才传播取消；不做全局 shield。晚到结果只归原 attempt。Agent 先捕获原账号/attempt，再取消本地流并向 svc 投递同 ID 的幂等取消；未确认请求持久保留。槽位释放以账号+原 login_session_id CAS，不取消新预约，不调用 logout，槽位释放与辅助资源完成分开报告。

user 主动分别清理 chatlog 与 Narrator；任一失败仍尝试另一项。账目保留 attempt/account、获取是否封闭、各 kind/generation/target/state/reason 与 cleanup_pending。只允许自有 chatlog-key/chatlog-server/Narrator，绝不包含 WeChat 主进程。target 绑定 PID、创建时间、exe、SID、Windows session；chatlog 另有资源/工作目录身份和允许资产摘要。核验与终止/等待使用同一进程句柄，不按名称扫描补目标。auto/skip 不启动 Narrator，取消不得重新开启取钥仪式；R6-118 E9 回收例外不扩张至登录取消。

| service 票据合同 | 必须保存/核验的事实 |
|---|---|
| 身份与授权 | ticket_id、protocol_version=1、安装 SID、holder PID/created/session、attempt/account、kind/generation/target |
| 状态与 CAS | revision、state、cancel_requested_ms、expires_ms；attempts、next_attempt_ms、last_error、exit_observed_ms、receipt_revision |
| 持有方 | svc 受保护 settings 内部 `wechat.cleanup.v1` 账目，事务 revision CAS；user 不写 svc 库；不记令牌、聊天或命令正文 |
| 容量与期限 | 架构设计界限为最多 64 个未归档票据、终态摘要最多 30 天；满载拒绝新获取，不驱逐 pending |

可信 holder 在仍连通时 register；svc 复核对端进程、安装 SID、session、允许 exe 和目标身份后持久 ACK。只在管道协商 `cleanup_ticket_v1` 后使用 register/cancel/handoff/result 控制帧，独立关联 ID；不开放 HTTP 任意 target。此处是 user↔svc 内部控制，不新增 Windows→Agent 业务反向通道。

| 状态 | 允许动作与失败结果 |
|---|---|
| ARMED | 仅登记归属；普通断链不授权终止 |
| PENDING | 明确 cancel/退出 handoff 已持久化，svc 主动唤醒，无需 Agent poll |
| RUNNING | CAS 单飞领取，保留真实执行句柄，仅处理票据目标 |
| DONE | 同句柄确认退出或确证原目标不存在，先持久结果再回执；终止调用成功本身不足 |
| PENDING 重试 | stop/等待失败或进程状态未知，保留 target/pending |
| NEEDS_REVIEW | 身份冲突、过期、耗尽；停止自动动作，cleanup_pending 仍为 true |

架构设计预算：首次受理 cancel 起 120 秒，最多 6 次，按 0/1/5/15/30/60 秒调度；重启、重复 cancel、ACK 丢失不续期/重置次数。到期仍在执行的调用保留句柄并结算，不并发起第二个 killer。恢复 RUNNING 须重核事实，不凭 OpenProcess 任意失败判退出。holder 更换不能改票据 owner/目标/期限；仅原目标准确匹配且原授权窗有效才继续。

退出顺序为禁新获取 → 取消原 attempt → 等所有获取登记结束 → 本地分别清理 → 剩余票据持久交接 ACK → 关 link。ACK 仅表示接管，不代表退出；ACK 前本地保 owner/任务，重连按原 ID 重交；ACK 后 svc 继续。**兼容旧 peer**：不支持票据能力时保留既有合法本地登录/取消及本地受管收尾，不因未升级而全局关闭微信；无法可信接管则报告 pending/能力不足，不伪造 ACK/DONE，也不降级为按 PID 列表杀进程。无票据强退遗留、未知孤儿、旧持久 PID 列表仅诊断，拒绝自动认领。

独验需含零后续 poll、旧取消撞新预约、获取晚成功/失败、双取消、chatlog 失败仍收 Narrator、ACK 前后断链/丢失、svc 重启、holder 更换/PID 复用/未知状态、满载/到期/耗尽、旧 peer 兼容与无证据孤儿拒绝。普通 status 只读，不触发清理；本地收尾绿不冒充跨端闭环。

<a id="installer"></a>
## 6. I1–I4：安装恢复、回滚事实和小根发布

### 6.1 完整恢复决策

正式成功链保持 token → firstboot → IMAGES 前置，状态次序为 PRECHECK → PAYLOAD_STAGED → WSL_FEATURE → WSL_MSI → KERNEL_STAGED → WSLCONFIG_WRITTEN → KERNEL_VERIFIED → DISTRO_IMPORTED → WINAGENT_INSTALLED → IMAGES_LOADED → CLIENTS_CHECKED → SELFTEST_OK → DONE；REBOOT_PENDING 是需重启分支，KERNEL_ROLLED_BACK 不能接入成功链。

bootstrap 与 clean-reinstall 共用完整 state/facts/intent resolver；返回 action/step/index/return_step/reason/evidence_revision。action 仅 RUN_STEP、VERIFY_TARGET、ROLLBACK、WAIT_REBOOT、WAIT_USER、COMPLETE、REJECT；未知动作/步拒绝，Inno index 默认为 -1，不回 0。

| 当前可信状态/事实 | 恢复结果（索引为 Inno 步索引） |
|---|---|
| 缺 state | 仅 I3 可信初始化/窄恢复产生 PRECHECK，否则 REJECT |
| PRECHECK / PAYLOAD_STAGED | RUN PAYLOAD_STAGED(0) / WSL_FEATURE(1) |
| WSL_FEATURE / WSL_MSI | RUN WSL_MSI(2) / KERNEL_STAGED(3) |
| REBOOT_PENDING | 无重启后事实 WAIT_REBOOT；有则回 WSL_FEATURE(1) 复核 |
| KERNEL_STAGED | RUN WSLCONFIG_WRITTEN(4)，重备 kcheck/baseline，保留确认门 |
| 配置写 intent 未决 | 等于写前事实则重备 baseline；等于本次目标则 VERIFY_TARGET；其他 REJECT |
| WSLCONFIG_WRITTEN / target_pending | VERIFY_TARGET(5)；已发生 shutdown 失败则 WAIT_REBOOT，不循环 shutdown |
| KERNEL_VERIFIED | 包与验证身份仍匹配才 RUN DISTRO_IMPORTED(6) |
| DISTRO_IMPORTED / WINAGENT_INSTALLED | 分别 RUN WINAGENT_INSTALLED(7) / IMAGES_LOADED(8) |
| IMAGES_LOADED | WinAgent 事实齐才 RUN CLIENTS_CHECKED(9)；可信旧链缺 WinAgent 则补 7 再复核 8 |
| CLIENTS_CHECKED | 镜像事实齐才 RUN SELFTEST_OK(10)；缺则保存 return_step=SELFTEST_OK，补完整 8 再到 10 |
| SELFTEST_OK | 依赖齐则 RUN DONE(11)；缺镜像则补 8 并重验 10，不重复已验客户端安装 |
| FAILED:已知步:原因 | 先适用 kernel/parked/依赖事实规则再重做该步；未知步 REJECT |
| rollback_pending / rollback_failed | pending 续明确未完成阶段；failed 等显式重试回滚，禁止自动重切 |
| rolled_back / KERNEL_ROLLED_BACK | WAIT_USER；仅显式 retry-kernel 回 KERNEL_STAGED 重备并新确认 |
| parked / DONE / 污染或身份矛盾 | 分别 WAIT_USER / COMPLETE（不自动重装）/ REJECT |

state 保存安装 SID/包 manifest 摘要、合同版本/revision/return_step/逐步证据；每步证据含 attempt、开始/完成时间、包 hash、资源 identity、checks。DISTRO 核名称/目录身份/rootfs 摘要；WINAGENT 核服务 exe/SCM/可信 bootstrap-token 非秘密绑定指纹/firstboot/防火墙；IMAGES 核逐镜像 ID/hash、rootfs/Agent 健康及真实网桥 CIDR/冲突。

副作用前持久 intent，后持久结果；成功但 checkpoint 未落时先核原资源事实，能证明才补记，不能证明则拒绝/停车，不重复导入、旋转 token 或重跑破坏动作。旧 state 需可信 history 加当前事实，history 不能替代完整镜像门。

### 6.2 I2 回滚事实

switch 记录 attempt、phase、original_failure、配置写前/后 hash、目标 kernel 行、baseline uname、kcheck identity、boot_id、shutdown 次数、rollback_stage/result、runonce_pending；普通 state 更新不清空。phase 分 prepared/config_write_intent/target_pending/target_verified/rollback_pending/rollback_failed/rolled_back。两个验证失败出口共用分类；仅 rb.Ok=true 写 rolled_back，成功回滚仍返回原安装失败，失败同时保留原错误及回滚阶段。

显式 rollback-kernel 按钮真正进入回滚，先保存按钮前失败结果；不能重调 verify-kernel 把 DOCKER_NOT_READY 覆盖。写回滚配置前 CAS 核本次目标 kernel 行，外部修改则拒绝；基于当前文件只移除已确认本次行，保留 memory 等用户键。配置恢复、shutdown、uname 复核、kcheck 清理分阶段持久化；仅写文件不能判成功。初次 shutdown 失败不再次 shutdown 回滚。RunOnce 先记 intent 再设置，持久化失败不推进切换，恢复对账实际 RunOnce。

### 6.3 I3 可信恢复与新初始化

旧无证据根即使空目录也 REJECT：不改 ACL 洗白、不补 marker、不删除。可信窄恢复仅 `phase=copying`、state 真不存在、唯一 journal+至少一个一致 marker，manifest/version/SID/live_root/cleanup_id/root_created_ticks 全匹配；空文件、坏 JSON、访问拒绝不等于不存在。仅容许匹配 marker、空 install、完整同身份 state 临时文件；额外内容、服务/任务/distro/进程存在或查询未知均拒绝，先核 ACL/reparse/身份再写。新 manifest 不续旧 1.0.7 事务。

新初始化只准备“小根”：根 ACL、owner marker、初始 install_state 及必要父目录，不复制完整 payload/rootfs/镜像。candidate 仅在已批准的严格受保护 stage 父目录下按固定 journal 命名创建，并与 live_root 同卷；不得因目标父目录满足安全谓词而把 candidate 放到该目标父目录。父 ACL/无 reparse/目录身份先核，已存在不认领。journal 保存 init_protocol=1、init_phase、candidate_path、父/候选卷号与文件 ID、初始 state/marker hash 及既有安装身份；marker 不存自身循环 hash。

**2026-11-03 父 ACL 定界（主控裁决）**：source stage/SourceParent、candidate/CandidateHandle 与发布后 LiveHandle 继续执行严格 RootACL 模板；系统目标父目录仅作句柄上的只读安全判定，不要求与新根模板逐条相同，不修改 ProgramData 或其他系统父目录 ACL。目标父读取 OWNER|DACL（GetSecurityInfo flags=5），不请求 GROUP/SACL、不启用额外权限。

目标父 owner 仅允许 SYSTEM/Administrators；DACL 必须 present、protected、非 NULL 且可解析，只识别普通 CommonAce Allow/Deny 与已知继承标记。generic GR/GW/GX/GA 先规范化；未知 rights/mask、callback/object 等复杂 ACE 拒绝。InheritOnly 不计当前父对象授权，继承而有效的 ACE 仍须核；effective Deny 保守拒绝，不猜组成员关系或用 Allow 并集冒充有效 FullControl。SYSTEM 与 Admins 均须有效 FullControl；非 trusted 的有效 Allow 禁 DELETE/DELETE_CHILD/WRITE_DAC/WRITE_OWNER（合计 `0xD0040`），其余只接受已知目录权限。目标父此谓词不得替代 source/candidate/live 的严格 RootACL。

本机 ProgramData 的 Users 1179817/278 及 CreatorOwner InheritOnly 仅为该安全谓词的兼容正例，不能推导任意系统父目录安全；null DACL、非可信 owner、未保护或危险权限仍拒绝。[微软权限说明](https://learn.microsoft.com/en-us/windows/win32/fileio/file-security-and-access-rights)用于核对通用权限与有效/仅继承 ACE 的含义；以上更窄的拒绝策略由本项目裁决定义。同源/父句柄、fixedleaf、同卷、no-reparse、no-overwrite、发布后身份校验及 Nt 入口不变。

| init_phase / 实际事实 | 唯一安全推进 |
|---|---|
| intent，candidate 未创建 | 以安全描述符创建并落身份；创建后身份未落即中断，拒绝认领 |
| building，身份一致 | 仅补有限清单 marker/state并复验；未知内容拒绝 |
| ready | state/marker/hash/ACL/身份全验后记 publish_intent |
| publish_intent，candidate 在、live 缺 | 重验同一候选，按句柄不覆盖发布 |
| publish_intent，candidate 缺、live 身份匹配 | 复验后补记 published |
| 两者均在、均缺或身份不同 | REJECT，不能猜测、删除、合并或重新初始化 |
| published | live 复验后进入 copying；完整 payload 复验后才 prepared/PAYLOAD_STAGED |
| 任一持久化失败 | 保留最后可信阶段及现场，不返回成功 |

发布选用用户态 `NtSetInformationFile(FileRenameInformation=10)`（标准 ntdll 导出），以已持有的源目录句柄、RootDirectory 父目录句柄和固定叶名执行，ReplaceIfExists=false；保持同卷、ACL、安全描述符创建、限制替换共享、no-reparse 和发布后 live 身份复核。NTSTATUS 非成功或结果未知时保留现场；只有调用成功且最终身份匹配才记 published，不增加权限或绝对路径/copy/覆盖 fallback。禁止路径检查后换源、File.Replace 目录替代、跨卷 copy、覆盖/合并或重启后移动。仅发现批准 stage 父目录下一层 journal 及精确候选/live，多个候选拒绝；全程同一安装互斥。

**2026-11-02 技术补注（主控裁决）**：[微软官方说明](https://learn.microsoft.com/en-us/windows-hardware/drivers/ddi/ntifs/nf-ntifs-ntsetinformationfile)明确用户态使用 Nt 名称，FileRenameInformation 为 10，返回 NTSTATUS；不可与 Win32 FileRenameInfo=3 或 GetLastError 混用。[I3 独立记录](../../.codex/implementation-20261102/B3-I3-tests.md)及[原语汇总](../../.codex/implementation-20261102/B3-I3-evidence/native-interface-summary.json)表明，本机 Win11 x64/NTFS 的 Win32 相对 RootDirectory 在父权限、跨目录和布局对照后仍返回 87；同约束 Nt 组 5/5（四项实际目录行为及一项 IO_STATUS_BLOCK 布局）通过，含 Unicode、source/parent/live FileID、目标抢占拒绝和源/父替换阻断。仅选定已证可行的用户态入口，不新增业务需求或操作授权；不外推为所有 Windows/文件系统结论。

原 Win32 失败实验原字节/日志保留为比较证据；交付门选择 Nt 执行同一 namespace/身份/no-overwrite/真实句柄合同，不将 87 判成功，不 skip/xfail 或放宽功能断言。**上述为 2026-11-02 原语阶段证据，不等于 I3 完成**；2026-11-03 candidate02 父 ACL 19 绿及 I1/I2 保护 213 绿已冻结，协议 95 绿仅绑定此前 candidate01 的适配版本，不能套当前 candidate02。Raman 正进行 candidate02 同源复验/真实小根 native 装配准备，待独立签收；旧 33 RED 保留为修复前基线，不当作当前候选结果。管理员真实产品小根仅限获准隔离 TestDrive，不写 ProgramData；不扩大到安装、签名、部署或现场，不冒称断电安全。

**完成门**：resolver/rollback 需所有状态、两消费者及索引一致的隔离断点证据；真实按钮、句柄/ACL/会话/共享模式、小根发布在获授权的 Windows 隔离环境通过行为门后才能声明对应能力完成。小根还需 Unicode、目标抢占、源替换、跨卷、各写盘/发布断点与失败发现；API 存在不证明断电原子性。不支持/未知拒绝，Windows 未验不阻塞其他已满足前置的小修。未知现场动作不因登记合同获授权。

I4 仅由独立测试责任方维护行为门：实际 WorkingDirectory/helper 与相对归档成员预期，错误 CWD、绝对输入、扁平化、缺成员、同名目录、Unicode/UTF-8/listing 失败均应红。已有 S0 报告不证明真实 7z、包启动或真装通过。

<a id="winagent"></a>
## 7. P-02 / W2 / W3 / W4：WinAgent 局部边界

P-02 先核同一 Chatlog 资产是否支持 ffmpeg 专用绝对路径接口，支持则采用；不支持才独立验证 server 子进程 PATH，二者不叠加。只改 server child env，不改父 PATH/cwd、取钥进程、TEMP/TMP。ffmpeg 不能以“仅语音”裁掉，WXGF/动画等图片转换也需按同资产验证；它仍不是挂 hook 的必需条件。独验覆盖 exe 目录≠cwd、无系统 ffmpeg、空格/Unicode、同名诱饵、缺失/坏工具，以及 JPEG/PNG 和 WXGF/动画各自结果。

W2 无默认路由时仅取受管主接口唯一可信私网 IPv4：管理 flags 必须 UP 且非 LOOPBACK，UNKNOWN+UP+合法地址可接受，明确 DOWN/LOWERLAYERDOWN/DORMANT 拒绝。docker0/tun/VPN、多地址歧义、坏 JSON、接口变化不能猜 URL；仅确证 mirrored 后取回环。不启动已停 distro，地址发现与端口可达分开报告。

W3 扫描全链携带 complete/errors/已知字节下界及自有普通文件证据，不以 `or 0` 抹未知。不存在与拒绝访问分开；部分可读、迭代/stat 失败、预算耗尽不报完整。扫描/删除共用既有截止预算，仅已证自有普通文件参与。已知下界达既有容量阈值可触发对应判据，已证副本+低空间可触发原低空间判据；全未知且无副本证据不因低空间盲杀，独立 uptime 判据保持。未停 server 不删，冷却/效果退避及阈值仍归 05 §2.4.10、02 §7.2。

W4 沿用 64 MiB/5 备份与 key max=0 的原规则；轮转/打开/写入/flush/close 失败冻结旧 active 字节，继续排空子进程输出并计数丢弃新输出，不截断、不无限 append。诊断使用独立限频通路，不递归写坏 sink；按统一方案的 5 秒重试。旧泵 EOF/释放 writer 后新泵才接写，重启仍单 writer；启动 tail 占用计入预算。已有超大文件无法轮转只保证不增长，不宣称立即达总量上限，不删旧日志求绿。独验逐 I/O 断点、ENOSPC、诊断重入、重启与泵交接。

<a id="transport"></a>
## 8. A2：共享下行拒绝分类与 ACK 分层

owner 在共享 runtime 源；独验后固定新 wheel，QTrade 仅薄封装消费。源、wheel、实际导入必须同源；本文引用的架构快照 shared `5920041c068523fcbc932525aa73cd43195feae6`、njcb `3ddc36c78a56234fcddc9660ea36392960964027` 不是本席当前运行/对端配置核验。实施前冻结 peer schema/hash/读取时点及所有权，变化即重新对齐，不覆盖对端并行成果。

| 分类 | 处置 |
|---|---|
| 确定永久坏包 | 已确认陈旧 CONTEXT_SUPERSEDED、固定合同下无效 ACK 结构、不支持操作/合同、确定非法类型/范围等，使用固定业务原因码 |
| 暂态/未知 | 未来时间、账号未就绪、handler 未装配、DB busy/盘满/I/O、认证/网络故障、回执发布失败及未知异常继续重试/诊断 |
| 期限与时间错误 | 过期、非法时间、时钟领先分开判；不以 ProtocolError/ValueError 或错误文本整类永久消费，既有时间阈值不变 |

逐 manifest 原子记录拒绝原因、原封套/身份、终局消费状态、连续游标和必要 ip_ack；核 source/scope/kind/id/fingerprint，不嵌套调用自开事务 ack。持久隔离失败全回滚且不 ACK。暂存入口同样逐条分类，含暂存后过期；暂态控制失败不让依赖命令越屏障。前面已提交正常项保持幂等，未交 Bridge 的普通包仍 pending，不整批 ACK。

本地 `ack(source)` 仅代表消费；`data_ack` 仅停止不可变包传输重试；`context_ready`/执行 receipt 才代表相应业务结果。永久拒绝不伪造 ready/sent/failed，无效 data_ack 不生成 ACK-of-ACK，不新增负 ACK 协议。保留 data_ack 整批原子回滚、认证/身份/channel、scope+id+fingerprint 匹配；未知 ID 无副作用，不缓存待未来匹配，同 ID 异指纹不能确认。保留 source_done → receipt queue → mark_source → ack 链及 UNKNOWN，receipt 重投不再次原生执行；指纹匹配不等于独立发送方身份认证。

独验覆盖坏包在批前/中/后、隔离写/提交失败、未来时间/无 handler、暂存后过期、控制屏障、ACK 丢失/重投/整批失败、同 ID 异文、错 scope/channel、未知 ACK、UNKNOWN 和原生执行次数不变。

<a id="retention"></a>
## 9. M2：本地 owner 副本寿命与控制证据

E-18 只约束 QTrade 明确拥有的本地数据副本，不能套到 njcb/询价端历史业务、远端归档、共享 UNKNOWN 或控制证据。逐副本登记 owner、scope/账号/UID/epoch、读者、原始寿命锚点与到期动作；实施前补齐实际物理表/字段映射，不以表名笼统 DELETE。

**2026-11-03 消息期限层级澄清**：沿用 02 §2.8.4 的会话 > 账号 > 普通全局，NULL 向上继承；先选首个非 NULL 的配置，再施加 30 天上限及已生效的 critical cap/本次显式 cleanup cap。普通 global 是默认值，不是强制 cap，不能取会话、账号、global 三者最小值：global7/账号14/会话NULL 应为14；global7/账号14/会话30 应为30（均在没有更紧 cap 时）。账号/会话可以长于或短于普通 global；主 messages/FTS、native_capture_source、producer 与 host 的同一消息来源采用这一共同解析结果和原消息时间，不以入库/重试时间延寿。

critical 收紧上限与 normal global 分开保存/应用，回 normal 不自动回弹已生效上限；本次显式 cleanup cap 只能额外收紧，不能抹掉更短 scope，也不能被更长 override 绕过。commands_days、audit_days 等数据类别仍独立，不把消息 normal global 当作其期限；各类只再受其已生效 cap/既有上限约束。既有义务/副本首次冻结的 deadline 只可收紧规则保持；这不把普通配置层级变成三者 min。独立11门7 RED、producer2 RED和显式 cap/审计类2 RED是本轮修正依据，不将原实现的误删口径写成新合同。

**2026-11-03 command 副本字段映射（本轮主控裁决）**：已认证且来源证明绑定具体 command_id 的 `tx_message`、`fg_download`、`rx_command` 正文，以原 `command.created_at` 加本地 `commands_days` 计算保留期（≤30天，再受独立 critical/本次 cleanup cap），不采用消息账号/会话 override。`command.expires_at` 仅用于执行资格/原业务期限，不自动变为本地正文 TTL，不据此终结 UNKNOWN 对账。首次冻结期限只可收紧，重投或新信封时间不能延长；ACK、控制状态、UNKNOWN、source/cursor/高水位和指纹不变。

这是依据 02 §3.3 的 commands+results 分类、07 的独立配置及本节逐副本要求，**由本轮完成的精确字段映射**，不是声称旧文早已逐字段列明。未认证或无 command 证明的包不按名称/时间字段认领；不扩到通用未知包、邻 scope 或对端默认行为，不改执行协议或只读对账实现。独立执行 TTL/保留 TTL 红例先行，当前实现与验收状态只见进度页，不因裁决登记宣称已修复。

| 副本族 / owner | 读者与期限依据 | 到期动作与保留边界 |
|---|---|---|
| messages/FTS、native_capture_source；QTrade Store | UI、确认、backfill/canonical；原来源时间及 02/06 有效消息期（上限 30 天） | 有效期内已消费仍保可信恢复；到期终结数据恢复、清正文/索引，不把 local ID 消失当过期 |
| 已验证 producer 的 capture_message.event / capture_outbox.payload / capture_rejected.snapshot | producer 扫描、隔离恢复、发布；继承来源期限，不用 checked_at/last_at 重置 | 包括停用 grant 的自有副本；到期不重新入库/实时发布，仅保无正文有界诊断 |
| media 字节/元数据、raw、邮件 archive | 06 §2.10/§2.6.7 与 02 §7 的文件期/ref_count/last_ref_ms 规则 | 字节与元数据分别处理；共享 hash 不误删他账号引用，不另设期限或取消合法重取 |
| mail_delivery_obligation、mail_outbox/邮件正文 | sender/重试/撤回；义务按 §3，既有邮件行按 06 §2.6.7 | 未过期不因消费删除；到期与 claim 协调，SENDING/UNKNOWN 不伪造成成功/重发 |
| 明确归本地 owner/scope 的传输数据：ip_delivery.blob、tx_packet.blob、fg_download.blob、tx_message/event/publication.data、rx_command.command_json、rx_deferred.data | transport/恢复/发布；按来源数据类别继承原期限；已认证 command 三类副本按上方 commands_days 映射，需 owner 显式传入并核验 | 内容与账本分开处理；不自动扫描其他库/scope，不删整行控制状态求清空 |
| UNKNOWN、tx_outbox/fg_upload pending、rx_command 指纹/状态、tombstone、source/native/control/context/reset/fence、水位、ACK/序号/原始哈希 | 既有各 owner 的幂等、屏障、未知结果合同 | 本轮保持；MAX(seq)/高水位不回退，不据内容清理冒充 ACK 或清账 |

**2026-11-03 无凭据清理的窄边界**：共享内部入口 `server.transports.scrub_retained_replicas` 仅接受关键词参数 path、owner_scope、file_identity、source_deadlines、now、limit；file_identity 为 fsid/inode，owner_scope 沿既有六个公开身份字段。只识别固定 publication/receiver 账本，先核文件/owner/scope，再允许写入；不构造 Binding/Codec/gateway/transport、不读取认证状态或传入 keys，不恢复 grant/账号/发送授权。

仅增加两个窄元表：`replica_policy(scope,owner,identity)` 保存显式 opt-in 公开身份；`replica_provenance(scope,owner,table_name,row_id,body_digest,source)` 保存精确副本来源证明，无密钥。证明与真实已认证入站暂存、出站封装/持久正文在同连接事务登记；未 opt-in 默认不记录/不清理。离线清理只接受既有 policy 及逐表逐行、摘要匹配的证明；缺证明/摘要错配为 unverified，不按相同 ID、邻 packet 或相同密文推断来源，不为旧根补造证明。仅擦正文及既有期限处理，不改 ACK、UNKNOWN、控制/序号/指纹；原总 limit、防复活、原子性保持，不建立通用扫描/清理框架；共享媒体 M:N 另按下方已裁决引用/代次合同，不因 keyless 局部通过宣称完成。

物理清点必须区分 producer 的 `capture.sqlite3` 与其独立 `publication.sqlite3`；capture 内副本通过不能证明已传输 blob 生命周期闭合。grant 撤销后仍须在已验证 owner 精确根内接入 coordinator/Maintenance 清理，包括对象释放和 Store 重开；不以恢复凭据或扫描未知库替代。host/retired 传输账本同属原 M2 范围，窄 helper 通过不代替实际调度接线。[四源接口及冻结](../../.codex/implementation-20261102/B6-keyless-impl.md)、[capture 传输库反例](../../.codex/implementation-20261102/main-B6-keyless-tests.md)为本次承接依据；这些 shared 源修改须由新 wheel 承接并完成独立实物验货；源码/helper 通过不能代替该门。

**2026-11-03 媒体获取代次、多引用与 inline 不可变包裁决**：本段承接主控媒体方案末节及 rulings，限定本地副本生命周期，不新增 wire/config、消息类型/ID、纯文本降级协议或图片发送。典型消息源30天、媒体7天分别计期，仍服从各自有效配置及来源上限；媒体到期不删除仍在消息期内的 canonical 文本/FTS。source 已冻结期限只可收紧，重试时间、spool 存在或 ready 去重都不是新获取。

SDK 窄入口为 `register_retained_media_refs`，关键词参数 path、owner_scope、file_identity、references、now（秒）；身份与既有 deadline 登记一致。每条引用含 source（原 event）、target_kind（manifest/event）、既有 wire target_id、media_id、first_seen_ms、ready_ms、sha256、media_deadline_ms（最后有效整数毫秒）。返回与输入同序的 reference_id/live/effective_deadline_s；reference_id 为 `mr-` 加 scope、owner_user_id、source、target_kind、target_id、media_id、first_seen_ms、ready_ms、sha256 固定字段数组的 digest，不含可变 deadline。有效截止取已有 source deadline 与 `(media_deadline_ms+1)/1000` 中较早者；source 基准缺失整批拒绝，登记不能重设 source 或冒充认证 provenance。

获取代次由 media_id/first_seen_ms/ready_ms/sha256 标识，同代次跨 source 的媒体期限只收紧；退休引用不可复活。固定 chunk 任一合法有效引用仍在则保留，全部引用退休后擦除；新合法 source 或仍有效 source 的真实新获取可登记新引用，普通 ready 去重不刷新 ready_ms。`publish_manifest`/`_Store.packet` 的本地 `retained_media_refs=()` 只传 reference_id tuple，不入 wire；先核引用、目标、代次、原 fingerprint 与 provenance，原子恢复本地正文，不因恢复主动上传。

inline 复合原包须 source 有效且**每份内含媒体**分别有匹配有效引用才能使用，不能以任一引用存活保全部附件。任一媒体到期就暂停原整包重试/重放，清 tx_packet/ip_delivery 整段正文；host_event/host_media/tx_event/rx_deferred 保原快照骨架，仅定点移除 attachments[].content_base64，缺媒体骨架不得被出口当完整包发送。固定 chunk 的明文 data 同样受媒体期限约束。canonical 文字保持原消息期，不随媒体到期删整条消息；native_media manifest 按复合媒体包整体处理，不以它的恢复替代 event inline 恢复。

合法新获取只能填回已核原字节，完整匹配 original_hash/packet fingerprint；多附件须全部恢复后原包才可用，不从当前 canonical 拼历史，不生成新 eventID/seq/chunkID，不重发原消息，不改 ACK、UNKNOWN、source seq/hash、first/last/attempts/replay 等控制事实。恢复的引用登记不得延长原 source。未 opt-in/未知共享消费者维持原边界。

host 在 prepare_media 前后核 source 与实际媒体代次，先登记引用再落 spool，旧已发 chunk 也承接新增引用/必要本地恢复。清理按短 host 锁冻结/登记→释放 host 锁做 shared 清理→短锁复核完整引用集合和代次后删本 owner spool；不只核本批或 source cursor，失败/预算耗尽保留重试。正文与原生执行锁不删、不用超时绕过。

此处为正式目标行为，不代表实现已闭合。SDK11/联合123/runtime2623及2.2.19外41/内123为各自冻结的既有通过事实；最新只读审查[真实探针结果](../../.codex/implementation-20261102/B6-media-sdk-review-evidence/results.json)已暴露新缺口，主控判不能放行，待独立 RED/修复。host 原3+新8接线亦未验收；不修改测试或用旧通过数抵消新反例。

每次扫描/stage/refresh/发布前复核有效期与身份，并与清理共享既有 owner 锁，避免线程持旧副本复活内容。秒/毫秒明确转换，老行不得 DEFAULT now 延寿；无法核验旧数据归属/寿命不能伪称清理闭环。到期数据不因等消费 ACK 无限延长；有效期内不得按消费游标立即删。人工正文清理、到期、canonical、账号迁移分别处理，本地清理不向对端发送空正文/撤回。

有界批次/增量清理，不整库复制或全量 VACUUM，不遍历任意 SQLite/递归删根；shared 构造、导入、升级默认不清任何其他 owner。独验覆盖更严期限/30 天、有效期 backfill、canonical 换 ID、离线/停用 grant、到期重启和并发不复活、所有邻账号/scope/远端归档/njcb 历史数据零变更、UNKNOWN/控制证据不变。上述映射、读者和清理证据未闭合前不得宣称 M2 完成。

<a id="frontend"></a>
## 10. M3 / M4 / M5：前端请求生命周期与独立容量

M3 首屏和分页绑定单调 generation、account、cursor；A→B→A 不能复用旧世代。旧成功/error/finally 一律不能写新 items/error/loading；同 cursor 单飞，按 session.id 去重，旧分页不覆盖新首屏。

M4 预览写回同时核详情 ID、附件、generation 与抽屉 open；切详情/附件、关闭（即使未卸载）、卸载均失效。确认当前归属后才建 object URL，并与释放配对；202/410/迟到错误不得污染当前预览。用户主动下载与预览取消独立，不能共用取消误伤下载。

M5 仅限回执只读 GET：详情 4 与回执 2 分池，account+trace 单飞，等待最多 256 个不同键，获得名额后才开始 15 秒时限。数值来自统一方案的实施初值，尚未证明实际吞吐，不新增全局配置或扩展其他请求重试策略。满载只留一个合并补查标记，容量释放后沿已有 items 增量扫描，选中详情优先；不得建第二个无限队列、无界 Promise 或全量状态副本。

失败/null 每世代只尝试一次，不立即重排；command_done、重连、手动重试使相关世代失效后可再查，旧在途结果失效后最多补一次。共享订阅者各带写回世代，单人离页不取消其他订阅；全部退出、取消、超时、失败结算等待者并还容量，长期索引有界。回执不替代原生消息确认，不改认证刷新/429/发送/安装/导出合同。独验至少含 257 慢回执下详情前进、重复更多、乱序首屏/分页、多附件、关闭未卸载、共享订阅退出与长期回收。

## 11. 分阶段验证与停止条件

每阶段由独立测试方先证明红例，再实施、开发测试、独立验收；阶段门通过后沿统一方案依赖继续。本席仅落文档，不修改产品/测试/规范门。文档门、隔离行为、静态包、Windows 行为与真实联合链分别报告，均需绑定各自实际源码/资产；不从一层推导另一层通过。

本次文档门为在 docs 目录执行 `timeout 120 python3 check-truth-tables.py`。该门不等于新增合同全部已有可执行负例；不支持的规则交独立测试方，不能改门求绿。文档交接列当前冲突处理、原字节备份、实际验证与未验项；HANDOFF 不改为完成。全部 20 项、共享 wheel/实际导入、Windows 隔离门及必要联合验收未完成前，整体状态保持进行中。
