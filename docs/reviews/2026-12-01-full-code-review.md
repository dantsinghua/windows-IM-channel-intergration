# QTrade 全量代码评审（2026-12-01 · 加严）

安琳，本报告是 2026-12-01 全量加严 code-review 的正式汇总。八路独立只读评审完成后，总控对宣称已关的 CRITICAL/HIGH 与抽样仍开 HIGH 做了静态 + 合成复核；本报告只合并分批结论与总控复核，不新增产品缺陷、不改产品代码。

对照上一轮正式报告：[2026-11-30-full-code-review.md](2026-11-30-full-code-review.md)。本轮发现 ID 使用 `S2-R{n}-NN`，正式汇总表同时映射回 11-30 的 `F-xx`（若适用）。

## 0. 开头结论

**综合结论：REQUEST CHANGES（仍不可交付；相对 11-30 的 BLOCK 已降一级，因为两项安全 CRITICAL 已关）。**

- **已关并经总控采信：** F-01（WinAgent 提权链）、F-02（邮件空钥验签 fail-open）、F-20（Agent 文档入口收集门）、F-21（Pester 发现期假绿）。
- **仍开硬门：** 安装器续跑（F-03/F-04）、邮件指令/收信丢失链（F-05/F-06/F-07）、三通道读发丢消息（F-08/F-09）、配置整文件重写（F-10）、控制台令牌/导出/连通性/内存（F-12~F-14/F-19）、结构性性能（F-15~F-18）、测试宿主隔离与对端 live 假红（F-22 / S2-R8-02）。
- **新风险：** 修复引入或新发现的 HIGH 含无提权领取控制台令牌（S2-R5-01）、登录 chatlog 5s 外壳 vs 45s 内层（S2-R5-03）、对端实时工作区哈希门假红（S2-R8-02）。

**去重计数：CRITICAL 0 · HIGH 21 · MEDIUM 68 · LOW 42 = 131。** 疑似约 17 项单列，不计数。相对 11-30 的 133（C2/H20/M67/L44）：CRITICAL 清零；HIGH 因关掉 2 项又新增 3 项净 +1；总量略降。

**相对 11-30 收敛判断（一句话）：安全 CRITICAL 与两道测试入口假绿门已收敛，但安装续跑与指令/消息丢失类 HIGH 几乎原封未动，离可交付仍差续跑闭环 + 丢失链 + 配置/隐私硬门。**

**本轮无修复、无重打包、不提交、不推送。**

## 1. 基线与证据口径

### 1.1 基线

- 仓库 `C:\Users\anlin\Desktop\work`，分支 `main`，HEAD `747d894`。
- 评审对象 = **当前工作区字节**（含第一批安全修复、R6-124/125、以及 QQ/微信/WinAgent/console/installer 等后续脏改动），不是干净 HEAD。
- BRIEF：`.codex/full-review-20261201/BRIEF.md`。
- 总控复核：`.codex/full-review-20261201/controller-checks.md`。
- `C:\ProgramData\QTrade`：开评与总控复核时均不存在。

### 1.2 分批范围

| 批次 | 报告 |
|---|---|
| R1-core | [R1-core.md](../../.codex/full-review-20261201/R1-core.md) |
| R2-store-api | [R2-store-api.md](../../.codex/full-review-20261201/R2-store-api.md) |
| R3-adapters | [R3-adapters.md](../../.codex/full-review-20261201/R3-adapters.md) |
| R4-mail-ossbox | [R4-mail-ossbox.md](../../.codex/full-review-20261201/R4-mail-ossbox.md) |
| R5-winagent | [R5-winagent.md](../../.codex/full-review-20261201/R5-winagent.md) |
| R6-console | [R6-console.md](../../.codex/full-review-20261201/R6-console.md) |
| R7-installer | [R7-installer.md](../../.codex/full-review-20261201/R7-installer.md) |
| R8-tests | [R8-tests.md](../../.codex/full-review-20261201/R8-tests.md) |
| 总控复核 | [controller-checks.md](../../.codex/full-review-20261201/controller-checks.md) |

### 1.3 严重度与证据层级

沿用 BRIEF：CRITICAL / HIGH / MEDIUM / LOW；疑似单列不计数。证据层级：静态 / 合成执行 / 总控复核 / 实物只读（本轮 F-03 沿用 R7 对 1.0.9 manifest）。

