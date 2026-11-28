# 其余核心文件精简记录

## 2026-11-27 阶段冻结与主树复量

安琳，本次阶段冻结实测 **612 个核心文件、75,277 个有效行、90,240 个物理行**。相对初始减少 **74 个有效行**，增加 **227 个文件、685 个物理行**。超过 300 行的文件从 76 个降至 17 个。这是下一轮全项目复审的比较起点。按安琳最新要求，复查本轮新增的小文件，优先合并职责相同、分开后需来回跳转的模块，继续降低总代码量，并争取减少总物理行。该阶段的跨项目联合回归仍在运行，全项目最终交付数字待下一轮复量。

阶段主树已逐件回读，生产路径哈希漂移为零，清单外新增路径为零。612 个文件的路径与内容清单 SHA-256 为 `0e39879f9404813c167b74c12a56bb98b60f7092b08cdd7ef9e9069da8ce9bc3`。[阶段主树指纹](remaining-manifests/source-readback.json) · [逐文件哈希](current-inventory.tsv)

主树的采集端、WinAgent 与投递入口分别复核 14、64、18 项观察，与冻结源码一致。[主树入口复验](remaining-manifests/actual-product-entrypoints.json) · [主树统计](current-scope.json)

本阶段曾以单文件 150 行为优先目标，允许同一事务、锁、资源生命周期或复杂页面状态保留在 200–300 行。后续复审以全项目的职责划分、总有效行和总物理行为依据。下表沿用原审查范围，计入生产源码、配置及声明。独立注释与空行扣除，Python 文档字符串计入有效行，补丁只计新增有效行。[计数口径](REVIEW.md) · [首批基线](scope-after-first-batch.json)

| 版本 | 文件 | 有效行 | 物理行 | 151–200 行 | 201–300 行 | >300 行 |
|---|---:|---:|---:|---:|---:|---:|
| 原始审查 | 385 | 75,351 | 89,555 | 33 | 36 | 76 |
| 首批完成 | 435 | 75,332 | 89,824 | 33 | 35 | 72 |
| 本阶段主树 | 612 | 75,277 | 90,240 | 37 | 77 | 17 |

| 范围 | 原始有效行 | 阶段主树有效行 | 净变化 | 151–200 行 | 201–300 行 | >300 行 |
|---|---:|---:|---:|---:|---:|---:|
| 采集端 | 36,267 | 36,225 | −42 | 15 | 40 | 5 |
| WinAgent | 12,157 | 12,184 | +27 | 4 | 9 | 2 |
| 控制台 | 12,250 | 12,220 | −30 | 11 | 14 | 0 |
| 安装与交付 | 13,326 | 13,297 | −29 | 7 | 14 | 10 |
| 工具与内核构建 | 1,351 | 1,351 | 0 | 0 | 0 | 0 |

从初始审查到本阶段主树，物理行增加 685。按文件的原始字节换行计，非空行 81,325 → 81,289，减少 36；空行 8,228 → 8,949，增加 721。原审查的物理行按解码文本分行，另计邮件头源码内各一个 `U+2028`、`U+2029`，所以两期表中物理行均比对应字节行数多 2。[各文件 150 行以上明细](current-over150.tsv) · [300 行以上路径与指纹](current-over300.tsv)

### 本阶段分域验收

整合清单覆盖相对首批完成时有变化的 293 个生产路径。控制台、采集端、WinAgent、安装器的测试与假后端以及发行规格共 507 个输入，按路径与主树逐一核对 SHA-256，差异为零。33 个 Python 文件另移除 55 行多余空行，前后 AST 一致，这 55 行只影响物理行。[生产文件及哈希](remaining-manifests/product-final.json) · [507 个输入比对](remaining-manifests/combined-input-parity.json) · [空行与 AST 验证](remaining-manifests/final-whitespace-proof.json)

