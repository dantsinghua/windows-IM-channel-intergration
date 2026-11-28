# Windows IM 当前核心链路代码审查（2026-11-02）

安琳，本轮审查于 **2026-11-01 开始，跨午夜于 11-02 完成**。综合结论 **REQUEST CHANGES**：共 **16 项确定发现，CRITICAL 0 / HIGH 7 / MEDIUM 9**。code-reviewer 结论为 **REQUEST CHANGES**，architect 结论为 **BLOCK**。本报告汇总已完成的三路独审及主控复核，不代表全仓逐行穷尽，也不把全部问题归因为 10 月 30 日新增。

## 1. 基线、职责与证据口径

- 工作区：`/mnt/c/users/anlin/desktop/work`；分支 `main`；HEAD `d46403222eba27b49514d43c289ae16e34e56291`。文档席接手时产品工作区干净。
- 范围：安装器独审覆盖 17 个变更文件及状态/入口调用链；WinAgent 独审覆盖 18 个变更运行文件及调用链；架构独审覆盖当前源码及冻结 vendor runtime；主控另审采集持久化、保留期和前端异步链路，并复核安装顺序、rollback、stage 与 A1/A2 调用链。
- 遵循 [AGENTS.md](../../AGENTS.md)、[配置变更保护机制](../../.codex/CONFIG_CHANGE_GUARD.md)及当前基线规格。实现、测试、独立验收和文档职责分离。本席仅新增本报告，不改代码、测试、规格、HANDOFF 或其他角色成果。
- 主控原始输入：[main-findings.md](../../.codex/review-20261101/main-findings.md)、[main-probes.json](../../.codex/review-20261101/main-probes.json)、[main-source-hashes.json](../../.codex/review-20261101/main-source-hashes.json)。文档席核对五份源码哈希全部匹配，读取了追加的 I4 单项复核。三路独审结果由主控交接提供；本报告保留关键输入、输出与边界，离开本机仍可理解结论，不依赖忽略目录中的附件才成立。
- **静态**：依据当前文件和控制流确认；不等于真实安装或现场复现。**本轮合成执行**：审查方以隔离输入执行当前实现或抽取的当前函数，必要时使用假 API/内存库；不等于原生桌面、真实网络或完整浏览器验收。文档席只核证据与行号，未重跑业务探针。
- 路径均相对仓库根，行号绑定上述 HEAD；归档成员行号另行标明。修复建议是最小整改方向，不构成规格变更或执行授权。

### 原要求与旧行为保护矩阵

| 维度 | 本轮处置 | 保留及未验边界 |
|---|---|---|
| 地址、认证、配置持久化 | A1 登记保存版本与实际应用不一致 | 保留 URL/两钥编辑、本地 owner、Vault、保存后不被对端覆盖；未改配置、未读取秘密 |
| 工作台、账号与目录 | M3/W2 登记错配；身份规则仅列精简建议 | 稳定 ID、账号授权、独立 slot、离线目录语义保持；未发布目录、未重绑 |
| 邮件与对端 | A2 仅核冻结共享 runtime | 保留邮件收发及路由；不修改对端仓库/配置，不发新协议，不将入站认证当双向完成 |
| 安全与旧状态 | M1/M2、I1～I3、W1/W3、A2/A3 登记缺口 | 身份、CAS、UNKNOWN/journal、登录态、历史数据与可信进程所有权保持；不清队列或恢复账本 |
| 文案、规格、发布 | 仅汇总现有审查 | 不新增规则、产品文案或裁决；无修复、无重打包、不提交/推送、不外发 |

## 2. 发现摘要

按严重度及业务影响排序；ID 沿用各审查来源，不重新编号。

