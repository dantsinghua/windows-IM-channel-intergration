# QTrade 统一整改方案（2026-11-02）

> **2026-11-03 实施状态入口**：安琳已授权tests-first逐阶段推进；当前18/20，I3/M2待，最终统一冻结全量/终审/EXE未做。下文“仅方案/未实施”等为2026-11-02成稿快照，不覆盖当前授权与进展。现行行为见[R6-120合同](../implementation/2026-11-02-remediation-contract.md)，阶段证据及2.2.19最新审查阻断见[进度](../implementation/2026-11-02-remediation-progress.md)；既有实物门通过不代表当前放行。

## 1. 结果、版本与范围

安琳，本方案合并原独审与当前主分支问题，仅形成可执行计划，未实施产品、测试、规格或对端修改，未提交或发布。

| 基线 | 冻结身份 |
|---|---|
| QTrade main | `d46403222eba27b49514d43c289ae16e34e56291` |
| njcb main | `3ddc36c78a56234fcddc9660ea36392960964027` |

证据入口：[原独审](../reviews/2026-11-02-current-code-review.md)、[原修复方案复审](../reviews/2026-11-02-remediation-plan-review.md)、[njcb当前主分支分析](../reviews/2026-11-02-njcb-current-main-issue-analysis.md)。证据沿用已存报告，本轮不重跑调查或业务测试；历史通过数不代表本方案修复通过。

计数固定为17项旧问题＋P-02/P-03/P-04＝20项，其中19项产品/部署问题、I4一项测试门；HIGH 9、MEDIUM 11。下表沿用原问题编号，不因同批实施合并缺陷。

| 另列事项 | 处置边界（均不计入20项） |
|---|---|
| T01 | njcb测试初始化失败清理，由独立测试方维护，不作为产品修复。 |
| P05 | 仅旧candidate `f61fd1a` 问题，不纳当前main、不移植。 |
| T02 | candidate/r2及产物阶段输入冲突，不套当前main。 |
| B01 | 单封多图逐张解析待口径，不预设采集端或接收端改动。 |
| E01/E02/E03 | 网络/Dify、wx07旧下行未知内容、BI/Oracle/JDBC/浏览器等环境运维补验；不消费或清空未知旧队列，不恢复未知发送。 |

图片发送排除；保留原图接收/补发、UNKNOWN、账号身份、ACL、资源归属、旧配置、回滚及隐私边界。配置变更沿用既有配置保护机制；只抽取语义相同的小函数，不引入通用消息/取消/跨库事务框架或新依赖。

## 2. 八批顺序、依赖与完成判据

先由独立验收方固定原缺陷红例及错误修法负例；实现、开发测试、独验、文档、终审职责分离，同时最多3个agent。每个共享文件同一时段仅一个写者，后批基于前批最新字节集成，不以旧副本覆盖。

| 批次 | IDs与做法 | 依赖、顺序与完成判据 |
|---|---|---|
| B0 测试门 | I4：将源码字面串断言换成归档行为门；T01另在njcb测试职责处理。 | 独立测试方先固定手写预期；错误CWD、缺成员等负控应红，不修改产品求绿。 |
| B1 持久投递 | M1、P-03、P-04：消息/事件/邮件义务同库原子，复用scheduler/sender/mail_outbox。 | 先锁身份、列索引、正式迁移与期限；提交/物化断点、原图/撤回、跨72h和三通道独验闭合；P-04可提前。 |
| B2 生命周期 | A3、A1、C1、W1：停止静默、快照绑定、预约归属和取消收尾。 | 两支线分别为A3→A1、C1→W1，彼此可独立推进；C1/W1不等待Agent侧A3。W1本地先行，跨端另过设计门，不冒称端到端完成；最终仍须联合验收。 |
| B3 安装恢复 | I1、I2、I3：同一负责人串行整合resolver、回滚事实、可信缺state恢复。 | I1→I2→I3窄恢复；旧状态/索引共同核对，隔离持久化断点先过；新初始化发布单独设计及Windows证明。 |
| B4 WinAgent | P-02、W2、W3、W4：子进程依赖定位、可信网络发现、扫描事实、日志降级。 | W2可先；同文件主线C1→W1本地→P-02→W3→W4。P-02先验同资产接口，其他各过专属负例；W1跨端未定不连带停工。 |
| B5 共享下行 | A2：永久拒绝持久隔离，暂态与控制屏障保持。 | 源owner改共享runtime，独验后构建并固定新wheel，QTrade只接薄封装；源/wheel/实际导入一致，隔离失败不ACK。 |
| B6 副本寿命 | M2：逐副本锁定owner、读者、期限、到期动作后有界清理。 | 依赖B1投递身份及B5消费/控制合同；已消费未过期仍可回溯，其他账号/scope/历史数据零变更。 |
| B7 控制台 | M3、M4、M5：世代防旧响应、预览归属、回执独立容量。 | 同store/页面按M3→M4→M5串行，可与无共享文件的后端批并行；乱序、满载、取消、长期回收独验。 |

