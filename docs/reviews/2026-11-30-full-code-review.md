# QTrade 全量代码评审（2026-11-30）

安琳，本报告是 2026-11-30 全量代码评审的正式汇总。评审由安琳于 2026-11-30 20:01 发起，覆盖功能完善性、逻辑完整性、闭环性、可维护性、执行性能（含数据库、网络）、需求合理性和代码冗余七个维度。总控派出 8 个独立只读评审方分批完成报告，并对关键项做了静态复核；本报告由文档席依据这 8 份分批报告和总控复核记录合并而成，不新增发现，也不替评审方改结论。

## 0. 开头结论

**综合结论：BLOCK（阻断，比 REQUEST CHANGES 更严）。** 理由是两项 CRITICAL 都属于安全类，都已由评审方用合成执行复现，并经总控逐行静态复核成立：

- **F-01 WinAgent 本地提权链。** 在 WSL 中持有 Agent 令牌的进程，可以从 WinAgent Vault 读出控制台令牌；再以控制台身份向防火墙端点提交带单引号的 `lan_remote`，这个参数会被原样拼进 PowerShell，由 LocalSystem 服务执行。结果是从 WSL 侧获得 Windows SYSTEM 级别的任意代码执行。此外，Vault 的写接口同样不限制条目名，可以覆盖两把令牌条目。
- **F-02 邮件指令验签在指令钥缺失时失效。** 指令钥在 Vault 中不存在时（最常见的情形是管理员用 #68 吊销了某发件人的钥，但路由登记没有同步删除），取密函数返回空串，而验签函数不拒绝空密钥。任何人用空密钥签名的伪造指令邮件都能通过验签，进入总线。

这两处代码都不在 11-29 修复批的改动范围内。1.0.9 包由 11-29 工作区构建，因此推定 1.0.9 同样带有这两处问题；但本轮只对 1.0.9 实物核对了 F-03 一项，这两项没有做实物核对。**在两项 CRITICAL 修复并经独立验收之前，不建议继续分发 1.0.9，也不建议出新包。**

**计数。** 8 个批次共报确定发现 135 项，总控补充 2 项（1 项单独计数，1 项并入提权链）。合并 3 组同根因发现后，去重为 **133 项：CRITICAL 2、HIGH 20、MEDIUM 67、LOW 44**。另有疑似 21 项单列，不计数。计数方式见第 2 节。

**最需要先处理的几项：**

1. **测试环境门（F-20、F-21）。** 按文档规定的环境跑 Agent 全量测试，收集阶段出现 27 个错误后中断，一条用例都不执行；安装器的 Pester 入口在测试文件解析失败时仍以退出码 0 报绿。不先修这两道门，后续所有修复都拿不到可信的绿灯。
2. **两项安全 CRITICAL（F-01、F-02）。**
3. **安装器续跑闭环（F-03、F-04）。** F-03 已在 1.0.9 实物 manifest 上确认：安装在 WINAGENT 之后中断，就无法续跑。F-04 让磁盘满、超时这类常见失败把安装锁死，只能人工清理。
4. **指令和消息丢失（F-05 至 F-08）。** 已受理的邮件指令只存在内存里，一次重载或重启就丢失（F-05）；回执签名在事件循环里调用必然抛错，同批其余指令被丢弃（F-06）；IMAP 一次暂态失败会让一封邮件被静默漏收（F-07）；微信的一条坏数据可以让整个账号停读，或让其它会话的消息被永久跳过（F-08）。
5. **两项结构性性能问题（F-15、F-16）。** Store 全进程只有一条连接、一把锁，后台备份或清理持锁时，整个 Agent 事件循环随之停住；企点读库和历史补扫按表逐个起 adb 子进程，长期占用 CPU 和 ADB 通道。

**本轮无修复、无重打包、不提交、不推送。**

## 1. 基线与证据口径

### 1.1 基线

- 仓库 `C:\Users\anlin\Desktop\work`（WSL 路径 `/mnt/c/Users/anlin/Desktop/work`），分支 `main`，HEAD `747d894`。
- 工作区有 13 个已修改文件和 2 个未跟踪文件（`tests/test_review_20261129_regressions.py`、`winagent/build/embedded-runtime.py`），属于 2026-11-29 评审修复批，见 `.codex/release-review-fixes-20261129/PROGRESS.md`，该批已出 1.0.9 包。评审对象是**当前工作区字节**，包含这批未提交修改。文档席 2026-11-30 20:3x 复核 HEAD 与 `git status --short`，与 [BRIEF](../../.codex/full-review-20261130/BRIEF.md) 一致。
- 上一轮正式报告：[2026-11-02 当前代码审查](2026-11-02-current-code-review.md)，16 项旧 ID（M1~M5、A1~A3、I1~I4、W1~W4），现状见第 6 节。
- 行号绑定当前工作区字节；路径均相对仓库根。

### 1.2 分批范围

| 批次 | 范围 | 报告 |
|---|---|---|
| R1-core | `src/qtrade_agent/*.py` 根目录模块、`bus/`、`workflow/`、`account_service/`、`capabilities/` | [R1-core.md](../../.codex/full-review-20261130/R1-core.md) |
| R2-store-api | `src/qtrade_agent/store/`、`src/qtrade_agent/api/` | [R2-store-api.md](../../.codex/full-review-20261130/R2-store-api.md) |
| R3-adapters | `src/qtrade_agent/adapters/`、`src/qtrade_agent/runtime/`（含 scrcpy 画面流模块） | [R3-adapters.md](../../.codex/full-review-20261130/R3-adapters.md) |
| R4-mail-ossbox | `src/qtrade_agent/mail/`、`src/qtrade_agent/ossbox/` | [R4-mail-ossbox.md](../../.codex/full-review-20261130/R4-mail-ossbox.md) |
| R5-winagent | `winagent/src/`、`winagent/build/` | [R5-winagent.md](../../.codex/full-review-20261130/R5-winagent.md) |
| R6-console | `console/src/`、`console/electron/` | [R6-console.md](../../.codex/full-review-20261130/R6-console.md) |
| R7-installer | `installer/engine/`、`installer/build/`、`installer/rootfs/`、`installer/sfx-stub/`、`installer/signing/`、`scripts/` | [R7-installer.md](../../.codex/full-review-20261130/R7-installer.md) |
| R8-tests | `tests/`、`winagent/tests/`、`installer/tests/`、控制台测试：质量门有效性、冗余、覆盖缺口 | [R8-tests.md](../../.codex/full-review-20261130/R8-tests.md) |
| 总控复核 | R7-01 实物核对；R5-01 与 R5-02 提权链、R4-01、R2-02 静态复核；两项总控补充；跨批次疑点收口；R1 违规核对 | [controller-checks.md](../../.codex/full-review-20261130/controller-checks.md) |

### 1.3 严重度口径

沿用 BRIEF：CRITICAL 指数据丢失、安全泄露或必然故障；HIGH 指常见场景下功能错误或资源失控；MEDIUM 指边界条件错误、明显性能浪费或闭环缺口；LOW 指可维护性、风格或轻微浪费。推测性问题标为“疑似”并单列，不计数。

### 1.4 证据层级的含义

- **静态**：依据当前文件和控制流确认。不等于真实环境复现。
- **合成执行**：评审方在 WSL `/tmp` 下的隔离目录或内存中，用真实实现配合假后端、内存库、临时目录、计数桩执行复现。不等于真实设备、真实网络或完整桌面/浏览器验收。“合成计数”是合成执行的一种，只统计调用次数，单次真实开销没有实测。
- **总控复核**：总控对关键项逐行静态核对（见 controller-checks.md）。总控本身没有重跑评审方的探针，动态结论引自评审方报告。
- **实物核对**：对已产出的 1.0.9 构建物做只读解析。本轮只有 F-03 一项。

### 1.5 本轮边界

本轮**没有真装**，没有运行任何安装 EXE、引擎 EXE 或 WinAgent EXE，没有启动 Agent、WinAgent、Electron 或 Vite 服务；**没有使用真实账号，没有发任何 ADB 命令**，没有操作 Docker 或 WSL 生命周期，没有真实 IMAP/SMTP/文件网关/STS/OSS 调用，没有执行真实 PowerShell 防火墙或 netsh 命令。所有评审方只写自己的报告；文档席只新增本报告，没有重跑业务测试和探针，只对少数跨批次口径冲突点读源码核对（见第 11 节）。本报告不含真实令牌、口令或密钥。

## 2. 去重合并与计数方式

### 2.1 计数表

| 来源 | CRITICAL | HIGH | MEDIUM | LOW | 合计 |
|---|---|---|---|---|---|
| R1-core | 0 | 0 | 14 | 7 | 21 |
| R2-store-api | 0 | 4 | 10 | 8 | 22 |
| R3-adapters | 0 | 3 | 8 | 5 | 16 |
| R4-mail-ossbox | 1 | 4 | 8 | 4 | 17 |
| R5-winagent | 1 | 2 | 9 | 5 | 17 |
| R6-console | 0 | 4 | 11 | 5 | 20 |
| R7-installer | 0 | 2 | 3 | 7 | 12 |
| R8-tests | 0 | 3 | 4 | 3 | 10 |
| 8 个批次小计 | 2 | 22 | 67 | 44 | 135 |
| 总控补充 `account_updated` 未登记事件名 | — | — | 1 | — | 1 |
| 总控补充 `vault_put` 写名不受限 | 未单独定级，并入 F-01，不计数 | | | | 0 |
| 合并前合计 | 2 | 22 | 68 | 44 | 136 |
| 合并 R1-09 与 R2-01，按 HIGH 计为 F-15 | | | −1 | | −1 |
| 合并 R3-01 与 R4-05，按 HIGH 计为 F-16 | | −1 | | | −1 |
| 合并 R5-01 与 R5-02 为提权链 F-01，按 CRITICAL 计 | | −1 | | | −1 |
| **去重后** | **2** | **20** | **67** | **44** | **133** |

### 2.2 合并为一项的同根因发现

| 新 ID | 来源 ID | 合并理由 | 严重度取值 |
|---|---|---|---|
| F-01 | R5-01（CRITICAL）、R5-02（HIGH）、总控补充 `vault_put` 写名不受限 | 三者构成同一条提权链：Vault 对 Agent 角色不保护令牌条目，使 Agent 能拿到控制台身份；控制台身份可调用存在命令注入的防火墙端点。总控已建议令牌条目的读与写一并加保留名保护，修复面相同 | 取最高者 CRITICAL。**只计 1 项**；第 4 节按组成项 F-01a、F-01b、F-01c 分别说明，组成项不另计数 |
| F-15 | R1-09（MEDIUM）、R2-01（HIGH） | 都指向 `store/store.py:120-121` 把连接守卫锁换成全局 `_tx_lock`，所有读写串行在一条连接上，后台线程持锁时事件循环同步等锁。R1 侧重保养清理不分批，R2 侧重全进程读写与 API 路由 | 取 R2 的 HIGH：影响面是进程内全部 Store 访问，两个批次的合成执行分别测到 818 ms 和 2027 ms 的停顿，且随库大小线性增长 |
| F-16 | R3-01（HIGH）、R4-05（HIGH） | 都源于 `adapters/qidian/maindb.py` 的 `AdbMainDb` 每个方法起一次 `adb shell sqlite3`，调用方按表循环调用。R3 是实时读库全量轮，R4 是采集端历史补扫 | 两者均为 HIGH |
| F-20 | R8-01；R1、R2、R3、R4 报告中“测试 venv 缺 vendor wheel、需手动设 `PYTHONPATH`”的环境说明；R8 报告中的 `pyjks` 缺失 | 同一根因：`~/.venvs/qtrade` 未按 `pyproject.toml` 安装运行依赖，仓库没有锁文件。R1~R4 都把它作为环境说明而非发现，所以合并不影响计数 | 取 R8-01 的 HIGH |

### 2.3 与 11-02 旧项重叠（不另开新项，在第 6 节标注残留）

- R2-04（F-11）和 R2-19（F-101）是 11-02 M2 的残留。
- R6-14（F-81）是 M5 的残留；R6-10（F-77）是 M3 同类问题在其它 store 中的复现。
- R1-02（F-24）是 A3 的残留；R4-11（F-59）是 A2 的残留。
- R5-06（F-65）是 W3 的残留；R5-09（F-68）是 W1 相邻场景（会话代理崩溃），不属 W1 原场景。
- R7-06（F-124）是 I1 修复后留下的重复映射；R7-07（F-125）是 I2 的残留。
- R8-07（F-88）与 I4 属同一类问题（断言源码形式而非行为）。
- R2-20（F-102）对应 11-02 §6 的精简建议，当时不计数，本轮已多出第三套序列化，按 LOW 计入。

### 2.4 相关但不合并的发现（根因或位置不同）

- “结果未知却被当成可重试”是一类问题，涉及三处独立实现：F-49（R3-07，企点 UI 发送）、F-50（R3-08，QQ 发送）、F-55（R4-07，SMTP 外发）。R1 的疑似 S1 已被 F-49 和 F-50 覆盖，不另计。
- F-15 与 F-37（R2-06，purge 单事务不分批）：后者是 F-15 的放大因素之一，但位置和修复方式独立。
- F-16 与 F-60（R4-12，通讯录每 10 秒全量读取上传）：后者同样走 adb，但问题在刷新频率和不比较指纹。
- F-45（R2-14，进程内广播队列无消费者）与 F-48（R3-06，工作线程内发布事件）：口径有张力，见第 11 节。
- F-01 与 F-70（R5-11，`kernel_src` 任意路径由 SYSTEM 复制）：都属控制台角色端点以 SYSTEM 执行，根因不同。
- F-02 与 F-06：都与 `_mail_secret` 有关，前者是钥缺失时放行，后者是在事件循环中调用必抛。修复可以共用一个“独立取钥函数”。F-06 还会触发 F-05 的丢失路径。
- F-42（R2-11，服务端导出截断）与 F-13（R6-01，控制台存盘内容是 URL 文字）：同一功能两端各有缺陷。
- F-39（R2-08，服务端准入 16 并发不排队）与 F-79（R6-12，控制台无默认超时）：服务端和客户端两侧的问题。
- F-63（R5-03，WinAgent TOML 不转义）与 F-119（R6-16，控制台 TOML 不转义）：同类手写 TOML 序列化，进程不同。
- F-18（R5-04，WinAgent 子进程风暴）与 F-75（R6-08，控制台每 15 秒拉起 PowerShell）：两个进程各自的周期子进程。
- F-128（R7-10，未跟踪的 `embedded-runtime.py`）与 F-133（R8-10，未跟踪的 11-29 回归文件）：都是 11-29 未入库文件，需与修复同批提交。

## 3. 总发现表

按严重度排序，同级内按建议处理的先后和模块排列。CRITICAL 与 HIGH 在第 4 节逐项展开；MEDIUM 与 LOW 只在表中给出，来源 ID 链接到对应分批报告，展开内容以分批报告为准。

### 3.1 CRITICAL（2）与 HIGH（20）

