# 最终修订源码独立终审

安琳，**源码整合建议 APPROVE，确认问题 0 项。** 相对最初审查的全部核心生产文件，最终有效行净减 **1,062**，并已确认多处重复实现由共同入口承接。上轮 LOW 对应的桌面启动模块简介已逐字恢复。未修改产品或验收门。

| 源码范围 | 文件数 | 有效行 | 物理行 | 空行 | >150 | >200 | >300 |
|---|---:|---:|---:|---:|---:|---:|---:|
| 初始 385 文件 | 385 | 75,351 | 89,555 | 8,228 | 145 | 112 | 76 |
| 上阶段 product-final | 612 | 75,277 | 90,240 | 8,949 | 131 | 94 | 17 |
| 修订前 overall-final | 511 | 74,296 | 89,155 | 8,844 | 198 | 137 | 19 |
| 本次 overall-finalized | 510 | 74,289 | 89,148 | 8,842 | 200 | 137 | 19 |

本次相对上阶段 612 文件净减 988 个有效行、1,092 个物理行。相对上一候选少一个文件、7 个有效行和 7 个物理行。相对初始净减 407 个物理行，空行增加 614。最终 151–200 行有 63 个文件，201–300 行有 118 个。拆分与合并使文件长度分布变化，仍有 19 个文件超过 300 行。

| 业务域 | 初始有效行 | 上阶段有效行 | 最终有效行 | 初始至最终净减 |
|---|---:|---:|---:|---:|
| 采集端 | 36,267 | 36,225 | 35,627 | 640 |
| 控制台 | 12,250 | 12,220 | 12,043 | 207 |
| 安装与交付 | 13,326 | 13,297 | 13,210 | 116 |
| WinAgent | 12,157 | 12,184 | 12,081 | 76 |
| 工具与内核构建 | 1,351 | 1,351 | 1,328 | 23 |

## 完整性与去重

- 独立遍历源码树，用与初始相同的词法计数口径复算。初始 385 个文件的 SHA-256 和有效行与逐文件审查表完全匹配，全部原路径仍在。相对 612 文件删除 105 项、新增 3 项；被删项在最早源码树不存在，也均未被 Git 跟踪。5 个受保护文件和原来的 6 份 SQL、20 份 JSON、3 份补丁与初始逐字节一致。最终冻结清单 SHA-256 为 `e517168cde23f1e40fee2d8e4852c9c3b00851e26bae200c3c8a489bd5481ff4`，510 个核心文件的路径与内容组合指纹为 `a7e4d708fb993bfc8c97ac0b91f9c17c1efefa65532c4e5a98a41f3b13ac7d5d`。
- 五处 SQLite 事务包装引用同一实现，原有两个相同的系统文件读取实现归并为一个。安装步骤 57 处共用同一状态变更与持久化入口，保留缺省参数的传递方式。包含至少三条语句的 Python 函数体按 AST 做精确去重，多余副本由初始 6 个、上阶段 4 个降至 2 个。Python 语法 token 从初始 457,051 降至 453,964，语句由 39,892 降至 39,417，分号由 150 降至 106。
- `build_tools.py` 的四个函数均有明确归属。`guest.build` 的函数体与此前 `build_guest` 相同，使用的 `guest.run` 正是原包装器传给它的函数。`prepare.merge_native`、`prepare.stock_electron` 和 `common.run_build` 的函数体 AST 完全相同；`guest` 和 `prepare` 引用的是同一个 `common.run_build` 对象。四个最新启动工具模块在禁止外部进程和网络连接的环境成功导入，移动的函数无未绑定的直接全局名。
- `installer/build/build.ps1` 的 SFX 配置文件名、起始脚本及允许配置键的成对选择代码与上阶段逐行一致。两组配置分别匹配，原有 official 存根拒绝入口和两处二进制检查仍在。此项为源码复核，未执行正式安装。
- 相对初始，Python 注释和文档串、UI 和 Windows 脚本等初始有变更语言的所有不同注释原文均保留。五处相同事务文档串随函数归并保留一处。相对上阶段，三个随合并消失的临时模块的简介分别作为行注释保留于 `scripts/local_e2e/launch.py:20`、`scripts/local_e2e/common.py:36`、`installer/rootfs/verify-wheels.py:41`。重复的 API 函数说明仍在现存入口。上轮 LOW 已关闭。

