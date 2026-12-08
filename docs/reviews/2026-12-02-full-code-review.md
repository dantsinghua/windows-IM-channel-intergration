# 2026-12-02 全量加严 code-review（S3 合并）

安琳，本报告是 2026-12-01/02 S3 全量加严 code-review 的正式汇总。八路独立只读评审完成后，总控裁定 F-15/F-16 张力，并对宣称已关的 21 HIGH + 4 保留门做抽样复核。本报告只合并分批结论与总控复核，不新增产品缺陷、不改产品代码。

分批原稿：`.codex/full-review-20261201-s3/R1-core.md` … `R8-tests.md`；总控抽样：`.codex/full-review-20261201-s3/controller-checks.md`。

## 0. 开头结论

**综合结论：APPROVE（相对 R6-126 的 21 项 HIGH 源码合同）。**

- **CRITICAL：0；仍开 HIGH：0。** S2 的 21 项 HIGH 在 HEAD `6c86d32` 上均可采信关闭（其中 **F-15 为部分关**，残留降 MEDIUM；**F-16 稳态已关**，历史补扫不计入该 HIGH）。
- **保留门 F-01/F-02/F-20/F-21：** 保持已关，本轮复证未翻案。
- **去重计数：CRITICAL 0 · HIGH 0 · MEDIUM 74 · LOW 39 = 113。**
- **可交付性：** 源码 HIGH 合同门可通过；制品有 1.0.10 内部候选但本轮未再解包对 HEAD；现场干净实装/续跑/升级回滚/真账号 **未验** —— **不得写成可上线**。

**相对 S2 一句话：** 21 项 HIGH 从全开收到清零，丢失链、安装续跑、控制台四门与企点稳态 shell 等硬门已收敛；剩余为 MEDIUM/LOW 债与现场门。

## 1. 基线与证据口径

### 1.1 基线

| 项 | 值 |
|---|---|
| 仓库 | `C:\Users\anlin\Desktop\work`，`main` |
| 评审对象 | HEAD `6c86d32865d55fa8ace0d559a3f5be9b9cb9450e`（工作树干净；相对 `origin/main` 领先 1，未 push） |
| 上一轮正式报告 | [2026-12-01-full-code-review.md](2026-12-01-full-code-review.md)（S2：REQUEST CHANGES；C0/H21） |
| 交付合同 | [2026-12-01-delivery-acceptance.md](2026-12-01-delivery-acceptance.md) + R6-126 |
| 交接 | HANDOFF 顶部 1.0.10 节 |
| 制品只读 | `C:\Users\anlin\qtrade-build\qtrade-high-candidate-20261201.BT8ebwqr\DELIVERY-VERIFICATION.md` |
| ProgramData | 开评/收工均不存在 |

### 1.2 分批范围

| 批次 | 范围 | 交卷计数（裁定前） |
|---|---|---|
| R1-core | 根模块、bus、workflow、account_service、capabilities | 0C/1H/15M/7L |
| R2-store-api | store、api | 0C/0H/11M/7L |
| R3-adapters | adapters、runtime | 0C/0H/11M/5L |
| R4-mail-ossbox | mail、ossbox | 0C/1H/9M/4L |
| R5-winagent | winagent | 0C/0H/10M/4L |
| R6-console | console | 0C/0H/9M/3L |
| R7-installer | installer、scripts | 0C/0H/4M/7L |
| R8-tests | 各测试树 | 0C/0H/5M/2L |

### 1.3 本轮边界

只读合并。允许定点 pytest 与 `/tmp` 探针。禁启服务、禁 EXE、禁写 ProgramData、禁 git 写。未跑命令不写成通过。

## 2. 张力裁定（必须）

### 2.1 F-15 → 部分关（残留降 MEDIUM）

- **合同主断点（读/备份在持写锁下仍可读已提交 WAL 快照；旧「整站读冻」）：已关。** 证据：`store/store.py:165-192`；总控探针 snap/backup OK；合同 `test_f15_*`。
- **残留（purge 事务内删文件；写连接/事件环同步读尖峰；解耦未尽）：MEDIUM。** 合并 R1 S3-R1-01 与 R2 S3-R2-01/11 为 **S3-F15-RES**，不得再计 HIGH。
- **不得采信：**「F-15 已完全无性能债」。**可采信：**「F-15 HIGH 合同主断点已关」。