| 新 ID | 来源 ID | 严重度 | 维度 | 模块 | 一句话问题 | 主位置 | 证据层级 |
|---|---|---|---|---|---|---|---|
| F-01 | R5-01、R5-02、总控补充 `vault_put` | CRITICAL | 安全 | WinAgent | Agent 令牌能读出控制台令牌，控制台身份能向防火墙端点注入 PowerShell，组合后从 WSL 获得 Windows SYSTEM 代码执行；Vault 写入也不限条目名 | `winagent/src/qtrade_winagent/win/firewall.py:46-51` | 合成执行＋总控复核 |
| F-02 | R4-01 | CRITICAL | 安全 | 邮件 | 指令钥缺失或为空时取密返回空串，用空密钥签名的伪造指令邮件通过验签进入总线 | `src/qtrade_agent/mail/service.py:279` | 合成执行＋总控复核 |
| F-03 | R7-01 | HIGH | 闭环 | 安装器 | 正式 manifest 的 rootfs 条目没有 `version`，续跑事实恒判首启未完成，WINAGENT 之后中断无法续跑 | `installer/engine/modules/QtPart-State-ResumeFacts.ps1:119-122` | 静态＋总控复核＋实物核对（1.0.9） |
| F-04 | R7-02 | HIGH | 闭环 | 安装器 | DISTRO、WINAGENT、IMAGES 任一失败都被判为“副作用未决”，磁盘满等常见失败后续跑、同包重跑、换包全部被拒 | `installer/engine/run-step.ps1:638-653` | 静态 |
| F-05 | R4-02 | HIGH | 闭环 | 邮件 | 已受理和已批准的邮件指令只存在内存列表，重载、重启、超时取消或提交异常即丢失，行永久停在 ACCEPTED | `src/qtrade_agent/mail/ingest.py:255-259` | 静态＋合成执行 |
| F-06 | R4-03 | HIGH | 功能完善 | 邮件 | 回执签名在事件循环中调用生产取密函数必然抛错，首条无回执、同批其余指令丢弃，reparse 对签名邮件回 500 | `src/qtrade_agent/mail/command_receipts.py:69-74` | 静态＋合成执行 |
| F-07 | R4-04 | HIGH | 逻辑完整 | 邮件 | IMAP 取大小暂态失败后，后续 UID 成功即推进水位，失败的那封永不再取、无留痕、无告警 | `src/qtrade_agent/mail/fetcher.py:189-204` | 静态＋合成执行 |
| F-08 | R3-03 | HIGH | 闭环 | 微信适配 | 全量轮单行归一化异常没有隔离：坏行所在会话先处理时整账号永久停读且不告警；后处理时其它会话的消息被全局水位永久跳过 | `src/qtrade_agent/adapters/wechat/poll.py:100-141` | 合成执行 |
| F-09 | R3-02 | HIGH | 闭环 | QQ 适配 | 重连后补历史在收帧循环内同步等待，自身发出的请求无人认领，必然逐个超时，期间不分发任何消息和心跳 | `src/qtrade_agent/adapters/qq/onebot.py:122-125` | 合成执行 |
| F-10 | R2-02 | HIGH | 功能完善／数据丢失 | API | `PUT /settings/{group}` 整份重写 `agent.toml`，安装器写入的 `[runtime]` 等段和嵌套表全部丢失 | `src/qtrade_agent/api/routes/settings.py:106-143` | 静态＋合成执行＋总控复核 |
| F-11 | R2-04 | HIGH | 闭环／安全（隐私） | API／Store | #8 真删和 #54 清理只处理 `messages` 本表，恢复源、outbox、引用原文和转写文本里的正文副本仍在 | `src/qtrade_agent/api/routes/account_purge.py:153-219` | 静态＋合成执行 |
| F-12 | R6-03 | HIGH | 需求合理／逻辑完整 | 控制台主进程 | 令牌续签失败一次就丢弃仍有效的令牌，全部 Agent 请求被取消并弹出全屏门禁 | `console/electron/main/token.ts:81-86` | 静态＋合成执行 |
| F-13 | R6-01 | HIGH | 功能完善 | 控制台 | 消息导出存盘写入的是 `download_url` 这串文字而非导出产物，扩展名错误，离页后进度丢失 | `console/src/pages/msg/MsgPage.vue:127` | 静态 |
| F-14 | R6-02 | HIGH | 功能完善 | 控制台 | 环境页“检查连通性”读取一个已废弃且无人写入的 localStorage 键，新装机器上恒提示没有可检查的连接 | `console/src/pages/env/EnvPage.vue:45-64` | 静态 |
| F-15 | R1-09、R2-01 | HIGH | 性能-数据库 | Store | 全进程单连接单锁，路由和适配器又在事件循环里同步调 SQLite，后台备份、清理、purge 持锁时整个 Agent 停顿 | `src/qtrade_agent/store/store.py:120-121` | 静态＋合成执行 |
| F-16 | R3-01、R4-05 | HIGH | 性能-网络／子进程 | 企点适配／采集端 | 企点读库全量轮和历史补扫按表、按操作各起一次 `adb shell sqlite3`：168 张表时每 5 秒 338 次，100 个会话时每 2 秒约 103 次 | `src/qtrade_agent/adapters/qidian/maindb.py:170-196` | 静态＋合成计数 |
| F-17 | R2-03 | HIGH | 性能-数据库 | Store | QQ 入库去重条件 `OR … LIKE` 用不上唯一索引，单条入库耗时随账号历史线性增长，并持全局锁 | `src/qtrade_agent/store/message_merging.py:51-61` | 静态＋合成执行 |
| F-18 | R5-04 | HIGH | 性能-CPU内存 | WinAgent | 服务常驻后每 10 秒起 8 个、每 60 秒再起 16 个 PowerShell；会话代理每 10 秒约 9 次 `wsl.exe` 并重写 `host.json` | `winagent/src/qtrade_winagent/main_svc.py:151-195` | 合成计数＋静态 |
| F-19 | R6-04 | HIGH | 性能-CPU内存 | 控制台 | messages store 离开消息页后仍无上限地前插所有消息事件，订阅不收窄反而放宽，每条事件 O(n) 处理 | `console/src/stores/messages.ts:97-104` | 静态＋合成执行 |
| F-20 | R8-01（并入各批次缺 wheel/pyjks 的环境说明） | HIGH | 闭环（质量门） | 测试 | 按文档规定环境跑 Agent 全量，收集期 27 个错误后中断、0 条用例执行；补上 wheel 后仍缺 `pyjks`；仓库没有锁文件 | `.codex/PROJECT_CONTEXT.md:215`；`pyproject.toml:21-22` | 合成执行 |
| F-21 | R8-03 | HIGH | 闭环（质量门） | 测试 | Pester 入口只看 `FailedCount`，测试文件解析失败或发现期抛错时仍以退出码 0 报绿 | `installer/tests/run-pester.ps1:74-80` | 合成执行 |
| F-22 | R8-04 | HIGH | 安全（隔离） | 测试 | 宿主子进程护栏只覆盖验收目录，约 3000 条开发测试和 WinAgent 测试没有子进程、网络和真实目录护栏 | `tests/acceptance/conftest.py:72-74`；`src/qtrade_agent/app_wiring.py:121,130` | 静态＋只读环境核对 |

### 3.2 MEDIUM（67）

| 新 ID | 来源 ID | 严重度 | 维度 | 模块 | 一句话问题 | 主位置 | 证据层级 |
|---|---|---|---|---|---|---|---|
| F-23 | [R1-01](../../.codex/full-review-20261130/R1-core.md) | MEDIUM | 闭环 | 工作流 | 停机取消或崩溃后工作流 run 永久停在 running，#42 删除被 409 挡住 | `src/qtrade_agent/workflow/engine.py:229-264` | 静态＋合成执行 |
| F-24 | [R1-02](../../.codex/full-review-20261130/R1-core.md) | MEDIUM | 闭环 | 生命周期 | 停机遇到白名单外异常（如 `COLLECTOR_WORKER_STOP_FAILED`）时监督方直接抛出，Store 未关或 #83 半停（A3 残留） | `src/qtrade_agent/app_lifecycle.py:133-165` | 静态＋合成执行 |
| F-25 | [R1-03](../../.codex/full-review-20261130/R1-core.md) | MEDIUM | 闭环 | 调度 | `disk_tick`、`roll_up`、`outbox_retention` 仍用裸 `to_thread`，调度超时后线程仍在跑而 Store 已被关闭 | `src/qtrade_agent/health.py:117,121` | 静态＋合成执行 |
| F-26 | [R1-04](../../.codex/full-review-20261130/R1-core.md) | MEDIUM | 逻辑完整 | 总线 | 未执行就被拒的指令（队列满、停机、排队期超时）把幂等键落为 DONE，同键重投 7 天内永不执行 | `src/qtrade_agent/bus/command_execute.py:262-269` | 静态＋合成执行 |
| F-27 | [R1-05](../../.codex/full-review-20261130/R1-core.md) | MEDIUM | 逻辑完整 | webhook | webhook 进死信或被人工停用后，已排队的副本仍逐条投递 | `src/qtrade_agent/webhook.py:195-201,286-293` | 静态＋合成执行 |
| F-28 | [R1-06](../../.codex/full-review-20261130/R1-core.md) | MEDIUM | 性能／并发 | 账号 | restart(error) 的停止窗口内，并发 start 能通过额度检查，WSL 内存预算被双占 | `src/qtrade_agent/account_service/lifecycle.py:40-56` | 静态＋合成执行 |
| F-29 | [R1-07](../../.codex/full-review-20261130/R1-core.md) | MEDIUM | 闭环 | 账号 | 企点账号处于 logging_in 时 Agent 重启，账号成为孤儿，login、login_cancel、start 全部拒绝 | `src/qtrade_agent/account_service/lifecycle.py:263-274` | 静态＋合成执行 |
| F-30 | [R1-08](../../.codex/full-review-20261130/R1-core.md) | MEDIUM | 需求合理／闭环 | 启动恢复 | 内存 critical 时被跳过恢复的账号，水位回落后不再续恢复 | `src/qtrade_agent/app_lifecycle.py:40-57` | 静态＋合成执行 |
| F-31 | [R1-10](../../.codex/full-review-20261130/R1-core.md) | MEDIUM | 性能-CPU/IO | 保养 | 磁盘 high/critical 水位下每 15 秒一轮全量清理，每轮约 8 次目录遍历并写审计和设置 | `src/qtrade_agent/maintenance_purge.py:14-37` | 静态 |
| F-32 | [R1-11](../../.codex/full-review-20261130/R1-core.md) | MEDIUM | 性能-数据库 | 内存水位 | 内存水位告警期间，每 30 秒在事件循环上对 `messages` 全表 GROUP BY 两次 | `src/qtrade_agent/pressure.py:54-72` | 静态 |
| F-33 | [R1-12](../../.codex/full-review-20261130/R1-core.md) | MEDIUM | 闭环 | 作业 | 回收器把超龄 running 作业退回 queued 却没有消费者，#109 最长 7 天返回 409 | `src/qtrade_agent/monitor.py:260-281` | 静态 |
| F-34 | [R1-13](../../.codex/full-review-20261130/R1-core.md) | MEDIUM | 逻辑完整 | 账号登录 | 微信 #12 返回的 `login_session_id` 与实际登录尝试不同，用它调 #16b 取消会被判为 stale | `src/qtrade_agent/account_service/login.py:29-34` | 静态 |
| F-35 | [R1-14](../../.codex/full-review-20261130/R1-core.md) | MEDIUM | 需求合理／功能完善 | 工作流 | 账号切换时挂起工作流的规格未落地，`pause()` 无调用方，`resume()` 可能产生两个执行体 | `src/qtrade_agent/workflow/engine.py:177-192` | 静态 |
| F-36 | [R2-05](../../.codex/full-review-20261130/R2-store-api.md) | MEDIUM | 性能-数据库 | Store | `messages.trace_id` 没有索引，每次发送确认要扫 2~4 遍全表，部分在写事务内 | `src/qtrade_agent/store/message_readback.py:28-29` | 静态＋合成执行 |
| F-37 | [R2-06](../../.codex/full-review-20261130/R2-store-api.md) | MEDIUM | 性能-数据库 | API／Store | #8、#54 删除在一个事务里完成，20 万行持锁 2.09 秒，WAL 涨到 61.6 MB 后不回收 | `src/qtrade_agent/api/routes/account_purge.py:160-166,213-218` | 合成执行 |
| F-38 | [R2-07](../../.codex/full-review-20261130/R2-store-api.md) | MEDIUM | 逻辑完整 | API | 畸形 JSON 或非对象请求体回 `500 INTERNAL retryable=true`，调用方会自动重放 | `src/qtrade_agent/api/routes/commands.py:96,101` | 合成执行 |
| F-39 | [R2-08](../../.codex/full-review-20261130/R2-store-api.md) | MEDIUM | 性能-网络 | API | 准入并发上限 16 且不排队，长请求占槽后普通请求回 503，错误码与映射表不一致 | `src/qtrade_agent/api/body_limit.py:14-20,51-57` | 静态 |
| F-40 | [R2-09](../../.codex/full-review-20261130/R2-store-api.md) | MEDIUM | 安全（授权） | API | 令牌的 `allow_accounts` 在读取作业、取消作业和读取媒体三个端点漏检 | `src/qtrade_agent/api/routes/jobs.py:41-77` | 静态 |
| F-41 | [R2-10](../../.codex/full-review-20261130/R2-store-api.md) | MEDIUM | 安全 | API | 可以创建 HMAC 且 admin 级别的调用方，违反“公网调用方最高 write” | `src/qtrade_agent/api/routes/api_clients.py:61-66,76-79` | 静态 |
| F-42 | [R2-11](../../.codex/full-review-20261130/R2-store-api.md) | MEDIUM | 功能完善／性能-内存 | API | 受限令牌的消息导出被静默截断，全部行和 CSV 都在内存里拼接 | `src/qtrade_agent/api/routes/jobs.py:142-157` | 静态 |
| F-43 | [R2-12](../../.codex/full-review-20261130/R2-store-api.md) | MEDIUM | 逻辑完整 | API | `POST /accounts` 幂等是先查后建，客户端重试可能建出两个号且 seq 不复用 | `src/qtrade_agent/api/routes/account_lifecycle.py:143-156` | 静态 |
| F-44 | [R2-13](../../.codex/full-review-20261130/R2-store-api.md) | MEDIUM | 性能-CPU | API | 异步受理以 1 毫秒间隔在事件循环上同步查库忙等，最长持续 25 秒 | `src/qtrade_agent/api/routes/commands.py:68-70` | 静态 |
| F-45 | [R2-14](../../.codex/full-review-20261130/R2-store-api.md) | MEDIUM | 可维护／性能-内存 | 事件 | 进程内广播队列没有消费者，攒满后每次 emit 都打 WARNING 并常驻 1 万帧 | `src/qtrade_agent/events.py:99-105,126-132,175-184` | 静态＋合成执行 |
| F-46 | [R3-04](../../.codex/full-review-20261130/R3-adapters.md) | MEDIUM | 逻辑完整／闭环 | 企点适配 | 水位行被删后整表重扫，已被保留期清掉的旧消息按新消息重新入库并扇出到 webhook 和邮件 | `src/qtrade_agent/adapters/qidian/poll.py:205-208` | 合成执行 |
| F-47 | [R3-05](../../.codex/full-review-20261130/R3-adapters.md) | MEDIUM | 逻辑完整（并发） | 企点适配 | 全量轮和加速轮并发访问同一账号的读状态，可能抛异常或让游标后退 | `src/qtrade_agent/adapters/qidian/poll.py:133-159` | 静态 |
| F-48 | [R3-06](../../.codex/full-review-20261130/R3-adapters.md) | MEDIUM | 逻辑完整（线程安全） | 企点适配／事件 | 企点读库在工作线程里发布事件、执行提交回调，属非线程安全调用 | `src/qtrade_agent/events.py:119-131` | 合成执行（影响描述见第 11 节） |
| F-49 | [R3-07](../../.codex/full-review-20261130/R3-adapters.md) | MEDIUM | 闭环 | 企点发送 | UI 发送没有整体期限，总线已回可重试的 TIMEOUT 后，队列中的流程仍可能点发送，调用方重试即重复 | `src/qtrade_agent/adapters/qidian/ui_delivery.py:17-119` | 静态 |
| F-50 | [R3-08](../../.codex/full-review-20261130/R3-adapters.md) | MEDIUM | 闭环 | QQ 发送 | 发送请求已写出后响应超时，被当作可重试的 SEND_FAILED，而 NapCat 可能已经发出 | `src/qtrade_agent/adapters/qq/adapter.py:126-129` | 静态 |
| F-51 | [R3-09](../../.codex/full-review-20261130/R3-adapters.md) | MEDIUM | 性能-网络／逻辑完整 | QQ 适配 | H08 主动重连与收帧循环竞争连接，泄漏多余 WS 并重复补历史 | `src/qtrade_agent/adapters/qq/onebot.py:94-125` | 静态（时序部分疑似） |
| F-52 | [R3-10](../../.codex/full-review-20261130/R3-adapters.md) | MEDIUM | 性能-数据库／网络／闭环 | 微信适配 | 每次发送在 settings 留一条读回记录且永不删除，每轮轮询都 LIKE 全量扫描 | `src/qtrade_agent/adapters/wechat/readback.py:252-280` | 静态 |
| F-53 | [R3-11](../../.codex/full-review-20261130/R3-adapters.md) | MEDIUM | 闭环／可维护 | 运行时 | CLI 后端吞退出码并混入 stderr，NapCat 配置读取会把 docker 错误文本交给 `json.loads` | `src/qtrade_agent/runtime/backends.py:144-146,180-182` | 合成执行（前置条件疑似） |
| F-54 | [R4-06](../../.codex/full-review-20261130/R4-mail-ossbox.md) | MEDIUM | 闭环 | 邮件 | 单个邮件账号异常就中断整轮取信且不留痕，时间型 STALLED 告警没有调用方 | `src/qtrade_agent/mail/service.py:155-157` | 静态＋合成执行 |
| F-55 | [R4-07](../../.codex/full-review-20261130/R4-mail-ossbox.md) | MEDIUM | 逻辑完整（外发幂等） | 邮件 | SMTP DATA 已发出、应答丢失时被当暂态重发，同一 Message-ID 外发两次 | `src/qtrade_agent/mail/sender.py:99-112` | 静态＋合成执行 |
| F-56 | [R4-08](../../.codex/full-review-20261130/R4-mail-ossbox.md) | MEDIUM | 性能-CPU内存／网络 | 邮件 | 出站先整读并哈希附件再判限速，SMTP 连接失败时逐行重连 | `src/qtrade_agent/mail/sender.py:60-94` | 静态＋合成执行 |
| F-57 | [R4-09](../../.codex/full-review-20261130/R4-mail-ossbox.md) | MEDIUM | 性能／可用性 | 采集端设置 | 11-29 改动后 `GET /settings/ossbox` 与采集端配置共用一把锁，配置期间设置页挂起 | `src/qtrade_agent/ossbox/collector_settings.py:83-85` | 静态 |
| F-58 | [R4-10](../../.codex/full-review-20261130/R4-mail-ossbox.md) | MEDIUM | 闭环／安全 | 采集端设置 | 换钥后旧修订的 Vault 凭据永不清理，未确认的补偿条目永久保留 | `src/qtrade_agent/ossbox/collector_settings.py:123-201` | 静态＋合成执行 |
| F-59 | [R4-11](../../.codex/full-review-20261130/R4-mail-ossbox.md) | MEDIUM | 逻辑完整 | 采集端 | 未知 op 或畸形 manifest 在调用方抛出不可隔离的错误，该账号下行持续阻塞（A2 残留） | `src/qtrade_agent/ossbox/institution_sync.py:28-45` | 静态＋合成执行（调用方部分） |
| F-60 | [R4-12](../../.codex/full-review-20261130/R4-mail-ossbox.md) | MEDIUM | 性能-网络 | 采集端 | 每个在线账号每 10 秒全量读取通讯录并加密上传，内容不变也上传 | `src/qtrade_agent/ossbox/institution_sync.py:99-114` | 静态 |
| F-61 | [R4-13](../../.codex/full-review-20261130/R4-mail-ossbox.md) | MEDIUM | 功能完善／需求合理 | 邮件 | 清理节拍、手动清理、dry_run、归档容量上限均未接线，手动清理和 dry_run 对用户报成功 | `src/qtrade_agent/mail/fetcher.py:153-156` | 静态 |
| F-62 | 总控补充（R1 转交线索），见 [controller-checks](../../.codex/full-review-20261130/controller-checks.md) | MEDIUM | 逻辑完整 | 采集端／事件 | 企点换号路径 emit 未登记的事件名 `account_updated` 必然抛错，控制台收不到账号更新，后续唤醒被跳过 | `src/qtrade_agent/ossbox/institution_sync.py:161` | 总控复核（静态） |
| F-63 | [R5-03](../../.codex/full-review-20261130/R5-winagent.md) | MEDIUM | 逻辑完整／安全 | WinAgent | `PUT /wa/v1/settings/wechat` 不校验类型和取值，可写出非法 TOML，使服务下次启动失败 | `winagent/src/qtrade_winagent/svc_routes/wechat_control.py:249-262` | 合成执行 |
| F-64 | [R5-05](../../.codex/full-review-20261130/R5-winagent.md) | MEDIUM | 闭环／数据 | WinAgent | Vault 覆盖写先删旧 blob 再写新 blob，失败后旧值永久丢失；若是令牌条目，服务起不来 | `winagent/src/qtrade_winagent/vault.py:159-177` | 合成执行 |
| F-65 | [R5-06](../../.codex/full-review-20261130/R5-winagent.md) | MEDIUM | 逻辑完整 | WinAgent | 扫描不完整时回收判据把副本数按 0 计，低空间时不触发回收（W3 残留） | `winagent/src/qtrade_winagent/wechat.py:844-855` | 合成执行 |
| F-66 | [R5-07](../../.codex/full-review-20261130/R5-winagent.md) | MEDIUM | 功能完善／闭环 | WinAgent | 告警序号纯内存，服务重启后归零且没有 epoch，持旧水位拉取会漏告警；未按规格落库 | `winagent/src/qtrade_winagent/alerts.py:90-108` | 合成执行＋静态 |
| F-67 | [R5-08](../../.codex/full-review-20261130/R5-winagent.md) | MEDIUM | 需求合理／性能-网络 | WinAgent | 连通性探测逐目标串行，没有单目标与整轮总时限，同步跑完才回 202，targets 不校验 | `winagent/src/qtrade_winagent/netprobe.py:312-329` | 静态 |
| F-68 | [R5-09](../../.codex/full-review-20261130/R5-winagent.md) | MEDIUM | 闭环 | WinAgent | 会话代理重启后旧清理票据成为孤儿，残留讲述人挡住后续仪式 | `winagent/src/qtrade_winagent/cleanup.py:66-76` | 静态 |
| F-69 | [R5-10](../../.codex/full-review-20261130/R5-winagent.md) | MEDIUM | 安全 | WinAgent | 会话代理连接命名管道时不核验服务端身份，管道名空出期间可被其它本地账户抢注 | `winagent/src/qtrade_winagent/win/pipes.py:196-222` | 静态（需多账户前提） |
| F-70 | [R5-11](../../.codex/full-review-20261130/R5-winagent.md) | MEDIUM | 安全 | WinAgent | `kernel/apply` 的 `kernel_src` 可为任意本地或 UNC 路径，由 SYSTEM 复制 | `winagent/src/qtrade_winagent/installer_ops.py:96-105` | 静态 |
| F-71 | [R5-12](../../.codex/full-review-20261130/R5-winagent.md) | MEDIUM | 安全／功能完善 | WinAgent | 找不到微信主窗口时截图退化为整屏，把用户其它窗口内容回传 | `winagent/src/qtrade_winagent/win/wechat.py:2009-2019` | 静态 |
| F-72 | [R6-05](../../.codex/full-review-20261130/R6-console.md) | MEDIUM | 逻辑完整 | 控制台主进程 | 新窗口加载完成就清零崩溃计数，安全页阈值永远达不到，崩溃后也不回原路由 | `console/electron/main/index.ts:185-198` | 静态＋合成执行 |
| F-73 | [R6-06](../../.codex/full-review-20261130/R6-console.md) | MEDIUM | 需求合理／闭环 | 画面 | 画面流收到 4503、4401、4400 后退化为每 2 秒截图轮询，与 01 §5.1 原文相反 | `console/src/codec/stream-protocol.ts:157-163` | 静态 |
| F-74 | [R6-07](../../.codex/full-review-20261130/R6-console.md) | MEDIUM | 性能-网络 | 画面 | 画面流重连退避与规格不一致且无抖动，断开即并发截图轮询，没有单飞和乱序保护 | `console/src/pages/screen/useScreenViewer.ts:49-94` | 静态 |
| F-75 | [R6-08](../../.codex/full-review-20261130/R6-console.md) | MEDIUM | 性能-CPU内存 | 控制台主进程 | 应用运行期间每 15 秒拉起一次 PowerShell 做两次 CIM 查询 | `console/electron/main/winagent-recovery.ts:20-29` | 静态 |
| F-76 | [R6-09](../../.codex/full-review-20261130/R6-console.md) | MEDIUM | 功能完善 | 画面 | 截图保存用 `fetch(blob:)`，而 CSP 的 `connect-src` 不含 `blob:`，CSP 生效时必然失败且无提示 | `console/src/pages/screen/useScreenViewer.ts:230-234` | 静态 |
| F-77 | [R6-10](../../.codex/full-review-20261130/R6-console.md) | MEDIUM | 逻辑完整 | 控制台 | 日志、账号、邮件等 store 缺过期响应保护，旧响应覆盖新 Tab 的行和游标（M3 同类） | `console/src/stores/audit.ts:45-58` | 静态＋合成执行 |
| F-78 | [R6-11](../../.codex/full-review-20261130/R6-console.md) | MEDIUM | 逻辑完整 | 控制台 | 事件流 retry/open 不关旧连接，旧回调不校验身份，泄漏连接并误报“已断开” | `console/src/api/ws.ts:127-203` | 静态＋合成执行 |
| F-79 | [R6-12](../../.codex/full-review-20261130/R6-console.md) | MEDIUM | 性能-网络 | 控制台 | HTTP 客户端与 IPC 代调都没有默认超时，健康探测没有在途合并，可能占满同主机连接 | `console/src/api/http.ts:28-47` | 静态 |
| F-80 | [R6-13](../../.codex/full-review-20261130/R6-console.md) | MEDIUM | 性能-网络 | 控制台 | 每条 mail 事件在全局触发 5 个 GET 且不合并，存在 ttl=0 项时每秒重拉 | `console/src/stores/mail.ts:36-53` | 静态 |
| F-81 | [R6-14](../../.codex/full-review-20261130/R6-console.md) | MEDIUM | 性能-网络 | 控制台 | 事件流每次重连都对全部已加载消息逐条回读（M5 残留） | `console/src/stores/messages.ts:305-309` | 静态 |
| F-82 | [R6-15](../../.codex/full-review-20261130/R6-console.md) | MEDIUM | 安全／逻辑完整 | 控制台 | 邮件口令写进全局 settings store，成功后不清除、失败后不回滚 | `console/src/pages/mail/useMailboxForm.ts:48-67` | 静态 |
| F-83 | [R7-03](../../.codex/full-review-20261130/R7-installer.md) | MEDIUM | 功能完善 | 安装器 | `after_kernel_switch` 取自 PRECHECK 时的旧值且 `kernel_sha256` 从不传入，首装时“回滚内核”分支不可达 | `installer/engine/run-step.ps1:777` | 静态 |
| F-84 | [R7-04](../../.codex/full-review-20261130/R7-installer.md) | MEDIUM | 闭环／需求一致 | 安装器 | clean-reinstall 除需确认外的失败一律退 200 且文案固定，旧根已删后磁盘满也提示“确认后才会删除” | `installer/engine/run-step.ps1:1075-1079` | 静态 |
| F-85 | [R7-05](../../.codex/full-review-20261130/R7-installer.md) | MEDIUM | 性能-CPU/IO | 安装器／构建 | 安装期对多 GB 载荷做 3~4 遍全量 SHA256；构建期 collect 跑两遍，全部载荷重复复制和哈希 | `installer/engine/qtrade-setup-engine.iss:945-955` | 静态 |
| F-86 | [R8-02](../../.codex/full-review-20261130/R8-tests.md) | MEDIUM | 可维护 | 测试 | 子目录 conftest 在导入时改全局 `sys.path`，定点测试的成败取决于收集顺序 | `tests/recovery2/conftest.py:40` | 合成执行 |
| F-87 | [R8-05](../../.codex/full-review-20261130/R8-tests.md) | MEDIUM | 闭环（验收独立性） | 测试 | 独立验收从实现方的开发测试导入夹具，并大量调用实现私有成员 | `tests/acceptance/test_relay_settings_wiring.py:5` | 静态 |
| F-88 | [R8-07](../../.codex/full-review-20261130/R8-tests.md) | MEDIUM | 闭环（脆弱断言） | 测试 | 测试断言源码注释、子串位置和压缩 CSS 串而非行为（与 I4 同类） | `installer/tests/test_spec_consistency.py:679-690` | 静态 |
| F-89 | [R8-08](../../.codex/full-review-20261130/R8-tests.md) | MEDIUM | 闭环（skip 掩盖） | 测试 | 重放未发生时直接 skip，重放回归会被记为跳过而不是失败 | `tests/acceptance/test_spec_xunjia_reply_wire.py:596-597` | 静态＋合成执行 |