**最先开工的小改清单：**I4独立行为门、P-04唯一邮件头、M3/M4/M5请求生命周期、W2可信接口筛选、W3扫描事实；P-02完成同资产能力核验后进入小改。共享文件仍按上述顺序排队。

**主链：**B0建立反例→B1邮件闭环优先；B2两支线A3→A1与C1→W1独立推进，B3恢复串行、B4共享文件串行；B5固定共享依赖后，与B1共同支撑B6；B7可独立前行，最终同源冻结并联合验收。批号不要求八批全局串行，也不允许跨局部门宣称完成。

## 3. 二十项专属追踪表

每行是一项独立缺陷；完成须同时满足具体修补和负例门，不能仅增加测试或吞异常。

| 原ID | 级别 | 批次／责任入口 | 最小修复 | 关键反例／完成证据 |
|---|---|---|---|---|
| M1 | HIGH | B1／Store、Events、采集入口 | 同连接写消息/session/FTS、游标、规范事件及投递义务；内部SQL helper承接，提交后派发。 | 第N条/第N个webhook失败整体回滚；提交后广播前崩溃不漏；重扫、UID/epoch切换及三通道不误合并。 |
| P-03 | HIGH | B1／Agent装配、MailStore、Media | 接通持久邮件义务及ready新版本，原子物化outbox与检查点；转换平面ctx前执行方向、路由、身份、capture_text门。 | message/event各1仍须有合格初始义务；pending→ready跨72h、重复ready、重启、撤回交错不漏不重；无文件不算原图成功，正文不能泄漏或改收件人。 |
| P-04 | MEDIUM | B1／MailSender、headers | 唯一设头入口把既有outbox RFC-ID写入MIME，不在渲染时生成；终态resend新行新ID，保留父链。 | 信息/回执/告警各恰一个Message-ID；同版自动重试wire-ID＝账本ID，新版本新ID。 |
| A3 | MEDIUM | B2／App、hosts、退出入口 | 先停止接纳并通知全部owner，再排空线程/Bus/port；保留在途句柄、租约及依赖，静默后关库退出。 | 首项stop失败不漏通知；to_thread/native pending未退不新建worker；取消/重复stop只续未完成阶段，不catch后继续关库。 |
| A1 | HIGH | B2／配置快照、host、状态API | 构造时绑定配置与revision；失败旧host真正停净后才按新快照重建，显示名刷新不冒充配置已应用。 | start失败→保存→重试；save/start/stop交错无双worker、假applied或旧revision覆盖。 |
| C1 | MEDIUM | B2／WeChat预约、Narrator获取 | create_task前绑定attempt；专属获取任务收到线程结果并登记完整target归属后再传播取消，不做全局shield。 | 旧ID取消不伤新预约；晚成功/晚失败、二次取消不丢句柄；保留PID/created/exe/SID/session及CAS，不按名杀进程。 |
| W1 | MEDIUM | B2／Agent、user、svc | 本地取消后主动分别收尾chatlog/Narrator，失败保留target/pending；跨端由svc受管驱动，关link前可信交接。 | 零后续poll仍收尾；stop/killer失败不清pending；holder变更、断链、重启、ACK丢失不误杀；取消不登出，auto/skip不启Narrator。 |
| I1 | HIGH | B3／State、run-step、Inno | 保持token→firstboot→IMAGES及DISTRO→WINAGENT→IMAGES→CLIENTS；统一完整可信state resolver、旧chain及索引。 | WINAGENT/IMAGES落盘前后中断；旧CLIENTS缺镜像事实补完整hash/rootfs/网段门并保留后续点；未知动作不回索引0，不重复导入或绑token。 |
| I2 | HIGH | B3／Kernel结果、resolver、按钮 | 分开目标待验、rollback_pending、回滚成功/失败并保存原错误；成功回滚后显式重试重备kcheck/baseline；按钮真正执行rollback。 | 两阶段失败、shutdown超时、RunOnce落盘失败、配置被改各有确定结果；rb.Ok才记成功，verify成功不覆盖原失败，不清用户其他配置键。 |
| I3 | HIGH | B3／Stage、journal、ACL | 仅可信同包journal/marker且state真缺失时窄恢复PRECHECK；无证据旧根明确拒绝；新根先完整初始化再受控发布属候选。 | SID/hash/根/marker不一致、宽ACL、reparse、歧义或资源查询失败均拒绝；检查在改ACL前；新发布失败不覆盖，不放宽旧包manifest。 |
| I4 | MEDIUM | B0／独立安装测试方 | 执行真实WorkingDirectory参数/helper及相对归档成员行为，固定预期替代Push-Location字面串门。 | 去CWD、绝对输入、扁平化、缺成员、同名目录、Unicode/UTF-8异常、listing失败均红；fake门不冒充真实7z/EXE通过。 |
| P-02 | HIGH | B4／WinAgent server spawn | 先核同一Chatlog资产支持专用绝对路径接口；不支持才独立验证child PATH。仅server子进程env透传，不叠加两方案。 | exe目录≠cwd、无系统ffmpeg、空格/Unicode、同名诱饵、缺失/坏工具；JPEG/PNG及WXGF/动画分别验；父PATH、cwd、key、TEMP/TMP不动。 |
| W2 | MEDIUM | B4／网络发现 | 无路由仅认受管主接口和可信私网IPv4；保留UNKNOWN+UP，拒绝DOWN/歧义；仅确认mirrored后回环。 | eth0离线可识别，docker0/tun/VPN、多IP/坏JSON/接口变化不能猜URL；不启动已停distro，发现地址不等于端口可达。 |
| W3 | MEDIUM | B4／扫描及回收调用链 | 全链传播complete/errors/已知下界，去掉or 0；仅已证自有普通文件参与回收，扫描/删除共用截止时间。 | 不存在≠拒绝访问；部分可读、迭代/stat失败、预算耗尽不报完整；全未知+低空间不杀，保留已知下界及独立uptime判据。 |
| W4 | MEDIUM | B4／LogSink、启动轮转、泵 | 轮转失败冻结旧active，排空并计数丢新输出，限频独立诊断/5s重试；旧泵EOF后新泵接写，不截断或无限append。 | rename/open/write/flush/close、ENOSPC、诊断重入、重启均保旧字节和单writer；既有超大文件仅保证不增长，不虚报立即达总量上限。 |
| A2 | HIGH | B5／共享runtime源、Transport、Ledger | 确定永久坏包逐条原子记录隔离事实与消费游标；未来时间、未就绪、无handler及DB/I/O失败仍重试，暂存入口同分类。 | 坏包前中后、隔离写失败不ACK；data_ack整批回滚、同ID异指纹/错scope不误认；控制暂态不越屏障，receipt重投不再原生执行，UNKNOWN不变。 |
| M2 | HIGH | B6／QTrade数据owner、Maintenance | 清点本地正文/媒体/恢复/邮件副本及期限；分离控制证据，显式owner/scope有界幂等清理；不按已消费即删，不重置寿命。 | 有效期内backfill/canonical换ID不丢；停用grant、过期重启不复活；MAX(seq)/高水位不回退；其他账号、scope、历史业务及远端归档零变更。 |
| M3 | MEDIUM | B7／messages会话分页 | 单调generation绑定account/cursor；旧首屏、分页、error/finally全部失效，同cursor单飞并按session.id去重。 | A→B→A、旧分页撞新首屏、重复更多不覆盖；旧error/finally不清新loading。 |
| M4 | MEDIUM | B7／MsgPage预览 | 详情ID/附件/generation/open共同判归属；切换、关抽屉、卸载均失效，确认当前结果才建URL，释放配对。 | 同消息多附件乱序、202/410、迟到错误、关闭未卸载、卸载后完成；预览取消不取消用户下载。 |
| M5 | MEDIUM | B7／回执只读GET | 详情4、回执2分池；account+trace单飞，等待最多256键、获名额后15s；满载合并补查标记，沿items增量扫描。 | 257慢回执下详情前进；失败/null每世代仅一次，command_done/重连/手动重试可失效；共享订阅取消不误伤，全部退出释放容量，原生确认不被回执替代。 |

