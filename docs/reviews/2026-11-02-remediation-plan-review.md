# 修复方案深化审查汇编（2026-11-02）

安琳，本报告仅汇编四份独立审查正文，基线为 `main d46403222eba27b49514d43c289ae16e34e56291`。正文逐字节保留，不另行重写或二次分析；本文件包含全部正文，可脱离 `.codex/` 独立携带。

## 总览与决策

- 本次范围为现有16项深化 + 新增C1，共17项方案：**READY 6、REVISE 8、BLOCK 3**。
- **整体方案不能直接全面开改。READY仅可进入隔离实现和独立验证，不等于已修复。** REVISE须先补齐方案边界，BLOCK须先解除阻断条件。 三个BLOCK是方案阻断，审查任务本身已完成，不表示等待用户泛化批准。
- 合并本轮新增C1后，17项的严重度分类为 **HIGH 7、MEDIUM 10**；该分类与本轮“16项深化 + C1”的方案状态统计分别保留。各独立正文中的历史数字仅代表各自局部范围，不据此重新合计或改写正文。
- 本轮未修改产品、测试、规格，未修改peer，没有修复后回归。五个反例已实际执行，69项既有capture + webhook测试通过；这些是已有审查证据，不是本次汇编重新执行的业务测试，也不能作为修复完成证明。
- 架构源/包18成员一致；peer当前HEAD和hash保留在下方backend原文的基线记录中。本轮未修改peer。
- 新增C1涵盖“旧ID取消新预约”及“资源获取取消丢所有权”的同根因交错，单独计为一项，不重复统计W1。
- backend原文开头“受角色只读约束未写小报告”描述审查方返回时的状态；该正文现已由主控原样归档，本汇编亦完整纳入，不代表汇编缺失。

| 状态 | 数量 | 项目 | 决策 |
| --- | --- | --- | --- |
| READY | 6 | M3、M4、M5、I4、W2、W3 | 仅可进入隔离实现和独立验证 |
| REVISE | 8 | M1、M2、A1、A2、I1、I2、W4、C1 | 先修订方案边界 |
| BLOCK | 3 | A3、I3、W1 | 先解除阻断，不直接实施 |

### 必须保留的实施边界

| 项目 | 方案边界 |
| --- | --- |
| M1 | 事务不嵌套emit；投递义务必须在同一事务内持久化。 |
| M2 | 全副本寿命和控制证据分离；不可按游标删除。 |
| I1 | 保持凭据 → firstboot → 镜像的依赖，不能简单更换执行顺序。 |
| I2 | 保留rollback成败并重建kcheck；明确显式rollback按钮语义。 |
| I3 | 旧无证据目录拒绝；缺证据旧根不可安全自动恢复，这是明确边界；新包hash不同，不能直接按旧事务续跑。 |
| A1 | 失败对象静默后重建；不可冻结现有显示名刷新。 |
| A2 | 临时错误、未来时间错误不能永久吞掉；ACK层次分开，并保留整个ACK事务原子性。 |
| A3 | 线程与Bus在途任务确认静默后，才允许关闭依赖并退出事件循环。 |
| W1 | 跨Agent/user/svc的清理责任必须闭合。 |
| W4 | 保旧日志且限制磁盘代价的语义为计数并丢弃新输出；不承诺既有超大文件立即达标。 |
| C1 | 闭合旧ID取消新预约与资源获取取消丢所有权的同根因交错；不与W1重复计数。 |

### 依赖顺序

先建立独立反例/行为门；I1/I2/I3作为同一安装恢复批次审；A3静默先于A1替换旧host；C1资源归属先于W1取消清理；M1事件身份/投递义务与M2寿命共同核对；M3/M4可独立，M5共享工具但隔离容量。

以下四节为独立报告原文。文件名用于标识来源，报告正文均已嵌入；原独立报告和旧docs报告保持原样。

---

## 独立报告原文：main.md

# M1–M5 修复方案反证与最小边界

安琳，本轮基线 `d46403222eba27b49514d43c289ae16e34e56291`。以下是方案审查，不是产品修复。当前产品源码未改；真实安装、账号、外发、重启、构建均未执行。READY 表示边界足以进入隔离实现及独立验收，不表示实现已通过；REVISE 表示上一轮简述不能直接作为实施方案。

## M1：消息、游标和投递义务须原子持久化 — REVISE

根因不是缺少一次重试，而是采集事实与投递义务被分成两次提交。`poll.py:231–245` 在 `ingest_batch` 提交后才 `Events.emit`；重扫会被去重，因此遗漏事件无法凭重跑补回。

本轮反证：
- 在现有 `Store._tx()` 中直接调用 `Events.emit()` 得到 `OperationalError: cannot start a transaction within a transaction`；`insert_outbox_event` 自开事务，RLock 可重入不代表 SQLite 事务可嵌套。
- 只延后游标提交但保留消息独立提交，第二次 ingest 为 `inserted=False,changed=False`，仍无事件。
- 配置一个启用且订阅的合成 webhook 后，仅插入 WS 事件并跑真实 `deliver_due`，假 HTTP 调用为0；显式 fanout 后才变1。仅修 WS 不等于投递链全部闭合。

最小实施约束：
1. 拆出 Store 内部“使用现有连接写入”的 SQL 小方法，保留现有公开 `ingest_batch`/`insert_outbox_event` 的行为与返回契约；不得全局让 `_tx()` 静默忽略嵌套 BEGIN。
2. 企点批次的一次事务内完成消息/session/FTS、游标及规范事件写入。事件 id/seq、账号 UID/epoch、reply、方向/origin、正文与时间必须来自本次提交的一致事实，不用提交后再读取的可变账号身份。
3. webhook 订阅目标的投递义务也须在同次提交中持久化，或具有明确定义的持久恢复检查点；首选复用现有 `events_outbox` 多 target/唯一约束，避免新队列。不能一边改成原子插入，一边又让原 on_emit 再次 fanout 造成重复/UNIQUE错误。现有公共 emit 的其他调用方须继续有效。
4. 事务内只执行确定的本库读取、纯转换和本库 SQL；不调用任意 `on_emit`、外部账本、网络、HTTP或异步等待。`app._fanout_webhooks` 还会调用 host.observe，不能整段移入本库事务。
5. 提交后只广播已提交记录并唤醒现有消费者；失败可以从既有持久事件恢复。原生发送副作用不得因消息重放而执行第二次。WS 规范事件被标 delivered 只是 WS 记录状态，不是 webhook/业务 ACK。
6. 原子范围先限定企点缺口，不同时重写QQ/微信所有采集器、全部消息序列化和接收账本；它们的既有入口用兼容测试保护。事件/视图公共层重构另批处理。

实施前需在接口草案中固定提交前后边界、webhook目标生成及旧 on_emit 的分工；不能将上述约束替换为任意事务内回调。原生 history 仍为历史事实，不充当实时补发。

独立验收必须包含：入库/FTS/游标/WS/第N个webhook任一点失败均整体回滚；提交成功后广播前中断并重启；重复批次与撤回/读回合并；空批推进游标；账号切换CAS；capture_text=false及reply；禁用/新增webhook与提交交错；事件ID一致且一事件一目标至多一行；订阅者慢/失败不得持有采集事务；QQ/微信与其他事件入口行为不变。

## M2：数据副本全生命周期，而非单表清理 — REVISE

根因是新增恢复数据进入持久化后，没有纳入原数据寿命和清理所有权。原方案“给 native_capture_source 加 TTL”不完整。

本轮反证：
- 删掉已消费源记录，但原消息仍存在，再执行 `_backfill()`，报 `CAPTURE_BACKFILL_SOURCE_MISSING`：源记录还承担可信取证用途，不能因为游标已过就删。
- 即使原消息和源表已清空，`capture_message.event`、`capture_outbox.payload` 仍含合成正文。`capture_rejected.snapshot` 也是副本；仅清源表不能满足本地数据保留期。
- `Store.confirm_wechat_native` 会删除临时原生消息、保留canonical消息并追加恢复事实（store.py:818–837）；不能对旧 message_id 简单加级联删除，或把“原行不存在”直接判成过期。

最小实施约束：
1. 列出本地副本台账：messages/native_capture_source；每个已知producer的capture_message/outbox/rejected；共享runtime中的持久传输数据副本。逐一确定所有者、寿命锚点、过期后的消费者行为。数据正文与UNKNOWN、去重、identity/control证据分开处理，不按表名批量删除共享账本。
2. 数据期限遵循现有 E-18/文件保留规则与更严的有效配置；不能用反复更新的 checked_at/last_at 重置寿命；秒与毫秒必须显式转换。媒体字节与消息元数据分别遵守原期限。旧表新增寿命信息不能简单 DEFAULT now 延长全部旧数据。
3. 源记录在有效数据期内仍为后补/隔离恢复保留可信证明；不新增“按已消费游标立即删”的优化。过期后应终结该数据的恢复/投递，记录不含正文的有界诊断，而非永远重试缺失来源或重新制造实时事件。
4. 不能仅删除主表后让其他线程从已读到的副本重新入库/发送。清理与producer扫描、stage、refresh及发布使用既有所有者锁协调；每次使用前复核有效期和身份，不依赖一次启动检查。
5. 按已知、已验证归属的producer/transport根清理；不能遍历任意sqlite文件或递归删除目录。活跃和已停用grant产生的自有数据均要有清理入口，不能只在“在线采集”时运行清理。
6. 保留期到期、人工正文清理、原生canonical合并、账号迁移不是同一种删除原因。分别锁定行为，避免删除证明或将本地清理解释为向对端发送空正文/撤回。对端已接收的数据不由本地清理擅自删除。
7. 用有界批次、现有写锁和增量回收，避免整库复制/全量VACUUM、临时备份大库或每条消息新增全表扫描。不得因“清理安全”把30天变成无限等待消费者ACK。

此项须先完成副本寿命表及共享runtime所有权对齐，才可宣称“清理闭环”。本轮已确认本地producer副本遗漏；共享runtime控制证据不能纳入宽泛DELETE。

独立验收：30天及缩短保留期边界；秒/毫秒；老迁移行；无grant/离线消费者；清理与新增/媒体补全/发布交错；已消费但仍需backfill的有效期内记录；canonical换ID；账号/epoch迁移与隔离恢复；重启后不复活过期正文；未消费到期可见而不误ACK；停用grant数据清理；其他账号/UNKNOWN/journal完全不变；批量空间/写锁预算。

## M3：会话列表请求按世代失效 — READY（待实现验收）

根因：异步写回没有绑定发起时的账号、列表世代及分页位置。只比较当前账号字符串会遗漏 A→B→A 的旧A响应；只加 AbortController 也不能保证已经完成的响应不写回。