### 3.3 LOW（44）

| 新 ID | 来源 ID | 严重度 | 维度 | 模块 | 一句话问题 | 主位置 | 证据层级 |
|---|---|---|---|---|---|---|---|
| F-90 | [R1-15](../../.codex/full-review-20261130/R1-core.md) | LOW | 可维护／可观测 | 生命周期 | `_retry_close` 无上限重试且不写日志，SIGTERM 时运维只看到进程挂住 | `src/qtrade_agent/app_lifecycle.py:152-165` | 静态 |
| F-91 | [R1-16](../../.codex/full-review-20261130/R1-core.md) | LOW | 逻辑完整 | 账号 | restart 吞掉 stop 失败后继续 provisioning，覆盖错误态 | `src/qtrade_agent/account_service/lifecycle.py:48-53,85-87` | 静态 |
| F-92 | [R1-17](../../.codex/full-review-20261130/R1-core.md) | LOW | 闭环 | 通讯录 | 微信好友目录 `future.result(timeout=30)` 超时后不取消，协程继续占用 WinAgent | `src/qtrade_agent/app.py:241-246` | 静态 |
| F-93 | [R1-18](../../.codex/full-review-20261130/R1-core.md) | LOW | 性能 | 健康探测 | 每 10 秒逐账号 docker inspect，每秒 N+1 查询，采样在写事务内读 /proc | `src/qtrade_agent/health_containers.py:10-15` | 静态 |
| F-94 | [R1-19](../../.codex/full-review-20261130/R1-core.md) | LOW | 可维护 | 总线／应用 | 超长函数、模块尾部回绑形成循环依赖、六重 mixin 靠隐式属性协作 | `src/qtrade_agent/bus/bus.py:163` | 静态 |
| F-95 | [R1-20](../../.codex/full-review-20261130/R1-core.md) | LOW | 闭环 | 调度 | `wait_for` 包住 `run_blocking` 时超时不生效，日志却写“本轮作废”，超时后 vacuum 被跳过 | `src/qtrade_agent/scheduler.py:104-111,224-243` | 静态 |
| F-96 | [R1-21](../../.codex/full-review-20261130/R1-core.md) | LOW | 性能-内存 | 工作流 | `WorkflowEngine.tasks` 只增不删 | `src/qtrade_agent/workflow/engine.py:152` | 静态 |
| F-97 | [R2-15](../../.codex/full-review-20261130/R2-store-api.md) | LOW | 功能完善 | API | 规格 #107 写明的 `GET /jobs` 列表端点没有实现 | `docs/02-后端与本地数据库设计.md:1917`（`src/qtrade_agent/api/` 无此路由） | 静态 |
| F-98 | [R2-16](../../.codex/full-review-20261130/R2-store-api.md) | LOW | 逻辑完整 | API | WS `since_seq` 大于当前最大值时静默不推事件，非整数时抛未捕获异常 | `src/qtrade_agent/api/routes/events.py:63-73` | 静态 |
| F-99 | [R2-17](../../.codex/full-review-20261130/R2-store-api.md) | LOW | 需求合理／性能-数据库 | API | 画面流把 pong 等非注入帧也逐条写入 `stream_input` 审计 | `src/qtrade_agent/api/routes/stream_connection.py:120-126` | 静态 |
| F-100 | [R2-18](../../.codex/full-review-20261130/R2-store-api.md) | LOW | 闭环 | API | settings 表中 broadcast、selftest、wsl_restart、idem.accounts 几类键只增不删 | `src/qtrade_agent/api/routes_ext2.py:259-264` | 静态 |
| F-101 | [R2-19](../../.codex/full-review-20261130/R2-store-api.md) | LOW | 可维护 | Store | `native_capture_source` 绕过迁移体系，脱敏后的行永久保留（M2 残留） | `src/qtrade_agent/store/message_batches.py:148-156,181-193` | 静态＋合成执行 |
| F-102 | [R2-20](../../.codex/full-review-20261130/R2-store-api.md) | LOW | 冗余／一致性 | 事件／API／邮件 | 同一条消息有三套序列化，发送人显示名和 `text_len` 口径不一致 | `src/qtrade_agent/events.py:72-88` | 静态 |
| F-103 | [R2-21](../../.codex/full-review-20261130/R2-store-api.md) | LOW | 可维护／逻辑 | API | webhooks 与邮件模板的写路径绕过 Store 和磁盘满判定，PATCH 不校验，改名撞名回 500 | `src/qtrade_agent/api/routes/events.py:148-176` | 静态 |
| F-104 | [R2-22](../../.codex/full-review-20261130/R2-store-api.md) | LOW | 性能-数据库 | API／Store | 审计列表排序、消息游标和会话排序与索引不匹配 | `src/qtrade_agent/api/routes/audit.py:34-41` | 静态＋合成执行 |
| F-105 | [R3-12](../../.codex/full-review-20261130/R3-adapters.md) | LOW | 性能-CPU内存 | 画面 | scrcpy 请求关键帧的任务列表只增不清 | `src/qtrade_agent/scrcpy_connection.py:217-239` | 静态 |
| F-106 | [R3-13](../../.codex/full-review-20261130/R3-adapters.md) | LOW | 资源释放 | 画面 | `AsyncAdb.run` 在调用方取消时不回收 adb 子进程 | `src/qtrade_agent/screen_adb.py:71-77` | 静态 |
| F-107 | [R3-14](../../.codex/full-review-20261130/R3-adapters.md) | LOW | 安全 | 运行时 | 新生成的 NapCat WebUI 令牌只有 32 bit（端口仅绑 127.0.0.1） | `src/qtrade_agent/runtime/runtime.py:132` | 静态 |
| F-108 | [R3-15](../../.codex/full-review-20261130/R3-adapters.md) | LOW | 冗余 | 企点／微信适配 | 两处 `_sent_by_us` 和 `norm_text` 没有调用方，且内含直连 SQL | `src/qtrade_agent/adapters/qidian/poll.py:252-272,306-308` | 静态 |
| F-109 | [R3-16](../../.codex/full-review-20261130/R3-adapters.md) | LOW | 可维护 | QQ 适配 | websockets 依赖下限与 `proxy=None` 参数不符，所有异常都被归为“连接未就绪” | `src/qtrade_agent/adapters/qq/onebot_protocol.py:52-61` | 静态 |
| F-110 | [R4-14](../../.codex/full-review-20261130/R4-mail-ossbox.md) | LOW | 性能-网络／可维护 | 采集端 | 采集 worker 持续失败时没有退避，每秒一次请求和一条 warning | `src/qtrade_agent/ossbox/xunjia_v22.py:285-295` | 静态 |
| F-111 | [R4-15](../../.codex/full-review-20261130/R4-mail-ossbox.md) | LOW | 性能-数据库 | 邮件 | POP3 每封判重都重新读取并解析最多 2000 项的游标 | `src/qtrade_agent/mail/fetcher.py:215-223` | 静态 |
| F-112 | [R4-16](../../.codex/full-review-20261130/R4-mail-ossbox.md) | LOW | 性能-数据库 | 采集端 | `online()` 每次调用都重查两次账号列表，presence 循环每秒重复 | `src/qtrade_agent/ossbox/institution_sync.py:10-27` | 静态 |
| F-113 | [R4-17](../../.codex/full-review-20261130/R4-mail-ossbox.md) | LOW | 可维护／逻辑完整 | 邮件 | 同一 POP3 UIDL 游标存在两套相反的排序约定 | `src/qtrade_agent/mail/mail_store.py:191-239` | 静态 |
| F-114 | [R5-13](../../.codex/full-review-20261130/R5-winagent.md) | LOW | 闭环 | WinAgent | 系统 hosts 先截断后写，写入失败会留下空或半截的 hosts | `winagent/src/qtrade_winagent/win/hosts.py:25-48` | 静态 |
| F-115 | [R5-14](../../.codex/full-review-20261130/R5-winagent.md) | LOW | 安全 | WinAgent | 令牌用非常量时间比较，请求体无大小上限（均在鉴权之后） | `winagent/src/qtrade_winagent/svc.py:64-73` | 静态 |
| F-116 | [R5-15](../../.codex/full-review-20261130/R5-winagent.md) | LOW | 性能-数据库 | WinAgent | cleanup worker 每 250 毫秒在事件循环上开一次写事务，每日保养也同步跑在事件循环上 | `winagent/src/qtrade_winagent/cleanup_worker.py:21-31` | 静态 |
| F-117 | [R5-16](../../.codex/full-review-20261130/R5-winagent.md) | LOW | 性能-CPU／逻辑 | WinAgent | 进程枚举先取全部属性后过滤；`current_requests` 判据恒等于自身，“请求丢失重申请”永不触发 | `winagent/src/qtrade_winagent/win/sysinfo.py:64-79` | 静态 |
| F-118 | [R5-17](../../.codex/full-review-20261130/R5-winagent.md) | LOW | 可维护／冗余 | WinAgent 构建 | 生产包带假后端模块且生产 exe 接受 `--dev`，hiddenimports 注释误导 | `winagent/build/qtrade-winagent-svc.spec:30-39` | 静态 |
| F-119 | [R6-16](../../.codex/full-review-20261130/R6-console.md) | LOW | 安全 | 控制台主进程 | IPC 来源和参数校验不一致，`config.patch` 接受任意键值且写 TOML 不转义换行 | `console/electron/main/index.ts:254-290` | 静态 |
| F-120 | [R6-17](../../.codex/full-review-20261130/R6-console.md) | LOW | 闭环 | 控制台 | 告警抽屉“修复防火墙”没有确认也没有成功或失败反馈 | `console/src/App.vue:59` | 静态 |
| F-121 | [R6-18](../../.codex/full-review-20261130/R6-console.md) | LOW | 需求合理 | 控制台主进程 | 崩溃对话框提示去环境页导出诊断包，但该入口已被移除 | `console/electron/main/index.ts:191` | 静态 |
| F-122 | [R6-19](../../.codex/full-review-20261130/R6-console.md) | LOW | 性能-CPU内存／冗余 | 控制台 | 存在无人读取的 1 秒定时器和结果无用的请求 | `console/src/useShellRuntime.ts:36,98-100` | 静态 |
| F-123 | [R6-20](../../.codex/full-review-20261130/R6-console.md) | LOW | 安全 | 控制台 | 审计 CSV 导出没有防公式注入 | `console/src/pages/log/LogPage.vue:36-40` | 静态 |
| F-124 | [R7-06](../../.codex/full-review-20261130/R7-installer.md) | LOW | 可维护 | 安装器 | 状态链与续跑索引在三处各自定义，`.iss` 步骤注释编号与执行顺序不符（I1 残留） | `installer/engine/qtrade-setup-engine.iss:862-877` | 静态 |
| F-125 | [R7-07](../../.codex/full-review-20261130/R7-installer.md) | LOW | 逻辑完整／可观测 | 安装器 | 回滚成功后的 `KERNEL_ROLLED_BACK` 被 `FAILED:...` 覆盖后才落盘，规格终态永不可见（I2 残留） | `installer/engine/run-step.ps1:497-498,556-557,585-590` | 静态 |
| F-126 | [R7-08](../../.codex/full-review-20261130/R7-installer.md) | LOW | 安全与健壮 | 构建 | 7z 退出码 1（警告）被视为成功，归档复核只比对路径不比对大小 | `installer/build/build.ps1:580-616` | 静态 |
| F-127 | [R7-09](../../.codex/full-review-20261130/R7-installer.md) | LOW | 可维护／编码门 | 构建 | 编码门不覆盖 `sfx-stub` 和 `scripts`，两个新脚本带 BOM | `installer/build/build.ps1:237-238` | 静态＋编码扫描执行 |
| F-128 | [R7-10](../../.codex/full-review-20261130/R7-installer.md) | LOW | 闭环（构建依赖） | 构建 | 未提交的嵌入式运行时校验门依赖未跟踪的 `winagent/build/embedded-runtime.py` | `installer/build/collect-payload.ps1:90-92,279-284` | 静态 |
| F-129 | [R7-11](../../.codex/full-review-20261130/R7-installer.md) | LOW | 安全与健壮 | rootfs | 容器 janitor 同时订阅 die 与 stop，一次停止跑两遍钩子，且钩子无超时 | `installer/rootfs/files/opt/qtrade/bin/qtrade-container-janitor.sh:22-40` | 静态 |
| F-130 | [R7-12](../../.codex/full-review-20261130/R7-installer.md) | LOW | 性能-磁盘 | 脚本 | 本地联调部署每次都保留旧 app 目录备份，从不回收 | `scripts/local_e2e/Deploy-And-Bind.ps1:22-40` | 静态 |
| F-131 | [R8-06](../../.codex/full-review-20261130/R8-tests.md) | LOW | 可维护 | 测试 | 测试模块互相导入，混用裸名与包名，靠钉回 `sys.modules['conftest']` 维持 | `tests/acceptance/test_spec_capture_volume_boundaries_20261102.py:19-20` | 静态 |
| F-132 | [R8-09](../../.codex/full-review-20261130/R8-tests.md) | LOW | 性能（测试耗时） | 测试 | 测试用真实墙钟等待（单条 15 秒），scheduler 验收用实时窗口断言次数，有 flaky 风险 | `tests/test_screen_scrcpy.py:929` | 合成执行＋静态 |
| F-133 | [R8-10](../../.codex/full-review-20261130/R8-tests.md) | LOW | 可维护 | 测试 | 回归文件按评审日期不断堆积，11-29 回归文件未入库，安装器门混入 Agent 套件 | `tests/test_review_20261129_regressions.py` | 静态 |