### 1.4 本轮边界

未真装；未启 Agent/WinAgent/Electron；未发 ADB；未碰 Docker/WSL 生命周期；未写 ProgramData；未跑 Agent/WinAgent/安装器全量执行态套件（仅 collect-only、定点验收与合成探针）。报告不含真实令牌/口令。

## 2. 去重合并与计数

### 2.1 计数表

| 来源 | CRITICAL | HIGH | MEDIUM | LOW | 合计 |
|---|---|---|---|---|---|
| R1-core | 0 | 1 | 15 | 7 | 23 |
| R2-store-api | 0 | 4 | 10 | 8 | 22 |
| R3-adapters | 0 | 3 | 9 | 6 | 18 |
| R4-mail-ossbox | 0 | 4 | 9 | 4 | 17 |
| R5-winagent | 0 | 3 | 9 | 5 | 17 |
| R6-console | 0 | 4 | 9 | 3 | 16 |
| R7-installer | 0 | 2 | 3 | 7 | 12 |
| R8-tests | 0 | 2 | 4 | 2 | 8 |
| 八路小计 | 0 | 23 | 68 | 42 | 133 |
| 合并 F-15（R1∪R2） | | −1 | | | −1 |
| 合并 F-16（R3∪R4） | | −1 | | | −1 |
| **去重后** | **0** | **21** | **68** | **42** | **131** |

### 2.2 同根因合并

| 正式映射 | 来源 S2 ID | 理由 |
|---|---|---|
| F-15 | S2-R1-01、S2-R2-01 | `store.py:120-121` 全局 `_tx_lock` + 事件循环同步 SQLite |
| F-16 | S2-R3-03、S2-R4-04 | `AdbMainDb` 每方法一次 `adb shell sqlite3`；实时轮与历史补扫同根 |

### 2.3 相对 11-30 CRITICAL/HIGH 状态速览

| 11-30 | 严重度 | 2026-12-01 | 证据要点 |
|---|---|---|---|
| F-01 | CRITICAL | **已关** | 保留名闸 + CIDR 校验 + `_q`；验收 301 passed；总控复跑一致 |
| F-02 | CRITICAL | **已关** | `verify` 拒空/缺钥；R4 e2e + 总控探针 |
| F-03~F-19、F-22 | HIGH | **仍开**（见第 3 节） | 抽样 path:line + 各批合成 |
| F-20 | HIGH | **已关** | 无 PYTHONPATH collect 4912 / 0 error |
| F-21 | HIGH | **已关** | 发现期失败 EXIT 1 |

## 3. CRITICAL / HIGH 全表（去重后）

本轮 **CRITICAL = 0**。下表为去重后 **HIGH 21**；`S2` 为主 ID，`F-xx` 为 11-30 映射（无则「新」）。

