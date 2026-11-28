# R6-120 整改实施进度（2026-11-03 续记）


## 2026-11-03 07:08 最新短更新：candidate02 源通过，2.2.20实物待验

**仍18/20，I3/M2待；最终统一冻结全量、独立终审、新EXE未做。** SDK19独审五类七反例与R4 retry单门已按独立RED修复。[candidate02最终记录](../../.codex/implementation-20261102/B6-media-sdk-review-candidate02-final.json)及[交接](../../.codex/implementation-20261102/B6-media-sdk-review-candidate02-handoff.json)：联合131绿、完整runtime2631唯一用例（152文件13批，非整站tests）零失败/错误/跳过，416输入无漂移。[Descartes review2](../../.codex/implementation-20261102/B6-media-sdk-review2.md)限定APPROVE，原candidate01七探针与candidate02增量retry1分列，不累加为同版动态全覆盖。

[主控已构建集成2.2.20](../../.codex/implementation-20261102/main-B6-wheel220-integration.json)，唯一vendor，79,658B，SHA256 `10032bed0c0a28e0dd26ab050c12c0ffa8c6e69b96b9e9e1ba04d522d4ce7522`；四pins/18 ZIP源manifest一致。**Planck独立实物验收正在跑，当前pending，尚未取得PASS。** 19字节已精确保留before-wheel-b6-220，禁止交付标记及旧绿/阻断事实保持。Kuhn的host四文件草稿仍未完成，待包PASS恢复，不将SDK修复记作全M2完成。

I3 UAC取消exit231，用户异步未答不重试，95协议/19ACL不代原生实测。D最新 **64.389GiB**，62GiB停新临时写、60GiB硬reserve；[package-space-plan](../../.codex/implementation-20261102/package-space-plan.md)仍 **BLOCKED**，D新增峰值无可信上界。主控已在C备好26个固定wheel约13.9MB及Electron zip约115MB，总约129MB；**未extract/build，备料不等于大包启动**。单根单大阶段、30秒监测与精确清理边界保持，不启动全量/打包/现场或提交。

本批只更新vendor/progress/HANDOFF/PROJECT_CONTEXT四个入口，设计合同及主控报告只读；原字节/hash见[docs-wheel220-before](../../.codex/implementation-20261102/docs-wheel220-before/manifest.json)。下方各段为原阶段快照，旧“当前”不覆盖本段；继续按已授权tests-first推进，全部完成后再统一冻结fullgreen/终审放行。

## 以下为此前进度快照（原文保留）

安琳，**统一整改仍在执行：18/20 项源码阶段通过，I3/M2 为 pending；最终统一冻结全量、独立终审及 EXE 未做，不放行。** 本次2026-11-03媒体批同步2.2.19既有实物证据及其后新审查阻断；host后续已按主控通知安全冻结，各组通过数只绑定当次快照。

当前实核为 `main...origin/main`，HEAD `d46403222eba27b49514d43c289ae16e34e56291`，有多批未提交产品/测试/文档修改，HEAD 不能代表已冻结运行字节。以主控最新指令和各阶段证据为准；[CHECKPOINT](../../.codex/implementation-20261102/CHECKPOINT.md) 下方旧待办、旧 wheel 路径和旧包状态只作历史。

用户已授权 **tests-first：每阶段先独立 RED，再实施、验证，阶段 GREEN 后继续；所有修改完成后统一冻结源码、依赖及实际导入，最终 full green 并经独立终审后才放行**。遵循[配置变更保护机制](../../.codex/CONFIG_CHANGE_GUARD.md)，保留原配置、账号身份、ACL、UNKNOWN、对端所有权及未验边界。不从此次进度回写扩张 commit/push、真装、真实发送、旧队列恢复或系统重启权限。

## 2026-11-03 最新：媒体SDK新审查阻断，2.2.19不得放行