### 2.2 F-16 → 稳态已关；历史补扫非同合同 HIGH

- **合同「已知表稳态增量一次 SQLite」：已关。** 证据：`maindb.py:211-227`；总控探针 168→一次批；合同 `test_f16_hot_*`。首次发现与稳态分别计数已在合同中预留。
- **历史补扫每轮 `tables()`（`history_publish.py:37` → `list_message_tables`/逐表 peer）：不在 F-16 HIGH 合同内**，记 **MEDIUM S3-R4-01**。R4 不得与 R3 稳态关闭结论各算一个 F-16 HIGH。
- 混合 extStr 每轮 3 shell、引用逐条 shell：保持 R3 **MEDIUM** 旁路，不重开 HIGH。

## 3. 去重合并与计数

### 3.1 计数表

| 来源 | CRITICAL | HIGH | MEDIUM | LOW | 合计 |
|---|---|---|---|---|---|
| 八路合计（含张力 HIGH） | 0 | 2 | 74 | 39 | 115 |
| F-15：HIGH→MEDIUM 后与 R2 残留并一 | | −1 | −1 | | −2 |
| F-16：R4 HIGH 移出仍开 HIGH（改 MEDIUM，已含） | | −1 | 0 | | −1 |
| **去重后** | **0** | **0** | **74** | **39** | **113** |

### 3.2 同根因合并

| 合并 ID | 来源 | 说明 |
|---|---|---|
| S3-F15-RES | S3-R1-01 ∪ S3-R2-01 ∪ S3-R2-11 | F-15 HIGH 关闭后的性能残留，计 1×MEDIUM |
| （F-16 稳态） | R3 已关；不与 S3-R4-01 并 HIGH | 历史补扫单独 MEDIUM |

## 4. 已关表（21 HIGH + 4 保留）

| 编号 | S2 时 | S3 总控 | 证据摘要 |
|---|---|---|---|
| F-01 | 已关 | **已关** | 保留名 + lan_remote + `_q`；R5 验收复跑 |
| F-02 | 已关 | **已关** | `sign.verify` 拒空；mail 定点抽样 |
| F-03 | 仍开 | **已关** | `rootfs_contents.rootfs_version`；无外层 version 可完成；Facts |
| F-04 | 仍开 | **已关** | attempt/proven/retryable/SIDE_EFFECT；Facts（未真中断，不降级） |
| F-05 | 仍开 | **已关** | `mail_pending_commands` + reload/重开 |
| F-06 | 仍开 | **已关** | 回执 `to_thread`；缺钥 defer |
| F-07 | 仍开 | **已关** | IMAP 暂态 `break` 不越水位 |
| F-08 | 仍开 | **已关** | 坏行隔离 + 会话水位同批提交 |
| F-09 | 仍开 | **已关** | 补历史与收帧分离；cancel 无迟到写 |
| F-10 | 仍开 | **已关** | 整组替换保留 runtime/他组 |
| F-11 | 仍开 | **已关** | 副本脱敏；重放不回填 |
| F-12 | 仍开 | **已关** | 续签失败保留未过期令牌 |
| F-13 | 仍开 | **已关** | 导出真实 CSV 字节经桌面桥 |
| F-14 | 仍开 | **已关** | probe 不吃旧 localStorage 目标 |
| F-15 | 仍开 | **部分关** | 读/备份快照已关；残留 MEDIUM |
| F-16 | 仍开 | **已关** | 稳态 168→1；历史放大≠本 HIGH |
| F-17 | 仍开 | **已关** | QQ 族查走 `ux_messages_ext` |
| F-18 | 仍开 | **已关** | 周期采样复用 + host hint 租约 |
| F-19 | 仍开 | **已关** | 离页停 message 积累 |
| F-20 | 已关 | **已关** | 无 PYTHONPATH collect 4948 |
| F-21 | 已关 | **已关** | Pester 发现期失败 EXIT 1 |
| F-22 | 仍开 | **已关** | 默认宿主隔离；残留逃逸 MEDIUM |
| S2-R5-01 | 仍开 | **已关** | LAN/内核需 elevated 凭据 |
| S2-R5-03 | 仍开 | **已关** | 读服务跨 poll；真失败≠ KEY_FAIL |
| S2-R8-02 | 仍开 | **已关** | runtime 冻结 zip 自给，不依赖 live peer |