| 范围 | 相对首批完成时的变化及阶段冻结验证 |
|---|---|
| 采集端 | 存储、邮件、工作流、账号和通道的重用抵消了部分模块拆分的开销。采集端这一阶段涉及的 53 个原生产文件为 21,170 行，最终 148 个文件为 21,144 行，净减 26 行。其中采集留存、机构接收、维护、留存清理、画面流及 WinAgent 客户端六项合计 3,663 → 3,722 行，净增 59 行，各项最长文件为 251–290 行。采集主套件 4,718/4,718，积压与恢复独立套件分别为 48/48 和 31/31。[六项逐组证据](remaining-manifests/collector-six-services.json) · [服务兼容性检查](remaining-manifests/collector-service-groups.json) |
| 控制台 | 12,248 → 12,220 行，净减 28 行，全部文件均在 300 行以内。账号向导保留原生 Vue 组件，入口为 299 行。隔离构建对比旧版与最终版，生产环境的 12 个私有项均无法从公开入口读取；开发环境的普通组件代理均可见 0 项，调试用 `setup` 均可见 12 项。复验类型、lint、构建通过，单测 740/740，浏览器 44/44。曾暴露私有项的候选已弃用，历史首败保留在独立验收中。[控制台最终独立验收](remaining-manifests/console-final-accepted.json) |
| WinAgent | 服务入口、管道、用户会话、清理四项拆分合计增加 48 行，复用列表读取减少 11 行。WinAgent 这一阶段涉及的原 18 个生产文件合计 5,008 行，最终 37 个文件为 5,036 行，净增 28 行。WSL 完整套件 1,693 通过、4 项平台跳过。替身公开方法与字段另做旧新版差分。[四项拆分](remaining-manifests/windows-four-closures.json) · [读取复用](remaining-manifests/windows-shared-rows.json) · [最终清单](remaining-manifests/windows-final.json) |
| 安装与交付 W | 安装域 13,326 → 13,297 行，净减 29 行。构建、安装调度、Inno 与原生模块的签名和固定入口约束分别留证。原生 Windows、WSL 的原有 Python 用例各 321 项，Pester 原有 1,330 项，逐例结果与基线相同，分别保留 24、12、27 项失败。新版 W1 下的 9 个新增 PowerShell 脚本均无 BOM、全文 ASCII，86 个原 G1 脚本及 5 个旧 `sfx-stub` 脚本保留 BOM。46 个生产 PowerShell 文件解析通过，355 个公开函数签名一致，ISCC 编译通过。中文 Win10 真机执行待验。[W 独立验收](remaining-manifests/installer-final-independent.json) · [安装模块取舍](remaining-manifests/installer-final-limits.json) |

### 冻结源码中超过 300 个有效行的 17 个文件

| 路径 | 有效行 | 本轮保留原因 |
|---|---:|---|
| `winagent/src/qtrade_winagent/win/wechat.py` | 2,284 | 保留 Windows 微信实现原件。旧拆分增加 41 行，拆分后主文件仍有 1,652 行。 |
| `winagent/src/qtrade_winagent/wechat.py` | 1,324 | 保留共享会话的互斥、取消和清理入口。旧拆分增加 17 行，主文件仍有 476 行。 |
| `src/qtrade_agent/app.py` | 1,238 | 上游待批。依赖装配、账号恢复顺序和停机收尾需一并裁决。 |
| `installer/engine/run-step.ps1` | 1,098 | 保留原 CLI 调度和退出 JSON。16 个既有非 ASCII 步骤分支占 859 行，拆分还须兼容旧命令解析。 |
| `installer/engine/qtrade-setup-engine.iss` | 930 | 已提取可独立编译部分。20 个含非 ASCII 的既有函数占 793 行，阶段回调自身占 215 行，原验收覆盖向导和步骤的直接调用。 |
| `src/qtrade_agent/ossbox/xunjia_v22.py` | 847 | 上游待批。断点续传、幂等、媒体和回执顺序继续由原实现维护。 |
| `installer/build/build.ps1` | 602 | 保留离线物料核对、空间检查和签名前的执行顺序，已提取通过差分核验的部分。 |
| `src/qtrade_agent/ossbox/institution.py` | 561 | 上游待批，涉及组织快照、工作台与账号绑定。 |
| `installer/engine/modules/QTrade.Kernel.psm1` | 550 | 16 个含非 ASCII 的既有函数约占 480 行，保留内核切换、条件写与回滚的原调用入口。 |
| `src/qtrade_agent/store/schema_agent.sql` | 549 | 初始化与迁移共用这份 DDL，保留完整原始字节。 |
| `installer/engine/modules/QTrade.Wsl.psm1` | 538 | 26 个含非 ASCII 的既有函数约占 465 行，保留配置读写及失败恢复的原调用入口。 |
| `installer/signing/QTrade.Signing.psm1` | 522 | 30 个含非 ASCII 的既有函数约占 512 行，签名计划与执行共用原公开入口。 |
| `installer/rootfs/profiles/device_profiles.json` | 521 | 设备模板按既有路径、顺序和内容指纹交付，保留原件。 |
| `installer/engine/modules/QTrade.WeChat.psm1` | 490 | 21 个含非 ASCII 的既有函数约占 457 行，保留版本判断、取消、备份及恢复的原语义。 |
| `installer/engine/modules/QTrade.Native.psm1` | 371 | 已提取独立 ASCII 实现。20 个含非 ASCII 的既有函数占 251 行，另有 16 个固定位置的系统函数占 109 行。 |
| `installer/sfx-stub/qtrade-sfx.patch` | 324 | 按补丁新增有效行计数。补丁按固定上游基线应用，保留完整原件。 |
| `src/qtrade_agent/adapters/qidian/org.py` | 320 | 上游待批，需保留组织目录树顺序与异常分类。 |