| 顺序 | ID | 严重度 | 确定问题 | 证据层级 |
|---|---|---|---|---|
| 1 | M1 | HIGH | 企点消息/游标已提交，实时事件尚未持久化时失败，实时触发丢失 | 静态＋本轮合成执行 |
| 2 | A2 | HIGH | 永久无效 manifest 未隔离、未消费，持续阻塞正常下行 | 静态＋本轮合成执行 |
| 3 | A1 | HIGH | 启动失败对象复用旧配置，却报告新 revision 已应用 | 静态＋本轮合成执行 |
| 4 | M2 | HIGH | 恢复源保存完整正文，却未纳入保留期清理 | 静态＋本轮合成执行 |
| 5 | I1 | HIGH | 安装顺序与续跑表不一致，跳过镜像/rootfs/网络校验 | 静态控制流 |
| 6 | I2 | HIGH | 回滚状态被失败状态覆盖，续跑反复验证官方内核 | 静态控制流 |
| 7 | I3 | HIGH | 根目录初始化中断后，可信自有根缺状态而无法恢复 | 静态控制流 |
| 8 | I4 | MEDIUM | 归档质量门仍断言旧源码形式，当前确实失败 | 静态＋本轮隔离测试执行 |
| 9 | A3 | MEDIUM | 单个 collector 停止异常截断其余资源收尾 | 静态＋本轮合成执行 |
| 10 | W1 | MEDIUM | 活跃 poll 中取消登录漏掉讲述人最终清理 | 静态＋本轮合成执行 |
| 11 | W2 | MEDIUM | 无默认路由时误认唯一私网接口为 Agent 地址 | 静态＋本轮合成执行 |
| 12 | W3 | MEDIUM | 副本目录不可读被当作零副本和清理完成 | 静态＋本轮合成执行 |
| 13 | W4 | MEDIUM | 日志轮转失败后截断原日志，丢失旧诊断证据 | 静态＋本轮合成执行 |
| 14 | M3 | MEDIUM | 旧账号会话响应覆盖新账号列表及分页游标 | 静态＋本轮合成执行 |
| 15 | M4 | MEDIUM | 迟到媒体响应覆盖当前详情，卸载后可能泄漏对象 URL | 静态＋本轮合成执行 |
| 16 | M5 | MEDIUM | 回执 GET 脱离消息刷新限流，无界叠加 | 静态＋本轮合成执行 |

## 3. HIGH：7 项

### M1：企点提交后、事件持久化前的失败窗口

- **位置**：`src/qtrade_agent/adapters/qidian/poll.py:231–245`；`src/qtrade_agent/store/store.py:922–935`；`src/qtrade_agent/ossbox/xunjia_v22.py:265–276`。历史补扫另见 `src/qtrade_agent/ossbox/history_publish.py:58–75`、`src/qtrade_agent/adapters/qidian/history_native.py:100`。
- **触发与影响**：`ingest_batch` 已提交消息及游标，`Events.emit` 尚未成功写入 outbox 时异常或进程中断。下一轮从新游标继续；人为重扫的未变消息也因 `inserted=False, changed=False` 不再发事件。同批后续尚未发布的行受同样影响。outbox 重放不能恢复从未入表的事件。**原生 history 补扫存在，但标为 `historical=true`，不能替代实时业务触发；并非消息正文必然从所有路径永久丢失。**
- **证据**：静态＋本轮合成执行。真实 Store 内存库、FakeMainDb，对发布注入 `OSError` 后恢复并重试，结果 `messages=1, message_events_after_retry=0, cursor=1`。
- **最小修复**：同一事务持久化消息、待发布事件与采集游标，提交后广播；复用现有 outbox，并以同一事件身份重试，不另造补扫队列绕开原子性。
- **测试缺口**：首条/批中事件写失败、提交后广播前崩溃、重启补发和去重；历史补扫不能误触发实时业务。

### A2：永久无效 manifest 阻塞后续正常下行