**已关 HIGH 数：21（含 F-15 部分关按 HIGH 表关闭）。仍开 HIGH：无。**

## 5. 仍开 CRITICAL / HIGH 全表

本轮 **CRITICAL = 0**，**HIGH = 0**。无仍开 HIGH 行可列。

MEDIUM / LOW 以各批 `S3-R*` 为准；总控已合并的 F-15 残留见 **S3-F15-RES**。主要仍开簇（不升 HIGH）：

- 停机/恢复/webhook（R1：F-23～F-35 等）
- API 授权与忙等（R2：jobs/media、HMAC admin 等）
- 适配器并发与结果未知（R3：UI 发送期限、QQ 已写出超时等）
- 邮件/ossbox 边界与历史 `tables()`（R4）
- WinAgent PS 拼接、Vault 非原子写等（R5）
- 控制台门禁文案、WS/探测性能（R6）
- 安装器首启等待路径 RootfsVersion 收口不全（R7，修引入旁路 MEDIUM）
- 测试裸解释器逃逸、字面/skip 假绿（R8）

## 6. 相对 S2 收敛

| 维度 | S2 | S3 |
|---|---|---|
| 结论 | REQUEST CHANGES | **APPROVE（HIGH 源码合同）** |
| CRITICAL / HIGH | 0 / 21 | **0 / 0** |
| MEDIUM / LOW | 68 / 42 | 74 / 39 |
| 总量 | 131 | **113** |
| 丢失链 F-05～09 | 仍开 | **已关** |
| 安装 F-03/04 | 仍开 | **已关** |
| 控制台 F-12～14/19 | 仍开 | **已关** |
| 性能 F-15～18 | 仍开 | **F-16/17/18 已关；F-15 部分关** |
| 测试 F-22 / S2-R8-02 | 仍开 | **已关** |
| WinAgent S2-R5-01/03 | 仍开 | **已关** |

## 7. 可交付性三分

| 门 | 状态 | 说明 |
|---|---|---|
| **源码门** | **通过（HIGH 合同）** | 21 HIGH + 4 保留可采信；MEDIUM 债不阻塞本结论，但应排期 |
| **制品门** | **有候选、未本轮重核同源** | 1.0.10 EXE/清单/回归见 DELIVERY-VERIFICATION；自签 Authenticode `UnknownError`；现役未切 |
| **现场门** | **未验** | 独立 Windows 干净实装、中断续跑、升级/回滚、真实账号整链待做 |

## 8. 未覆盖与置信度

- **未覆盖：** Agent/WinAgent/installer/console 本轮未再跑全量执行（采信 HANDOFF/制品页历史全量数字时标明来源）；未真装中断；未真机 ADB/企点/微信；未对 EXE 再解包对 HEAD。
- **高置信：** F-15 主断点与 F-16 稳态（总控探针）；抽样 12+21 合同/保留相关 pytest；八路强制项合成叙述。
- **中置信：** F-04 无真实磁盘满中断；多数 MEDIUM 静态残留。
- **修引入关注（非 HIGH）：** R1 `ingest_batch_async` 未入 `run_blocking` 登记；R7 首启等待 RootfsVersion；R8 裸解释器逃逸。

## 9. 给安琳的执行摘要

R6-126 的 21 项 HIGH 在干净 HEAD 上已收束，S3 结论 **APPROVE（源码 HIGH 合同）**；去重 **113（0/0/74/39）**。F-15 读/备份冻结已关、尖峰残留 MEDIUM；F-16 只关稳态、历史 `tables()` 降 MEDIUM。出可上线结论前仍须过现场门，并处理 MEDIUM 债与签名信任链。