- **已完成的小批证据**：[host native-loop主控74](../../.codex/implementation-20261102/main-B6-host74-independent.md)、作者相关1018为当时2.2.18输入；邮件实际Maintenance四门主控独验4，作者[728/57](../../.codex/implementation-20261102/B1-B6-mail-impl.md)分组；capture传输[主控联合100](../../.codex/implementation-20261102/main-B6-capture-independent.md)、作者相关144，包含已修capture传输2门。各组范围重叠且快照不同，不相加，不自动套当前源码；旧command/capture RED保留历史，不继续标为本轮尚未修复项。
- **SDK既有冻结通过**：[媒体SDK freeze02](../../.codex/implementation-20261102/B6-media-sdk-impl.md)新增11、联合123、完整runtime2623均通过；runtime为150文件分13批、全cutover+约定四developer，**不是整站tests**。主控ZIP18/源manifest核对同源；[Planck 2.2.19独验](../../.codex/implementation-20261102/B6-wheel219-tests.md)外41/实际zip内123绿，真实spawn前后18模块无漂移。这些是当时覆盖用例的事实，不是质量总PASS。
- **后发生的审查阻断优先**：Descartes只读真实探针[results.json](../../.codex/implementation-20261102/B6-media-sdk-review-evidence/results.json)在同三源前后hash不变下暴露新缺口；主控归纳5类SDK阻断并判当前不能放行。此处不转述未经核对的严重性，也不把探针当已建立的独立回归门。**待独立RED与修复，host后续已通知安全冻结**；旧11/123/2623/41绿不得覆盖本结果。
- **host媒体边界**：[原3门及新增8门](../../.codex/implementation-20261102/B6-media-reference-tests.md)仍未签收；原3为2RED/1控制，新8为5RED/3控制的2.2.18快照，不能把组内控制绿或SDK绿当host恢复完成。Kuhn负责最窄接线，本次按主控新通知冻结后续，不据尚未完成的工作更新M2为done。
- **当前唯一vendor**：`xunjia_collector_runtime-2.2.19-py3-none-any.whl`，78,462B，SHA256 `d3f97257277187370c6a11468a958a3d08b939d2f77124f7145d6f2086bcb511`。四pins同版；2.2.17/.18及失败.16证据仅历史，19亦因新审查缺口不得放行，不进行同版本换字节。
- **I3/磁盘硬门**：UAC取消exit231，异步重试未答，不重发；95协议/19ACL不代真实native。最近验包报告D最低 **65.025GiB**、主控C约 **107GiB**（历史79GiB非当前）；保60GiB reserve、**D≤62GiB停止新临时写入**，每30秒核容量，WSL承载仍D:\WSL。大包未启，最新新审查也不授权真实账号/发送/旧队列、系统根或部署动作。

## 2026-11-03 第二批历史：期限分类、2.2.17 与 native 待验

- **消息共同期限**：[独立层级门](../../.codex/implementation-20261102/B6-scoped-retention-tests.md)按正式02 §2.8.4锁定会话 > 账号 > 普通全局、NULL继承；normal global与critical/显式cleanup cap分开，不取三者min。原11门7 RED、producer2 RED、显式cap/审计类2 RED后已作共同解析收口；其修复前证据保留。host/相关1012绿仅当次快照；后续扫描进度2 RED、owner错key1 RED修复后，[同源68/1012](../../.codex/implementation-20261102/B6-host-retry-impl.md)分列，不与旧组相加。
- **command 尚待修复**：[主控字段映射及新门](../../.codex/implementation-20261102/main-B6-command-lifetime-tests.md)为3门 **2 RED / 1控制绿**：已认证tx_message/fg_download/rx_command按原command.created_at继承独立commands_days≤30及cap；execution expires不自动变正文TTL或UNKNOWN终结。此精确映射本轮才完成，不冒称旧文逐字段已有；前述68/1012不覆盖这3个新门，当前产品在途，不能提前全绿。
- **runtime 2.2.17**：当前唯一vendor实物74,920 bytes，SHA256 `aa008c1f17117bee656584bebf322e1227ff1f9b5f5ef6763378d69055f94983`。[Planck独验](../../.codex/implementation-20261102/B6-wheel217-tests.md)外层 **41** /实际zip内 **104** 全绿，真实spawn父/子18模块路径/hash同包；[主控CHECKPOINT](../../.codex/implementation-20261102/CHECKPOINT.md)的shared **2604**为既定runtime相关范围，通过数不累计，非整站或当前QTrade全量。2.2.16是失败候选，历史不改。旧main-B6-keyless-source-full.log是误选整站并中断记录，不能作为2604通过日志；2.2.17仅所覆盖隔离实物验收，不代表EXE/全M2。
- **I3仍未native通过**：candidate02同源协议 **95绿** /父ACL **19绿**，与早前candidate01适配95分开。主控正常gsudo发起真实小根脚本后UAC取消，见[启动记录](../../.codex/implementation-20261102/main-I3-native-admin01.md)：**exit231，`Error: The operation was canceled by the user.`**，无result，保护根不存在；不推断取消者/原因。重试异步问题待用户答复，**未答不得再次发UAC**；协议/ACL绿不代native执行。
- **M2剩余门**：capture传输库2门、共享媒体3门及上述command新门未闭合；host已有修复绿不等于这些路径通过。最终统一冻结full green、终审、EXE仍待；不扩真实账号、发送、旧队列、系统根、签名/部署或重启权限，不因文档更新启动现场操作。