## 4. CRITICAL 与 HIGH 逐项展开

### F-01（CRITICAL）WinAgent 本地提权链

来源：R5-01、R5-02、总控补充 `vault_put` 写名不受限。按一项 CRITICAL 计数，下面三个组成项不另计数。

- **组成项 F-01a：防火墙规则参数注入（R5-01，原 CRITICAL）。** `POST /wa/v1/firewall/ensure` 允许控制台和安装器角色调用（`winagent/src/qtrade_winagent/svc_routes/host_controls.py:112-119`），请求体里的 `lan_remote` 原样经 `netprobe.py:288-290` 填进 `FirewallRuleSpec.remote_address`，再在 `win/firewall.py:46-51` 拼成 `-RemoteAddress '<原文>'` 交给 PowerShell，由 LocalSystem 服务执行。没有转义，也没有 IP/CIDR 校验。
- **组成项 F-01b：Vault 读不限条目名（R5-02，原 HIGH）。** 控制台令牌存于 Vault 条目 `winagent/console_token`（`config.py:28`）。`POST /wa/v1/vault/{name}/read`（`svc_routes/vault.py:20-34`）只要求 Agent 角色、`X-Trace-Id` 和 loopback 或 WSL 子网来源，`vault.py` 中也没有保护名单，所以 Agent 令牌能读出控制台令牌。
- **组成项 F-01c：Vault 写不限条目名（总控补充，未单独定级）。** `PUT /wa/v1/vault/{name}`（`svc_routes/vault.py:55-66`）允许 Agent、控制台、安装器写任意条目名，包括 `winagent/agent_token` 和 `winagent/console_token`。
- **触发与影响：** WSL 内持有 Agent 令牌的进程先读出控制台令牌，再以控制台身份提交含单引号的 `lan_remote`，就能在 Windows 上以 SYSTEM 身份执行任意 PowerShell。02 §3.6 的令牌矩阵本意是让 WSL 侧 Agent 碰不到防火墙、内核、设置等端点，这层隔离因此失效。另外，控制台令牌管道（`console_pipe.py:40-53`）只校验对端 SID、不要求提权，安装用户的任意中完整性进程也能领到控制台令牌，直接走 F-01a 绕过 UAC。写名不受限则允许 Agent 覆盖令牌条目；这一点的具体后果没有单独复现。
- **证据：** R5 探针 P1（合成执行，只替换 `run_text`，没有执行真实 PowerShell）：响应 200，生成的脚本为 `… -RemoteAddress '10.0.0.0/8'; Write-Output PWNED_AS_SYSTEM; '' -Profile Any`，载荷位于引号之外。R5 探针 probe2：`status 200 agent_token_reads_console_token True`。总控逐行静态复核 F-01a、F-01b 成立，并补充 F-01c。文档席核对 `svc_routes/vault.py` 中 `vault_read` 在第 21 行、`vault_put` 在第 56 行，与总控引用一致。
- **最小修复方向：** `lan_remote` 在入口按 `ipaddress.ip_network` 严格校验（可限定私网），拒绝非字符串；`WinFirewall` 改为参数化调用（`-EncodedCommand` 加 JSON stdin，`win/storage.py` 已有同款做法，或改用防火墙 COM 接口），一并清理其它字符串拼接的 PowerShell 调用；Vault 对 `winagent/` 前缀条目的读和写，对 Agent 角色一律回 403 并记审计；Agent 侧只需要控制台令牌的哈希，改为安装期一次交付。控制台和安装器角色写令牌条目是否保留，由 WinAgent 所有者确定。
- **需补测试：** 含 `'`、`;`、换行或非字符串的 `lan_remote` 回 400，且生成的命令不含调用方原文；参数化后用假 `run_text` 断言脚本体固定、参数只出现在 stdin；Agent 令牌读或写 `winagent/console_token`、`winagent/agent_token` 均回 403，其它条目照常可读写。

### F-02（CRITICAL）指令钥缺失时邮件 HMAC 验签失效

来源：R4-01。

- **触发与影响：** 取信线程里 `_verify_signature` 先按发件人短名取路由登记的钥（`mail/command_validation.py:35-38`），再调 `verify(canonical, self.secret_of(key.secret_ref), sig)`（第 61 行）。生产的 `secret_of` 是 `_mail_secret`，Vault 返回 404 时 `or ""` 得到空串（`mail/service.py:279`）；`mail/service.py:102` 和 `mail/ingest.py:48` 的默认 `secret_of` 也是返回空串。`mail/sign.py:79-86` 的 `verify` 只拒绝空签名，不拒绝空密钥，攻击者用空密钥自己就能算出合法 HMAC。最常见的触发是管理员用 #68 吊销某发件人的钥：`api/routes/mail_connection.py:209-217` 只删 Vault 条目和 `mail.hmac.<短名>` 设置，而验签读取的是路由 `inbound_json.hmac` 或 TOML `[mail.inbound.hmac]`，两者不同源，吊销后路由仍登记该短名。`secret_ref` 为空、钥从未写入也会触发。白名单只比对 `From`，在没有 DMARC 强制的场景下容易伪造。结果是“吊销”这个安全动作反而打开了口子。`send_text` 是 `danger=false`，默认 `allow_ops=["*"]`，伪造邮件可以直接触发对客户的 IM 外发；成交词仍会被总线红线闸拦截，但“仅授权发件人”这道前置门被绕过。
- **证据：** R4 探针 p8 第 (1) 段（合成执行，假 Vault 中没有该钥）：用空密钥签名的指令邮件经生产 `_mail_secret` 落为 `ACCEPTED`。总控逐行静态复核成立。现存测试 `tests/test_api_sec1.py:229-234` 锁定了“Vault 缺值时 `_mail_secret` 返回空串”，这一语义原本只针对邮箱连接密码。
- **最小修复方向：** 验签和回执签名改用独立的取钥函数，钥缺失、为空串或读取失败时一律判 `SIG_INVALID`（或 `NOT_READY`）并告警，不复用“连不上就用空密码”的语义；#68 吊销时同步失效所有路由中的该短名，或以 `mail.hmac.*` 设置作为验签的唯一来源。这个取钥函数同时可以解决 F-06。
- **需补测试：** 钥缺失、`secret_ref` 为空、吊销之后三种情形下，用空密钥和任意密钥签名的邮件都被拒绝；吊销后重新签发同短名的新钥能恢复受理。

### F-03（HIGH）rootfs 版本契约断裂，WINAGENT 之后中断无法续跑

来源：R7-01。

- **触发与影响：** 生产方 `installer/build/collect-payload.ps1:254-276` 只给 `kernel/bzImage-6.6` 条目写 `version`，`wsl/rootfs.tar` 条目没有。首启脚本写入的 `.imported.rootfs_version` 取自镜像内 `/etc/qtrade/rootfs-version`，非空。消费方 `QtPart-State-ResumeFacts.ps1:119-122` 要求两者相等，后者恒为空，所以 `firstboot_complete` 恒为假，进而 `winagent_complete` 恒为假（`:228`，`QtPart-State-Evidence.ps1:110-118`）。状态为 `CLIENTS_CHECKED`、`SELFTEST_OK` 或对应失败态时续跑直接以 `WINAGENT_EVIDENCE_UNKNOWN` 拒绝；状态为 `IMAGES_LOADED` 时被导向 WINAGENT 步骤，再以 `WINAGENT_INTENT_UNRESOLVED` 停住。影响只限于中断后的续跑，一次装完的安装不受影响。规格 03 §2.2.1 的 manifest 样例（`docs/03:152`）明确带 `"version": "rootfs-1.0.0"`，验收 M1-12（`docs/03:1164`）也按此判定。
- **证据：** 静态，三处代码对照。总控对 1.0.9 实物做只读解析：`C:\Users\anlin\qtrade-build\qtrade-release-109-QID0mi6f\assembly\payload\install\manifest.json`（2026-11-29 21:26:56，`package_version=1.0.9`）中，内核条目 `version=6.6.123.2-microsoft-standard-WSL2-binder`，`wsl/rootfs.tar` 条目 `version` 为空。测试夹具 `installer/tests/QTrade.Remediation20261102.Facts.Tests.ps1:109` 手工给 rootfs 条目补了 `version`，没有使用收集器的真实输出，因此 Facts 测试是绿的（引自 R7，总控未逐行复核该夹具）。没有真装复现。
- **最小修复方向：** 比较源统一为 `manifest.rootfs_contents.rootfs_version`（与 `.imported` 同源，都来自 `build-rootfs.sh` 的 `ROOTFS_VERSION`），或让收集器从 `contents.json` 读取并写入 rootfs 条目的 `version`。不要放宽比较。
- **需补测试：** 在隔离夹具中由 `collect-payload.ps1` 生成 manifest，再交给 `Get-QtResumeFacts`，断言 `firstboot_complete` 为真；版本不等的负例为假。

### F-04（HIGH）失败即“副作用未决”，DISTRO/WINAGENT/IMAGES 失败后无法续跑

来源：R7-02。

- **触发与影响：** 以 `wsl --import` 磁盘满为例：`run-step.ps1:642-647` 先写 DISTRO 意图证据（无 `completed_at`），再建目录并导入；导入失败返回 `DISK_FULL`，目录不清理，退 123。清出空间后续跑，`QtPart-State-ResumeFacts.ps1:83-86` 把这条未完成记录识别为未证明的意图，`QtPart-State-Evidence.ps1:92-96` 返回 `REJECT / SIDE_EFFECT_UNRESOLVED`；就算放行，`run-step.ps1:605-610` 和 `:638-640` 也会因意图未决或目录已存在而拒绝。用同一包重跑会恢复旧 journal 回到同样的拒绝；换新包被 `STAGE_IDENTITY_MISMATCH` 拒绝；卸载和修复入口已停用。WINAGENT 在写意图后才装 VC++、注册服务、取令牌、等健康和首启，其中任何一步失败都会被同样拒绝；IMAGES 本身是只读步骤，也先写意图。03 §3.4（`docs/03:955`）和 §2.7.2（`:630`）规定 123 可续跑，验收 M1-30（`:1175`）要求清盘后从断点继续到 DONE。现实现把“已证明失败、没有副作用”与“结果未知”混为一谈，常见暂态失败会把安装锁死，只能由管理员手工清理 `%ProgramData%\QTrade`、`QTrade-Staging`、已注册发行版和服务。
- **证据：** 静态控制流，逐步可追；没有做真实中断复现，各失败点的出现频率是推断。
- **最小修复方向：** 把证据拆成“尝试开始”和“副作用已提交”两类；导入返回非零且发行版未注册、目录创建时间与证据一致时，删除自有目录并清除意图；WINAGENT 只在签发令牌前后记录凭据意图；IMAGES 不记录意图；对确实无法证明的情形，仿照 `retry-kernel` 提供需要用户明确意图的重试入口，不放宽归属校验。
- **需补测试：** import 返回 `0x80070070` 后清盘续跑到 DONE；VC++ 失败后续跑；WinAgent 健康超时后续跑；IMAGES 以 `AGENT_NOT_READY` 失败后续跑；同包重跑与异包运行的提示和退出码。

### F-05（HIGH）已受理的邮件指令只在内存，丢失后无恢复

来源：R4-02。

- **触发与影响：** `_classify` 把指令落为 `ACCEPTED` 后只 `self.pending.append(...)`（`mail/ingest.py:255-259`），高危指令批准后同样只追加（`mail/confirm.py:86`）。`dispatch` 先把整个列表换出再逐条 `await bus.submit`（`mail/command_receipts.py:97-109`）。以下任一情形都会丢失：路由或模板 PUT 触发的 `reload()` 重建对象（`mail/service.py:114-143`）；进程重启时不扫描 `ACCEPTED` 行，同一封再取到时被第一层去重直接返回；调度 300 秒超时取消本轮；任一 `bus.submit` 抛异常，同批后续丢失。行永远停在 `ACCEPTED`（不在终态集合，清理也不选它），发起方收不到回执，指令不会执行。
- **证据：** R4 探针 p1（合成执行）：普通指令后 reload，`bus_calls=0 row=ACCEPTED receipts=0`；批准后 reload，`bus_calls=0 row=ACCEPTED`；批准后新建 `MailService` 模拟重启，`bus_calls=0 row=ACCEPTED`；首条 submit 抛错时两行都停在 `ACCEPTED`。
- **最小修复方向：** 以 `mail_inbox.status='ACCEPTED'` 作为持久队列，dispatch 从库中取行并重建指令，逐条 CAS 到“派发中”再提交，提交结果与状态同事务落库；启动时扫描恢复，对已提交但结果未知的条目按总线幂等键查结果；批准后主动触发一次派发。
- **需补测试：** reload、重启、取消、提交异常四种中断后，指令最终恰好执行一次并有回执；批准后不必等下一轮取信。

### F-06（HIGH）回执签名在事件循环中必抛，批次中断

来源：R4-03。

- **触发与影响：** `mail_inbound_tick` 在线程里取信后，在事件循环上 `await self.mail.dispatch(self.bus)`（`mail/service.py:309-313`）。每条结果调用 `_send_receipt`，发件人登记了指令钥时（`require_signature=true` 的正常配置都会登记）执行 `sign_header(canonical, self.secret_of(...))`（`mail/command_receipts.py:69-74`），而 `_mail_secret` 检测到运行中的事件循环会直接 `raise RuntimeError`（`mail/service.py:273-278`）。首条在抛错前已落 `DONE` 但没有回执；`pending` 已清空，同批其余指令全部丢失（叠加 F-05）。`POST /mail/inbox/{id}/reparse` 在事件循环里重跑验签，对签名邮件同样回 500。
- **证据：** R4 探针 p8 第 (2) 段（合成执行，假 Vault 中有正确的钥）：两封合法指令在线程中受理为 `ACCEPTED`；事件循环中 dispatch 抛 `RuntimeError`，结果 `bus_calls=1 inbox=['DONE','ACCEPTED'] receipts=0 pending_left=0`。现有测试都注入 `secret_of=lambda ref: SECRET`，没有覆盖生产取密路径。
- **最小修复方向：** 回执签名改用异步取钥，或在派发前于线程中预取；单条回执失败只影响该条并留痕，不中断批次。可与 F-02 共用独立取钥函数。
- **需补测试：** 用生产 `_mail_secret` 加假 Vault 跑完整的 `mail_inbound_tick`，断言每条都有签名回执；reparse 对签名邮件可用。

### F-07（HIGH）IMAP 取大小暂态失败后静默漏收