### B1：候选接口与身份合同

采用候选：同Agent库窄表 `mail_delivery_obligation`＋现有scheduler/sender/mail_outbox，无外部队列或依赖。正式顺序迁移、具体列/唯一索引/状态转换须先过B1接口设计门；本方案不是已批准迁移。

窄表承载稳定通知键、业务版本、源UID/epoch/原生身份、local引用、路由/模板配置身份、必要脱敏事实、期限、状态及outbox关联，不存凭据。消息/游标/事件/义务同连接提交；物化outbox与完成检查点也原子提交。内部SQL helper不调用自开事务的公共emit/enqueue，事务内无网络或任意回调，提交后仅派发/唤醒。

外发业务 `ext_msg_id`、本地 `messages.id`、邮件RFC-ID严格区分。初始/原图/撤回各为新邮件版本、新RFC-ID；同版自动重试同RFC-ID。稳定业务键不依赖local ID、随机suffix或重试时间；canonical换local ID只更新关联，不重复业务通知。先文本/可用缩略图、后原图，ready持久触发且附件核验后才完成。

邮件义务有独立期限，不能套当前非WS默认72h删除规则；真正到期终结义务不伪造成功。撤回抑制尚未发送旧版本；SMTP在途不可撤销，不能凭本地顺序保证跨SMTP/IMAP乱序下撤回永不复活或物理恰好一次，保留与njcb联合验收边界，不暗改对端合同。