## 2026-11-03 早前候选记录（保留历史，最新以第二批续记为准）

- **I3**：[Linnaeus candidate02](../../.codex/implementation-20261102/B3-I3-impl.md)已冻结关闭，仅 Stage/Directory 的目标父只读安全谓词补口；父 ACL **19 绿**、I1/I2 保护 **213 绿**分列。source/candidate/live 严格 RootACL 不变，不写 ProgramData。按主控本次交接，协议 **95 绿仅旧 candidate01 适配版本**，不能作为 candidate02 证据；Raman 正同源复跑/准备真实小根 native，仍待独立签收，不把原语或父 ACL 通过当 I3 完成。
- **shared pending/keyless**：[主控门记录](../../.codex/implementation-20261102/main-B6-keyless-tests.md)确认正常 pending 参数错位仅一行修正，主控 **3 绿**、作者 **73 绿**分列。Franklin 四源 keyless 已冻结关闭，新 **17 门主控独验绿**；旧 combined90 为 **86绿/4阻断**，源报告不改。文档核对时取得 Epicurus [最新分类/provenance 独验](../../.codex/implementation-20261102/B6-keyless-depth-tests.md)及[冻结验证](../../.codex/implementation-20261102/B6-keyless-depth-verification.json)：仅将 replica_policy/provenance 精确归为生命周期元表，原控制断言及定点篡改拒绝保持，新增组 **103 passed / 13.08s**。此为新文件集合/源码范围，不改写旧90结论，不与17或73相加，不宣称 M2/包级通过。
- **M2 未闭合**：capture **32 绿只覆盖 capture.sqlite3**；2026-11-03 新 `test_spec_retired_capture_transport_20261103.py` 两个有效 RED，真实已发布 capture_fact 的独立 publication.sqlite3 在撤 grant、coordinator 或 Store 重开后 Maintenance 仍留 ip_delivery.blob，见[新日志](../../.codex/implementation-20261102/main-B6-capture-transport-red01.log)。host 原8红范围与 retired blob 原4红范围亦待接线收口，各按原测试快照分列；keyless helper 绿不替代这些路径，也不新增未知根扫描/凭据恢复权限。
- **依赖边界（主控最新集成）**：当前唯一 vendor 候选为 **2.2.16**，74,914 bytes，SHA256 `dd48926b47deba7aeb7199b229b5f4caa291455524d8459739d0ab5f57516c9d`；[集成记录](../../.codex/implementation-20261102/main-B6-wheel216-integration.json)绑定18归档成员与当次 shared 源字节一致，pins四文件已更新，旧2.2.15已精确备份并删除。**Planck 独立实物验收待执行，不能称包级通过**；[shared最终源码全量日志](../../.codex/implementation-20261102/main-B6-keyless-source-full.log)已启动，本页不等待、不预判结果。两窄元表无keys，只处理固定publication/receiver；新小wheel不等于完整大包或全M2完成。
- **容量仅只读快照**：[build-preflight-notes 最新节](../../.codex/implementation-20261102/build-preflight-notes.md)记录 C **107.23 GiB** / D **79.03 GiB**，WSL 承载为 `D:\WSL`；D 高于60GiB储备约19GiB，不能拿 WSL 逻辑剩余空间代替。固定 base 已只读核 image hash（`069818908548659dcc64d0c1e65056e2056263497a80a25aaa556367969253d3`）；只证明可追溯输入，不是新构建或现场验收。旧大包/已清构建根路径不作本轮执行入口。

## 二十项阶段矩阵

`done` 仅表示该项已取得下列范围的源码/隔离阶段证据，**不是最终发布完成**；同组测试数不按行重复累计，不同组、平台、快照也不相加。