- **位置**：`vendor/xunjia_collector_runtime-2.2.12-py3-none-any.whl` 内归档成员 `server/receiver_ledger.py:111–120`、`server/institution_transport.py:148–160`、`relay/collector_bridge.py:42–53`、`server/transports.py:147–161`。这些不是仓库中的同名源码路径。文档席复核 wheel SHA256 为 `699d16cc6d2f799f4b3400b135f4ca2e9e61b055342351d39f72460e2e3552e6`。
- **触发与影响**：有效验签封套携带旧 `activate_context` 或业务无效 `data_ack`。旧 context 抛 `CONTEXT_SUPERSEDED`；manifest 循环无逐条隔离，在 ACK 前退出整个 poll。桥接层归约成 `FILE_GATEWAY_DOWNLINK_UNAVAILABLE`，未 ACK 行每轮重返，阻塞后续正常包；重建 transport 也不能消除持久阻塞。
- **证据**：静态＋本轮合成执行。架构独审两个探针各运行三轮，正常处理均为 0，重开 transport 仍阻塞；主控复核共享 wheel 调用链支持结论。未连接真实文件网关。
- **最小修复**：逐条区分永久协议拒绝与暂态故障；前者持久隔离、保留诊断后完成消费，后者重试。保留 UNKNOWN 与原账本，不清队列。须在共享 runtime 源修复、验证并更新冻结 wheel，不直接篡改二进制归档。
- **测试缺口**：旧 context/无效 data_ack 与正常包混排、跨重启隔离持久性、暂态错误仍可重试、消费/隔离的幂等性及 UNKNOWN 不被误清。

### A1：旧 transport 被标记为新配置已应用

- **位置**：`src/qtrade_agent/app.py:1198–1207`；`src/qtrade_agent/ossbox/institution.py:447–448`；`src/qtrade_agent/ossbox/routes.py:24–28`。
- **触发与影响**：对象先赋值再 `start`；`start` 暂态失败后对象仍保留。用户保存新 URL/凭据 revision，重试复用旧 transport；启动成功却从当前 `saved()` 读取新 revision，接口因此误报 `applied=true`。页面的应用状态与实际通信配置不一致。
- **证据**：静态＋本轮合成执行；架构探针 `runtime_url_old=True, new_revision_reported_applied=True`，主控复核支持。
- **最小修复**：固定构造时配置与 revision 快照；保存版本变化后，确认旧失败对象完全停止再重建，不能只更新应用标记。保留本地配置所有权及保存/运行分离。
- **测试缺口**：现有 `test_windows_compat_20261030` 只测 factory 抛错、未生成对象；需覆盖对象已生成但 start 失败、期间保存新配置、旧对象停不净及后续重试。

### M2：恢复源正文副本绕过保留期

- **位置**：`src/qtrade_agent/store/store.py:180–225`；`src/qtrade_agent/maintenance.py:386–439`。规则依据：`docs/00-共享基线与口径.md:589` 的 E-18 本地数据最长 30 天。
- **触发与影响**：正常微信采集写入 `native_capture_source.payload_json`，保留完整正文，不以 capture grant 存在为前提；无外键级联、TTL 或 retention 删除入口。消息清理后正文副本仍在，正常和紧急清理均不能回收该副本，数据库及备份持续增长。
- **证据**：静态＋本轮合成执行。写入 40 天前合成消息后执行真实 `cleanup_once`：`deleted_messages=1, messages_after=0, capture_rows_after=1, body_still_present=true`。
- **最小修复**：明确恢复源保留期并有界清理，覆盖已消费、未消费、隔离事实到期的处置；保留身份及 UNKNOWN 语义，不能直接清空恢复账本。
- **测试缺口**：带恢复源记录的过期清理、无消费者持续采集、消费滞后到期、critical 缩短保留期。

### I1：安装执行顺序与续跑顺序分叉

- **位置**：`installer/engine/modules/QTrade.Exit.psm1:79`；`installer/engine/qtrade-setup-engine.iss:998,1152,1161`；`installer/engine/run-step.ps1:687–714`。
- **触发与影响**：状态链为 `DISTRO → IMAGES → WINAGENT → CLIENTS`，实际先执行 WINAGENT 后 IMAGES。WINAGENT 完成后中断，`Get-QtResumeStep` 返回 CLIENTS，`ResumeStepIndex` 返回 9，跳过 IMAGES，包括镜像存在、rootfs 哈希及 Docker 网段校验。
- **证据**：静态控制流；独审及主控均复核，**没有真装中断复现**。
- **最小修复**：统一实际执行顺序和续跑映射，保留镜像及网络验证，不靠更改状态标签跳过阶段。
- **测试缺口**：分别覆盖 WINAGENT 完成后/IMAGES 前、IMAGES 完成后/CLIENTS 前两个中断点，核实际分派和校验是否执行。