| S2 / 正式 | F-xx | 维度 | 模块 | 一句话 | 主位置 | 证据 |
|---|---|---|---|---|---|---|
| — | F-01 | 安全 | WinAgent | （已关）原提权链 | — | 验收 301 + 总控 |
| — | F-02 | 安全 | 邮件 | （已关）空钥验签 | — | R4 + 总控探针 |
| S2-R7-01 | F-03 | 闭环 | 安装器 | rootfs 条目无 `version`，续跑恒判首启未完成 | `QtPart-State-ResumeFacts.ps1:119-122` | 合成+1.0.9 实物 |
| S2-R7-02 | F-04 | 闭环 | 安装器 | 常见失败→`SIDE_EFFECT_UNRESOLVED`，续跑/重跑/换包拒 | `run-step.ps1:638-653` | 静态 |
| S2-R4-01 | F-05 | 闭环 | 邮件 | 已受理指令只在内存 pending，reload/重启丢失 | `mail/ingest.py:255-259` | 合成 |
| S2-R4-02 | F-06 | 功能完善 | 邮件 | 回执在事件循环调生产取密必抛，断批丢指令 | `mail/service.py:271-279` | 合成 |
| S2-R4-03 | F-07 | 逻辑完整 | 邮件 | IMAP size 暂态失败后水位越过，该封永漏收 | `mail/fetcher.py:189-204` | 合成 |
| S2-R3-01 | F-08 | 闭环 | 微信 | 坏行未隔离→整账号停读或他会话水位永久跳过 | `wechat/poll.py:102-141` | 合成 |
| S2-R3-02 | F-09 | 闭环 | QQ | 重连补历史在收帧循环内自锁，必然超时 | `qq/onebot.py:124-125` | 合成 |
| S2-R2-02 | F-10 | 数据丢失 | API | `PUT /settings/{group}` 整文件重写丢 `[runtime]` 等 | `api/routes/settings.py:106-143` | 合成 |
| S2-R2-04 | F-11 | 隐私 | API/Store | #8/#54 正文副本残留 capture/outbox/reply/asr | `account_purge.py:153-219` | 合成 |
| S2-R6-01 | F-12 | 逻辑完整 | 控制台 | 续签一次失败丢弃未过期令牌→全屏门禁 | `electron/main/token.ts:81-86` | 合成 |
| S2-R6-02 | F-13 | 功能完善 | 控制台 | 导出存盘写 `download_url` 文字 | `MsgPage.vue:127` | 静态 |
| S2-R6-03 | F-14 | 功能完善 | 控制台 | 连通性读废弃 `qtrade.ossbox` | `EnvPage.vue:45-64` | 静态 |
| S2-R1-01∪S2-R2-01 | F-15 | 性能-DB | Store | 单连接单锁，备份/清理冻结事件循环 | `store/store.py:120-121` | 合成 |
| S2-R3-03∪S2-R4-04 | F-16 | 性能-子进程 | 企点 | 按表逐次 adb；168 表稳态约 338 次/轮 | `qidian/maindb.py:170-214` | 合成计数 |
| S2-R2-03 | F-17 | 性能-DB | Store | QQ `LIKE` 去重扫账号历史，持全局锁 | `message_merging.py:51-61` | 合成 |
| S2-R5-02 | F-18 | 性能 | WinAgent | 周期 PowerShell/`wsl.exe` 风暴结构未改 | `main_svc.py:146-175` | 静态（未重计） |
| S2-R6-04 | F-19 | 性能-内存 | 控制台 | 离页 messages 无界前插 | `stores/messages.ts:98-104` | 合成 |
| — | F-20 | 质量门 | 测试 | （已关）文档入口可收集 | `tests/conftest.py` | collect 4912 |
| — | F-21 | 质量门 | 测试 | （已关）Pester 按 Result 退出 | `run-pester.ps1` | EXIT 1 |
| S2-R8-01 | F-22 | 安全隔离 | 测试 | 宿主子进程护栏仍只覆盖 acceptance | `acceptance/conftest.py:72-74` | 静态 |
| S2-R5-01 | **新** | 安全 | WinAgent | 中完整性进程可无提权领取 C 令牌并开合法 LAN | `console_pipe.py:40-53` | 静态 |
| S2-R5-03 | **新** | 闭环 | WinAgent | 登录 `wait_for(..., 5.0)` vs 启动时限 45s → 假 KEY_FAIL | `wechat.py:765` | 静态+常量 |
| S2-R8-02 | **新** | 质量门 | 测试 | 对端 live 工作区哈希进默认验收→假红（wheel 未漂） | `test_spec_runtime_wheel_…:407-409` | 合成 |

MEDIUM / LOW 展开以各批报告为准；去重后合计 MEDIUM 68、LOW 42。主要仍开簇：停机/恢复（原 F-23~F-35）、API 授权与忙等（F-36~F-45）、适配器并发与结果未知（F-46~F-53）、邮件/ossbox 边界（F-54~F-62）、WinAgent 残留（F-63~F-71）、控制台网络/安全（F-72~F-82）、安装器可维护（F-83~F-85、F-124~F-130）、测试脆弱断言（F-87~F-89）。

## 4. 已关项（CRITICAL / HIGH）

| ID | 原严重度 | 关闭依据（总控采信） |
|---|---|---|
| **F-01** | CRITICAL | 保留名拒绝 HTTP 读写删；`lan_remote_cidrs` + firewall `_q`；R5 合成；总控复跑验收 **301 passed** |
| **F-02** | CRITICAL | `sign.verify` 拒空/缺密钥；缺钥伪造 → `SIG_INVALID`；R4 46 条定点 + 总控探针 |
| **F-20** | HIGH | 根 conftest 注入 wheel + 依赖自检；总控 `pytest --collect-only` **4912 / EXIT 0** |
| **F-21** | HIGH | `run-pester.ps1` 按 `Result -ne Passed` 退出；发现期失败合成 **EXIT 1** |