| ID | 状态 | 阶段证据与边界 |
|---|---|---|
| M1 | done | B1 同库投递阶段；749 门组内证据，见 B1 |
| P-03 | done | B1 持久邮件/原图版本阶段；真实 SMTP/联合链未验 |
| P-04 | done | S0 持久 RFC-ID 设头阶段；B1 后续回归承接，非真实邮件验收 |
| A3 | done | 作业/真实执行体静默补口主控独验 117；正常退出与强制终止保证分开 |
| A1 | done | B2 配置快照与旧 host 静默替换阶段；最终集成仍需重跑 |
| C1 | done | B2 原 attempt/资源归属阶段；W1 后续保护承接 |
| W1 | done | 原阶段独验 82 及 Windows 同句柄合成 child 探针；额外终态句柄独验进行中，不据旧结果宣称新增门通过 |
| I1 | done | 主控直接对活源码独验 213 绿；仅源码隔离阶段，见 B3 |
| I2 | done | 同组 213 覆盖回滚/恢复等深门，不与 I1 重复累计；非现场回滚验收 |
| I3 | pending | 同源95/19仅隔离协议/ACL；UAC取消exit231，异步未答不得重发，native未验 |
| I4 | done | S0 归档行为门；不替代真实 7z/最终 EXE 验货 |
| P-02 | done | B4 子进程依赖定位；同资产 help-only，不证明真实 WXGF/动画采集链 |
| W2 | done | B4 可信接口发现阶段；不等于现场网络/端口可达 |
| W3 | done | B4 扫描完整性/已知下界阶段；合成输入与临时文件边界 |
| W4 | done | B4 日志降级/单 writer 阶段；Linux 80、Windows 82 分列 |
| A2 | done | B5 candidate03/2.2.13 阶段证据保留；当前依赖另按 B6 candidate03/2.2.15 独验绑定 |
| M2 | pending | host74/邮件4/capture联合100为局部证据；媒体SDK新审查阻断待RED修复，host原3+新8未签收 |
| M3 | done | B7 请求世代阶段；本轮早前控制台 731 待最终统一重跑 |
| M4 | done | B7 预览归属/回收阶段；不替代真实浏览器/Electron 验收 |
| M5 | done | B7 独立容量/回执阶段；内部容量上限与长期行为仍由最终终审核对 |

## 2026-11-02 阶段证据索引（历史快照，当前变化见上节）