来源：R4-04。

- **触发与影响：** `run_cycle_imap` 对每个 UID 先 `fetch_size`，遇到 `MailTransientError` 时 `stats.errors += 1; continue`，不更新水位；下一个 UID 成功后 `last_uid = uid` 并持久化，水位越过了失败的那一封（`mail/fetcher.py:189-204`）。`ImapLibBackend.fetch_size` 在服务器回 `NO`/`BAD` 或响应里找不到 `RFC822.SIZE` 时抛该异常。该封永久留在 INBOX，不登记、不告警；如果是指令邮件，就是丢指令。这与同文件 `_isolate` 的“第 2 次失败落 INGEST_ERROR 留痕”策略不一致。
- **证据：** R4 探针 p4（合成执行）：UID 1 首次 `fetch_size` 抛暂态错，UID 2 正常；三轮后库中只有 UID 2，水位为 `(1, 2)`，告警为空。
- **最小修复方向：** 失败时截断本文件夹本轮（不推进到更大的 UID），或为该 UID 落可重试行，按 `fail_count` 隔离并告警。
- **需补测试：** 中间 UID 暂态失败、末尾 UID 暂态失败、持续失败三种情形，断言不漏收或有留痕告警。

### F-08（HIGH）微信全量轮单行异常导致停读或跳过消息

来源：R3-03。

- **触发与影响：** `WechatPoller.poll` 全量轮用 `since_seq = max(各会话水位)`（`adapters/wechat/poll.py:100`）向 WinAgent 取最多 200 行，`_ingest` 按会话分组逐组归一化和入库（`:121-141`）。`to_message` 对非法媒体 key、无法解析的时间、非整数 type 等抛 `ValueError`（`adapters/wechat/normalize.py:76-78`），而 `poll` 只捕获 `WeChatNotReady`/`WeChatCallFailed`（`:104-114`）。坏行所在会话先处理时，每轮都在同一处抛错，整个账号永久停读，`read_fail_streak` 不变，不降级、不告警；坏行所在会话后处理时，前面会话的水位已推进，坏行所在会话的其余正常消息被全局水位永久跳过。
- **证据：** R3 探针 probe_wechat（合成执行，真实 `WechatPoller` 加假 WinAgent，坏行为 `type=3, md5="../bad"`）。坏会话在前：三轮都是 `ValueError`，`stored=[] read_fail_streak=0 degraded=False`。坏会话在后：`stored=['a-ok','a-ok-2']`，B 会话 seq 11 和 13 两条永久未入库。
- **最小修复方向：** 逐行捕获，坏行记脱敏诊断并计数后越过（游标照常推进，与企点“不产出的行水位照常越过”同口径）；任何未预期异常都计入读失败，能触发 `WECHAT_READ_RETRY_EXHAUSTED`；`client.read()`、`profiles()` 比照 11-29 对 `sessions()` 的收紧做形态校验。
- **需补测试：** 多会话批次中单行坏数据的两种顺序；read 返回非列表；异常计入降级与告警。

### F-09（HIGH）QQ 重连后补历史在收帧循环内自锁

来源：R3-02。

- **触发与影响：** NapCat 重启或 WS 断开后，`_run` 退避再 `_connect_once()`，随后 `await self._on_reconnect()`（`adapters/qq/onebot.py:122-125`）。`on_reconnect` 是补历史（`adapters/qq/adapter.py:73`），它的每个 `call_action` 写出请求后等待 10 秒（`onebot_protocol.py:128-130`），而响应只能由同一个 `_run` 循环读帧后认领，所以必然逐个超时。期间入站消息、撤回和心跳都不分发；心跳停更又会触发 H08 判心跳丢失并主动重连（叠加 F-51）。重连补历史（02 §2.8.1 P-13）实际永远不会成功，每次断线收帧循环被阻塞 10 秒乘以（1 + 本地会话数，最多 1000）。
- **证据：** R3 探针 probe_onebot（合成执行，真实 `OneBotClient` 加假 OneBot）：循环外同一 action 立即成功；回调内 `get_status 等待响应超时(1.0s)`，期间 `events_seen_during: []`，回调返回后才分发积压事件。既有 `tests/test_qq_onebot.py:171` 的 `on_reconnect` 只记录调用、不发 action，没有覆盖。
- **最小修复方向：** `_run` 里用 `create_task` 启动补历史并保留句柄（close 时取消），收帧循环继续读；补历史与关闭、再次重连之间加代际校验。
- **需补测试：** 断线重连后补历史真正拿到历史行；补历史进行中入站事件仍及时入库；补历史中再次断线。

### F-10（HIGH）#89 写回整份覆盖 agent.toml

来源：R2-02，总控复核成立。

- **触发与影响：** `PUT /settings/{group}`（ossbox、mail、resources 三组除外）调用 `_write_agent_toml`（`api/routes/settings.py:106-124`），合并基底是 `store.settings_get("config.__all__")`，只包含经 API 保存过的分组，不读现有文件，随后整文件 `os.replace`。安装器首启只往 `agent.toml` 的 `[runtime]` 写 `redroid_image`、`napcat_image`、`apk_url`、`apk_sha256` 四键，这些从未经 API 保存的段会从文件中消失；`_toml_dump` 还跳过值为 dict 的键（`:137-143`），嵌套表也会丢。下次重启后 `[runtime]` 回到缺省值（`apk_url=""`），企点装 APK 会失败，离线环境拉不到镜像。控制台目前只对 mail 组调 PUT，走的是不调 `_write_agent_toml` 的专用分支，所以控制台用户暂时不会触发，R2 据此定为 HIGH 而非 CRITICAL；但这是已登记的公开端点，任何 admin 脚本或下一版 UI 一调就会丢配置。
- **证据：** R2 探针 probe_toml（合成执行）：写回前段为 `['api','runtime']`，写回后为 `['retention']`，`runtime.apk_url=None`、`api.port=None`。总控静态复核 `:112-120` 和 `:142` 成立。
- **最小修复方向：** 用 `tomllib` 读出现有文件，只替换目标表，未知表原样保留；写前比对“目标段以外不变”，不满足即拒绝（参照 `installer_bootstrap.configure_runtime` 的保守写法）。
- **需补测试：** 已有 `[runtime]`、`[api]` 的 `agent.toml` 经 `PUT /settings/retention` 后，其它段逐键不变；嵌套表不丢；非标准 TOML 写法拒绝写入。

### F-11（HIGH）#8 真删和 #54 清理留下正文副本

来源：R2-04。

- **触发与影响：** `purge_account_rows` 只删 `messages`、`sessions`、`cursors`（`api/routes/account_purge.py:209-219`）；`text_only` 模式只把 `messages.text` 置空（`:160-164`）。正文另外还落在：`native_capture_source.payload_json`（整行消息，`store/message_batches.py:207-220`）、`events_outbox.payload_json` 的 message 事件（`events.py:107-117`）、行内的 `reply_json.text`（引用原文）和 `asr_text`（转写文本）。用户执行不可逆清理后，正文仍留在库里和每天的备份中。附带问题：`DELETE FROM cursors WHERE owner=?` 用裸账号 id，而 identity epoch ≥1 时游标 owner 是 `<id>:identity:N`，会漏删且回报计数偏小。这也是 11-02 M2 的残留之一。
- **证据：** R2 探针 probe_purge_scope（合成执行）：真删后 `messages left: 0`，但 `native_capture_source` 和 `events_outbox` 各有 1 行仍含正文。`text_only` 的遗漏为静态确认。
- **最小修复方向：** 同一作业内把同账号（或同时间窗）的 `native_capture_source` 脱敏为过期占位，`events_outbox` 中的 message 事件删行或脱敏；`text_only` 一并清 `reply_json.text` 和 `asr_text`；游标按 `_cursor_owner` 前缀删除。保留身份、高水位和 UNKNOWN 等恢复语义，不清恢复账本的身份字段。
- **需补测试：** 真删和 `text_only` 之后，全库按正文 LIKE 查询为 0（覆盖上述四处）；epoch≥1 的账号游标被删除。

### F-12（HIGH）控制台续签一次失败就丢弃有效令牌

来源：R6-03。

- **触发与影响：** 主进程每 30 秒续签一次（`console/electron/main/index.ts:20-23`）。`fetchTokens` 一旦抛错（WinAgent 重启、管道 8 秒超时、短暂不可用），`token.ts:81-86` 就把 `bundle` 置空、状态改为 `winagent_offline`；`netguard.ts:46-50` 随即取消全部 Agent HTTP/WS 请求，渲染进程弹出全屏门禁。01 §5.3（第 1479 行）要求“已经持有有效令牌则控制台继续工作，仅部分功能降级”。现在 WinAgent 每重启一次，控制台就整体不可用到下一次续签成功。现有测试 `tests/unit/electron-token-renewal.spec.ts:63-66` 断言续签失败后为 `winagent_offline`，锁定的是偏离规格的现状，应由验收方按规格复核。
- **证据：** R6 探针 P3（合成执行）：先拿到 1 小时有效令牌，下一次续签失败后输出 `authState= winagent_offline agentToken= null`。
- **最小修复方向：** 续签失败时只要令牌未过期就保留 bundle，单独用 `winagentReachable=false` 驱动 §5.3 的降级面；令牌到期后才转入门禁。
- **需补测试：** 令牌有效期内管道失败，Agent 请求不被取消、门禁不出现、微信与保险库功能降级；令牌到期后再失败才进门禁。

### F-13（HIGH）消息导出存盘内容是 URL 文字

来源：R6-01。

- **触发与影响：** 在消息页点“导出查询结果”，作业成功后 `MsgPage.vue:127` 执行 `saveAs('messages-*.zip','application/zip', String(job.result?.download_url ?? ''))`。02 #52 规定 `download_url` 是相对路径 `/api/v1/exports/<job_id>/file`，01 §2.7.7 第 659 行要求“取下载流再存盘”。现在存下的文件只是一行路径文字，扩展名标成 zip，而实际格式是 csv。`exportsApi.file` 已写好但没有调用方；`JobProgress` 卸载时清除作业、`exportJobId` 从未使用，离页后导出作业就跟丢了。服务端导出本身另有截断和内存问题（F-42）。
- **证据：** 静态；检索 `exportsApi` 只命中定义处。
- **最小修复方向：** 调用 `exportsApi.file(job.job_id)` 取字节后存盘，扩展名按格式（带媒体时为 zip）；作业 ID 存进 store，回到页面可恢复进度。
- **需补测试：** 导出成功后 `saveAs` 收到的字节等于 `/exports/{id}/file` 的内容；扩展名与格式一致；离页再回来进度仍在。

### F-14（HIGH）环境页连通性检查读取废弃的本地草稿

来源：R6-02。

- **触发与影响：** 环境页“检查连通性”的 `runProbe()` 从 `localStorage['qtrade.ossbox']` 读 `transport/endpoint`（`console/src/pages/env/EnvPage.vue:45-64,130-135`）。该键是旧版本的浏览器草稿，当前没有任何代码写它，所以新装机器上恒提示“还没有可检查的连接”；邮件中转用户也命中不了 imap 分支。`env.ts:128-131` 已有不带 targets、使用 Agent 已配置探测目标的 `runProbe()`，页面没有用。
- **证据：** 静态；检索 `qtrade.ossbox` 只命中这处读取和一条说明它已废弃的注释。
- **最小修复方向：** 默认不带 targets 调 `systemApi.probe()`；如需展示目标，从服务端配置推导。
- **需补测试：** localStorage 为空、服务端已配置时，“检查连通性”确实发出探测。

### F-15（HIGH）Store 单连接单锁，后台持锁冻结事件循环

来源：R1-09、R2-01。

- **触发与影响：** `Store.open()` 把连接守卫锁换成 `_tx_lock`（`src/qtrade_agent/store/store.py:120-121`），`LockedConnection` 的 `execute`、`fetch*`、`backup` 都拿这把 RLock（`store/locking.py:25-44`），全进程所有读写串行在一条连接上。API 路由都是 `async def` 却直接同步调 `agent.store.*`，鉴权每次同步读写 `api_clients`，WS `/events` 每个连接每 0.2 秒同步调一次 `replay_outbox`，QQ 和企点的入库也在异步回调里同步执行。后台线程持锁时：`maintenance_purge.py:299` 的 `con.backup(dest)` 一步拷完整库（该行注释写着“WAL 下不阻塞读”，但在这把锁下事件循环上的读同样被挡住）；`_purge_media`、`_purge_file_refs` 不分批且在写事务内删文件；`_mark_media_json_expired` 在写事务内全表扫描；#8/#54 的 purge 是一个大事务（F-37）。这期间所有 HTTP、WS、适配器回调和心跳一起停住。02 §2.2.8 要求“一条写连接加 N 条只读连接，读走只读池，长查询不阻塞写”，第 500 行要求阻塞 I/O 离开事件循环；`AsyncStore`（`store.py:295-321`）全仓没有调用方，docstring 却声称并发靠它。
- **证据：** R1 探针 F（合成执行，197 MB 库）：循环每 10 ms 调一次 `settings_get` 时最大间隔 818 ms。R2 probe_lock：80.5 MB 库在线备份期间单次读最长等 275 ms；probe_purge：删 20 万行 2.09 秒，并发读等 2027 ms。两者都随库大小线性增长；每天 03:00/03:30 的备份清理会触发，磁盘 critical 水位下还会每 15 秒叠加清理（F-31）。
- **最小修复方向：** 读路径改用独立只读连接（WAL 下读不阻塞写），并通过 `run_blocking` 离开事件循环；写路径收敛到单写线程或队列；备份改用只读连接或 `backup(pages=N)` 分步执行；媒体和文件引用清理按 `cleanup_batch` 分批，删文件移到事务提交之后；`AsyncStore` 要么接入要么删除并更正 docstring。
- **需补测试：** 后台持锁（备份、大事务）期间，事件循环上一个 `asyncio.sleep(0)` 心跳的最大延迟有断言上限；读请求不被写事务阻塞；清理分批数与 `cleanup_batch` 一致。

### F-16（HIGH）企点读库与历史补扫按表起 adb 子进程

来源：R3-01、R4-05。

- **触发与影响：** 生产后端 `AdbMainDb` 的每个方法都经 `_shell`/`_sql` 起一次 `subprocess.run([adb, ..., "shell", "sqlite3 ..."])`，并在设备侧只读重开主库（`src/qtrade_agent/adapters/qidian/maindb.py:170-196`）。实时读库全量轮每 5 秒对每张表调 `uniseq_at` 和 `rows_after`（`adapters/qidian/poll.py:198-209`），缺 `extStr` 列时每表再多一次回退，群缺口检查每 60 秒再按群表各起一次（`:286-289`）。采集端历史补扫每约 2 秒挑一个在线账号跑一轮（`ossbox/institution_sync.py:180-190`），每轮 `tables()` 对**全部**会话表逐表查最后一行（`adapters/qidian/history_native.py:23-44`），却只处理其中一张（`ossbox/history_publish.py:32-60`），追平后也不停止。06 §2.9.5 ④ 明文要求“一次 sqlite3 调用里对 todo 逐表查，不要每表起一次 adb shell”。表多时一轮可能超过 5 秒周期而被跳过，入站延迟和 CPU 常驻上升，并与实时轮询、发送 UI 自动化争用同一设备。
- **证据：** R3 probe_qidian（合成计数，真实 `QidianPoller` 加计数后端）：168 张表时稳态全量轮 506 次（真机有 `extStr` 列时为 338 次），群缺口检查 112 次。R4 探针 p6（合成计数）：100 张会话表、空闲 5 轮共 `exists 5、list 5、last_row_peer 500、page_sql 5`，平均每轮 103 次。单次 adb 的真实耗时没有实测。
- **最小修复方向：** 一轮一个 shell：用单条 SQL（`UNION ALL` 带表名列或多语句分隔输出）取所有表的最大 `_id` 与水位行 uniseq，只对有变化的表取正文；`_missing_extstr` 按表缓存；历史补扫缓存表清单与身份校验结果，只为本轮选中的表取最后一行，全部追平后按小时级退避。
- **需补测试：** 用计数后端断言“一轮 shell 次数与表数无关”；空闲补扫轮为 O(1) 次 ADB 查询；新增会话表能被发现；身份不符仍拒绝。

### F-17（HIGH）QQ 入库去重代价随历史线性增长

来源：R2-03。

- **触发与影响：** QQ 分支去重条件为 `account_id=? AND (ext_msg_id=? OR ext_msg_id LIKE ?) AND <identity> ORDER BY ts_ms DESC, rowid DESC LIMIT 1`（`store/message_merging.py:51-53`），判定为 ID 复用时还要再 `COUNT(*)`（`:59-61`）；撤回路径 `_find_family_row` 同样写法（`adapters/qq/adapter.py:246-251`）。默认大小写不敏感的 `LIKE` 用不上 `ux_messages_ext`，EXPLAIN 显示按账号索引扫该账号全部行加临时排序。QQ 群消息量大、保留期 30 天，入库又在事件循环里同步执行并持全局锁（F-15），消息高峰会拖住全部服务。
- **证据：** R2 probe_plans（合成执行）：qq01 有 5 万行时单次查询 13.06 ms，新消息全链路入库 32.8 ms/条；企点 20 万行只要 0.7 ms/条；线性外推 50 万行约 330 ms/条。
- **最小修复方向：** 改为 `ext_msg_id = ? OR (ext_msg_id >= ?||'#' AND ext_msg_id < ?||'$')` 并显式绑定当前 `identity_epoch`，让唯一索引能走区间；或新增族键列并同步规格。
- **需补测试：** EXPLAIN 不出现按账号索引全扫；大库下单条入库耗时有上限；`#n` 复用语义回归。

### F-18（HIGH）WinAgent 周期子进程风暴

来源：R5-04。