最小方案：会话列表维护独立单调 generation，账号切换或重置查询时递增并清空旧cursor；每次请求记录 generation/account/cursor。返回、报错、loading清除均须校验当前世代。分页同一世代/同cursor单飞，按session.id去重；旧分页不能追加到新首屏。账号/会话业务ID不变，不改变消息查询本身的筛选合同。切换/离页取消只读请求，但取消是资源回收，版本校验才是写回判据。

验收矩阵：A→B、A→B→A乱序；首屏刷新与旧分页交错；重复点击更多；空页/错误/取消；旧错误不能覆盖新成功；旧finally不能清新loading；分页顺序和选中会话保持；消息页、目录及其他账号状态不被重置。

## M4：媒体请求绑定详情所有者 — READY（待实现验收）

根因：响应操作共享 mediaUrl/mediaKind，却未携带详情ID及请求世代；当前抽屉仅 `v-model:open`，关闭不等于卸载页面。

最小方案：详情切换、抽屉关闭、页面卸载都使媒体世代失效并取消对应只读请求。响应完成先核对 request generation、详情ID和打开状态，再创建对象URL；过期响应不创建URL。分清“失效当前请求”与“释放旧URL”，成功替换时不能把自己刚创建的请求标记成过期。只释放本预览持有的URL，不清共享下载/其他组件资源。媒体下载与预览生命周期分离，关闭预览不取消用户已经发起的附件保存。

验收矩阵：A/B倒序、A/B/A；同消息多附件；抽屉关闭但页面未卸载；路由卸载；202/pending、410/expired、取消、错误；旧响应/错误不影响当前图；每个对象URL释放一次且无卸载后创建；附件下载不受预览取消影响。

## M5：回执查询有界、单飞且可失效 — READY（待实现验收）

根因：refreshMessage 的4并发只限制详情；fire-and-forget 的 loadResult 不占这个预算。单纯将 loadResult 改成 await，会让慢回执占满详情名额；如果内外还复用同一池，更可能形成持有名额等待同池任务的死锁。

最小方案：复用小型有界请求工具的实现，但详情与回执使用独立池/明确配额，不创建全局写请求调度器。保留已有详情4并发，回执设小的独立固定预算，排队按账号+trace去重；不重复铺257个相同键任务。普通列表仅为已有错误详情需求读回执，详情页仍可按需读取。每个实际GET有完成/错误/取消/超时释放路径，超时从取得名额开始计，不让排队时已到期的请求浪费名额。

单飞不能缓存过期状态：command_done 到达时，对此前发起的同trace读取标记失效；旧读取结束后最多安排一次新读取，不能复用早于完成事件的 null/运行中结果而漏掉最终回执。共享请求的一位订阅者离页，不能取消其他仍需要它的订阅者；响应按各自世代决定是否写回。结果永远不能替代原生DELIVERED确认。

先只为相关只读GET增加可取消/超时入口，不能全局给发送、安装、导出写请求自动超时重试，避免真实副作用重复或UNKNOWN语义变化。不要同时重写HTTP认证重取与429策略；延迟队列里的取消应能最终完成等待者，而不是留下永远pending的Promise。

验收矩阵：257条慢回执的峰值；详情继续前进；相同trace多消息ID/订阅者；pending请求遇command_done后重新获取；乱序结果不倒退；全部失败释放容量；取消排队及执行中任务；超时；A→B→A；并发认证刷新/429；已确认状态及选中消息不变；长运行后队列及索引有界。

## 本轮证据、交互与实施顺序

- `main-counterexamples.json`：5条实际反例（SQLite嵌套事务、只延后游标、WS独持久化漏webhook、按消费删源破坏backfill、源表清理后producer副本仍在）；内存库、临时producer目录和FakeHttp，无真实请求。
- 既有边界测试：`test_capture_native_atomic_source_20261027.py`、`test_wechat_capture_contract_20261027.py`、`test_webhook.py`，本轮 **69 passed / 3.66s / exit 0**。这证明需要保留的旧行为，不是未实施方案的绿灯。
- M1先锁定持久化边界，M2再按事实寿命清理；不能让M2把M1尚待投递且未过期的记录删掉。到期策略则不能被“可靠投递”无限延期。
- M3/M4可独立小步修复；M5复用工具但保持独立容量。先补独立反例，再做最小行为修复，最后才删重复分支。
- 不把提取所有序列化、所有取消包装器或全局请求框架作为这批缺陷修复的前置。只抽已有且已证明语义相同的小方法；分阶段差异保留。


---

## 独立报告原文：backend.md

安琳，结论：**A1、A2 方案需修订，A3 当前方案阻断；整体架构状态 `BLOCK`。**以下为可交实现方的审查正文。受本席上级“只读、不得写文件”约束，**未创建 `.codex/remediation-review-20261102/backend.md`**。

## 基线与验证边界

- QTrade：`main d46403222eba27b49514d43c289ae16e34e56291`；结束时仍只有原审查报告未跟踪。
- peer：`/home/anlin/work/xunjia-agent`，HEAD `5920041c068523fcbc932525aa73cd43195feae6`；仅 `.codex/` 未跟踪。
- vendor wheel SHA256：`699d16cc6d2f799f4b3400b135f4ca2e9e61b055342351d39f72460e2e3552e6`。18 个源码成员均匹配内置哈希及当前 peer 原字节；RECORD 检查 22 项，无差异。
- 下文 shared 文件行号引用上述 peer，已确认与 wheel 对应成员一致；服务专属文件另行注明。
- 本轮只读源码、测试与规格，执行了内存 SQLite及受控线程探针；没有联网、现场数据库访问、真实服务/账号/ADB、安装、构建或提交。**没有实施修复，不宣称无回归。**

## A1：配置快照与部分启动生命周期——`REVISE`

**根因与反证。** 当前配置锁能保护一次构造，却不能保护跨次重试的配置归属：旧 host 留在 `self.xunjia_v22_host`，下轮跳过构造；`start()` 又读取最新 `settings.saved()` 标记已应用。不是缺一个锁，而是**对象配置与 revision 未绑定**。[app.py](/mnt/c/users/anlin/desktop/work/src/qtrade_agent/app.py:1180)（1180–1221）；[institution.py](/mnt/c/users/anlin/desktop/work/src/qtrade_agent/ossbox/institution.py:166)（166–173、430–461）。

现有测试主要让 factory 抛错，没有覆盖“对象已存在、start 失败后保存新配置”；不能用这些测试反证本问题。`tests/test_windows_compat_20261030.py:42–68,110–142`。

**最小修改位置与算法。**

1. **revision 来源明确化。** 在 `from_settings()` 当前已持有的 settings 锁内，从 `CollectorReportingSettings.saved()` 返回的同一配置记录捕获 `revision、credentials_ref、public`，读取该引用对应的秘密，形成 host 私有构造快照。无保存记录则明确记录 seed 来源、revision 为 `None`。不得在 `start()` 完成时重新读取 revision，也不得把秘密放入公开状态。[collector_settings.py](/mnt/c/users/anlin/desktop/work/src/qtrade_agent/ossbox/collector_settings.py:80)（80–93、119–166、168–195）。
2. **锁顺序保持单向：**生命周期入口 `_lifecycle_lock → _collector_lock → settings._lock`；保存只持 settings 锁，释放后才调用 configure。快照读取完成即可释放 settings 锁，旧对象排空和启动不需要长期占用它；整个替换过程仍由 collector 锁串行化。禁止反向取锁。
3. `_configure_collector_locked()` 遇到旧失败对象，先执行可重试 stop，并确认线程、原生提交与租约均已排空，再清引用重建。**stop 超时不能清引用，也不能调用 start 重入或另造新对象。**同 revision 的失败对象也应先确认上次部分启动已完整回收。
4. `InstitutionCollectorHost.start()` 已先持租约、再 reconcile；`reconcile_accounts():258` 却在子 host 启动后才登记。应在启动前登记待启动对象，失败后保留未停净对象；创建后台 task 后立即登记。仅当所有启动阶段成功且没有停止意图时发布 running/applied。
5. `routes.view():20–28` 应使用同一保存快照，并要求实际初始化完成、非 stopping，不能仅凭提前置真的 `active` 判断 applied。
6. `institution.py:309` 现有名称刷新读取最新显示名；这是独立的现行行为。**保留改名不换 ID及名称刷新，不因冻结 transport 快照顺手冻结显示名。**显示名刷新也不能冒充新凭据已应用。

**必须保留。** URL/两钥编辑、Vault 引用、本地配置所有权、稳定工作台 ID、账号隔离、已运行对象保存后待重启的语义，以及 5/10/20/40/60 秒退避和单 worker。

**最容易新增的 bug。** 停止超时后丢掉唯一引用；重复取得自身仍持有的租约；save/configure 锁倒置；初始化期间 active 导致假 applied；迟到启动结果覆盖 shutdown；只更新 revision 而仍用旧认证。

**验证矩阵。**

| 正常 | 故障 | 竞态／重启 |
|---|---|---|
| seed、首次保存、同值保存、只改名、换 URL/两钥 | factory 失败、对象 start 失败、子 host 部分启动、Vault 失败、stop 超时 | save/start/stop 交错；同 UID 旧 worker 未退出；迟到 factory；重启后仅读取已提交配置 |
| 断言通信配置和 applied revision 一致 | 失败对象及租约仍可追踪，不虚报 running | 至多一个所有者；旧 owner 完整退出后才替换 |

## A2：永久拒绝与 transport 消费——`REVISE`

**根因与反证。** `InstitutionTransport.poll():148–160` 将 manifest 处理放在整批返回前，任一异常使业务列表无法返回；Bridge 再统一归约成链路不可用。协议层坏封套已有隔离，缺的是**验签成功后的 manifest 业务拒绝处置**。[institution_transport.py](/home/anlin/work/xunjia-agent/server/institution_transport.py:148)（148–166）；`server/file_gateway_transport.py:82–99`；`relay/collector_bridge.py:42–53`。

反证已实测：现有 `_accept_ack()` 在后续 item 无效时整笔回滚，错误指纹不改变记录，重复正确 ACK 幂等。**这些不是待修缺陷，不能被逐条提交改坏。**

**最小修改位置与算法。**