### I2：已回滚状态被覆盖，续跑进入重复失败

- **位置**：`installer/engine/qtrade-setup-engine.iss:1017–1022,1070–1074`；`installer/engine/run-step.ps1:471–473,508`。
- **触发与影响**：内核失败回滚后，先记 `KERNEL_ROLLED_BACK`，随后被 `FAILED:KERNEL_VERIFIED` 覆盖。下次续跑进入 `verify-kernel -SkipShutdown`，不重新写目标 kernel，却对已恢复的官方内核进行目标内核复验，继续失败。
- **证据**：静态控制流；主控复核支持，**没有真实切内核/回滚复现**。
- **最小修复**：区分“已回滚”与“已写目标内核待验证”；重新切换仍遵守确认及影响边界，不无条件 shutdown。
- **测试缺口**：回滚成功后续跑、回滚未完成、目标已写待验证三类状态及再次切换的确认分支。

### I3：根目录初始化中断后无法识别自有事务

- **位置**：`installer/engine/modules/QTrade.Stage.psm1:423–442`。
- **触发与影响**：创建根、ACL、journal、marker 后才写初始 `install_state`。此间中断，下次因状态缺失报 `PARTIAL_COPY_OWNERSHIP_UNKNOWN`，自有根不能恢复；此前旧安装可能已经清除。
- **证据**：静态控制流；主控复核支持，**未在真实安装根复现**。
- **最小修复**：仅对可信事务身份、内容受限的初始化窗口提供恢复；不放宽未知目录、身份不符或歧义目录的拒绝规则。
- **测试缺口**：逐个初始化写入点中断，可信 marker/journal 恢复及伪造、缺失、歧义、异常内容的拒绝负例。

## 4. MEDIUM：9 项

### I4：归档质量门的旧源码断言失效

- **位置**：`installer/tests/test_spec_consistency.py:696–701`；`installer/build/build.ps1:578–583`。
- **触发与影响**：测试仍要求字面串 `Push-Location $StageDir`；当前实现用 `Invoke-QtBuildNative -WorkingDirectory $StageDir`。质量门确实红，但不证明归档路径实际错误，**也不是新编包失败**；本轮没有构建新包。
- **证据**：静态＋本轮隔离测试执行。独审三个静态测试文件 `140 passed / 1 failed`。主控另复核 `installer/tests/test_spec_consistency.py::test_build_verifies_archive_against_manifest`，`1 failed / exit 1 / 0.50s`，原因为上述旧断言；该单项与独审集合重叠，不另累加。
- **最小修复**：由独立测试方改为验证实际 WorkingDirectory、相对归档路径及错误路径负例，不能删门或由被挡住的实现方绕过门。
- **测试缺口**：行为等价执行器覆盖、错误工作目录/绝对路径负例；实际归档结果须在后续获准构建后独立验证。

### A3：停止异常阻断后续收尾

- **位置**：`src/qtrade_agent/ossbox/xunjia_v22.py:431–437`；`src/qtrade_agent/ossbox/institution.py:451–461`；`src/qtrade_agent/app.py:1241–1263`。
- **触发与影响**：worker 等待 120 秒可超时；institution 顺序停止任一 host 失败，后续 host 被跳过；异常继续传播，webhook、adapter、bus、Store 的收尾也跳过。
- **证据**：静态＋本轮合成执行。第一个 host 注入 `TimeoutError` 后，第二个 host、bus、store 的停止未被调用。
- **最小修复**：分阶段收尾并聚合错误；尚未静默的线程仍需其对象引用、租约及数据库，不能简单吞错后关闭 DB。
- **测试缺口**：collector stop 异常链、后续可独立资源收尾、未退出线程依赖保护、重试收尾和错误汇总。

### W1：活跃 poll 取消漏掉讲述人清理