- **触发与影响：** 服务常驻后，每 10 秒一轮里 `desired_listen` 和 `sync_host_hint` 各调一次 `wsl_adapter()`，每次 4 个 PowerShell，共 8 个；每 60 秒的 `refresh()` 再起 16 个，并跑 3 次 powercfg（`power.recheck` 每 60 秒，而 04 写的是 10 分钟周期）。合计每分钟约 64 个 PowerShell（`winagent/src/qtrade_winagent/main_svc.py:151-195`、`netprobe.py:166-191,221-233`、`win/netinfo.py:31-59`）。会话代理侧，`sync_host_hint` 每 10 秒触发约 9 次 `wsl.exe`，并因 `written_ms` 每次重写并 fsync `host.json`（`user.py:126-199`、`win/wsl.py:58-61`）。这些开销与业务负载无关，在任何装好的机器上持续存在。
- **证据：** R5 探针 P5（合成计数，`WinNet` 真实现加计数用的假 `run_text`）：`per 10s round: 8`、`extra per 60s refresh: 16`；`wsl.exe` 次数为静态计数。单次开销没有在真机测量，严重度依据调用频次。
- **最小修复方向：** `WinNet.adapters()` 合并为一次 PowerShell 输出并在同一轮内缓存（或改用 `GetAdaptersAddresses`/`psutil.net_if_addrs`）；`sync_host_hint` 只在 adapter IP 或 guest IP 变化时下发；`wsl.network` 结果与 `agent_endpoint()` 复用（`main_svc.py:184` 现在丢弃了返回值）；`power.recheck` 按 10 分钟周期执行。
- **需补测试：** 用计数假后端断言稳态每轮的 PowerShell 和 `wsl.exe` 调用上限；adapter 不变时不重复下发 `wsl.host.update`。

### F-19（HIGH）控制台 messages store 离页后无界累积

来源：R6-04。

- **触发与影响：** App 挂载时对所有 store 执行 `bindEvents()`，messages store 从此常驻监听 message 事件。默认筛选只有 `{limit:50}`，所有入站消息都通过筛选，`applyMessageEvent` 走到 `putMessage` 执行 `unshift`，再对全数组跑一遍去重（`console/src/stores/messages.ts:97-104,256-279`）。离开消息页时 `MsgPage.vue:160` 调 `events.narrowMessages([])`，而 `events.ts:180-182` 把空数组解释为 `['*']`，即订阅全部账号。01 §2.8 第 799 行要求消息页不在前台时收窄订阅，实现反而放宽。控制台随托盘常驻、开机自启，`items` 以及多个 Map 在整个运行期只增不减，回到消息页时一次渲染全部行，没有虚拟化。它还会放大 F-81 的重连回读。
- **证据：** R6 探针 P1（合成执行，jsdom，未挂载任何页面）：注入 3000 条入站事件得到 `items=3000、newCount=3000`；1000 条耗时 3.4 秒，3000 条 15.7 秒，增长快于线性。
- **最小修复方向：** 不在消息页时只累加 `newCount`、不前插，或给 items 设上限窗口（如 500 条）；收窄方案需另行设计，因为订阅帧的 `accounts` 对所有事件类型生效，不能误伤 `account_state`（见第 5.6 节需求疑问）；各 Map 按现存 ID 清理。
- **需补测试：** 离页注入大量事件后 items 不增长；Map 大小有上界；单条事件处理耗时不随历史量增长。

### F-20（HIGH）文档规定的 Agent 全量测试入口在规定环境里跑不起来

来源：R8-01；并入 R1、R2、R3、R4 关于测试 venv 缺 vendor wheel 的环境说明。

- **触发与影响：** `.codex/PROJECT_CONTEXT.md:215` 规定在仓库根执行 `timeout 900s ~/.venvs/qtrade/bin/python -m pytest -q`。`pyproject.toml:21-22` 声明运行依赖 `pyjks==20.0.0` 和 `xunjia-collector-runtime==2.2.22`，但 `~/.venvs/qtrade` 里两者都没有；仓库没有 `uv.lock`，`requirements-dev.txt` 只有 pytest 和 pytest-asyncio。收集期 27 个错误会让 pytest 直接中断，**0 条用例执行**。这 27 个模块恰好包含 11-02 A1/A3 的回归和 M2 系列回归。即使手动补上 wheel 路径，`jks` 缺失仍带来 18 个以上的错误或失败。最容易出现的应对是用 `--ignore`/`--deselect` 绕开，这正是开发规范禁止的“拿旧绿灯充数”。11-29 PROGRESS 记录的“4732 项全过”是在冻结副本的另一套环境中得到的，靠仓库无法复现。
- **证据：** R8 执行记录：规定环境 collect-only 得 `4545 collected / 27 errors / Interrupted`；加 wheel 路径后 `4811 collected, exit 0`；验收 `-x` 运行在 `jks` 处出错；`pyjks` 相关两个文件 `21 passed / 4 failed / 18 errors`，全部是 `No module named 'jks'`。R1、R2、R3、R4 的定点测试都观察到同一环境问题，需手动设 `PYTHONPATH` 指向 wheel 才能收集。
- **最小修复方向：** 提交锁文件，或提供测试环境引导脚本，按 `pyproject` 的 `[tool.uv.sources]` 安装 vendor wheel 和 `pyjks`，在 `PROJECT_CONTEXT` 写明创建命令；根 conftest 在会话开始时自检 `import relay, server, jks`，失败时给出单行明确原因。
- **需补测试：** 在干净 venv 中按引导脚本建环境后跑 collect-only，要求 0 error，作为可执行的门。

### F-21（HIGH）Pester 入口在发现期失败时报绿

来源：R8-03。

- **触发与影响：** `installer/tests/run-pester.ps1:80` 的退出码逻辑只看 `$result.FailedCount`。在 Pester 5.5.0 下，测试文件解析错误、文件顶层或 `Describe` 体内抛错、`-ForEach` 数据求值抛错都属于发现期失败，只计入 `FailedContainersCount`。这是安装器唯一的官方 Pester 入口，11-29 发布验收引用的“1329 通过”也来自它。PowerShell 5.1 对无 BOM 的 UTF-8 中文文件会解析出错，本项目有前例，所以“整份测试文件无法解析而门仍为绿”是现实风险。11-29 的 1329 是否已经漏掉失败容器，本轮无法判断。
- **证据：** R8 用缓存的 Pester 5.5.0 运行内存 ScriptBlock 合成容器（不落盘、不触碰仓库）：发现期抛错时结果为 `Result=Failed, Passed=1, Failed=0, FailedContainers=2`，按入口逻辑退出码为 0。同次探针证明 BeforeAll 失败会计入 Failed，所以补救文件开头的 `PROTECTED_ROOT_EXISTS` 守卫仍能判红。
- **最小修复方向：** 退出码改为 `$result.Result -ne 'Passed'` 时为 1；汇总行增加失败块数和失败容器数；可选核对预期测试文件数。
- **需补测试：** 用内存容器或临时目录中的坏文件驱动 `run-pester.ps1`，断言退出码为 1。

### F-22（HIGH）开发测试缺全局宿主隔离护栏

来源：R8-04。

- **触发与影响：** 宿主子进程拦截只在当前用例属于 `tests/acceptance/` 时生效（`tests/acceptance/conftest.py:72-74,100-102`）。`AgentApp` 未注入 `adb`/`containers` 时使用真实 `AdbCliBackend()` 和 Docker 后端（`src/qtrade_agent/app_wiring.py:121,130`），本机 WSL 确有 `/usr/bin/adb` 和 `/usr/bin/docker`。`make_rig` 使用默认 `AgentConfig()`，默认目录指向 `/var/lib/qtrade/apk` 和 `/var/lib/qtrade/accounts`（`src/qtrade_agent/config.py:192,195`），而本机该目录存在且当前用户可写；`tests/test_integration_wiring_common.py:57` 注释却假定“开发容器里没有写权限”。AGENTS 禁区规定未经授权不向真实 `qtrade-redroid` 发任何 ADB 命令，真实 Docker/ADB/WinAgent 操作不由普通单测隐式触发；验收 conftest 头部记录过一次真实事故，但护栏只修到了验收目录。新写的开发回归只要漏注入一次，就会在有真实账号设备的机器上执行宿主命令。
- **证据：** 静态加只读环境核对。`/var/lib/qtrade` 自 2026-09-23 后没有修改记录，**没有发现当前用例实际越界**；本项定为护栏缺口，不是已发生的事故。
- **最小修复方向：** 把子进程拦截抽成共享插件，在 `tests/conftest.py` 和 `winagent/tests/conftest.py` 默认启用，确需子进程的用例显式标记加白（只放行当前解释器）；默认禁止 `socket.connect`/`getaddrinfo`（ASGI 和内存传输不受影响）；会话前后快照 `/var/lib/qtrade`、`/etc/qtrade`，有变化即判红。
- **需补测试：** 护栏自检：故意构造未注入 adb 的 `AgentApp` 和真实 socket 连接，断言两者都在执行前被拦下并判红。

## 5. 专题分组

本节只按主题引用总表 ID，不重复展开。

### 5.1 数据库性能

- **结构性问题：** F-15（单连接单锁、事件循环同步调 SQLite）是根，下列各项都通过它放大为整进程停顿。
- **缺索引或用不上索引：** F-17（QQ 去重 LIKE）、F-36（`trace_id` 无索引）、F-104（审计、消息游标、会话排序与索引不匹配）、F-32（内存水位期间对 `messages` 全表聚合）。
- **大事务与不分批：** F-37（purge 单事务、WAL 不回收）；F-15 中保养清理的媒体、文件引用和 `media_json` 标记不分批。
- **高频小查询与轮询：** F-44（异步受理 1 毫秒忙等）、F-52（微信读回记录 LIKE 全量扫描且只增不删）、F-111（POP3 每封重读游标）、F-112（presence 每秒重查账号）、F-93（每秒 N+1 查询、采样在写事务内读 /proc）、F-99（非注入帧也写审计）、F-116（WinAgent cleanup worker 每 250 毫秒开写事务）。
- **只增不删的表或键：** F-100（settings 中几类键）、F-101（`native_capture_source` 脱敏后永久保留）、F-52（读回记录）、F-58（补偿日志条目）。
- **磁盘与 IO：** F-31（critical 水位每 15 秒全量清理）、F-85（安装与构建期重复全量哈希）。

### 5.2 网络与子进程性能

- **子进程风暴：** F-16（企点按表起 adb）、F-18（WinAgent 每分钟约 64 个 PowerShell 和高频 `wsl.exe`）、F-75（控制台每 15 秒 PowerShell）、F-93（每 10 秒逐账号 docker inspect）。
- **无效或过频的外部请求：** F-60（通讯录每 10 秒全量上传）、F-110（采集 worker 失败无退避）、F-56（SMTP 失败逐行重连、限速前读附件）、F-67（探测串行无总时限）。
- **连接与重连：** F-09（补历史自锁）、F-51（H08 与收帧循环竞争连接、泄漏 WS）、F-74（画面流退避与截图轮询）、F-78（事件流旧连接泄漏）。
- **控制台请求放大：** F-19 与 F-81（离页无界累积，加上重连逐条回读，构成请求风暴）、F-80（mail 事件 5 个 GET 不合并）、F-79（无默认超时、探测不单飞）。
- **服务端准入：** F-39（16 并发不排队、回 503）与 F-79 互相作用：控制台只对 429 退避，而服务端回 503。

### 5.3 闭环与生命周期（停机、恢复、续跑、幂等）

- **停机：** F-24（白名单外异常使监督方退出）、F-25（裸 `to_thread` 使 Store 先于线程关闭）、F-95（`wait_for` 包 `run_blocking` 超时不生效）、F-90（无限重试无日志）、F-92（超时不取消）。
- **启动恢复：** F-23（工作流 run 永久 running）、F-29（企点 logging_in 孤儿）、F-30（内存水位回落不续恢复）、F-33（回收后的作业无人消费）、F-68（WinAgent 清理票据孤儿）、F-64（Vault 覆盖写失败使服务起不来）。
- **安装续跑：** F-03（rootfs 版本契约，1.0.9 实物已确认）、F-04（失败即副作用未决）、F-83（回滚内核分支不可达）、F-84（清空重装退出码与文案）、F-125（回滚终态不落盘）、F-124（续跑映射多处定义）。
- **幂等与“结果未知”：** F-26（未执行的拒绝占幂等键）、F-43（建号幂等竞态）、F-49（企点 UI 发送超时后仍可能点发送）、F-50（QQ 已写出却按可重试失败）、F-55（SMTP DATA 后断连重发）。三处“结果未知”建议一次裁决（第 5.6 节）。
- **指令与消息丢失：** F-05（邮件指令只在内存）、F-06（回执签名必抛中断批次）、F-07（IMAP 漏收）、F-08（微信坏行停读或跳过）、F-54（单账号异常中断整轮）、F-59（永久协议错误阻塞下行）、F-62（未登记事件名使账号更新丢失）。
- **重放与重复：** F-46（企点重扫重放已过保留期的消息）、F-27（死信 webhook 仍投递）、F-35（工作流可能双执行体）。
- **质量门闭环：** F-20、F-21、F-22、F-86、F-87、F-88、F-89。

### 5.4 安全

- **CRITICAL：** F-01（WinAgent 提权链）、F-02（邮件验签 fail-open）。
- **WinAgent 其它：** F-70（`kernel_src` 任意路径由 SYSTEM 复制）、F-69（管道客户端不核验服务端）、F-71（截图退化为整屏）、F-63（设置写回不校验、可写坏 TOML）、F-115（非常量时间比较、请求体无上限）、F-118（生产包带假后端、接受 `--dev`）。
- **Agent 授权与隐私：** F-11（清理留下正文副本）、F-40（`allow_accounts` 漏检）、F-41（HMAC 调用方可获 admin）、F-58（旧凭据修订不清理）、F-107（WebUI 令牌 32 bit）。
- **控制台：** F-82（口令进全局 store）、F-119（IPC 校验不一致、TOML 不转义）、F-123（CSV 公式注入）；疑似项“生产包可能没有 CSP”见第 7 节。
- **测试隔离：** F-22（开发测试可能隐式触发真实 ADB/Docker）。

### 5.5 可维护性与冗余精简建议（不计入缺陷数）

以下汇总各批次第 5 节的精简建议，合并时须保留的边界以各分批报告为准。

- **无调用方或已死的代码：**
  - Agent：`AsyncStore`（R2，与 F-15 一起决定接入或删除）；`Pool.reserve`/`pool_claim_wsl`/`Pool.calibrate`（R1，可接入 F-28 的修复）；`WebhookDispatcher.start/run_forever`（R1）；`insert_outbox_event` 的 message 分支、`_principal_async`（R2）；`_sent_by_us`、`norm_text`（已计 F-108）。
  - ossbox 第一期模块 `bind`、`bridge`、`crypto`、`gcm_auth`、`envelope`、`imap_out`、`keys`、`schema`、`split`、`images`、`services` 只被包内 `__init__` 和测试引用，引用任一子模块都会加载它们（R4）；`command_allowed` 的名字容易让人误以为红线闸在这里。
  - mail：`rotate_archive`、`check_stalled` 建议接线而非删除（见 F-61、F-54）；`CleanupPolicy.purge_rows`、`MailStore.purge_inbox_rows`/`uidl_remember`、`inbox_purge_nonces`、`MailService.poll_once` 无调用方（R4）。
  - WinAgent：`PipeHub._drop` 的接管分支、`_client_sid`（R5）。
  - 控制台：已退役的 `/cmd`、`/flow` 残留 store、组件和多组 API 方法；`mediaUrls`、`exportJobId`（后者应由 F-13 用上）；`NOTICE_FIXED_PARAGRAPHS`（第 2 段与裁决 R6-101 口径相反，应删除）；不存在目录的 `@shared` 别名；`src/` 下三个 `*.session-reset-before` 本地遗留文件；为对账而放的隐藏 testid 元素（R6）。
  - 安装器：官方 SFX 回退路径残骸及过时的 BOM 注释（R7）。
- **重复实现：**
  - `127.0.0.1:{16000+seq}` 的 serial/端口推导在 Agent 中至少 10 处各写一遍（R1、R3 都报了），建议收敛到 `runtime.port_plan`。
  - ADB 执行封装有 4 套，且只有部分检查退出码、支持取消回收（R3，与 F-53、F-106 一起改）。
  - 会话参数拆 native_id 4 处、企点表身份识别 2 处（R3）；QQ 键族查询 2 处（R2、R3，与 F-17 一起改）。
  - body 解析、审计包装、WS 鉴权各有多套（R2，与 F-38 一起改）。
  - 原生参数 CRT 转义 2 处（R7，11-02 已提）。
  - 控制台“昵称 · UID”拼法、1 秒时钟、分页“加载更多”各写多遍（R6，可与 F-77 的守卫一起抽取）。
  - 测试侧约 40 处 rig 夹具、8 个可拨时钟类、backlog 与 recovery2 两份近乎相同的 conftest、10 个文件复制的 ProgramData 守卫（R8）。
  - WinAgent spec 手工 hiddenimports 清单易与代码漂移（R5，见 F-118）。
- **其它可维护性：** Store 旁路写库（F-103，另有 `account_service/login.py` 直接 `UPDATE accounts`）；`Get-QtResumeFacts` 每次 `Import-Module` 7 个模块；`.iss` 在 DONE 之后再写一遍引擎脚本（R7）；企点 XOR 逐字节解码（R3）；`_has_render_notes` 每次 PRAGMA、`_succeed` 每封都扫过期（R4）；`_merge_pop3_uidls` 的 O(n·m) 浪费（R1）；`kernel_verify` 层叠挂载 binder、`kernel_rollback` docstring 与实现不符（R5）；慢验收约 0.37 秒每条，建议先查 setup 热点（R8）。

### 5.6 需求合理性疑问（需规格方或安琳裁决，不计入缺陷数）