1. 在 `InstitutionTransport.poll()` 增加逐 manifest 的窄分类；业务 handler 只返回已明确的终局拒绝或可重试失败。不能笼统消费 `ProtocolError/ValueError`。
2. **可永久拒绝：**确定陈旧的 `CONTEXT_SUPERSEDED`、固定合同下无效的 ACK 结构、不可支持的 manifest 操作/合同。错误 token 应在对应业务验证入口归一为固定原因码。
3. **保持可重试／待诊断：**`CONTEXT_ACCOUNT_NOT_READY`、handler 尚未装配、DB busy/磁盘满/I/O、认证或网络故障、发布回执失败及未知异常。它们不能变成永久包错误。
4. **时间错误必须拆开判断。** `ReceiverLedger.activate_context():114–115` 的 `CONTEXT_VERSION_INVALID` 同时包含类型/范围错误和“版本时间超过当前时钟 60 秒”。后者可能随时间恢复，不能整类永久消费。`Codec._validate():237–238` 也混合了过期、时间领先与非法时间，不能按异常文本一刀切。
5. 复用现有 transport SQLite：增加窄的 `reject_manifest` 事务入口，核对 source、scope、kind、ID及 fingerprint；同事务持久化固定拒绝原因、终局消费状态、连续游标推进及必要的 `ip_ack`。可提取内部 SQL helper，**不能在事务内调用现有自开事务的 `ack()`**。保留原封套、身份和原因，不清账本。[transports.py](/home/anlin/work/xunjia-agent/server/transports.py:130)（130–172）。
6. **隔离写失败必须回滚、不 ACK。** 不能以“继续处理正常包”为理由丢掉失败包；报告持久化错误。暂态控制失败维持重试，不贸然让依赖该 context 的命令越过控制屏障。
7. 还须处理 `FileGatewayTransport._poll_pending():101–118` 的提前整批校验：已暂存 manifest 之后过期，也可能在进入上述逐条 handler 前抛错。应逐条保留分类结果，不能靠放宽全局认证或命令有效期解决。
8. **三个 ACK 概念分开：**本地 `ack(source)` 是消费状态；`data_ack` 只停止不可变包的传输重试；`context_ready`／执行 receipt 才表达业务结果。永久拒绝持久化后可完成 transport 消费，但绝不能伪造 context_ready、sent 或 failed 原生命令结果。无效 `data_ack` 不再生成 ACK-of-ACK；本轮不发明新的负 ACK 协议。
9. 批中前面已成功处理的 manifest 保留已提交状态；重投只按同 ID/fingerprint 幂等处理。尚未返回 Bridge 的普通包继续 pending，不能整批 ACK。原 `source_done → receipt queue → mark_source → ack` 链及 UNKNOWN 保持不变。`relay/collector_bridge.py:65–111`。
10. ACK 仍须经过现有认证、绑定身份和 channel 校验；保留 `scope+id+fingerprint` 精确匹配、未知 ID 无副作用、整批原子性。不得缓存未知 ID 的 ACK 供未来记录匹配，也不得按 ID 单独确认。[protocol.py](/home/anlin/work/xunjia-agent/relay/protocol.py:215)（215–238、293–322）。
11. 共享机构密钥不是发送方独立身份凭据；掌握合法密钥及目标指纹的一方可构造合法 ACK。不得将指纹匹配宣称为抵御所有伪造；改变这一信任边界需要另行协议设计，不混入本轮修复。

**必须保留。** command/query/cancel/reset 顺序及原生执行闸、授权绑定、收据持久化先于消费、下载/上传 UNKNOWN、幂等和固定路由。

**最容易新增的 bug。** 把时间领先或临时账号未就绪永久丢弃；隔离未提交先 ACK；ACK 表部分更新；拒绝当业务成功；改变封套 fingerprint 算法；重投触发再次原生执行。

**验证矩阵。**

| 正常 | 故障 | 竞态／重启 |
|---|---|---|
| 合法 activate/context_ready/data_ack；坏 manifest 前中后混排 | 隔离写/提交失败、ACK 上传失败、临时无 handler、时钟领先、已暂存后过期 | 已处理包重投、隔离提交后崩溃、ACK 丢失再投、同 ID 异文、跨账号/channel、重复 ACK |
| 正常包最终可处理 | 暂态仍重试，永久拒绝可诊断 | UNKNOWN 前后不变；原生发送次数不增加；未知 ACK 不影响未来记录 |

## A3：停止异常与真实静默条件——`BLOCK`

**根因与反证。** 顺序 stop 异常确实截断后续清理，但“catch 后继续关库”会引入更严重回归。`shield` 保护普通停止超时下的 worker，是已有正确行为；问题在于**缺少覆盖线程、Bus 提交和生产退出入口的完成条件**。[xunjia_v22.py](/mnt/c/users/anlin/desktop/work/src/qtrade_agent/ossbox/xunjia_v22.py:403)（403–437）；`institution.py:451–461`；`app.py:1229–1263`。

本轮抽取当前函数的隔离探针证实：

- 取消 `run_once()` 后，底层线程仍运行，但 `_tick_lock` 已释放。
- worker 已结束而 `port.quiescent()==False` 时，现有 host.stop 仍返回成功。
- 原生端超时不取消 Bus 提交，这是刻意保留 UNKNOWN 的行为。`relay/qtrade_native_port.py:84–96,204–228`。
- 生产 shutdown 在 `finally` 中无条件 `server.should_exit=True`；仅让 app 保留 DB引用仍不足以保住事件循环。[main.py](/mnt/c/users/anlin/desktop/work/src/qtrade_agent/main.py:251)（251–261）。

**最小修改位置与依赖停止顺序。**

1. 先设置 stopping，拒绝新的 configure、恢复、collector 执行和相关任务入口；启动入口不得因 `_started=False` 就清掉尚未完成的停止状态。
2. 停止调度新轮次、工作流等生产者。`Scheduler.stop():58–71` 取消 runner 不代表它启动的 `to_thread` 结束；对实际访问 Store 的在途线程保留独立任务句柄。现有 `ObjectIO.run():16–22` 的保存 task＋shield 模式可复用，不引入通用生命周期框架。
3. 所有 institution 后台循环及所有账号 host **先发停止意图，再等待**；不要等第一个 host 超时才通知第二个。后台循环失败、账号失败分别收集，继续通知并收取其他独立任务结果。
4. 保留 Store、Bus、适配器/客户端和事件循环，排空 metadata/history/capture、collector tick及其派生协程。微信目录调用和媒体刷新都可能跨线程提交协程；外层超时或 cancel 不能作为其已经退出的证明。`app.py:1047–1051,1165–1172`。
5. 同时确认相关 `port.quiescent()` 和 `bus.account_quiescent(account_id)`；**不能先调用会取消消费者的 `Bus.close()` 充当 drain。**Bus 的现有 close 还会写入最终不确定状态。`bus/bus.py:88–123`。
6. 生产者静默且原生作业排空后，再停止 webhook 投递、断开适配器和画面资源、关闭 Bus；确认其他 Store 使用者均退出，最后关闭 Store。
7. collector 租约至少保持到该 owner 的后台线程、子 host和原生提交全部静默。离线目录发布失败单独记诊断；其在途 I/O 也必须可追踪，不能拖失租约归属。
8. 超时时返回/抛出明确的 shutdown pending，保留未完成引用和租约，允许重试；已完成阶段不重复执行。聚合错误与“是否仍有资源依赖”分开，不能把所有异常都当可忽略。
9. **同步修正生产退出条件。** `main.py:258–261` 不得在未排空时无条件退出。lifespan 的停止等待也须承接同一完成条件。不能依靠后台 task 在事件循环关闭后继续收尾。

**必须保留。** 不强杀线程、不重放发送、不改 UNKNOWN；原生 guard 不获取正在由发送线程持有的 receiver 文件锁，防止循环等待。`server/receiver_ledger.py:428–433`。

**最容易新增的 bug。** gather 首个异常被误当全部结束；取消释放 tick 锁后重复启动；Bus 仍执行时关闭适配器或 DB；提前释放租约；停止返回后生产入口退出，迟到线程永久等待已关闭的 loop。

**验证矩阵。**

| 正常 | 故障 | 竞态／重启 |
|---|---|---|
| 无 host、正常多 host、重复 stop | 首个/中间 host 异常、线程超时、目录发布失败、Bus 提交超时 | stop 调用方取消、save/start/stop 交错、worker 结束但 native 未结束、停止重试 |
| 按依赖顺序全部收完 | 独立资源仍尝试收尾；共享依赖保留 | 无提前关 DB/释放租约；无第二 worker；未静默不触发生产退出 |

阻断解除条件：方案覆盖上述生产退出入口及真实静默判据，并通过独立故障/竞态验证；不能仅扩大 `try/except`。

## shared vendor 交付边界——可追溯性 `READY`

当前没有发现 18 个共享源码成员的源/包不一致。但 `_collector_build.py` 只保存版本与源码哈希，不能据此反推原始构建提交；本轮证明的是**与当前 peer 源码匹配**。

后续由 shared owner 修改源仓、独立验证后更新 wheel和依赖固定输入；禁止手改归档。本轮没有执行更新或构建。构建白名单及哈希生成见 `scripts/build_collector_runtime.py:19–55`。

## 给主控的 M1 短建议

按拟议方向拆 SQL helper 和提交后 dispatch，**不要把 emit 放入事务**。

QD 采集层显式编排一个短事务：内部 ingest helper 返回最终 ID/合并结果 → 仅为 inserted/changed 项计算当前既有 origin → 冻结最终 msg、identity、event_id、时间和序列化 payload → 同连接插入 outbox及更新游标 → 提交后按序 dispatch。Store 只接收数据和 SQL参数，不接收 callback、不导入 Events/host/webhook。

`_sent_by_us()` 依赖合并后的数据库行，不能在 ingest 前预计算；`insert_outbox_event()` 补充的 identity 必须返回给 dispatch，不能提交后再读当前账号重建。公开 `emit()` 保持返回 seq、二维码脱敏、队列及扇出异常行为。参考 `poll.py:231–245,260–274`、`store.py:365–375,921–935,1266–1289`、`events.py:107–147`。

## 给主控的 M2 共享账本反馈

| 类别 | 实际内容与保护边界 |
|---|---|
| 明确含数据副本 | `ip_delivery.blob`、`tx_packet.blob`、`fg_download.blob`；`tx_message.data`、`tx_event.data`、`tx_publication.data` 保存完整封套/载荷；`rx_command.command_json` 含命令正文，`rx_deferred.data` 含原生消息。见 shared `institution_transport.py:35,62–76`、`transports.py:35–43`、`receiver_ledger.py:64–82`。 |
| 不能直接删整行 | `tx_outbox`、`fg_upload` 的 pending/UNKNOWN、`rx_command` 状态/指纹、`rx_tombstone`、`rx_source/native/control/context/reset`及 fence、水位；`tx_source/cursor`、消息指纹/ACK、事件序号/原始哈希也承担去重和屏障。 |
| 删除会造成的具体回归 | `tx_event` 以 `MAX(seq)+1` 分配序号，以 `MAX(seq)` 返回高水位，删历史行会影响单调性；`tx_packet/message/event` 现有读者直接解析 blob/data，不能直接置空而不改读路径。见 `transports.py:60–79,99–115,195–224`。 |
| 真实清理反证 | peer 服务每小时调用 `download_retention`；只清超过30天、已 ACK且有可核验解码副本的下载 blob，保留 UNKNOWN和解码正文。见服务专属 `institution_runtime.py:196–204`、`download_retention.py:80–138`。 |
| 不可误用的反证 | shared 基类 `relay/institution_archive.py:189–211` 有删除历史逻辑，但实际服务导入 `server.retained_archive`；后者 `105–165` 明确保留历史和媒体内容，只清文件缓存。collector wheel不含上述服务清理入口，QTrade维护模块也未发现接入。 |