- **位置**：`winagent/src/qtrade_winagent/wechat.py:1181–1198`，取消后 poll 的短路见 `:1082`。
- **触发与影响**：poll 活跃时 `login_cancel` 只 cancel 并返回 `cleanup_pending`，跳过 `_finish_cancel`；poll 异常/close 只收 chatlog，后续 poll 因 cancelled 返回 idle，不请求 `narrator_stop`。既有遗漏被新的 existing-narrator 拒绝机制放大，后续仪式可能受残留阻碍。
- **证据**：静态＋本轮合成执行。always 模式讲述人启动后执行 poll → cancel → poll → close，仍 running，记录中只有 start 调用。未操作真实 Narrator。
- **最小修复**：统一取消最终清理，保持可信 PID、创建身份及所有权校验，不能按进程名杀进程。
- **测试缺口**：活动 poll 与取消的交错、重复取消、close 兜底及非本次所有进程的拒绝。

### W2：无默认路由时误取其他私网接口

- **位置**：`winagent/src/qtrade_winagent/user.py:207–222`，关键为 `:215`。
- **触发与影响**：默认路由为空时移除 `dev` 限定，遍历全部接口，只要唯一私网 IP 就接受，未验证接口归属和状态，可能发布不可达或错误 Agent 地址。
- **证据**：静态＋本轮合成执行。`nat`、`routes=[]`、仅 `docker0 DOWN 172.17.0.1`，最终发布 `http://172.17.0.1:17600`；没有 NAT 实机验收。
- **最小修复**：验证受管接口归属与状态，不以“唯一私网地址”猜测；保留已确认 mirrored 与显式配置语义。
- **测试缺口**：残留 Docker/VPN 接口、DOWN 接口、无路由、歧义接口与有效受管接口。

### W3：不可读目录被归约为零副本

- **位置**：`winagent/src/qtrade_winagent/win/wechat.py:380–410`，`scandir/stat` 错误处理在 `:385–399`。
- **触发与影响**：扫描捕获 `OSError` 后返回空列表或跳过条目，权限不足被当作没有副本，清理回报可能为 `complete=true, failed=0`。临时卷仅剩 1 字节且 server 已确认归属的合成场景，也因 copies=0 不回收。**独立临时卷告警仍有效，不是所有磁盘保护失效。**
- **证据**：静态＋本轮合成执行；注入 `PermissionError` 得到上述结果，未操作真实账号目录。
- **最小修复**：区分不存在与不可读，未知事实显式诊断，不能返回假零；保留只清可信归属副本的边界。
- **测试缺口**：scandir/stat 分别拒绝、部分可读、真实空目录、低空间与所有权组合，以及不完整结果的状态传播。

### W4：轮转失败截断旧日志

- **位置**：`winagent/src/qtrade_winagent/win/wechat.py:306–316`，关键为 `:310–313`。
- **触发与影响**：轮转 rename 失败后以 `wb` 打开原日志并清空，没有诊断，导致排障证据丢失。
- **证据**：静态＋本轮合成执行。临时目录中将 `.1` 目标建成目录，制造轮转失败，原 `OLD-TRACE` 变为 `NEW`。
- **最小修复**：在有界磁盘预算内保留原日志，继续排空子进程输出，记录限频错误、丢弃计数与重试；不能用无限 append 规避截断。
- **测试缺口**：现测试只保证输出泵存活和大小上限，缺旧证据保留、失败诊断、重试与磁盘上界的联合断言。

### M3：会话响应跨账号覆盖

- **位置**：`console/src/stores/messages.ts:151–160`；`console/src/pages/msg/MsgPage.vue:95`。
- **触发与影响**：A → B 切账号后，B 响应先到、A 后到，A 会话及游标写入 B 筛选；旧分页响应同样可追加到新列表。
- **证据**：静态＋本轮合成执行。执行当前函数源码配合合成 refs/API promises，结果 `selected_account=B, displayed_account=A, cursor=cursorA`，不是完整 Vue/浏览器验收。
- **最小修复**：请求捕获账号/查询版本，写回前校验；切换重置游标，分页有界单飞并按 ID 去重，复用现有过期响应规则。
- **测试缺口**：切账号逆序响应、切换时分页在途、重复分页及游标归属。

### M4：媒体响应脱离详情生命周期