- **S0/B1**：[S0 独验](../../.codex/implementation-20261102/S0-tests.md)、[B1 主控独验](../../.codex/implementation-20261102/main-B1-independent.md)。B1 为同组 **749 passed**；报告当时的 2.2.12 描述已由后续 B5 集成替代，不能沿用为当前依赖。
- **A3/A1**：[A3 owned-jobs 主控独验](../../.codex/implementation-20261102/main-A3-owned-jobs-independent.md)为 **117 passed**；[B2 后端独验](../../.codex/implementation-20261102/B2-backend-tests.md)保留各组输入与旧门范围，不与 117 或其他组求和。
- **C1/W1**：[最终独验日志](../../.codex/implementation-20261102/main-W1-independent-final.log)为 **82 passed**；[Windows 同句柄探针](../../.codex/implementation-20261102/native-cleanup-probe/README.md)及[结果](../../.codex/implementation-20261102/native-cleanup-probe/result.json)确认合成 child 的身份/归属、运行不算退出、generation 检测、同句柄终止并观察退出成功。该小程序虽采用测试文件名 chatlog.exe，**并非真实 Chatlog**；不证明真实 Narrator、LocalSystem 跨用户权限、断电恢复或干净安装。
- **B4**：[主控独验](../../.codex/implementation-20261102/main-B4-independent.md)为 **Linux 80 / Windows 82**，分别记录；Windows 额外覆盖实际临时文件占用。仅 fakes、临时目录/文件与合成进程，没有启动真实 Chatlog/key/Narrator/微信/网络发现或安装 EXE。
- **B5**：[源回归日志](../../.codex/implementation-20261102/B5-impl-shared-full04.log)为 **2515 passed**；[wheel 独验](../../.codex/implementation-20261102/B5-wheel-tests.md)为外层 **35 passed**、内部行为 **33 passed**，不得将嵌套数字相加。18 源字节/RECORD/实际导入同源结论**仅绑定当时 candidate03 冻结与 2.2.13**；不将 B5 的旧同源结论套到 B6 后续共享源，当前依赖见下方 2.2.15 独验。
- **B7/T01**：[B7 本轮早前独验](../../.codex/implementation-20261102/B7-tests.md)为控制台 **731 passed**，仍需最后统一重跑；另列的 [T01 独验](../../.codex/implementation-20261102/T01-tests.md)为 **22 passed**，只关闭 fixture 生命周期隔离，不计入 20 项、不证明真实 DB/BI。
- **B3**：[主控 I1/I2 独验](../../.codex/implementation-20261102/main-B3-i1i2-independent.md)直接引用活源码取得 **213 passed / 0 failed / 0 skip / 0 notrun**，前后 26 份输入 SHA 一致；此前 candidate02 的 CIM/Name-DisplayName 待验描述不再作当前 I1/I2 状态。该组与 Raman 另次 213 及旧回归分列，不累加。I3 的 [Nt 原语 5/5](../../.codex/implementation-20261102/B3-I3-evidence/native-interface-summary.json)仅证明本机小目录能力；[独立报告](../../.codex/implementation-20261102/B3-I3-tests.md)保留 Win32 87 失败历史。Stage/InitialRoot 原 33 行为 RED、产品装配及完整恢复仍待，I3 不放行。
- **B6**：[首批主控日志](../../.codex/implementation-20261102/main-B6-first-independent.log)为 **93 passed / 7.66s**；[retired candidate03 升级主控日志](../../.codex/implementation-20261102/main-B6-upgrade-independent.log)已核 **17 passed / 3.43s**。[实施记录最新节](../../.codex/implementation-20261102/B6-impl.md)撤回 candidate02 对合法旧 producer 一刀切拒绝的回归：当前有效 grant 与可信精确旧根可只读核验后登记，未知无 grant 根仍不认领。[host/shared 深门](../../.codex/implementation-20261102/B6-depth-tests.md)的 **25 门、20 RED / 5 控制绿**保留为当时修复前基线，不当作当前共享源结果；最新 wheel 阶段见下文，局部通过仍不关闭 M2。

2026-11-02 历史 wheel 证据：`xunjia_collector_runtime-2.2.15-py3-none-any.whl` 为72,901 bytes，SHA256 `9827cc937332cb11318f3a7ab23db29da5137bf9379066585caeb7467ec3b1c0`；[当时独验](../../.codex/implementation-20261102/B6-wheel215-tests.md)外层41/内部70分列，仅绑定当时18源/RECORD/实际导入。2.2.15不含后来pending/keyless四源，现已由候选2.2.16替换；旧2.2.14身份绿及语义阻断历史保持，均不挪作2.2.16验收。

## 后续门与本次停止点

剩余 I3/M2 各自完成红→绿、W1 额外终态句柄门完成独验后，统一冻结全部修改与依赖，再做全量、独立终审、新包及相应产物验收。源码阶段绿不替代真实安装、重启、多用户、账号或联合传输验收；未执行项继续明示，不操作未知旧队列求绿。

**大包尚未构建。** 打包前重测 Windows 宿主 C/D 及 WSL VHDX 承载卷：C、D 各保留至少 **60 GiB**；全流程新增产物峰值不超过 **35 GiB**，把解压、stage、rootfs、压缩、最终包及副本同时占用计入。只用单工作根、同一时段一个大阶段，每 **30 秒**监测；D≤62GiB停止新临时写入，60GiB为硬reserve；不得等跌破reserve才停。清理先列精确路径、核归属/在途与保留项，仅清本轮可再生中间件，不宽泛删除或全局 prune。少量隔离测试、小引擎/小 wheel 与必要证据可保留，不把这些称为完整大包。

本次文档批仅同步媒体引用/代次/inline合同、阶段进度和vendor身份，主控.codex协调报告及他人测试/实现成果只读。原字节/hash/BOM/换行备份见[docs-media219-before](../../.codex/implementation-20261102/docs-media219-before/manifest.json)。文档门通过即冻结交回，不派工、不改产品或测试、不启动全量/打包/现场操作、不提交或更新记忆。新审查缺口按主控安排建立RED，不修改门抵消冲突。