因此，“重试过期”或“消费游标已过”都不等于副本删除。主控按消息寿命处理副本的方向合理，但应将正文到期与控制证据保留分开；不能直接删 `ip_delivery/tx_packet` 或清 UNKNOWN来达标。本轮只提供边界，不扩展清理实施。

## 最后摘要

A1 要把构造配置和 revision 绑定，并先排空失败对象后重建；A2 要按确定业务原因隔离，隔离与消费原子化，保留 ACK 的既有回滚、绑定及幂等保护；A3 必须补齐线程、Bus和生产退出入口的停止顺序，当前仍阻断。源/包18项一致，内存探针支持上述风险判断，但没有修复或回归验收。指定小报告未落盘，以上正文供主控承接。




---

## 独立报告原文：installer.md

# 安装器 I1–I4 独立方案审查（2026-11-02）

安琳，本席仅复核方案，不实施修复。结论：**REQUEST CHANGES；I1 REVISE、I2 REVISE、I3 BLOCK、I4 READY**。READY 仅表示方案可交独立责任方实施，不表示修复或回归验证已经完成。

## 代码审查摘要

**审查文件：25 个核心源码/测试文件**（范围见下）；**问题：4 项**，沿用原报告编号，不把补充根因重复计数。
- CRITICAL：0；HIGH：3（I1/I2/I3）；MEDIUM：1（I4）；LOW：0。
- 基线：`main`，`d46403222eba27b49514d43c289ae16e34e56291`；接手仅 `docs/reviews/2026-11-02-current-code-review.md` 未跟踪。
- 遵循根 `AGENTS.md`、`.codex/CONFIG_CHANGE_GUARD.md`；读取 resume 技能、PROJECT_CONTEXT 与 HANDOFF 顶部。后两者是历史交接，不能替代本次源码与授权。
- 范围：`installer/engine/modules/QTrade.{Exit,State,Stage,Kernel,Native,Acl,Distro}.psm1`、`run-step.ps1`、`qtrade-setup-engine.iss`；`installer/build/{build.ps1,QTrade.BuildSpace.psm1}`；rootfs `qtrade-firstboot.sh`；WinAgent `installer_ops.py`、`schema_winagent.sql`（14 源码文件）。
- 测试复核：`QTrade.State.Tests.ps1`、`QTrade.Kernel.{Resume,Boundary}.Tests.ps1`、`QTrade.KernelFailure.Tests.ps1`、`QTrade.Compatibility20261030.Tests.ps1`、`QTrade.Compatibility20261030.BuildSpace.Tests.ps1`、`QTrade.Portability.{CleanReinstall,Remaining,BootstrapOrder}.Tests.ps1`、`test_spec_consistency.py`、`test_clean_reinstall_consistency_guards.py`（11 文件；结合引用定位读取，不声称全仓逐行穷尽）。
- 补充检索：WinAgent `svc.py/main_svc.py`、诊断与现场证据收集、退役 Upgrade/Uninstall 模块、SFX 测试；未改 peer、产品、测试、规格或其他席成果。

## 原要求与旧行为保护矩阵

| 合同 | 本轮处置 | 不得借修复改变的行为 |
|---|---|---|
| 同包续跑 | 修复跳步与误分派 | 同版本、同 manifest SHA、同安装 SID、同正式根；DONE 重新清空必须新确认 |
| 初始化恢复 | 只恢复身份可证明的事务 | UNKNOWN、缺证据、歧义、异常 ACL/reparse 全部拒绝；不靠清空目录解决 |
| 内核切换 | 分离目标待验、回滚完成、回滚未完成 | 再次切换确认；初次 shutdown 失败不自动再 shutdown；保留原错误与恢复错误 |
| 本地配置/历史 | 保留 | 不换 SID、不重置 Vault/token、网络段、客户端选择、账号/用户数据；不做对端配置对齐 |
| 质量门 | I4 改为行为合同 | 独立测试方维护；不删门、放宽结果或增加成功兜底 |

## 公共状态层与所有消费者

- `QTrade.State.psm1:129` 的 Set-QtState 追加 history 并清 substate；`:235` 的 Get-QtResumeStep 当前只收字符串，无法区分旧顺序、回滚结果或写配置中断阶段。`:89` 用固定 `.tmp` 原子替换文件；JSON/注册表/journal 之间并非一个事务。
- 真正续跑消费者为 `run-step.ps1:154`（bootstrap）和 `:995`（clean-reinstall 返回）；两处各自重复 `wslconfig_writing` 特判。应共同调用一个小型、无副作用的恢复判定函数，不增加通用状态机框架。
- Inno 消费点：`:988` ResumeStepIndex、`:1017` 已装引擎专用验证、`:1070` 新 stage 续跑验证、`:1077` 后续分派；还必须覆盖 `:1170` 的“回滚内核”按钮和 `:934` 的确认输入。未知/空恢复动作不得按默认索引 0 从头重做；新安装 PRECHECK/PAYLOAD_STAGED 必须显式区分。
- `QTrade.Stage.psm1:277` prepared、`:303` cleaning、`:382` removing/root_empty、`:418` copying 是另一条事务链，不能随着安装步骤换序而改 phase 含义或重做清空。
- `QTrade.Kernel.psm1:209`、Stage 归属校验读取 state 的 SID/manifest；Distro 的导入判据读取 distro 记录。恢复补字段不能伪造这些证明。
- `QTrade.State.psm1:334` 将固定 section 序列化进 WinAgent 行；`winagent/.../installer_ops.py:58,65` 读写同名 section，`schema_winagent.sql:11` 不对 state 做枚举 CHECK。新增小量恢复证据优先放已有 `resume/wslconfig` section，避免新增 DB 列或改状态名。
- WinAgent `installer_ops.py:80,155,202` 的运行期内核 history 是独立流程，不能当安装器续跑依据；搜索未见产品调用 ConvertTo-QtWinAgentRow/put_state 实现自动文件回填，不能假定 DB 已同步。诊断/fieldtest 复制 JSON，只是证据消费者。控制台/src 未发现按安装步骤排序的第二份实现。
- Upgrade/Uninstall 保留模块虽仍导入，实际入口在 `run-step.ps1:665,998,1004` 已拒绝，不能为了恢复旧状态重新启用。
- **1.0.7 边界**：`run-step.ps1:118` 与 `Stage.psm1:275` 都要求同 manifest；修复后的脚本/嵌入引擎重新打包必然改变 manifest。旧 JSON 能解析不等于新包获准续接旧 1.0.7。不得保留版本号却放宽 hash 或改旧 journal hash；旧包原地续跑仍执行旧嵌入代码。跨包救援另交主控/architect 明确合同，本方案不授权。
- 公共层判定 **REVISE**：需成套复核两个生产者、两条 Inno 入口、持久化断点及旧 fixture；仅改单一 chain 或增加“失败就从头开始”均不通过根因门。

## [HIGH] I1：执行顺序与持久进度顺序不一致 — REVISE

**根因及反证**：`QTrade.Exit.psm1:79` 为 DISTRO→IMAGES→WINAGENT→CLIENTS；Inno `:1152,1161` 实际 WINAGENT→IMAGES。WINAGENT 成功落盘（`run-step.ps1:656`）后中断，当前 resolver 直接返回 CLIENTS，索引 9 跳过镜像检查。反向中断在 IMAGES 成功后则返回 WINAGENT，索引 7 重装服务/任务并再验镜像。
- 不能把 Inno 换回旧表：`run-step.ps1:634–640` 先绑定可信 token、再 Start-QtDistroFirstboot；`QTrade.Distro.psm1:271` 以 install.env/token 为前置，rootfs firstboot `:156` 才加载镜像。先 IMAGES 会检查尚未启动的 Agent。
- 不能用 `Test-QtImagesLoaded` 代替整步：`QTrade.Distro.psm1:612` 只核镜像引用和 Agent active；完整步骤 `run-step.ps1:691–714` 还核 rootfs 内容及网络段。
- 规格张力：`docs/03:247–249` 状态图仍旧顺序；R6-102 的凭据 bootstrap 与现实现依赖不同。把这项交主控/architect 与文档席裁决/同步，不由实现方偷偷改规格或改测试消红。

**最小修改位置/算法**：
1. 保持实际安装动作顺序；统一 Exit chain 的 DISTRO→WINAGENT→IMAGES→CLIENTS，Inno `:997` 分开 WINAGENT=7、IMAGES=8；不重命名状态，不靠改成功标签掩盖未完成校验。
2. State 的恢复判定须允许读取完整已验身份的 state；两个 run-step 消费者统一调用。对本次已知 1.0.7 顺序，WINAGENT 完成续至 IMAGES；IMAGES 完成且 history 证明 WINAGENT 在先才续 CLIENTS。
3. 无顺序版本字段的旧记录，不因 `package_version` 字符串就推断顺序：已知旧 IMAGES 在 WINAGENT 前的记录仍先补 WINAGENT，再跑完整 IMAGES；history 缺失/矛盾则显式报恢复依据不足，不能跳 CLIENTS，也不盲重装服务/token。兼容分支只限明确登记的旧格式。
4. 旧 CLIENTS/SELFTEST 未 DONE 若 history 根本没有 IMAGES 成功事实，登记为旧跳步污染：须补完整 IMAGES 门后才能继续。保留原待执行点，校验成功不能误触发已完成的微信重装；失败持久保存 IMAGES 失败和原待执行点，重复重启不得跳门。

**必须保留**：网络 env 先于 Docker；可信凭据先于 firstboot；同包状态、选择项与数据；不重复导入/清空；镜像/rootfs/网络任一失败均停在客户端与 DONE 之前。
**最容易新增的 bug**：只换 chain 不换索引导致重复 WINAGENT；把旧 IMAGES 当作新顺序终点漏装服务；补镜像门时覆盖后续进度或重装微信；用 history 代替 SID/manifest 的身份授权。