1. **嵌入式运行时与 PyInstaller 两套入口哪个是正式服务入口。** 载荷里同时有 `winagent/python`（`embedded-runtime.py` 准备的嵌入式源码运行时）和 `winagent/app`（PyInstaller 产物）；11-29 PROGRESS 记载成品中嵌入式 Python 实际导入了两个入口。R7 没有正面回答，只在 F-128 指出校验门依赖未跟踪文件。待安琳或构建所有者确认，另一套是否删除（R5 §5、R7-10、总控）。
2. **WinAgent 告警没有消费方。** 总控和文档席在 `src/` 检索 `/wa/v1/alerts` 均无匹配，静态成立；对照 04 §2.4“经 Agent 统一推”和 02 #6，WinAgent 产生的 H11/H12/H14/H16/H21 等告警可能没有出口。是否为规格要求的链路尚未核对（R5 疑似 S-1）。F-66 的实际价值也取决于此。
3. **停机无上限重试与运维出口。** R6-120（02 第 597 行）要求只在 STOPPED 退出，但没有定义永久性失败时的出口和可见性（R1，F-90）。
4. **停机是否取消等人类登录阶段。** `wait_quiescent()` 会等微信登录流到 `qr_max_wait_s`，登录流没有收到停机通知的入口（R1，R6-120）。
5. **restart 的额度判定时点。** 02 §2.2.5 的 `can_add` 与 R6-55“created 计入 used”使 restart(error) 入口不占额度、中途却占（R1，F-28）。
6. **“结果未知”的统一口径。** `TIMEOUT` 的 retryable 语义（00 §8.3、`models.py:132`）与“调用成功不等于送达”冲突（R1）；QQ“请求已写出、响应丢失”没有结果码（02 §2.2.3 qq 行、06 §2.12，R3）；SMTP DATA 后断连（06 §2.1 第 159 行，R4）。建议一次裁决覆盖 F-49、F-50、F-55。
7. **#82 drain 只拦六个 POST**（02 第 1838 行、R6-65④）：工作流运行、调度工作流、邮件指令仍能进总线（R2）。
8. **每个请求写一次 `last_used_ms`**（02 §2.2.1）是否可按分钟合并（R2）。
9. **`native_capture_source` 脱敏后永久保留**与 E-18“本地数据最长 30 天”（`docs/00` E-18）是否冲突（R2，F-101）。
10. **#58/#59 邮件是否受 `allow_accounts` 约束**（R2 疑似 3）。
11. **#54 `text_only` 的“正文”是否包括引用原文和转写文本**（02 第 1794 行，R2，F-11）。
12. **企点重扫与保留期的关系**（06 §2.9.5 约第 989 行，R6-41/R6-42 开放项）：F-46 需要新裁决；R6-41 要求的“库重建前后 uniseq 是否稳定”真机实测，本轮未见结论（R3）。
13. **企点全量轮是否进账号串行队列**（02 第 340 行，R3，F-47）。
14. **06 §2.9.5 “一次调用”约束的范围**：采用单 shell 批量查询时，表发现与 bootstrap 是否也须合并（R3，F-16）。
15. **邮件清理的节拍**：06 §2.6.6（清理在取信同线程）与 §2.6.3①（第 549 行，每 `cleanup_interval_min` 一轮）、第 620 行手动清理需要合并口径（R4，F-61）。
16. **通讯录 10 秒刷新、历史补扫 2 秒节拍**在规格中未检索到依据（R4，F-16、F-60）。
17. **POP3 `pop3_uidl_recent` 上限 2000**（06 §2.9.3）的已知代价是否写入规格（R4）。
18. **控制台令牌 `expires_at` 与轮换语义**（02 §4）：回报 1 小时过期但令牌从不轮换（R5）。
19. **微信登出按进程名结束全部微信进程**（D-1、02 #43 R6-88），是否改为按绑定账号的进程收敛（R5）。
20. **锁屏拒写是否在 WinAgent 侧加双保险**（00 §8.1、C-20，R5）。
21. **#14 的 202 语义**（02 #14、04 §2.8.1）：实现为同步跑完才返回（R5，F-67）。
22. **消息页离页订阅收窄**（01 §2.8 第 799 行）：订阅帧的 `accounts` 对所有事件类型生效，照字面实现会误伤 `account_state`（R6，F-19）。
23. **画面流“同退避”与 5 秒封顶**（01 §5.1，R6，F-74）。
24. **诊断导出和 qq_data 导出入口的登记**（01 §2.7.8、§4、裁决 R6-81、第 895 行码表提示）需与崩溃提示一并收口（R6，F-121）；`client.ts:129` 关于企点截图的注释已过期（R6）。
25. **安装器：** 异包一律拒绝时缺少受控放弃旧事务的路径（03 第 792 行，Q1）；stage 永不自动删除，每次运行累积数 GB（03 第 128 行，Q2）；stage 到 live 用复制而非移动（03 第 122 行，Q3）；验收 M1-12 文案与现状态链不一致（03 第 1164 行与 00 第 332 行，Q4）（R7）。
26. **测试入口时限与测试环境引导**没有出处（`PROJECT_CONTEXT.md:215` 的 `timeout 900s`），建议写进 `PROJECT_CONTEXT` 而非规格文档（R8）。

## 6. 11-02 旧 16 项现状

| 旧 ID | 11-02 严重度 | 现状 | 残留对应的新 ID | 依据批次与说明 |
|---|---|---|---|---|
| M1 | HIGH | 已修 | — | R2、R3：企点、微信、QQ 入库都在同一事务写消息、游标和 `events_outbox`，提交后才广播；R3 合成执行注入 `OSError` 后整批回滚、恢复后重试一致。R8：已有回归。提交后回调在工作线程执行的问题另见 F-48 |
| M2 | HIGH | 部分修复 | F-11、F-101 | R1：`cleanup_once` 每轮分批调用 `expire_capture_sources`，调用侧已修。R2：40 天前的正文已被脱敏（合成执行），但脱敏后的行永久保留且不在迁移体系中（F-101），#8/#54 主动清理不覆盖这张表（F-11） |
| M3 | MEDIUM | 已修 | F-77（同类问题在其它 store） | R6：messages store 已有代次与查询键守卫，分页单飞并按 ID 去重；同类保护没有复用到 audit、accounts、mail、env |
| M4 | MEDIUM | 已修 | — | R6：详情生命周期、取消和对象 URL 释放已配对。小残留 `downloadMedia` 不可取消，R6 未计入缺陷 |
| M5 | MEDIUM | 部分修复 | F-81（被 F-19 放大） | R6：回执并发已受控（并发 2、单飞、队列上限、超时）；重连时逐条回读全部已加载消息，请求总量仍无界 |
| A1 | HIGH | 已修 | —（疑似小残留见第 7 节 R4 S-2） | R1：配置时先停旧 host 再按当前保存值重建，整个过程持设置锁。R4：`test_a1_*` 本轮通过 |
| A2 | HIGH | 部分修复 | F-59 | R4：wheel 升至 2.2.22 后已隔离 `CONTEXT_SUPERSEDED`、`ContextShapeError`、`PATH_ACK_INVALID` 等；调用方抛出的 `COLLECTOR_SYNC_REQUEST_UNSUPPORTED`、`PATH_MANIFEST_VERSION_UNSUPPORTED` 仍会阻塞下行 |
| A3 | MEDIUM | 部分修复 | F-24 | R1：institution 改为 `gather` 停全部 host，两个指定错误码退避重试；白名单外异常（包括 A3 原始触发点 `COLLECTOR_WORKER_STOP_FAILED` 和 `TimeoutError`）仍使监督方抛出退出（合成执行）。R4 判为“基本修复”，口径差异见第 11 节 |
| I1 | HIGH | 已修 | F-124（映射重复） | R7：状态链、`.iss` 索引、执行顺序与 `Resolve-QtResumeAction` 一致；同一映射仍有三处定义，验收 M1-12 文案仍是旧顺序。未做真实中断复现 |
| I2 | HIGH | 部分修复 | F-125 | R7：续跑已改按 `switch.phase` 判定，回滚后需用户确认走 `retry-kernel`，功能已修；`KERNEL_ROLLED_BACK` 终态仍被覆盖后落盘，与规格 §2.3 不一致。未做真实切内核和回滚 |
| I3 | HIGH | 已修（代码层） | — | R7：新增候选根、句柄身份和原子发布协议，旧 journal 可兼容恢复；原生/UAC 与真实中断验证仍未执行 |
| I4 | MEDIUM | 已修 | F-88（同类断言） | R7、R8：已改为从 `build.ps1` 截取真实归档段配合假归档器的行为门，带变异负例。R7 刻意没有执行该门（需调 `powershell.exe`），结论为静态核对 |
| W1 | MEDIUM | 已修 | —（相邻场景 F-68） | R5：活跃 poll 取消后走 `_cleanup_owned` 并停止受管讲述人；验收用例本轮通过。会话代理崩溃导致的票据孤儿不属 W1 原场景 |
| W2 | MEDIUM | 已修 | — | R5：无默认路由时只认 `eth0` 且校验接口状态和唯一地址；验收用例本轮通过 |
| W3 | MEDIUM | 部分修复 | F-65 | R5：扫描与清扫已区分“不存在”与“不可读”并输出 `scan_complete`；回收判据 (c) 仍把不完整扫描当零副本（合成执行） |
| W4 | MEDIUM | 已修 | — | R5：轮转失败保留原文件，丢弃新输出并计数、限频诊断、定时重试；验收用例本轮通过 |

**统计：** 已修 10 项（M1、M3、M4、A1、I1、I3、I4、W1、W2、W4），部分修复 6 项（M2、M5、A2、A3、I2、W3），仍存在 0 项。“已修”指 11-02 描述的原场景已修复，表中注明的同类或相邻问题以新 ID 另计。11-02 不计数的安装覆盖缺口（缺 WSL 包、WSUS 被 MEM_LOW 提前结束、kill 失败 5 秒未退出等）本轮 R7、R8 均未复核。

## 7. 疑似项汇总（共 21 项，不计数）

| 来源 | 内容 | 收口结论 |
|---|---|---|
| R1 S1 | 企点或 QQ 指令执行中超时返回可重试的 TIMEOUT，换新键重试可能重复发送 | 已被 R3 的确定发现 F-49、F-50 覆盖，不另计 |
| R1 S2 | 启动恢复首轮 WinAgent 探测完成前处理微信账号得 503，之后不再续恢复 | 与 F-30 同根，随 F-30 修复 |
| R1 S3 | 微信 `holder==id` 时恢复直接转 running、不先探测 | 由 `check_wechat` 在 5 秒内纠正；待复核 |
| R1 S4 | `_qq_relogin` 打开 NapCat WebUI 但不登记到期时间，`expire_qq_webui` 不会关闭它 | R3 未核实 `set_napcat_webui` 的监听范围；未收口 |
| R2 疑似 1 | 某条消息的邮件义务稳定抛错时，同事务的游标永远推不过去 | 需 R4 核实 `mail/delivery.py` 是否存在永久失败输入，R4 未涉及；未收口 |
| R2 疑似 2 | `mail_delivery_obligation.facts_json` 在真删后是否残留正文 | 探针未生成该表的行，未验证 |
| R2 疑似 3 | 邮件收件箱 #58/#59 不受 `allow_accounts` 约束 | 列为需求疑问第 10 条 |
| R3 S-1 | 微信全量轮全局水位依赖 WinAgent 按全局 seq 排序截断 | 总控核对 `winagent/src/qtrade_winagent/wechat_read_page.py:73-94` 按 `(seq, talker)` 全局升序取前缀，分页层**已基本排除**；`_scan` 内部是否先汇总再截断未逐行核 |
| R3 S-2 | `AdbMainDb` 路径单引号包裹依赖上游对 `self_uid` 的校验 | 目前 `discover_self_uid` 限定 5–20 位数字，其它写入入口未逐一核对 |
| R4 S-1 | 工作线程每次 `asyncio.run(vault.read(...))` 新建事件循环，若底层客户端绑定主循环可能报错 | 未读传输层、未复现 |
| R4 S-2 | A1 小残留：`start()` 以非可重试异常失败后，保存修正配置不会自动重试，需重启 | 页面显示 `restart_required`，不误报 applied；未复现 |
| R4 S-3 | 带图片附件的 `send_text` 被注入 `args["image"]`，schema 不允许却被总线放行 | 需与 R1/规格方确认应拒绝还是剥离 |
| R5 S-1 | Agent 内没有 `GET /wa/v1/alerts` 的调用方，WinAgent 告警无出口 | 总控与文档席检索静态成立；是否为规格要求链路未核，列为需求疑问第 2 条 |
| R5 S-2 | `[ipc] max_frame_kb` 无上限校验，大于 1 MiB 的消息会被服务端当作断开 | 未在真机验证 |
| R6 疑似 1 | 生产包可能没有 CSP（CSP 只经 webRequest 注入，`file://` 是否覆盖未验证） | 需在获准的隔离环境中核实；无论结果如何都应处理（若生效则 F-76 在生产态也失败） |
| R6 疑似 2 | 窗口 `show` 时发送路由，渲染进程可能尚未就绪 | 并入 F-72 的修复 |
| R7-S1 | SFX 祖先/暂存目录锁句柄的权限不参与共享检查，注释的保证偏强 | 实际防护靠 ACL 校验，风险有限；未做原生验证 |
| R7-S2 | 旧版已切 QTrade 内核时清空重装，基线 `uname` 采到旧内核，回滚后可能误报失败 | 未做真机复现 |
| R8 S1 | 文档规定的 `timeout 900s` 很可能不够跑完全量 | 本轮未跑全量，无法确证 |
| R8 S2 | `/var/lib/qtrade/accounts/qd01/{tmp,data}` 疑似由 2026-09-23 早期测试创建 | 此后无新写入，来源无法确证 |
| R8 S3 | 双名导入导致同一测试模块执行两次 | 静态推断，未做运行期核验 |

## 8. 验证记录

以下是各批次本轮实际执行的结果。**各批次的测试集合互有重叠（例如 `tests/test_review_20261129_regressions.py` 被 R1、R3、R4 分别运行），通过数不累加；本轮没有任何一方跑完 Agent 全量测试；历史绿灯（如 11-29 的 4732 项、Pester 1329 项）不作为本轮结果。** 凡标注“加 wheel 路径”的，都是临时设 `PYTHONPATH=vendor/xunjia_collector_runtime-2.2.22-py3-none-any.whl`（zip 导入，未改 venv）才能收集，原因见 F-20。

| 来源 | 命令摘要 | 结果 | 说明 |
|---|---|---|---|
| R1 | 8 个核心测试文件（含 11-29 回归），不加 wheel 路径 | 收集失败：`No module named 'server'` | 环境问题，并入 F-20 |
| R1 | 同上，加 wheel 路径 | 86 passed，2 warnings，35.94 s | |
| R1 | 另 13 个文件（pool、scheduler、恢复等），加 wheel 路径 | 122 passed，2 warnings，55.58 s | |
| R1 | 探针 A~I（生命周期、总线、webhook、账号、恢复、197 MB 库事件循环延迟）、AST 长函数统计 | 复现结果见 F-15、F-23~F-30、F-94 | 内存库、临时目录、假后端，令牌为 `fixture-only` 字样 |
| R2 | SQLite 版本 | 3.45.1 | |
| R2 | 18 个 store/api 测试文件，不加 wheel 路径 | 2 个文件收集失败；其余 16 个文件 242 passed / 3 failed（均为 `No module named 'relay'`） | 环境问题，并入 F-20 |
| R2 | 出问题的 3 个文件，加 wheel 路径 | 43 passed | |
| R2 | 探针 probe_plans、probe_lock、probe_toml、probe_events、probe_auth、probe_capture、probe_purge、probe_purge_scope、probe_audit、probe_envelope | 结果见 F-10、F-11、F-15、F-17、F-36~F-38、F-45、F-104 | probe_auth 首跑因探针自身导入错误失败，修正后重跑；probe_envelope 有两条用例因假 agent 缺依赖失效，不计入 |
| R3 | 23 个定点测试文件，不加 wheel 路径 | 2 个文件收集失败，rc=2 | 环境问题，并入 F-20 |
| R3 | 同上，加 wheel 路径 | 483 passed，2 warnings，121.69 s | 已有用例不覆盖 R3 的任何发现 |
| R3 | 探针 probe_qidian、probe_onebot、probe_wechat、probe_napcat、probe_thread_queue、probe_m1 | 结果见 F-08、F-09、F-16、F-46、F-48、F-53 与 M1 | 首次 for 循环命令因 PowerShell 转义失败、未执行任何探针，改用脚本后执行 |
| R4 | 12 个 mail 测试文件 | 195 passed，61.88 s | |
| R4 | collector/ossbox/institution 24 个文件，不加 wheel 路径 | 8 个文件收集错误 | 环境问题，并入 F-20 |
| R4 | 同上，加 wheel 路径 | 362 passed，163.46 s | 含 11-29 回归 |
| R4 | A1/A3 两个独立验收文件，加 wheel 路径 | 30 passed，26.75 s | |
| R4 | 探针 p1~p9 | 结果见 F-02、F-05~F-07、F-16、F-54~F-56、F-58、F-59 | 假 Vault 中只有测试夹具假密钥 |
| R5 | WinAgent 两个验收文件 | 32 passed，3.01 s | |
| R5 | WinAgent 模块全量 | **1693 passed，4 skipped，1 warning，136.87 s** | 本轮唯一实跑的模块全量；warning 来自测试侧 AsyncMock 未 await |
| R5 | 探针 P1~P6、probe2 | 结果见 F-01、F-18、F-63~F-66 | 只替换 `run_text` 与 `require_windows`，**没有执行任何 PowerShell、netsh、wsl.exe 或 WinAgent EXE** |
| R6 | WSL ext4 独占副本中 `npm ci --offline --ignore-scripts` | exit 0，665 个包 | 仓库内未装依赖 |
| R6 | vitest 第一次（副本未带 docs） | 59 个文件中 4 个失败、699 条中 1 条失败 | 3 个为读不到 `../docs` 的环境问题；1 条为 `local-metrics.spec.ts` 时序断言，疑似对负载敏感 |
| R6 | vitest 第二次（带 docs） | **59 个文件、742 条全部通过** | |
| R6 | vue-tsc、eslint | 均 exit 0；eslint 0 错误、37 个风格警告 | |
| R6 | 合成探针 P1~P5（仅在 `/tmp` 副本） | 结果见 F-12、F-19、F-72、F-77、F-78 | |
| R7 | PowerShell 5.1 解析范围内 49 个受跟踪脚本 | 0 个语法错误 | |
| R7 | 编码字节扫描（对照 86 条豁免清单） | 8 个文件不在豁免清单却带 BOM 或非 ASCII | 第一次因当前目录不一致读取清单失败，改绝对路径后重跑 |
| R7 | 8 个纯静态安装器测试文件，剔除 I4 行为门 | 179 passed / 12 skipped / 1 deselected，35.55 s | 12 个跳过来自未提供 kcheck 构建产物；I4 行为门需调 `powershell.exe`，超出授权，刻意未执行 |
| R8 | 规定环境 Agent collect-only | 4545 collected / 27 errors / Interrupted | 见 F-20 |
| R8 | 加 wheel 路径 collect-only | 4811 collected，exit 0 | |
| R8 | WinAgent、安装器 collect-only | 1697 collected；340 collected | |
| R8 | 验收 `-x`，加 wheel 路径 | 107 passed，1 error（`No module named 'jks'`） | |
| R8 | 验收（去掉 `relay_private`），加 wheel 路径，`timeout 560s` | **超时被杀（EXIT=124），未取得汇总**；进度约 88%，约 1517 个通过、14 个错误、0 个失败 | 不写成通过 |
| R8 | `pyjks` 相关两个文件，加 wheel 路径 | 21 passed / 4 failed / 18 errors，均为缺 `jks` | |
| R8 | 11 个开发测试文件子集，加 wheel 路径 | 218 passed，71.3 s | |
| R8 | 4 个 reply wire 与打包相关文件，加 wheel 路径 | 142 passed，0 skipped | |
| R8 | Pester 5.5.0 内存合成容器（不落盘） | 发现期抛错时 `Failed=0, FailedContainers=2`，入口逻辑退出码 0 | 见 F-21；未运行任何仓库 Pester 用例 |
| 总控 | 1.0.9 manifest 只读解析；关键项逐行静态复核；WSL `/tmp` 只读列目录 | 见 F-01、F-02、F-03、F-10、F-62 及下文 | 未重跑评审方探针 |
| 文档席 | `git rev-parse --short HEAD`、`git status --short`、`git diff -U0` 查看 `mail/service.py` 改动位置；源码检索 `next_frame`、`on_committed`、`account_updated`、`/wa/v1/alerts`、`vault_put`、`AdbMainDb._shell/_sql`、`maintenance_purge` 备份与 vacuum 行 | HEAD `747d894`，13 改 2 新；`mail/service.py` 的 11-29 改动只在第 312、317、321 行（三个 tick），不涉及 `_mail_secret`；其余结果见第 11 节 | 只读 |
| 文档席 | 文档门 `check-truth-tables.py` | 见下方“文档门” | |