原始 6 份 SQL、20 份 JSON 和 3 份补丁逐字节一致。上游点名的五个文件均保留审批时的指纹，其中采集配置 `src/qtrade_agent/ossbox/collector_settings.py` 为 213 行，其余四个见上表。微信目录错误分类及超时任务回收等行为修复待安琳审批。[逐文件方案](UPSTREAM-FIVE-PLAN.md) · [五文件指纹](upstream-five-baseline.json) · [独立复量及哈希](remaining-manifests/final-source-independent.json) · [路由、控制台与 W1 合同复核](remaining-manifests/final-source-contracts.json)

### 未验及历史失败

- 两个旧采集组合的原生 `SIGSEGV` 根因未明，另一候选的旧总线注入缺陷及控制台曾暴露私有项的版本均留有记录。本轮验收覆盖冻结源码和隔离依赖，尚未进行正式整包真装、现场部署或真实账号业务验收。[原生崩溃复核](remaining-manifests/native-signal-review.json) · [控制台候选记录](remaining-manifests/console-final-accepted.json)

## 2026-11-27 第二阶段中间记录

安琳，本阶段以首批交付的 435 个核心文件、75,332 个有效行作为比较起点。按最新裁决，单文件优先控制在 150 个有效行。复杂核心逻辑可保留 200–300 行，尤其是同一事务、锁或资源生命周期需要放在一起维护时。评估拆分同时看全项目有效行净变化。控制台和 WinAgent 已各自保留能净减的子集。

### 当时已写入主工作树

| 范围 | 实际变化 | 对应冻结版本的验证 |
|---|---|---|
| 本机开发启动工具 | 1,100 行保持不变，原来超过 150 行的 3 个文件均达到优先目标 | 38 项原有检查和 21 项合成观察通过，另核验了 3 个 Windows CLI 帮助入口。[启动工具清单](remaining-manifests/launchers2.json) |
| 采集端存储、邮件与工作流 | 三部分合计 7,769 → 7,758 行，超过 150 行的文件 18 → 1。余下为保留原字节的 SQL。包含邮件和工作流的早一批与此批重叠 | 存储与启动工具组合、邮件与工作流组合分别通过 4,718/4,718。[三部分清单](remaining-manifests/data-accepted.json) · [邮件与工作流清单](remaining-manifests/mailflow-accepted.json) |
| 通道、对象加密及服务 | 连同已计入的启动工具、邮件与工作流，组合净减 29 行，超过 150 行的文件减少 26 个 | 该组合通过 4,718/4,718。范围重叠，分组数字不能累加。[组合清单](remaining-manifests/core-safe.json) |
| 控制台网络客户端、类型和状态 | 已写入的 44 个生产路径合计 3,190 → 3,056 行，净减 134 行，6 个文件达到 150 行目标 | 单测 740/740，浏览器 44/44，类型、lint 和构建通过。类型来源的独立检查有单独清单。[生产清单](remaining-manifests/ui-net-stores.json) · [类型来源检查](remaining-manifests/ui-types-source-contract.json) |
| WinAgent 配置、后端、监控与 WSL 辅助模块 | 首个子集涉及 19 个路径，1,746 → 1,742 行，7 个文件达到 150 行目标 | 原生 Windows 1,697/1,697，WSL 1,693 通过、4 项平台跳过。[子集清单](remaining-manifests/win-compact-1.json) |
| 安装与交付 U | 安琳批准 W1 后写回 38 个生产路径，另有 5 个验收辅助路径。相对第二阶段的安装基线，13,326 → 13,306 行，净减 20 行，超过 150 行的文件 28 → 30。6 个新增 PowerShell 脚本无 BOM、所有字节均在 0–127，均纳入原有签名流程 | Windows、WSL 的 Python 套件分别保留基线的 24、12 项失败，Pester 保留 27 项失败，逐例结果一致。43 个生产 PowerShell 文件解析通过，355 个公开函数签名一致，ISCC 编译通过。中文 Win10 真机验收待做。[U 独立验证](remaining-manifests/verified-installer-u-independent.json) · [验收辅助路径](remaining-manifests/installer-u-gates.json) |