| 验证类 | 独立方必须断言的可观察结果 |
|---|---|
| 正常 | 空安装实际事件为 token→firstboot→镜像/rootfs/bridge→CLIENTS；两种入口一致；IMAGES 完成后不再注册服务/任务 |
| 故障 | token/firstboot/镜像缺失/rootfs hash/网段失败分别阻断后续，保留原码；旧 history 缺失/冲突显式拒绝 |
| 中断/重启 | WINAGENT 成功写盘前后、IMAGES 成功写盘前后、补校验成功但恢复后续点前后逐点重启；每条已需要的门都执行，破坏动作不重放 |
| 旧状态/竞态 | 新旧顺序 fixture、1.0.7 跳到 CLIENTS 的 fixture、DONE、不同 manifest/SID；第二引擎互斥拒绝，失败重试不得多重 firstboot |

**现有测试不足**：`QTrade.State.Tests.ps1:114` 固化旧 chain；BootstrapOrder `:77` 只证明 WINAGENT 分支内部时序并 mock 状态写入；Python `test_iss_drives_every_state` 检查调用存在而非中断恢复。必须新增跨 resolver→分派→实际状态写读的行为验收，不复制被测 chain 作预期。

## [HIGH] I2：失败归因覆盖回滚结果，恢复分派丢失事实 — REVISE

**根因及反证**：`run-step.ps1:471–473` 和 `:521–523` 不看 rb.Ok 都先记 KERNEL_ROLLED_BACK 再覆盖成 FAILED:KERNEL_VERIFIED；最终只保存后者。`QTrade.Kernel.psm1:459` 已正确区分回滚成功、shutdown/verify/cleanup 失败的诊断，问题在持久化及分派，并非应删除诊断器。
- 仅删除第二次 Set-QtState 仍错：回滚失败会被标成已恢复；回滚成功已在 Kernel `:446` 清掉 kcheck，而 State `:250` 返回 WSLCONFIG_WRITTEN，Inno 索引 4 跳过 KERNEL_STAGED，KERNEL_SWITCH `run-step.ps1:398` baseline 将面对不存在的 kcheck。
- `substate=wslconfig_writing` 在 `run-step.ps1:411` 写配置之前就落盘，不能独自证明目标已写；旧 history 中 KERNEL_ROLLED_BACK 也曾无条件产生，不能据此认定成功。
- “verify-only”实际是专用恢复入口，不是严格只读命令：`:518` 验证失败会回滚。应保留已授权待验事务的既有验证/必要回滚语义，但不能把“重新切换”偷偷塞进它。

**最小修改位置/算法**：
1. 两个失败收尾复用一个小函数：rb.Ok=true 才持久 KERNEL_ROLLED_BACK；失败保留 FAILED:KERNEL_VERIFIED:KERNEL_ROLLBACK_FAILED。原 verify reason、rb.Stage/结果、日志定位分别持久保存到现有 section；返回原失败退出码，不回 OK，不只留 stdout/history note。
2. 在已有 wslconfig section 增加明确的恢复阶段/目标证明：写目标前保存意图，写后保存目标行；回滚前保存 rollback_pending，完成后记录成功/失败。不能放在 Set-QtState 会清掉的 substate 中。原子写失败就停，不继续系统动作。
3. 公共 resolver 优先处理 rollback_pending/失败，再处理目标待验；只对“本事务目标行仍匹配且未回滚”的状态选择 verify-kernel/SkipShutdown。旧 1.0.7 FAILED 先结合磁盘配置及可信记录分类；缺证据则保留错误并拒绝自动切换，不把所有 FAILED:KERNEL_VERIFIED 一律改成重切。
4. 成功回滚后的显式重试先返回 KERNEL_STAGED，重做 hash/ACL/归属受控 kcheck 导入与 baseline，再进既有确认后的 KERNEL_SWITCH。无确认只停车；从原 verify-only 模式恢复到重试动作时，Inno `:1017` 不能再无条件优先 verify。
5. 初次 shutdown 超时/非零：保持目标待验和 RunOnce，不立即回滚或第二次 shutdown。回滚 shutdown/官方复验/cleanup 失败：不宣称官方内核正常、不自动重新写目标；重启后只核恢复事实，cleanup 仍走 Remove-QtKCheck 原归属门。需要再次 shutdown 的重试另取明确确认。
6. 修正 Inno `:1170` 的调用语义：用户选择回滚不能调用“验证成功就返回成功”的 verify-kernel；保留镜像原失败结果，不让 LastStepExit 被覆盖为 0。该按钮应接受控显式 rollback 动作并消费同一收尾结果，不复制 rollback 实现。

**必须保留**：回滚基线是当前配置去 kernel 行（Kernel `:431`），不是整份旧备份；其他 memory/网络键及用户改动保留；原生退出码/超时/dmesg/两阶段失败证据；身份门和 kcheck 精确归属；用户发行版异常只报告，不据此自动回滚。
**最容易新增的 bug**：去掉 FAILED 后吞原错误；失败回滚冒充成功；重试缺 kcheck；恢复阶段被 Set-QtState 清空；RunOnce 在可靠结果落盘前被清，或旧 verify 模式绕过新分类；旧失败记录被 history 中的假成功误导。

| 验证类 | 独立方必须断言的可观察结果 |
|---|---|
| 正常 | 目标待验成功只校验不重写/不先 shutdown；切换失败且 rb.Ok=true 落回滚成功状态但仍返回原失败；明确重试准备 kcheck 后才切换 |
| 故障 | shutdown 非零/超时、rollback 写配置异常、rollback shutdown/verify/cleanup 失败分别留证；state/RunOnce 写失败不得继续或假成功 |
| 中断/重启 | 意图落盘后未写目标、目标写完未记成功、rollback_pending 后每个动作、结果落盘与清 RunOnce 间逐点中断；重复 verify-only 不自发重切 |
| 竞态/旧状态 | 两安装器、外部改 .wslconfig/替换 kcheck、旧无 recovery 字段及真假 rolled-back history、不同 SID/hash；未知阻断且不覆盖用户配置 |
| UI | 回滚按钮在“内核校验能通过但 Docker 不就绪”时仍执行所选回滚；失败码不能被 verify 成功覆盖；拒绝确认零 shutdown |

**现有测试不足**：KernelFailure `:19–64` 验证诊断文案；Kernel.Resume `:65` mock Set-QtState/Write-QtInstallState，未验证真实持久状态；Compatibility `:25` 只核 verify 身份门。需用真实状态序列化+假 OS 执行两个分支，并经过下一次 bootstrap，才可覆盖此根因。

## [HIGH] I3：未发布初始状态就暴露正式根 — BLOCK

**根因及反证**：`QTrade.Stage.psm1:433–442` 创建正式根→收紧 ACL→写根创建时间/journal→两个 marker→初始 state。`:423–426` 对现有根要求 PRECHECK state，故可信初始化中断也被拒绝。Find-QtResumeStage `:225` 在时间证据未更新时还会更早拒绝。现有 removing/root_empty 恢复解决的是“旧 state 已删除”，不能替代“新根尚未建立身份”。
- 不接受“缺 state 就 New-QtInstallState”“有 marker 就放过”“先修好 ACL 再认为可信”；这会把未知根、可写伪造证据或其他事务变成自有安装。`accepted=true` 也只是清空授权，不证明新目录是谁创建。
- **不可消除的旧证据边界**：1.0.7 若断在根创建之后、可信创建身份/marker 形成之前，现有证据无法区分自建空根与后来出现的外来空根。自动认领与“不放宽未知目录”冲突；这一分支必须 BLOCK 并保留现场证据，不写“全断点自动恢复”。

**最小修改位置/算法（交实现方的窄恢复部分）**：
1. 在 `Stage.psm1:422` 增加仅 `phase=copying` 且 state 真正不存在的分支；空白/损坏 JSON 不冒充不存在。复用 `:151–240` 的身份、reparse、ACL、marker 验证，当前 stage 自带 journal 与发现旧 journal 都必须走同样的验证。当前 stage 已有 journal 时，信任检查必须前移到 `:257` 的 Set-QtInstallRootAcl 之前；不得先 Set-Acl 洗白已有证据。
2. 要求唯一旧事务、当前完整验过的载荷和 manifest/version、SID/精确 live 根、creation ticks、cleanup_id 一致。至少一个既有可信 marker 与 journal 绑定，另一 marker 若存在必须一致；缺失可修复仅限已锚定根且符合下述窄内容集，不能泛化为任意 phase 的 marker 缺失。
3. 初始 state 缺失的树只能有匹配 owner marker、可选空 install 目录，以及经内容校验与目标 fresh state 同身份的原子写临时文件；任何载荷、用户文件、额外子项、不明 `.tmp` 均拒绝。查询 SCM/任务/发行版/进程/卸载登记及内核指针，必须无安装活动；查询失败不是“不存在”。
4. 全部证据通过后才补匹配 marker 和初始 PRECHECK state，继续既有 copying，并从本次已验证 stage 复制、复验；不回 cleaning、不重删旧根、不改 journal identity、不用旧 stage 载荷。读完到写前再核根身份/树/ACL，最终仍由全程持有的安装互斥体约束。
5. PRECHECK 已存在的 partial 路径及 prepared 路径保留原分支，同时复核信任；prepared 缺 state 或 DONE 不进入新恢复分支。old_state 是清空阶段的旧归属证明，不能写成新根当前状态。

**需主控/architect 裁决的剩余根因修复**：仅移动 Write-QtInstallState 到前面仍有 mkdir/ACL/state 间断点。建议评估“在同卷受保护事务临时根内先完成 ACL、marker、初始 state，再以不覆盖目标的原子目录移动发布到 live”这一局部发布协议；只替换 `:432–442` 的初始化发布，不重构清空流程。候选身份先落到原 journal，发布后校验同一目录身份；live 已出现则拒绝覆盖，跨卷/移动失败显式阻断；发现旧 stage 必须支持发布前后两种位置，不能遍历猜认候选。`Native.psm1:260` 的 File.Replace 只适用于文件，不可直接拿来搬目录。该协议及 journal 扩展尚未裁决/实施/验证，故 I3 整体保持 BLOCK。

**必须保留**：原 cleaning/removing/root_empty/prepared 的含义；旧清空确认不扩权；root_empty 后新子项拒绝；最终根只非递归空目录删除；签名包/manifest、SID、ACL、reparse、唯一 journal 和外来资源拒绝门。
**最容易新增的 bug**：把删除阶段 marker 当新根证据；当前 stage 与发现旧 stage 验证强度不一；以 Set-Acl 修复掩盖伪造；读后根被替换；发布失败后回退递归复制/合并到外来目录；新字段缺省被旧 journal 错解。