- **位置**：`console/src/pages/msg/MsgPage.vue:93,107–109,118`。
- **触发与影响**：A 图片未完成即切换 B，B 先完成、A 后完成，A 覆盖 B 媒体；卸载后的迟到响应还可能创建无人释放的对象 URL。
- **证据**：静态＋本轮合成执行。执行当前 `openMedia`，请求 A、清除、请求 B、按 B/A 返回，结果 `last_requested=B, displayed=blob:A`；卸载分支的资源风险由静态控制流确认。
- **最小修复**：详情/媒体请求绑定版本或取消信号，切换、清除、卸载时失效；仅当前请求创建及展示对象 URL。
- **测试缺口**：逆序完成、关闭/卸载期间完成、取消后迟到响应、对象 URL 创建与释放配对。

### M5：回执 GET 绕开刷新并发限制

- **位置**：`console/src/stores/messages.ts:83–93,105–130`。
- **触发与影响**：详情请求虽限流，但 `void loadResult(fresh)` 后立即释放名额；详情快、回执慢时 GET 可持续叠加，同 trace 也没有共享进行中请求，增加浏览器及后端压力。
- **证据**：静态＋本轮合成执行。当前 store 源码配合 257 条合成出向行，详情刷新完成时仍有 `257` 个 `commandsApi.get` 未完成。
- **最小修复**：回执纳入有界调度，按账号＋trace 单飞；列表仅按必要错误详情状态读取，详情按需读取；命令回执仍不能替代原生确认。
- **测试缺口**：慢回执大量刷新、同 trace 去重、失败释放名额、切账号/离页期间在途请求以及并发峰值上限。

## 5. 本轮验证记录与未验边界

以下为各责任方本轮结果，**互有重叠，不合计通过数**；文档席没有重跑这些业务测试。

| 来源 | 结果 | 解释与限制 |
|---|---|---|
| 主控既有回归 | `125 passed / exit 0` | `test_poll_maindb.py`、`test_maintenance.py`、`test_qidian_reply_decode.py`；未覆盖上述故障窗口 |
| 主控合成探针 | M1～M5 均取得复现输出 | 内存库/临时目录；前端为实际函数源码＋合成 refs/API promises；非真实账号或完整浏览器 |
| 安装独审静态测试 | `140 passed / 1 failed` | 三个静态测试文件；失败为 I4 旧源码断言 |
| 主控 I4 单项复核 | `1 failed / exit 1 / 0.50s` | 与独审失败重叠；不是新编包失败 |
| 安装独审其他检查 | 11 个变更 PowerShell 文件 Parser 零错误；bash 语法通过；26 个锁定依赖/清单、两 wheel 哈希、7 个顶层依赖一致 | 静态检查，不是真装或本轮构建证据；ProgramData/QTrade 在该独审前后均不存在 |
| WinAgent 主集合 | `181 passed / 2 skipped / 1 deselected` | 两项 Windows 路径/卷测试跳过；文件占用测试排除 |
| WinAgent 补充集合 | `19 passed / 6 deselected` | 排除内核范围；与主集合不相加 |
| WinAgent 静态检查 | 18 个运行文件 AST 通过，CRLF diff 检查通过 | Ruff 不可用；未取得 lint/typecheck 通过证据 |
| 架构独审 | A1～A3 隔离合成执行支持结论 | 当前源码＋vendor wheel；无真实文件网关、账号或桌面执行 |
| 文档席 | 五份主控源码哈希全部匹配，wheel 哈希及引用行号核对完成 | 只读核验及本报告写入；文档对账结果见下方 |

主控探针初次有 PYTHONPATH/fixture 接口配置错误，成功复跑前已修正；没有修改产品代码或测试门，不能将初次环境错误当成产品发现，也不把复跑写成首次即成功。

### 不计入 16 项的安装覆盖缺口

- 已启用功能但缺 WSL 包仍进入 WSL_MSI，尚无确定阻断证据。
- WSUS 用例被 MEM_LOW 提前结束，未验证完整链路。
- BuildSpace 只约束 BudgetPath 所在卷；rootfs 脚本自身无宿主/VHDX 监控，外层是否补足未核，不能据此断言整体监控缺失。
- Kill 失败、等待 5 秒仍未退出的路径未测。