**R1 的违规操作及核对。** R1 自报在探针 F 结束时执行了 `rm -rf /tmp/r1f-*`，删除的是自己探针建的临时库目录；AGENTS.md 禁用 `rm -rf`，R1 已登记并承诺不再使用。总控 2026-11-30 20:23 在 WSL 只读列出 `/tmp`：其他批次目录 `/tmp/r3probe`、`/tmp/r5probe`、`/tmp/qtrade-review-r6c-807219d3` 和 R1 其余探针目录都在，未见误删他人目录的迹象。

**ProgramData 前后检查。** `C:\ProgramData\QTrade`：R5 检查为不存在；R7 开工前（20:04:48）和收工后（20:17:17）均为不存在；R8 开工与收尾两次检查均不存在；文档席 20:37:02 只读复查仍不存在。`C:\ProgramData\QTrade-Staging` 存在，创建于 2026-10-13 21:24:15、最后修改于 2026-10-13 22:19:03，早于本轮（应为 10-13 SFX 欢迎页和取消验收留下），本轮各方没有写入，R7 列目录被 ACL 拒绝；R8 另记录 `C:\ProgramData\QTrade-E2E`（10-13 创建的授权联调隔离根），HANDOFF 有记录，不属测试泄漏。

**文档门。** 本报告写入后，文档席于 2026-11-30 约 20:40 在 WSL 执行 `cd /mnt/c/Users/anlin/Desktop/work/docs && timeout 120s python3 check-truth-tables.py`，共跑两次：
- 第一次用双引号包裹命令，屏幕输出完整，**总判定为“真值表全部一致”**；但 `echo EXIT=$?` 被 PowerShell 提前替换成了 `EXIT=True`，不是脚本的真实退出码，因此不作为退出码证据。
- 第二次改用单引号、输出重定向到 WSL `/tmp/docgate-20261130.log`，取得真实退出码 **exit 0**（同一命令行末尾附带的 grep 因引号问题报 `command not found`，与门结果无关）。
- 第 ⑤ 节 MIRROR 有 **5 项“取不到值，需人工核”提示**（`narrator_min_seconds`、`chatlog_port`、`processed_folder`、`h1_retention_d`、`public_ip_check_interval_s`），脚本按设计不判红。这 5 项与 11-02 报告记录的“5 项 MIRROR 提示”数量相同，本席没有扩大处理范围，也没有修改脚本。该门只核对规格文档的真值表一致性，不替代任何业务、安装或代码验收。

## 9. 建议整改顺序

本轮**无修复、无重打包、不提交、不推送**。以下是建议的整改先后，具体由各职责方按 AGENTS 的角色独立原则执行：实现方不改自己的测试，被质量门挡住的人不修那道门，验收用例由独立验收方撰写。

1. **先修测试环境门，让后续修复有可信的绿灯。** F-20（提供可复现的测试环境引导并加收集前依赖自检）和 F-21（Pester 入口按 `Result` 判定退出码）。同时补 F-22 的全局宿主隔离护栏，避免修复过程中新写的回归隐式触发真实 ADB/Docker。F-86（`sys.path` 顺序依赖）可随 F-20 一并处理。这一步由测试或构建职责方完成，不由被这些门挡住的实现方修改。
2. **两项安全 CRITICAL。** F-01（`lan_remote` 校验与参数化、Vault 令牌条目读写保护、令牌哈希改为安装期交付）；F-02（独立取钥函数、缺钥判 `SIG_INVALID`、吊销同步路由）。F-02 的取钥函数同时解决 F-06。修完后需要独立验收，再决定 1.0.9 的处置和下一个包。
3. **影响已交付 1.0.9 的续跑问题与数据、指令丢失类 HIGH。**
   - 安装器续跑：F-03（rootfs 版本比较源）、F-04（区分“尝试开始”与“副作用已提交”）。二者都需要补“由收集器真实输出生成 manifest 再喂给续跑事实”的契约测试，替换掩盖问题的手工夹具。
   - 指令与消息丢失：F-05、F-06、F-07、F-08、F-09；配置与隐私：F-10、F-11；控制台功能：F-12、F-13、F-14。
4. **性能与闭环。**
   - 性能 HIGH：F-15（只读连接、单写线程、分批清理）、F-16（单 shell 批量查询、补扫退避）、F-17、F-18、F-19。
   - 闭环 MEDIUM：停机与恢复（F-23~F-25、F-29、F-30、F-33）、幂等与“结果未知”（F-26、F-43、F-49、F-50、F-55，建议先按第 5.6 节第 6 条形成裁决）、丢失与阻塞（F-54、F-59、F-62）、安装器（F-83、F-84），以及其余安全 MEDIUM（F-40、F-41、F-63、F-64、F-69、F-70、F-71、F-82）。
   - 其余 MEDIUM 与 LOW 按模块随相关修复顺带处理。
5. **最后做精简（第 5.5 节）。** 在回归护栏下小步进行，不借此改变身份、配置所有权、历史语义或现场授权。
6. **入库注意。** 11-29 的未跟踪文件 `winagent/build/embedded-runtime.py`（F-128）和 `tests/test_review_20261129_regressions.py`（F-133）需要与对应修改同批提交，否则正式构建会失败、回归会丢失。提交与推送由安琳另行授权。

## 10. 未覆盖范围与置信度

### 10.1 各批次未细读的范围

- **R1：** `config.py`、`hmac_inbound.py`、`media.py`、`media_files.py`、`scrcpy_channel.py`、`scrcpy_connection.py`、`screen_adb.py`、`screen_scrcpy.py`、`sysenv.py`、`netprobe.py`、`timesync.py`、`vault_client.py`、`settings_secrets.py`、`deployment_disks.py`、`device_profiles.py`、`installer_bootstrap.py`、`operational_log.py`、`ids.py`、`text.py`、`timing.py`、`qidian_faces.py`、`winagent_client.py`、`winagent_endpoints.py`、`wechat_uplink.py`、`pool_calibrate.py`、`webhook.py` 前 120 行、`workflow/model.py`、`workflow/yaml_min.py` 以及 `capabilities/*.json` 的内容。R1 建议补审画面流（scrcpy socket 与线程收尾）、HMAC 入站和 Vault 客户端。
- **R2：** QQ 消息 ID 复用、企点占位与 `qidian_action` 证明、微信读回合并的逐分支业务语义（只追了性能和事务边界）；`ossbox/routes.py`；迁移在真实旧库上的升级演练；真实 VHDX 与 `/var/lib/qtrade` 上的 I/O、uvicorn 实际并发、真实 WS 慢客户端。
- **R3：** `qidian/ui_search.py`、`ui_private.py`、`ui_profile.py`、`org.py`、`org_rows.py`、`org_native.py`（除 100–190 行）、`history_media.py`、`media_download.py`、`media_file_index.py`、`media_metadata.py`、`presence.py`、`wechat/login.py`（只看主循环）、`wechat/account_merge.py`、`wechat/settings.py`、`adapters/base.py`、`runtime/__init__.py`。
- **R4：** `ossbox/capture*.py` 四个文件、`retention.py`、`host_retention_cleanup.py`、`institution_recovery.py`（约 1700 行），以及 mail 的 `parser.py`、`templates.py`、`catalog.py`、`codes.py`；微信采集授权与保留期副本清理的正确性本轮无结论。
- **R5：** `win/wechat.py` 约 990~1420 行和 2030~2566 行、`wechat.py` 650~800 行、`wechat_read_page.py`、`logfmt.py`（脱敏表）、`errors.py`、`ids.py`、`backends.py`、`fakes.py`/`fake_workstation.py` 细节、`tempvol.py`、`session_facts.py`、`console_signal.py`、`entry_svc.py`、`rthook_comtypes.py`、版本资源文件、`schema_winagent.sql`。
- **R6：** `api/types.ts`、`api/models/*`、`i18n/*`、`testids/*`、`theme/*`、`SetPage`、`SetupPage`、`AcctNewPage`、`WechatWizardSteps`、`SystemTopology` 只做引用核对；`OssboxConfig.vue` 后半部分约 190 行未精读；真机 WebCodecs 硬解与软解切换和解码性能未验证。
- **R7：** `QTrade.WeChat.psm1`、`QTrade.Acl.psm1`、`QTrade.Directory.psm1`、`QTrade.Diag.psm1`、`QTrade.Console.psm1`、`QTrade.Launch.psm1`、`QTrade.Selftest.psm1`、`QTrade.Upgrade.psm1`、`QTrade.Uninstall.psm1`、`QTrade.Firewall.psm1`、`QTrade.Log.psm1`，`QTrade.Preflight.psm1`/`QTrade.Wsl.psm1`/`QTrade.Payload.psm1` 的大部分，`code/qt-command-line.inc`、`qt-json-fields.inc`、`qt-process-api.inc`、`lang/*.isl`；rootfs 的 README、`requirements.lock`、`wheels.expected`、`verify-wheels.py`、`gen-wheel-manifest.sh`、`qtrade-install-selftest.sh`、systemd 单元、`device_profiles.json`；sfx-stub 的 `probe-behaviour.ps1`、`verify-space-rule.ps1` 和 `QTrade.SfxStub.psm1` 大部分；signing 的建证、导入、撤销脚本；`scripts/local_e2e/*.py`（除 `launch.py`）与 `scripts/build_twofish_py312_wheel.py`。
- **R8：** Agent、WinAgent、安装器 pytest 全量未跑（WinAgent 全量由 R5 跑过）；没有运行任何仓库 Pester 用例；控制台 vitest 只做静态阅读（R6 跑过）；`tests/e2e/`、`tests/acceptance/relay_private` 的设计合理性和安装器测试经 `wsl.exe` 代跑 guest 用例的机制只做浅读；11-02 旧项“已有回归”是否能在修复前判红未逐条核对。
- **全局：** 没有真装、没有原生中断或回滚、没有真实设备与账号、没有真实网络对端；所有性能数字来自 `/tmp`（WSL ext4）上的合成库或计数桩，量级可信，绝对值随硬件和库形态变化。11-02 不计数的安装覆盖缺口本轮未复核。

### 10.2 置信度

- **高：** 两项 CRITICAL（合成执行加总控复核）；F-03（三处代码对照加 1.0.9 实物核对）；有合成执行证据的各项，包括 F-05~F-12、F-15、F-17、F-19~F-21，以及 MEDIUM 中标注“合成执行”的各项。
- **中高：** F-04（控制流逐步可追，未真机复现，各失败点频率为推断）；F-16、F-18（调用次数为合成计数，单次开销未实测）；F-22（静态加环境核对）；静态控制流且行号已核对的其余 HIGH 和 MEDIUM。
- **中：** 依赖时序或前置条件的项（F-51、F-53、F-69）、依赖后端时序的控制台网络项（F-74、F-79、F-80、F-81）、LOW 项。
- **中低：** 全部疑似项。

## 11. 证据差异

以下差异不改变任何评审方的结论和严重度，只说明文档席在合并时如何处理。

1. **F-48（R3-06）的影响描述与 F-45（R2-14）存在张力。** R3-06 认为工作线程里 `put_nowait` 不唤醒事件循环，会让“实时 WS 推送延迟”；R2-14 则指出这个内存队列在全仓没有消费者，WS 实际是每 0.2 秒轮询 `events_outbox`。文档席检索 `src/`：`next_frame` 只有 `src/qtrade_agent/events.py:187` 的定义，没有调用方；`on_committed` 由 `src/qtrade_agent/app_wiring.py:228` 接到 `_observe_committed_message`，实际执行 `xunjia_v22_host.observe(...)` 和 `webhooks.fanout(...)`（`src/qtrade_agent/mail/service.py:300-307`）。因此 R3-06 的线程安全问题对提交回调（采集端观察与 webhook 扇出在工作线程执行）仍成立，但“生产 WS 推送延迟”这一影响在当前代码中不成立。两项均保留原严重度，修复时应一并决定队列的去留。
2. **A3 的现状判断不同。** R1 判为“部分修复”，依据是合成执行中注入 `COLLECTOR_WORKER_STOP_FAILED` 后监督方抛出退出，Store 未关；R4 判为“基本修复”，认为应用层中止关闭以保留依赖符合 11-02 修复方向。两者对行为的描述一致，分歧在是否符合 R6-120“只在 STOPPED 退出”。本报告采用“部分修复”，残留记为 F-24，因为 R6-120 是当前规格。
3. **M2 的现状判断范围不同。** R1 判为“本范围调用侧已修”，R2 判为“部分修复”。这是评审范围不同造成的，不矛盾；本报告取“部分修复”。
4. **F-16 的位置引用不同。** R3-01 引 `maindb.py:170-184`，R4-05 引 `maindb.py:182-196`。文档席核对：`_shell` 在第 170 行（第 172 行起 `subprocess.run`），`_sql` 在第 182 行。两者各指向自己关注的方法，都正确；合并后主位置写为 `maindb.py:170-196`。
5. **F-15 中 `incremental_vacuum` 的行号差一行。** R1-09 引 `maintenance_purge.py:288`，文档席核对 `PRAGMA incremental_vacuum` 的执行在第 287 行（函数定义在第 277 行）。不影响结论。另外，同文件第 299 行 `con.backup(dest)` 的注释写着“WAL 下不阻塞读”，但在 `LockedConnection` 的全局锁下，事件循环上的读同样会被挡住，这反而印证了 F-15。
6. **F-15 的严重度取值。** R1-09 定为 MEDIUM，R2-01 定为 HIGH。合并后取 HIGH，理由见第 2.2 节。
7. **F-01 的严重度与计数。** R5-02 单独看是 HIGH，与 R5-01 合并为提权链后按 CRITICAL 计一项。`vault_put` 写名不受限是总控补充，R5 报告只覆盖了读（R5-02）和覆盖写原子性（R5-05，即 F-64），没有覆盖写名限制。
8. **F-62 的来源。** 这是 R1 转交给 R4 的线索，R4 报告没有收录；本报告按总控静态复核的结论单列为 MEDIUM。文档席检索确认 `events.py:21` 的 `EVENT_NAMES` 不含 `account_updated`，第 149 行对未登记名 `raise ValueError`，而 `ossbox/institution_sync.py:161` 仍在 emit 它、`ossbox/institution.py:195` 仍在监听它。
9. **两项 CRITICAL 与 1.0.9 的关系是推定。** 文档席核对 `src/qtrade_agent/mail/service.py` 的 11-29 改动只在第 312、317、321 行（三个 tick 改走 `run_blocking`），不涉及第 279 行的 `_mail_secret`；R5 报告说明 `winagent/` 下 11-29 只改了两个 spec 的 hiddenimports 和一个未跟踪构建脚本。因此推定 1.0.9 同样带有 F-01 和 F-02，但没有对 1.0.9 实物逐字节核对。
10. **ProgramData 检查的时点不同。** R7 只在收工时检查 `QTrade-Staging`，开工时未单独检查；R8 开工与收尾都检查过；文档席 20:37 复查。合并后结论一致：`C:\ProgramData\QTrade` 前后均不存在，`QTrade-Staging` 的时间戳停在 2026-10-13，本轮未触碰。
11. **vendor wheel 版本已变。** 11-02 A2 引用的是 `xunjia_collector_runtime-2.2.12`；当前为 2.2.22，R4 本轮实测 SHA256 为 `885372086ab4cd643c56f7cf397aa955e107be3bf6049fb70bb2e807cbeec508`。第 6 节 A2 的现状判断基于 2.2.22。
12. **R6-03（F-12）有现存测试锁定偏离规格的行为。** `console/tests/unit/electron-token-renewal.spec.ts:63-66` 断言续签失败后为 `winagent_offline`。按开发规范“测试锁的是规格行为”，修复时该测试应由独立验收方按 01 §5.3 重写，而不是由实现方改动或据此维持现状。F-02 的 `tests/test_api_sec1.py:229-234` 情况类似。