| 验证类 | 独立方必须断言的可观察结果 |
|---|---|
| 正常 | 新空安装、已有 PRECHECK partial、可信 marker+journal 缺 state、新 GUID stage 找到唯一旧 copying；只复制复验，不再次清空 |
| 故障 | 逐个拒绝未知目录、缺 identity、错 SID/hash/version/cleanup_id、错 ticks、宽 ACL、journal/marker/祖先 reparse、坏 JSON、不明临时文件、额外内容、资源查询失败 |
| 中断/重启 | 每次 mkdir/ACL/journal/marker/state 原子写前后；旧根已删新根未建；若采用发布协议，再覆盖候选写完/发布前后/phase 写盘前后 |
| 竞态/安全 | 候选或 live 被替换/注入新文件、两旧 journal 匹配、跨卷、发布目标已存在；每次拒绝保持现场字节，不删除或重归属 |
| 历史保护 | 旧 removing 已删 state 仍能走原受控清空；root_empty 新内容仍拒绝；prepared/DONE 不被初始化恢复抢走 |

**现有测试不足**：CleanReinstall `:249` 覆盖删除旧 state 后续清空、`:319` 覆盖 root_empty 新对象拒绝；Compatibility `:187,219` 覆盖新 stage 找旧 removing。它们不是初始根建立的断点测试；部分 ACL 被 mock 为恒成功，不能当实际 NTFS ACL 或 TOCTOU 验收。

## [MEDIUM] I4：源码字面串门不再表达归档合同 — READY

**根因及反证**：`test_spec_consistency.py:701` 硬要求 Push-Location；当前 `build.ps1:582` 传 WorkingDirectory，`QTrade.BuildSpace.psm1:39` 确实写 ProcessStartInfo.WorkingDirectory，`build.ps1:580–581` 传相对项。旧断言失败只证明测试与实现形式脱节，不证明当前归档路径错误。
**最小位置/算法**：独立测试方替换 `:696–701` 的字面串要求，保留产品归档代码；从真实 build 脚本 AST 取第二块参数构造/调用及归档校验语句，在隔离 fixture 执行，仅替换外部进程、磁盘与日志边界。测试必须用事先手写的期望路径/内容，不从被测 `$rel`/manifest 遍历结果反生成预期。
- 第一层：捕获真实 helper 的 ProcessStartInfo，固定断言 CWD=fixture stage，嵌套文件为相对路径，含空格/非 ASCII 路径编码正确，ArchivePath 指向预期输出。不得自写假 7z 路径归一算法后拿它“证明”生产实现。
- 第二层：用固定 listing 输入驱动真实 `build.ps1:592–612` 校验：缺文件、根扁平化、同名不同目录、UTF-8 解码差错、listing 非零均失败且不进入 SFX/成功出口。mock 只提供已知输入/退出值，不重实现校验。
- 后续获准时再做三文件级真实 7z 临时归档/列举对照，独立读取成员及内容核对（不总装 EXE）；本轮禁止构建，未执行该项。只有 fake 边界证据不得宣称 7z 实物已验。
**必须保留**：两压缩块、相对归档路径、manifest 后验、显式 UTF-8、磁盘 reserve/超时/仅终止自有 child；不因修门恢复全局 Push-Location，也不修改现有退出码允许范围来消红。
**最容易新增的 bug**：把断言换成 WorkingDirectory 字面串仍只测文本；只测 helper 不测 build 调用；fake 7z 复刻实现；漏掉目录扁平化和非零 listing；测试目录被收进产物。

| 验证类 | 独立方必须断言的可观察结果 |
|---|---|
| 正常 | 嵌套/同名/空格/非 ASCII 文件按固定成员名保留；无 packed entries 合法；调用方 CWD 不被改动 |
| 故障 | 去掉/错设 CWD、把输入改绝对路径、缺成员、扁平化、7z/listing 失败、低空间/超时均由对应行为门判红 |
| 中断/重试 | child 中断不得拼成功包；既有 archive/final 仍拒绝覆盖；编码在异常后恢复；两个独立临时根不串状态 |

**现有覆盖**：BuildSpace.Tests `:40` 已验证 helper 的参数引号与 WorkingDirectory，但未贯穿 build 第二块和归档 listing。负控需由独立测试方在内存或副本中定点篡改生产调用，证明每种错误会红；本席不写测试。

## 本轮验证、交付边界与建议

- 本轮实跑：`timeout 30s env PYTHONDONTWRITEBYTECODE=1 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 /home/anlin/.venvs/qtrade/bin/python -m pytest -q -p no:cacheprovider --confcutdir=installer/tests installer/tests/test_spec_consistency.py::test_build_verifies_archive_against_manifest` → **1 failed，0.30s，exit 1**，定位旧断言 `:701`；禁用插件使根配置 asyncio_mode 提示 1 warning，与失败无关。
- Windows PowerShell 仅 Parser 解析 State/Exit/Stage/Kernel/run-step/build/BuildSpace 七文件：**7/7 parser_errors=0**；只读确认 `C:\ProgramData\QTrade` 不存在。未 dot-source 产品脚本、未运行 Pester/安装入口、未启动服务/账号/ADB、未联网、未构建/提交。
- 文档约定检查：在 `docs/` 执行 `timeout 30s python3 check-truth-tables.py` → **exit 0，真值表全部一致**；未修改文档门，也未据此否定 I1 的状态图/实际顺序张力。报告 144 行；八核心源码指纹复核未变化，Git 无 tracked diff。
- 上述八核心源（七 PS 文件加 ISS）按路径排序，累计 `path UTF8 + NUL + SHA256(raw bytes)` 的 SHA256 为 `c20bf5c708676e96dce93279cac767e4bee4a14ce85d0cd6c677086e20993c2e`；结论绑定本次源码，不绑定旧 1.0.7 实物验收。
- 改动仅本报告；产品未修改，故没有修复后诊断/回归结果。根因门已逐项排除吞错、假成功、宽兼容/未知根认领；具体回归矩阵交独立开发测试与独立验收方分别执行。
- **建议 REQUEST CHANGES**：I1/I2 按上述边界补全方案后实施；I3 先由主控/architect 确定安全发布协议及无法自动恢复的旧窗口；I4 可交独立测试方修门。任何源码绿灯仍与 Win10/11 真装、断电续跑、现场账户及完整产物验收分开报告。


---

## 独立报告原文：winagent.md

# WinAgent W1–W4 与取消／回收公共工具独立方案审查

安琳，本报告只评审方案，不实施修复。日期：2026-11-02；基线：`main d46403222eba27b49514d43c289ae16e34e56291`。
遵循 `AGENTS.md`、`.codex/CONFIG_CHANGE_GUARD.md`、原审查报告及 05 §2.4.3/§2.4.10、04 §2.6.2/§2.6.3、02 §7.2。
接手与末次检查均只有未跟踪 `docs/reviews/2026-11-02-current-code-review.md`；本席仅写本文件，不修改产品、测试、docs、peer 或其他席成果。
“READY”仅表示下面的限定方案足以交实现方；不是实现完成或无回归。BLOCK 为跨职责合同缺口，交主控／architect 裁定，不由本席擅定协议。

## Code Review Summary

**Files Reviewed:** 29（19 个源码文件的相关控制流、10 个现有测试文件的相关契约；非全文件穷尽审计）
**Total Issues:** 5（W1–W4 四项及公共取消工具 C1 一项；C1 是 W1 相关的新增确定交错）

### By Severity

- CRITICAL: 0
- HIGH: 0
- MEDIUM: 5
- LOW: 0

### Issues 与方案判定

| 项目 | 严重度 | 判定 | 交付边界 |
|---|---|---|---|
| W1 | MEDIUM | BLOCK | 局部修复可明确；“取消后无人轮询、关管道后提权收尾”的责任链尚缺，不能批准仅补 finally 的整体方案 |
| C1 | MEDIUM | REVISE | 先补启动预约归属与资源获取期间取消语义，再接 W1 收尾 |
| W2 | MEDIUM | READY | 使用下述限定接口与独立状态判断；禁止 UP-only 或无路由即拒绝 |
| W3 | MEDIUM | READY | 保留已知下界，显式传播扫描完整性；未知本身不触发杀进程 |
| W4 | MEDIUM | REVISE | 普通失败算法可实施；超限旧文件的保留与绝对磁盘上界必须明确降级口径 |

## 证据、诊断与原行为矩阵

- 本轮以 `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=winagent/src ~/.venvs/qtrade/bin/python` 执行内联隔离探针，35s 总预算，exit 0；只用 FakeWeChat、AsyncMock、线程事件与自动清理的小临时目录，没有真实进程／网络／服务／账号／ADB／构建。
- 19 个相关源码 `ast.parse` 全通过，并逐文件与 `git show HEAD:<path>` 比较原字节一致；这只是语法与来源诊断。未执行 pytest、Windows 原生 API 或候选修复；未修改测试门。
- W1 活跃 poll 取消：`cleanup_pending=true`；后续 poll 为 `{"phase":"idle"}`；close 后 Narrator 仍 running，调用只有两次 chatlog_stop。
- W1 空闲取消且普通停止失败：返回 `narrator_stop_pending=true`，但会话内字段仍 false，后续 poll 丢掉 pending。
- C1：预约新 start 后、action 尚未执行时，以旧 ID cancel，结果新 start 抛 WaError；模拟 Narrator 启动线程取消，线程完成后 `retained_target=null`。
- W2：无默认路由的 docker0/DOWN 被返回 `172.17.0.1`；相同条件 eth0/UNKNOWN/flags=[UP] 返回 `172.20.0.2`。后者是必须保留的反例输入，不是本机网络事实。
- W3：scandir 注入 PermissionError 后得到 `before_bytes=0,failed=0,complete=true`。W4：`.1` 为目录使 rename 失败，`OLD-TRACE` 被改成 `NEW`，原证据丢失。

| 用户原要求／旧行为 | 保留／修改／缺口 |
|---|---|
| auto 默认、skip、enabled=false | 保留 auto/skip 不启动 Narrator、不阻塞取钥读取；只清本次已取得的资源。关闭模式不能顺带启服务、探真实账号或补仪式 |
| always、取消已登录会话 | 保留显式仪式、关闭后 UI 复探、轮次规则；取消不登出微信；修复取消后的受管辅助进程收尾 |
| 资源身份 | 保留 PID+created+exe+SID+session、可信管道 holder、chatlog 创建句柄；未知／手工 Narrator／旧孤儿均不认领 |
| 回收及读取 | 保留 a/b/c、30s 自愈节流、读取空闲与冷却、低效翻倍及 3600s 上限；不重登、不取钥、不伪造空页或 KEY_FAIL |
| 配置／peer | 不改配置值、URL/两钥、稳定 ID、slot、目录或邮件合同；peer 为本仓 Agent 调用方，只读，见末尾快照 |
| 日志 | 保留脱敏、正常大小轮转、备份数；key 模式现行 max=0 不在本轮偷偷改成轮转，否则 key_progress 偏移语义回归 |