### 真实环境与发布边界

本轮未真装、未构建、未启动服务、未发 ADB、未执行真实发送/回执或账号链路。WinAgent 未进行原生桌面、句柄及 NAT 实机验证；安装 I1～I3 未做真实中断/回滚恢复。无干净 Win10/Win11 安装、重启、RDP/多用户、长时运行或生产验收结论。

10 月 30 日上一包的 `ACCEPT_STATIC_PACKAGE` 是当时冻结产物的静态验货结论，**不等于上述故障窗口已测**；本轮不改写历史通过记录，也不据当前源码审查推导上一包现场已发生故障。HANDOFF 顶部旧 HEAD/dirty 是 10 月 30 日快照；当前基线以本报告实核 HEAD 为准。

## 6. 精简建议（不另计确定缺陷）

| 范围 | 建议 | 必须保留的差异/边界 |
|---|---|---|
| 安装状态 | 状态转换与续跑映射在一处定义 | 保留实际阶段校验、回滚与确认分支 |
| 安装执行工具 | Native 与 BuildSpace 重复参数转义可复用纯函数 | 不合并两种执行器的生命周期/预算职责 |
| WinAgent 取消 | `wechat.py:367–382` 的 `_probe` 与 `win/wechat.py:48–63` 的 `_blocking` 可复用取消后等待线程退场的小工具 | 不提前释放线程仍持有的资源/所有权 |
| WinAgent 回收 | 多处标记复位统一 | 保留阶段冷却及效果退避差异 |
| 原生账号筛选 | `src/qtrade_agent/ossbox/institution.py:130–133,185–191,234–239,261–269` 的有效性和 `(channel,self_uid)` 唯一性抽取无状态纯函数 | 保留目录显示离线账号语义，不增加缓存注册中心 |
| 采集持久化 | 复用现有 outbox 统一原子提交 | 不另造恢复队列，不混淆实时与 historical |
| 前端请求 | 小型版本校验/有界单飞工具复用 | 各资源保留独立筛选、授权及生命周期，不引入大型状态框架 |
| 消息转换 | `events.message_payload` 与 `api.serialize.message_view` 可共享纯视图转换 | 先锁定兼容合同，再附加事件字段；API 的 `trace_id/confirmed_by` 与基础事件差异不能直接抹平 |

## 7. 建议整改顺序与交接停止点

1. 先处理七项 HIGH（M1、A2、A1、M2、I1、I2、I3）及 I4 质量门，由各自责任方完成修复和独立故障回归；共享 runtime 按源修复、冻结 wheel、承接验证的顺序推进。
2. 再处理取消/停止收尾、磁盘与日志清理、网络发现和前端竞态/并发；同时补齐相关异常和交错用例，不把现有绿灯当故障窗口覆盖。
3. 公共层精简放在回归护栏下小步进行，不借此改变身份、配置 owner、历史语义或现场授权。

本轮停止点为审查汇总及文档对账完成。**16 项均为待整改发现，本轮无修复、无重打包、不提交/推送。** 后续真实安装/业务验收及发布需按具体授权范围另行安排。

## 8. 文档验证与证据差异

- 本席仅新增本报告；代码示例不适用，未加入未经执行验证的操作示例。
- 文档门：2026-11-02 在 `docs/` 实际运行 `timeout 120s python3 check-truth-tables.py`，**exit 0，总判定“真值表全部一致”**；仍有 5 项 MIRROR 取值缺失提示需人工核，脚本未判红。本席未扩大处理范围；该门不替代业务或安装验收。
- 证据口径修正：M1 原摘要中的“不可恢复”限定为实时事件/触发窗口，保留原生 historical 补扫事实；A2 交接简写 `DOWNLINK_UNAVAILABLE`，归档源码完整错误码为 `FILE_GATEWAY_DOWNLINK_UNAVAILABLE`；I4 单项失败不是构建失败。
- 未发现影响 16 项计数或综合结论的证据矛盾。历史 HEAD 与当前 HEAD 属不同时点；本报告不将旧快照当当前产品状态。