### 候选取舍与待批事项

- **控制台与 WinAgent。** 完整控制台候选 12,248 → 13,278 行，25 个超 150 行文件降为零，总代码量增加 1,030 行。完整 WinAgent 候选 11,737 → 11,992 行，仍有 2 个文件超过 150 行，总代码量增加 255 行。安琳已裁定放弃这两种增加总代码量的拆分。后续从重复逻辑和可删除的中间层继续净减。[候选统计](remaining-verification.json)
- **采集端运行差异。** 两个较早的组合运行出现原生 `SIGSEGV`，根因仍未确认。另有独立组合通过 4,718/4,718。范围更大的组合也曾通过 4,718/4,718，但后续差分发现旧总线入口的依赖注入失效，该候选未整体写回。[原生崩溃复核](remaining-manifests/native-signal-review.json) · [各轮验证](remaining-verification.json)
- **安装与交付历次取舍。** P 候选有 36 个新文件含 UTF-8 BOM，Q 候选有 33 个新文件未通过当时的 W1。先行写回的 R 子集涉及 16 个生产路径和 3 个验收辅助路径，安装范围 13,326 → 13,265 行，超过 150 行的文件 28 → 26。其后按安琳批准的 W1 实施 U。86 个原 G1 脚本及另由一致性检查覆盖的 5 个旧 `sfx-stub` 均保留 BOM。R 与 U 的数字均从第二阶段安装基线起算。[R 独立验证](remaining-manifests/verified-installer-r-independent.json) · [W1 与 M0-10 规格](../../docs/03-安装引导与自动化配置.md)
- **上游点名的五个文件。** 组织读取、采集配置、V2.2 收发、机构发布和应用编排的逐文件方案已交付，实施待安琳审批。推荐优先裁决微信目录异常响应的分类，以及超时后后台读取任务的归属与收尾。[五文件方案](UPSTREAM-FIVE-PLAN.md) · [五文件基线指纹](upstream-five-baseline.json)

### 较早的候选快照

安琳，五文件方案交付后其余范围以首批完成时的 140 个超限文件为基线，其中 5 个专门评审的文件保留审批。以下各候选存在独立或重叠的冻结阶段，不作累计通过数。

| 范围 | 基线→候选有效行 | 超限数 | 状态 |
|---|---:|---:|---|
| 本机开发启动工具 | 1,100 → 1,100 | 3 → 0 | 已写回，38 项原门及 21 项合成观察、3 个 Windows CLI 帮助入口通过 |
| WSL 环境和卷探测 | 684 → 683 | 3 → 0 | 候选，185 项定向通过，保留完整进程复验 |
| 存储、邮件、工作流 | 7,769 → 7,758 | 18 → 1 | 候选，17 个 Python 超限消除；SQL 原始字节不变、仍超限。恢复旧模板常量导出后 324 项通过；整套一次进程崩溃单列排查 |
| WinAgent | 11,737 → 12,096 | 19 → 2 | 候选；Windows 1697/1697，WSL 1693 通过 / 4 平台跳过。总行增长，2 个原生相关文件仍超限 |
| 控制台阶段四 | 12,248 → 13,091 | 25 → 0 | 候选；类型/样式/组件的合法拆分需要独立来源与浅渲染接缝。生产改动与质量门补丁分开存证 |
| 安装与交付 A | 13,326 → 13,407 | 28 → 26 | 候选；Windows ISCC 成功、Pester 与基线同27失败，Python 双系统新增1个来源合同失败；新Windows文件正文全ASCII |
| 对象密封与服务规范 | 325 → 307 | 2 → 0 | 候选；现有AES-GCM算法和封套保留，增加防御性格式等价验证 |

当前交付记录以主树哈希和已回读的清单为准，候选阶段不能当作已部署。原始样例不进入报告。[首批结论](IMPLEMENTATION.md) · [五文件建议](UPSTREAM-FIVE-PLAN.md) · [首批后超限清单](remaining-over150.tsv)