## 最新分发与验证范围

使用最新冻结源码的独立副本、现有本地依赖离线构建两个 wheel。两个产物包含采集端 210 个、WinAgent 57 个 Python 模块，267 个文件均与最新源字节一致。84 个已移除的分发模块无残留内部导入。PyInstaller 规格声明的 17 个内部 hiddenimport 均存在。采集入口、WinAgent 两个发布入口及三个本轮新增模块均从此次解包产物导入。两端服务、EXE 和现场业务均未启动。

初始、上阶段和本次最终源码分别运行 17 组合成观察。Store 中途失败回滚、身份变更拒绝、异步入库、查询、配置、监控、媒体去重、微信假 HTTP 和轮询退避、历史发布失败及重试等结果完全一致，三份 JSON 的 SHA-256 同为 `869956be19cfff3da5e54a9e1e49ea7b27dbedb556cf47e258c4803eaba7f652`。本结论只覆盖已列独立核查，最终综合测试及原生安装验收由主控单列。

## 最新超过 300 行的 19 个文件

与修订前相比，19 个路径完全相同，只有 `installer/build/build.ps1` 由 585 变为 591 行。

| 文件 | 有效行 | 当前保留内容或取舍 |
|---|---:|---|
| `winagent/src/qtrade_winagent/win/wechat.py` | 2,284 | 原生微信适配原件。先前拆分组净增 41 行，主文件仍达 1,652 行。 |
| `winagent/src/qtrade_winagent/wechat.py` | 1,324 | 微信会话互斥和清理原件。先前拆分组净增 17 行，主文件仍达 476 行。 |
| `src/qtrade_agent/app.py` | 1,238 | 上游待批的生命周期与依赖装配文件，原指纹保留。 |
| `installer/engine/run-step.ps1` | 1,046 | 保留原安装 CLI、步骤状态及退出结果；重复状态变更调用已合并。 |
| `installer/engine/qtrade-setup-engine.iss` | 947 | 安装向导、步骤回调和固定事件入口继续位于现有 Inno 所有者。 |
| `src/qtrade_agent/ossbox/xunjia_v22.py` | 847 | 上游待批的传输与发布编排，原指纹保留。 |
| `installer/build/build.ps1` | 591 | 构建校验、SFX 配置配对与签名前置保持同一构建入口。 |
| `src/qtrade_agent/ossbox/institution.py` | 561 | 上游待批的组织快照、工作台及账号绑定，原指纹保留。 |
| `installer/engine/modules/QTrade.Kernel.psm1` | 550 | 内核切换、失败回滚，兼顾 W1 对原非 ASCII 函数所有者的约束。 |
| `src/qtrade_agent/store/schema_agent.sql` | 549 | 建库与迁移所用原始 DDL 字节保持一致。 |
| `installer/engine/modules/QTrade.Wsl.psm1` | 538 | 既有 WSL 配置、还原及状态操作保持在稳定入口。 |
| `installer/signing/QTrade.Signing.psm1` | 522 | 签名规划和公开签名接口仍归既有模块。 |
| `installer/rootfs/profiles/device_profiles.json` | 521 | 保留设备模板顺序、构建路径及原始字节。 |
| `installer/engine/modules/QTrade.WeChat.psm1` | 490 | 旧版本判断、安装及备份恢复入口保持原模块所有权。 |
| `installer/engine/modules/QTrade.Native.psm1` | 371 | 固定位置系统函数及原非 ASCII 函数保留在原生模块。 |
| `installer/sfx-stub/qtrade-sfx.patch` | 324 | 既有 SFX 补丁固定基线与原始字节保持一致。 |
| `src/qtrade_agent/adapters/qidian/org.py` | 320 | 上游待批的组织目录接口，原指纹保留。 |
| `src/qtrade_agent/ossbox/institution_receiver.py` | 311 | 接收器保留传输与台账类，恢复逻辑仍由独立模块承接。 |
| `src/qtrade_agent/pool_calibrate.py` | 302 | 校准配置、建议数据类型合回实际使用它们的校准入口。 |

原始五件中的 `collector_settings.py` 同样已核对指纹，未超过 300 行。复算证据为 `inventory.json`；最新归并与说明文字复核为 `refinements.json`；发版导入、注释和行为证据分别为 `package.json`、`notes_quality.json`、三份 `seams-*.json`。