关闭不等于无残留旁路：F-01 → S2-R5-01；F-02 → S2-R4-13 + F-06；F-20 → 无锁文件 / 子目录 `sys.path`（LOW/MEDIUM）。

## 5. 仍开 HIGH 建议处理顺序（最优先 8 项）

对齐 11-30 §9，在已关掉 F-20/F-21/F-01/F-02 之后：

1. **F-03** — manifest rootfs `version` 契约（否则 WINAGENT 后中断无法续跑）。
2. **F-04** — 区分 attempt / committed，避免磁盘满等锁死安装。
3. **F-05** — 邮件指令以库队列替代内存 pending。
4. **F-06** — 回执异步/预取钥；单条失败不中断批次（可与取密收口一并做）。
5. **F-07** — IMAP 暂态失败不得推进水位越过失败 UID。
6. **F-08** — 微信全量轮逐行隔离坏行。
7. **F-09** — QQ 重连补历史移出收帧循环。
8. **F-10** — settings 写回只替换目标段，保留安装器 `[runtime]`。

紧随其后的硬门：F-11（隐私残留）、F-12~F-14（控制台可用性）、F-22 + S2-R8-02（质量门可信度）、F-15~F-19（结构性性能）、S2-R5-01/S2-R5-03（WinAgent 新 HIGH）。

角色纪律：实现方不改自己的测试；被质量门挡住的人不修那道门；验收用例由独立验收方改写（尤其 F-12 现存测试仍锁偏离 01 §5.3 的行为）。

## 6. 相对 11-30 收敛判断

| 维度 | 判断 |
|---|---|
| 安全 CRITICAL | **收敛**：F-01、F-02 已关且总控复证 |
| 测试入口假绿 | **收敛**：F-20、F-21 已关 |
| 安装续跑 | **未收敛**：F-03/F-04 仍开；collector 脏改未修 version 契约 |
| 指令/消息丢失 | **未收敛**：F-05~F-09 均有本轮合成仍通 |
| 配置/隐私/控制台 | **未收敛**：F-10~F-14、F-19 仍开 |
| 结构性性能 | **未收敛**：F-15~F-18 仍开 |
| 修复引入 | **净增风险**：登录 5s 外壳、门禁成功文案脱节、QQ close 前移无限重试面、回执空钥旁路等 |
| 可交付性 | **仍不可交付**：缺续跑闭环 + 丢失链 + 配置整写硬门；建议结论 REQUEST CHANGES，出新包前至少收口第 5 节前 8 项并经独立验收 |

## 7. 未覆盖与置信度

- **未覆盖：** 与 11-30 各批未细读清单大体同构；本轮无全量执行态 pytest/Pester/vitest；无真装中断；F-18 未重做子进程计数；对端 xunjia-agent live 漂移已单列为测试体系问题，不记为 Agent 产品回归。
- **高置信：** 已关四项（总控复跑）；F-03/F-05/F-06/F-07/F-08/F-09/F-10/F-11/F-12/F-15/F-17/F-19 及本轮有合成的新 HIGH。
- **中高：** F-04（控制流清晰、未真中断）、F-16/F-18（计数或结构）、F-13/F-14/F-22（静态锚点稳）。
- **中低：** 各批疑似项。

## 8. 分批原始计数与正式映射索引

| 批次 | 原始 | 本轮 HIGH 主映射 |
|---|---|---|
| R1 | 0/1/15/7 | F-15 |
| R2 | 0/4/10/8 | F-15、F-10、F-17、F-11 |
| R3 | 0/3/9/6 | F-08、F-09、F-16 |
| R4 | 0/4/9/4 | F-05、F-06、F-07、F-16；（F-02 已关不计数） |
| R5 | 0/3/9/5 | S2-R5-01、F-18、S2-R5-03；（F-01 已关） |
| R6 | 0/4/9/3 | F-12、F-13、F-14、F-19 |
| R7 | 0/2/3/7 | F-03、F-04 |
| R8 | 0/2/4/2 | F-22、S2-R8-02；（F-20/F-21 已关） |

---

**给安琳的执行摘要：** 两项 CRITICAL 与两道测试入口门已关，结论从 BLOCK 降为 REQUEST CHANGES；去重 **131**（0/21/68/42）。仍开最优先修 F-03→F-10；不满足前不建议出新包或继续分发依赖续跑/指令邮件的构建。