## W1 [MEDIUM]：取消最终清理及 stop_pending 生命周期

**根因与反证**：`winagent/src/qtrade_winagent/wechat.py:1181` 活跃分支不执行 `_finish_cancel`；`:938` 失败收尾、`:472` close 只停 chatlog；`:1082` cancelled 短路；`:1192` 仅把停止失败写入本次返回，未写 `s.narrator_stop_pending`。不是服务没有停止能力：`svc.py:675` 已有可信目标提权入口，`:703` 在 Agent 状态轮询时消费 pending。
**每一调用边界**：start/poll/retry/ensure_server/recycle/logout 共用 `_operation`；user `:344–357` 附内部目标，svc `:670–705` 消费后剔除；main_svc `:310–318` 再核 holder；user `:167–184` 先关 link 再 close，close 此时无法依靠服务请求回来取得目标。`_wechat_module(:301)` 关闭走 logout，会清 session，不能据此丢失未完成 Narrator 所有权。
**对端反证**：`src/qtrade_agent/accounts.py:949` 先取消登录任务；`wechat_slot.py:102–105` 先释放槽位再 purge；`runtime/runtime.py:673–700` 的 purge 没有 WA login/cancel。`adapters/wechat/client.py:171` 方法只发送空 body，本仓没有它的实际调用。故不能假定取消后仍有 A 轮询或真实取消端点必被调用；这是 W1 端到端承诺的额外调用缺口，转交 Agent 负责人，不在本报告改 peer。
**精确最小修改候选**：
1. 在 `wechat.py:_finish_cancel/_cleanup_after_failure/close` 共用一个仅收尾既有所有权的动作；先等待本次在途获取结束，分别尝试 chatlog 与 Narrator 清理，一项异常不跳过另一项，最终保留各自失败事实。原 task 完成收尾前不让新操作获取同一资源。
2. 将 Narrator 的待停状态与可信 target 一起保留到客观确认停止；`_finish_cancel` 写回 pending。cancelled 的 `_poll` 只核对／收尾并返回 `login_status()`，不调用 `_after_narrator_stopped`、不重开仪式、不启动 hook；重复 cancel 幂等。
3. 在 `user.py:_with_narrator_target` 取同一收尾记录的目标快照，不拼接新会话目标；svc 继续剔除内部字段。仅 `narrator_stop` 成功／同一目标确定已退出才清 pending；拒绝访问、身份未知、killer 缺失／抛错仍 pending，有失败审计。服务成功后的本次响应可以 stopped，但下一次 user 核实前不假写其本地状态。
4. **待 architect 收口**：无人再 poll 时由谁驱动可信收尾，以及关管道前如何把未停目标交给服务。最小候选是复用现有 `main_svc.periodic(:337)` 的受管检查，限定同一 holder/尝试、单飞有界查询，并让取消调用链传入原 ls；不通过 C 只读请求触发杀进程，不新建通用后台框架。关 link 前的交接顺序、holder 变更拒绝及 peer 取消接线必须有明确所有者后方可整体 READY。
**必须保留**：auto/skip 不被用户手工 Narrator 阻塞；always 的提前试关只在非取消流继续；取消不等于登出；C 只读状态不推进；新会话不能被旧收尾结束；原生 `stop_owned` 同句柄验证不得简化。
**最易新增 bug**：只在 finally 停一下却丢 pending；close 对异常只 gather(return_exceptions=True) 然后声称完成；旧 pending 被新 session 覆盖；cancelled 分支复用正常“讲述人已停”逻辑而再次取钥；为重启恢复按进程名认领。
**验证矩阵**：正常=always 空闲／活跃取消、连续 cancel、auto/skip 无 Narrator 操作；故障=chatlog_stop 抛错仍尝试 Narrator、普通 stop=false/抛错、killer=false/异常/缺失、无目标拒绝；竞态=取消×poll/start/retry/recycle/logout/模块关闭/close，每个 await 前后注入；确认停止前每次状态 pending，停止后不启动 hook；重启=服务重启而 user 存活、管道重连 holder 改变、user 被强杀身份丢失只报未验／不可认领，不能声称自动恢复。
**判定：BLOCK**。上述 1–3 是明确局部修改，4 与 Agent 取消入口归属未闭环；不能把局部 READY 当整体根因修复。

## C1 [MEDIUM]：公共取消工具不等于资源获取事务

**根因与反证**：`wechat.py:448–453` 预约 start 时 `_operation_session=None`，新 session 到 `:571` 才发布；`:1176–1187` cancel 仅比较旧 `self.session` 就取消全局 active task。原有 lock 能挡“两个 action 同时执行”，挡不住“新 action 已预约但 session 仍旧”的窗口，隔离探针已证实。
另一窗口：`win/wechat.py:685` 在 `await to_thread(start_owned)` 后才登记 target，取消丢掉成功返回；简单换 `_blocking(:48)` 也无效，因为该 helper 等线程后仍重新抛取消、不会把返回值交给赋值方。`_spawn_owned(:792)` 则已有 shield 后收回 Process 的窄先例，应复用其语义而非推广异步大框架。
**精确最小算法**：
1. `login_start/_operation` 在 create_task 前原子预约“操作 task、尝试 ID、资源归属”，在取消分支按该 ID 判定；显式旧 ID 不 cancel 新预约，不把 `_operation_claimed=True` 写到另一尝试。预约取消且 coroutine 未进入时也能释放自己的预约。清理只处理捕获的旧 session/target，并比较身份后清共享字段。
2. `WinWeChat.narrator_start` 用专属受管 acquire task：屏蔽外层取消、等待并取得结果、登记完整 target，再传播取消给外层统一清理；重复取消仍不丢结果。预检 existing 与启动都在同一操作所有权期限内；取得目标之前不能放行另一轮启动。
3. 在 `wechat.py:583,1006,1012` 的每条 narrator_start 前登记本操作可能持有资源；普通停止线程同样等到结束才释放所有权，只有 target 仍相同才清字段。线程晚到异常留脱敏诊断并继续保持原 CancelledError，不能 `task.exception()` 消费后不留任何失败事实。
4. 不统一改造全部 helper：`_probe` 的 locate/key/status/UI/facts/sweep 调用、`_blocking` 的 preflight/reserve/DLL/prepare/record/remove/health/read/metadata/send 调用仍须等待线程退场；只有“返回值本身承载新资源”需要 acquire 分支。不能给每个读取都添加杀进程清理，也不能吞掉发送取消并重发。
**保留／回归风险**：`_cleanup_chatlog(:395)` 的 shield 收尾与取消传播保留；`_spawn_owned` 创建句柄、创建时间、记录 CAS、CTRL_BREAK→等待→句柄 kill 顺序保留。回收专有 E9 清理失败释放 BUSY 是 05:709 明文合同，有日志／冷却／身份保护，不能因反 fallback 守卫把它删掉；非回收失败仍粘住 BUSY。`win/pipes.py:26–68` 的 OVERLAPPED 存活、仅 pending 才 CancelIo/等待再关 event 不纳入抽象合并。
**验证矩阵**：正常=已有所有权完整创建／停止，readonly snapshot 不抢锁；故障=线程晚成功/晚失败、二次 cancel、stop 失败保引用、取消时记录写失败；竞态=新 start 预约未执行→旧 ID cancel、获取成功未登记→cancel、stop 中→新 start、close×cancel；重启=孤儿记录拒绝新启动，记录 operation_id 变化不删除，线程迟到不能写新尝试。各公共调用点均保留 timeout 与异常传播断言。
**判定：REVISE**。禁止“把所有 to_thread 换成同一个 shield helper”作为修复；按上述两个获取窗口定点改。

## W2 [MEDIUM]：接口身份与链路状态分开判断

**根因与反证**：`user.py:207–222` 无 route 时去掉 dev 限定而遍历所有接口，唯一私网地址不能证明属于 WSL 主接口。`netprobe.py:203–220` 不再验证接口，直接发布 URL。反例不是“无 route 全错”：断外网而本地 eth0 仍有地址可合法；也不能将合成 UNKNOWN 当成本机实测故障。
**精确最小算法**：只改 `_wsl_network` 的 NAT 候选选择／验证；已确认 mirrored 仍原样回环。route JSON 先验 list/object/dev 非空形状；有 route 时保留唯一 dev 约束，不择第一条；无 route 时只查询受管发行版固定主接口 eth0（04:375 的 NAT 主接口约定），不遍历 docker0、tun、其他私网地址。用 argv 固定 dev，不拼 shell。
对查询结果验 `ifname` 与所选 dev 一致、地址 family=inet/scope=global、私网 IPv4 唯一；明确 bridge/tun/veth/master 从属接口不接受。有路由却指向虚拟桥／VPN 也不应发布；若现有 JSON 缺区分依据，限定为已知 eth0，其他命名拒绝并保留诊断，不猜拓扑。
状态看管理 flags：必须 UP 且不是 LOOPBACK；明确 operstate=DOWN/LOWERLAYERDOWN/DORMANT 拒绝，UNKNOWN + UP + 合法本地地址可接受，不强求 operstate=UP、LOWER_UP、默认路由或公网连通。不把这次发现描述成端口可达验证；字段缺失/歧义保守返回 None，独立测试方补完整真实形状 fixture，不在实现方弱化门。
**保留**：不启动已停止 distro；wslinfo 只明确 mirrored 才回环；失败不改模式/网关/防火墙；显式配置优先是 `src/qtrade_agent/winagent_client.py` 等上层合同，本函数没有配置 URL 入参，不在这里发明优先级分支；`_wsl_host_update`、`main_svc.guest_ip`、`NetProbe.agent_endpoint` DTO 不变。
**最易新增 bug**：UP-only 拒 UNKNOWN；无默认路由直接 None 断本地；误用 Windows host 地址；要求外网 ping；认领 tun0 默认路由；给所有旧测试补“永远 UP”掩盖缺字段负例。
**验证矩阵**：正常=NAT eth0/UP、UNKNOWN+UP、无默认路由合法 eth0，mirrored 回环；故障=docker0 DOWN/UP、tun0、两个 dev、多 IP、loopback/APIPA/公网地址、无 flags、坏 JSON、exec 非零；竞态/重启=route 与 address 间接口消失/改名/IP变化、distro 停止不唤醒、NAT↔mirrored 后不沿用旧候选；显式配置、离线本地模式单列端到端未验。
**判定：READY**，仅按以上限定接口方案；新命名支持需事实，不新增全网卡兼容兜底。

## W3 [MEDIUM]：扫描未知必须贯穿回收事实与结果