### M2：数据所有权保护（D7）

2026-11-03 媒体细化按[R6-120 §9](../implementation/2026-11-02-remediation-contract.md#retention)：source/获取代次/多引用分开，媒体7天与消息源30天各依有效配置；inline任一媒体过期则暂停原包、清密文及定点base64，canonical文字保消息期，真实新获取仅按原hash本地恢复，不延source、不重发、不改ACK。SDK局部绿与host接线分门，当前新审查缺口待RED修复；不新增wire/config或图片发送。

M2只清QTrade明确拥有的本地采集/投递副本；E-18（E18）不得套用于njcb/询价端历史业务数据、远端归档或共享UNKNOWN/控制记录。shared runtime清理只能由调用方显式提供已验证scope、owner与期限，默认其他使用方行为不变；禁止库升级、导入或通用构造自动清所有scope。独验必须证明其他账号、相邻scope、服务端归档及njcb历史数据零变更，并核新wheel消费方兼容性。这是既有配置保护落实，不新增跨端清理授权。

### M5：有界调度候选参数

详情4并发、回执2并发、等待256个不同键、获得名额后15s为待行为/性能测试确认的实施初值，不是实测吞吐。满载仅置一个合并补查标记，释放容量后从现有items中增量扫合格消息，选中详情优先；不建备用无限队列或无界Promise，不复制全量消息状态。

失败/null亦记本世代已尝试，不能立即重排；command_done、重连、手动重试使对应世代失效后再查。在途旧结果失效后最多补一次；订阅者各有写回世代，单人离页不取消共享请求。取消、超时、失败均结算等待者并归还容量，长期索引有界；不改全局发送/安装/导出重试、认证刷新或429合同。

## 4. 三个局部设计门与小修先行

| 局部门 | 设计方必须交付的接口/状态表 | 独立负例及释放边界 |
|---|---|---|
| G-A3 停止静默 | 停止阶段、线程/Bus/port/跨线程协程句柄、未静默依赖保留、租约释放及生产loop退出条件；明确主动停机与OS强终止保证差异。 | stop失败/取消、线程晚退、Bus未排空、重复stop均不丢归属；只锁A3及依赖其保证的替换能力，不锁其他小修。 |
| G-W W1跨端交接 | Agent取消前捕获原login_session_id；user本地收尾账目、svc受管单飞清理；断link前接收结果、可信target/有效期/CAS/回执/重试上限及holder变更规则。 | 零poll、交接前后断链、服务重启、重复cancel/ACK丢失均不误杀不假成功；失败保pending，无证据孤儿仅诊断；只读status不触发杀进程。C1及W1本地可先行。 |
| G-I3 新初始化发布 | 同卷受保护候选根先完整写ACL/marker/state，再不覆盖发布；锁journal字段、目录身份、发现算法和每个持久化边界。 | 目标抢占、候选被换、跨卷、phase失败保现场拒绝；真实Windows证明前不称原子/断电安全。不能用File.Replace替代目录协议或copy覆盖回退；不阻塞I1/I2及可信窄恢复。 |

三门均须具体接口及负例关闭，不延续旧BLOCK为全局停工。B1迁移/列索引、I1/I2恢复决策表、P-02同资产能力及W4降级口径仍各有实施前提，分别由设计/需求方定界、独验方释放，不扩大为第四个全局停工门。

I3旧无证据根明确拒绝是安全结果，不能改ACL洗白、补造归属或删根；新manifest不续旧1.0.7事务，跨包救援另定合同。W4默认64MiB/5备份与key max=0保留；已有超限且无法轮转只承诺不增长，启动tail空间计入预算，不能删旧日志求达标。

## 5. 最终冻结、分层验收与磁盘安全

每批先由独验锁原缺陷/错误修法红例，独立实现及开发测试后再独验，文档回写与终审随后；不由被门挡住的实现方修改验收门。失败仅回退精确自有补丁，数据库遵循向前兼容，不降schema或清数据求回退。

| 验收层 | 交付证据与边界 |
|---|---|
| 源码/隔离 | 冻结QTrade、共享runtime及相关对端版本、dirty差异、文件hash、依赖wheel和实际导入；定向测试、故障注入、必要整合检查各留本轮结果。 |
| 静态产物 | 联合冻结后生成新manifest/EXE及校验，核包内零开发杂物；旧1.0.7不因源码修复自动更新，静态检查不替代启动/安装。 |
| Windows真机 | 获授权后在干净Win10/11验证安装、中断恢复、重启、RDP/多用户及长期运行；新初始化发布和真实rollback按钮单独取证。 |
| 真实联合链 | 分别签收原图、邮件、relay、njcb及SMTP乱序撤回；E01/E02/E03补验，不把隔离通过写成真实账号/现场通过，不操作未知旧队列。 |

大包构建前复测Windows宿主及WSL VHDX承载卷空间，预算源码/载荷/stage/压缩并存峰值与安全余量；使用独占工作根、有限并发、持续监测，余量不足停止新写入。保留最终产物、校验和必要证据，清理前列本轮精确中间路径并核归属；不全局prune、不重启WSL压缩盘、不启动未获授权EXE。

本轮停止于方案文档、20项机器覆盖及文档一致性检查；不运行上述业务验收，不修改旧报告、产品、测试、规格或peer，不提交。旧报告及既有dirty以成稿前后SHA-256和git状态对照保护。

文档检查记录：在docs目录执行 `timeout 120s python3 check-truth-tables.py`，exit 0，总判定“真值表全部一致”；5项MIRROR取值提示仍需人工核：narrator_min_seconds、chatlog_port、processed_folder、h1_retention_d、public_ip_check_interval_s，本轮不扩展调查。脚本核matrix的20个原ID各有唯一专属表行，级别/批次逐项一致，HIGH 9/MEDIUM 11，证据链接有效；不引用历史业务测试数字作通过证明。