**根因与反证**：`win/wechat.py:380–400` 对 scandir/stat 的 OSError 返回空或跳过；`:1307–1313` 将其变成零总量；`wechat.py:723` 再 `or 0`。单纯抛异常也不行，会使 `_recycle_check(:785)` 丢掉可独立判断的 uptime 与 temp free。低空间告警原本独立，不能称整个磁盘保护失效。
**精确最小算法**：扫描返回固定内部结构 `files/complete/errors/known_bytes/known_files`（或等价小 dataclass），仅根目录 FileNotFoundError 可作为不存在；PermissionError/其他 OSError、枚举中途失败、条目 stat 失败均 complete=false。条目消失按竞态重扫／标不完整；只保留已验证普通文件，不追链接。
`sweep_instance_copies(:404)`、`chatlog_recycle_facts(:1296)`、`chatlog_sweep_copies(:1316)` 三调用方一起改：不完整时总量未知，可用 None 加独立已知下界；清扫仍能删已验证条目，返回扫描失败数与 complete=false，不将整批伪装 0。unlink 失败沿用计数、继续删除其他文件，freed_bytes 只计实际删除；不可把扫描错误算成释放量。
`_read_instance_names(:1240)` 损坏／不可读须保留 names_complete=false，和真正“无历史记录”区分；保留可信 current/cached 前缀做局部统计，不扩大可清理集合。未知历史前缀不能因为 names=[] 跳过目录后报 complete=true。
`_recycle_reason(:718)` 在 running/server/owned 守卫后：a 用“已知字节下界≥阈值”，c 用“确证至少一个自有普通副本且 free 低”，b 仍可按 uptime；完全未知且无已知文件，不因低 free 盲杀，也不假断言没有副本。`_recycle_check`、`_recycle` 日志移除 `int(None or 0)` 假零；`backends.py:257–260`、FakeWeChat 和独立测试同步内部字段。
`_startup_sweep(:698)` 保留一次有预算启动清扫、不因失败挡正常读取，不把 `_startup_swept` 当清扫成功；失败留诊断供后续维护重试，避免每次 status 重扫。扫描和删除共用 monotonic deadline，超时产出不完整结果。扫描中途失败后的回收按“中途失败→低效冷却”处置，重拉走原 ensure_server，不留下无限重试或 KEY_FAIL。
**保留／新 bug**：R6-118 a/b/c 与冷却全部保留，不能 unknown→0 或 unknown→立刻杀；不因一个坏文件丢掉好文件；普通删除失败与扫描未知分开；统计与删除之间必须保持旧进程已停及同一操作锁。无已知归属“不删除”正确，不代表目录总量为零。
**验证矩阵**：正常=缺目录/真实空目录/当前+历史前缀/不属于本实例文件；故障=scandir open、迭代中途、is_file/stat、registry 各自失败，部分可读，unlink 占用；阈值=未知+低free无证据不杀、部分下界已超a可回收、已知一副本触发c、全未知仍允许b；竞态/重启=扫描时消失/出现、清扫预算耗尽、旧名字记录恢复、server 未停不删、失败后冷却与下次扫描恢复；临时卷告警仍单独发/解。
**判定：READY**。扫描错误为显式结果，不是吞错返回默认值；不得把新结构只改 native 而漏上层 `or 0`。

## W4 [MEDIUM]：轮转失败保原文件、排空与磁盘预算

**根因与反证**：`win/wechat.py:306–316` rename 失败后 `wb` 清空原日志；直接删除这段仍会 `_open(ab)` 后继续写，反而突破上限。`:254–285` 启动旧大文件先行轮转也可能失败；`:1183` 不拦启动，日志泵后续仍需认识该失败。现测试 `test_chatlog_copies_logrotate_r6118.py:399` 只验证 EOF 和尺寸，未证明保旧日志。
**精确最小算法**：
1. `_LogSink._rotate` 返回成功与否。失败关闭写句柄、冻结原 active 文件、不再 wb/append；置 retry_at（复用 5s 单调节流）并累计 dropped_lines/dropped_bytes/last_error。`write` 失败本行计数后返回，泵继续读取至 EOF；禁止缓存全部丢弃内容。
2. 到 retry_at 才重新尝试轮转；只有成功且重新读取的当前尺寸允许本次写入才恢复；reopen/write/flush/close 失败进入同样状态，partial write 后尺寸以文件事实重算，不用旧 _size 继续越界。恢复事件汇总丢弃量，不“补发”旧数据。
3. 诊断不写回同一个 sink，不递归调用 rotate/write；只发固定短码和计数给既有 wa logger，先设重入标记和下次允许时间再尝试 emit，emit 异常只存内存错误计数，不能在 except 中再次 log.error。诊断按进程/路径限频，不每行异常堆栈；主日志 handler 失败或 stderr 被重定向时同样验证不会反馈环。不能承诺诊断目标本身故障时仍能落盘。
4. `rotate_oversized_log` 与 `_prepare_server` 必须一并审：启动轮转失败保留原文件，sink 发现旧尺寸已超限即停止追加；固定 `.tail.tmp` 的临时空间也计入预算。正常旧超限日志成功时仍按现行规则只留末尾，不改成保全部历史。失败后的备份移动可能已部分完成，不宣称整个轮转事务回滚。
**三目标的实际界限**：正常 active≤M、备份≤B 时，可“保当前旧日志+持续排空+新增磁盘有界”，代价是显式计数丢弃新输出；正常稳态≤(B+1)M，启动 tail 另需最多 M。若既有 S0>M 且轮转失败，“保原文件”和“总量马上≤(B+1)M”不能保证同时成立；只能保证不再增长（含已存在备份/临时文件的事实基线），明确降级，交主控确认口径，不能谎报达标或静默截断。
**全部调用／默认**：`spawn_redacted(:482)`→`_pump_redacted(:348)`→sink；`_spawn_owned(:795)` 仅 server 使用配置，key 为 (0,0)，保持不限轮转／偏移逻辑。`max_bytes=0` 现行关闭轮转模式保留；`backups=0` 正常超限允许按原政策丢旧日志，但删除失败不得再用 wb 伪装成功。默认 64MiB/5 份不变，不改全局按天日志体系。
**最易新增 bug**：失败仍 append、每行 rotate 重试、先 truncate 再报错、过期 _size、每次泵重启重新无限刷错误、error handler 回调 sink 自递归、无限内存队列、误给 key 日志轮转导致取钥进度偏移失效。
**验证矩阵**：正常=恰好上限/多1字节/B=0/默认64MiB×5、脱敏；故障=第一个及中间 rename、open/write/flush/close、ENOSPC、日志路径为目录、诊断 handler 抛错/重入；联合断言=旧 active 字节不变+EOF持续排空+总新增字节有界+丢弃计数准确+重试频率有限；竞态/重启=失败恢复后第一行、失败期间重复起泵、旧大日志及tail残留、旧泵未EOF就重启时不能两个 writer 同写同路径（需复核泵退出/交接）；关闭轮转与key模式单列不变。
**判定：REVISE**。普通失败可按1–3实施；旧大文件降级口径及同路径旧泵交接未通过前不许承诺三目标在全部情形下同时达标。

## 快照与实现交接

读取时点：2026-11-02 本轮；下列本地 peer 与 native 输入均逐字匹配上述 HEAD。哈希为 SHA256；未读取任何外部 peer 配置／凭据，不代替真实部署 schema 快照。

| 输入 | SHA256 |
|---|---|
| winagent/src/qtrade_winagent/wechat.py | 1a0b087d5da58d4b3747fcd0c29a961bf183900cdfb0e163d4b848cac55ee36c |
| winagent/src/qtrade_winagent/win/wechat.py | e58e0a0cc3caef47f346baf5888f4a15a03ea099ae82634661e01a05fa8d5de4 |
| winagent/src/qtrade_winagent/user.py | 6d96f8fbd3e1612da6021299d524be427a0a15807660a6d28013302343df7244 |
| winagent/src/qtrade_winagent/svc.py | ea24fee7833c438031df8cc8c3d002abb11f4ecf4e999d64cdf51e16c4661c16 |
| src/qtrade_agent/adapters/wechat/client.py | 9417f805e1e0a5695dbd40ad1cb5df7b582f053f9814e0a016b787f0445741c4 |
| src/qtrade_agent/adapters/wechat/login.py | b806bcf4e940c215547f06ae52bdbe61a028c26156b0121330d3eb0632b7c2fd |
| src/qtrade_agent/accounts.py | 5988d8a7dba58087bd87f90aaadafee677b5bbdbe7cd43d0de595c5f64ea3f9d |
| src/qtrade_agent/wechat_slot.py | 4747056f9942233ec55142a17c7ae4ea3c6a00fbc745c1ce33cb402991d1acdd |
| src/qtrade_agent/runtime/runtime.py | 23a3f1267517b866d843001978a506faa307de4ea6ac33e09cb0e76f5910a5b2 |

既有测试参考（只读条款，不把历史绿灯当本轮结果）：`test_wechat.py`、`test_wechat_lifecycle_acceptance.py`、`test_wechat_background_portability.py`、`test_windows_compat_20261030.py`、`test_wsl_discovery_portability.py`、`test_chatlog_copies_logrotate_r6118.py`、`test_wechat_chatlog_recycle_r6118.py`、`test_wechat_chatlog_recycle_cooldown_r6118e.py`、`test_pipe_cancel_api.py`、`test_user_agent_link_lifecycle.py`（均在 winagent/tests）。
实现方改前按 CONFIG_CHANGE_GUARD 精确备份原字节/hash/换行；native win/wechat.py 当前 CRLF，勿整体改写。测试由独立测试方维护；故障注入由验收方覆盖上述矩阵；原生 Windows 启停、管道身份和磁盘行为另作获授权后的验收，本次未验。

### Recommendation

**REQUEST CHANGES**。先处理 C1 归属窗口，W1 跨端收尾交主控/architect；W2/W3 可按限定方案交实施，W4 收口故障与旧文件边界。不得用吞异常、未知当零、无限追加、按名杀进程或扩大兼容路径换取表面通过。


---

## 本次汇编验证结果

安琳，汇编及审查归档任务已完成；三个BLOCK仅表示对应方案阻断。

- 已在 `docs/` 运行 `timeout 120s python3 check-truth-tables.py`，退出码 **0**，总判定“真值表全部一致”。
- 校验器另报5项MIRROR取值缺失警告：`narrator_min_seconds`、`chatlog_port`、`processed_folder`、`h1_retention_d`、`public_ip_check_interval_s`；本次仅记录，未扩展研究，不将其表述为已人工核验。
- 四份嵌入正文逐字节核对 **4/4通过**；原独立报告及旧docs报告的SHA-256保持不变。总览含决策表及依赖顺序共41行，未超过100行。
- 本次仅新增本汇编文档，未执行业务测试、未提交或推送。五个反例与69项测试结论来自已有独立报告；没有修复后回归。
