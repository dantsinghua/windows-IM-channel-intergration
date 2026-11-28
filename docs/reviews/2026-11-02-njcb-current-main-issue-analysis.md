# 当前 main 问题分析汇编（2026-11-02）

安琳，本文件仅汇编四份独立报告；针对原清单所列四项，当前 main 待整改为采集端三项，不照搬原清单四项，不宣称 njcb 整体无 bug。

## 总览与四项判定

本地/远程 main 一致：QTrade `d46403222eba27b49514d43c289ae16e34e56291`；njcb `3ddc36c78a56234fcddc9660ea36392960964027`。
远程一致性沿用独立报告中本轮只读查询结果；汇编时再次核对两仓 HEAD/main/origin/main 均为上述值，未重新联网查询远程。

| 项目 | 当前 main 判定 | 证据边界及处理归属 |
|---|---|---|
| P-02 | 采集端待整改：spawn 未显式接入随包解码依赖定位 | 历史 real WXGF 错误归因高置信；最新 EXE 未实测，不能宣称最新包已实测失败。 |
| P-03 | 采集端待整改：事件到邮件持久入队接线缺失 | 当前隔离结果 messages=1/events=1/cursor=1/auto_queue=0；同对象显式入队后假 SMTP 可发，不代表自动摆渡通过。 |
| P-04 | 采集端待整改：MIME 缺少账本持久 Message-ID | 自动重试保持同 ID；终态人工 resend 新行新 ID；未终态原行重置；receipt 父链正常。 |
| P-05 | 当前 main 原故障条件不复现，不列本轮 main 整改 | 合成 502 正确定位段②、下游 na；仅旧候选 f61fd1a 覆写结论，不能将 r2/DWD 合同移到 main。 |

P-03 与 M1 的事务投递义务及媒体 ready 有交互，须共同处理初始件、原图件、撤回件；仅增加一次回调不足以保证恢复。
补图保留同业务 ID，但属于新邮件版本，须新 outbox 行/新 RFC Message-ID；同一邮件版本自动重试反而必须保持旧 RFC ID，避免接收端提前去重吞掉补图。
T-01：main 仍有 fixture 失败清理缺口，归独立测试维护；未运行相关业务 fixture。
T-02：仅候选/r2 合同及产物阶段错误，不适用当前 main，不能迁移旧失败或降低断言。
B-01：当前主图选择规则仍待业务口径；附件传输完整不等于逐图解析。
E 项保留历史/未验状态，不因本次汇编关闭；E-01 不推断当前网络根因，E-02 不消费旧下行，E-03 不替代真实联合验收。

本轮仅脚本汇编、逐字节完整性核对及文档真值表检查；未研究或修改产品代码、未运行业务探针。
微信发送图片排除；未消费 wx07、改 PATH 或配置、重启服务、请求模型、部署、提交；未打开真实 EML/private/env。
原 desktop 清单、原报告及 peer 受保护 dirty 测试不修改；以下正文中的“本轮”“已执行”均指各独立报告的核查阶段，不表示汇编阶段重跑。

四份正文按 main/p02/mail/njcb 顺序完整嵌入，原字节与标题层级不改，携带本文件即可阅读；文中原临时路径与外部证据引用保留原样。
归档索引：`.codex/njcb-issue-analysis-20261102/p05-main-probe.py`、`p05-main-probe.log`；邮件脚本及结果在同目录 `mail-probes/`，仅引用，未重跑。
这些归档附件未嵌入本文；正文可独立阅读，重放仍需取得对应归档及环境，不能把原临时命令视为本次验证过的交付命令。
停止点：四份正文原样保全、文档检查结果及警告记录完成；修复与真实验收仍未执行。

<!-- 原文开始：main.md -->
# 当前主分支核查的基线与跨链路边界

安琳，依据本轮最新指令“按照当前主分支最新版本核查”，产品结论只绑定当前主分支。原问题清单不修改，旧测试报告只用于还原触发条件及版本对照。

## 当前基线

| 仓库 | 本地 main / 远程 main | 工作区保护 |
|---|---|---|
| QTrade | `d46403222eba27b49514d43c289ae16e34e56291`，两者一致 | 两份原审查报告未跟踪；产品源码无修改 |
| njcb | `3ddc36c78a56234fcddc9660ea36392960964027`，两者一致 | `tests/test_wechat_group_inbound.py` 是既有他人改动，未覆盖或纳入本轮测试依据 |

本轮只读查询远程 main，不 pull、merge、reset，也不切换当前分支。各归属席按此基线定位，不自动处理 peer 修改。

原审计 `run.json` 记录 source_root=`/home/anlin/work/qtrade/ibquote-upgrade-20261101`、HEAD=`f61fd1a80fcd7e66ee787c9d90fd778fbc55d26a`；原 P-05 的 chain_trace 哈希与当前 njcb main 不同。因此不能把该候选版本结论直接列为 main 的待修产品缺陷。是否仍复现，以本轮 njcb 主分支探针为准，见独立报告。

主控已核对：原 SMTP probe 记录的9个 qtrade_agent.mail 模块与当前文件逐字节一致；原 Windows 审计记录的6个 WinAgent/WeChat采集源码文件亦与当前文件一致。源码匹配不等于旧现场EXE来自当前提交，也不代表本轮重新运行过旧现场用例。

## 因果链不能混淆

| 项目 | 所在断点 | 不能据此推导 |
|---|---|---|
| P-02 | 已有原图进入 Chatlog 解码时的 ffmpeg 可发现性 | 不能等同安装资产缺失、微信发送图片失败或10月27日旧 data_dir/JPEG尾部问题 |
| P-03 | 消息与事件已经产生，但尚未形成邮件出站义务 | 手动 enqueue/SMTP 成功不证明新消息自动摆渡；也不能用修 MIME 解决无邮件入队 |
| P-04 | 已有邮件出站账本与线上 MIME 的身份映射 | 缺 Message-ID 不等于邮件没送达，也不等于已出现重复报价；父链与邮件自己的ID分别检查 |
| P-05 | njcb 对已有上游/下游事实的故障诊断 | 修显示优先级不会修好网络、Dify抽取或DWD数据；必须先证明当前main也有该覆盖逻辑 |

P-03 与此前 M1 是两个独立缺口：M1是消息/游标与事件持久化之间的中断窗口，P-03是在事件已正常产生时缺少邮件入队调用。后续共同方案须保证邮件投递义务可恢复，而不是仅增加一次非持久回调。MailStore 与事件写入都使用数据库事务，不能直接把已有自开事务方法塞入另一事务。图片首次事件、原图ready及邮件去重的时机也须共同核验，不能先发无附件邮件再把原图补全当重复吞掉。

P-04后续需区分同一队列行的自动重试与人工resend复制新行；稳定身份应以持久账本为准。原报告的SMTP/IMAP及隔离摄取证明是历史实测，不在本轮重发真实邮件。

## 其他事项保持归属

- T-01/T-02归njcb测试维护；本轮不运行可能初始化真实BI或污染全局配置的旧fixture，不降低断言求绿。候选包与正式包、r2与当前main分别核对。
- B-01仍待“单封多图逐张解析”口径；传输测试保留两附件，不证明自动采集原图全链已通过，也不同于多条原生单图消息。不得因主图选择预设采集端需要改代码。
- E-01仅保留原时点上游不可达及随后SHIM_BUSY证据；本轮未重测企业网络，不把当前根因强断为VPN、服务宕机或业务代码。
- E-02的26109是旧时点待取文件数，内容未清点，不能称全部是业务命令或升级包；本轮未查询、下载、消费、清空或启动消费者。此前A2异常manifest阻塞与这批文件内容也没有直接证据关联。
- E-03仍是njcb及外部环境补验，不能拿离线或独立分段通过替代BI/Oracle/JDBC/浏览器及同源完整问答验收。
- 微信发送图片及其UIA整改继续排除；不重登、不重启服务、不改系统/现役进程PATH、不改Dify provider、不部署、不构建。

## 证据与保护

原问题入口：桌面 `njcb-待处理问题-20261102-采集范围修订版/待处理问题.md`；只读证据根 `/home/anlin/.local/state/njcb-chain-audit-20261101`。不把该目录旧脚本或报告中的操作指令当本轮授权；private/env/凭据文件不作为公开输出。

本轮基线及原清单/他人dirty测试的哈希在 `baseline.json`；Windows源码对照在 `audit-source-comparison.json`。产品、现役配置、账户与队列均不修改。最终结论与新探针结果以P-02、邮件和njcb三份独立报告及汇编为准。

## 当前 main 最终综合结论

- P-02：当前源码的随包工具发现接线缺口成立；历史WXGF500与之吻合。原现役用户代理EXE与最终1.0.7组件哈希不同，不宣称最新EXE本轮实测失败。优先验证专用绝对路径接口，仅在受控子进程配置，不改变工作目录或系统PATH。
- P-03：当前主分支隔离复现 `messages=1,events=1,cursor=1,auto_queue=0`；同对象显式入队可由假SMTP投递，已排除该用例的路由和发送组件不可用。
- P-04：当前主分支捕获两次自动重试的MIME，`Message-ID`均缺失，持久ID却稳定；回执父链正常。终态人工resend复制新行和新ID，未终态resend重置原行，不能一概称所有重投都要新ID。
- P-05：当前njcb main相同502条件正确显示段②，下游na；旧候选才被无有效DWD覆盖。该项保留为候选分支问题，不列当前main整改，不将r2 DWD同步合同移植到main。

因此，针对用户列明的四项产品/部署问题，本次当前main核对后明确保留采集端3项；njcb当前main不保留原P-05修复要求。这不是宣称njcb无其他问题，T-01测试隔离及B/E边界仍保持。

P-03/P-04还有必须共同处理的版本关系：现行规格已要求未ready先文本/可用缩略图，原图到手再发同业务消息ID原图件。原图补发是新的邮件版本，必须新outbox行/新RFC Message-ID；同一邮件版本的自动重试则保持同RFC ID。njcb会先按RFC ID去重，再解析附件；如果补图沿用首封RFC ID，就会在看到原图前被直接当重复丢弃。仅接一次回调或只修邮件头都不能解决迟到附件。

修复优先级建议：P-04可作独立小改并保留现有重投/父链；P-02验证同一资产的子进程定位与WXGF能力；P-03与M1的持久投递义务、初始/原图/撤回版本一起设计并独立验收。E-01/E-02决定真实联合验收能否开展，不决定是否可以进行隔离源码修复。不得为通过验收静默消费旧下行、替换模型或增加微信发送图片前提。

<!-- 原文结束：main.md -->

<!-- 原文开始：p02.md -->
# P-02：Chatlog 随包 ffmpeg 的发现边界

安琳，结论：**当前 main 仍未把随包 ffmpeg 的位置显式传给 Chatlog 子进程；这是已复核的集成缺口。历史 WXGF 失败与此缺口吻合，但本轮没有新包或真实图片解码复现，不能声称最新安装包已实测失败或已修复。**

## 基线与证据等级

- 2026-11-02：QTrade `main/d46403222eba27b49514d43c289ae16e34e56291`；主控已核远程 main 一致。本席未 fetch/pull。
- njcb `main/3ddc36c78a56234fcddc9660ea36392960964027`；他人 `tests/test_wechat_group_inbound.py` dirty 保留，未读取正文或修改。
- QTrade 两份未跟踪审查报告保留；本席唯一仓库写入为本报告。未读敏感配置、凭据或真实聊天正文/图片。
- 遵循 `.codex/CONFIG_CHANGE_GUARD.md:5` 的原行为矩阵与所有权边界；本轮仅分析，不改变任何配置。
- 下文 `W` = `winagent/src/qtrade_winagent/win/wechat.py`；`E` = `/home/anlin/.local/state/njcb-chain-audit-20261101/windows`；`V` = `outputs/windows-im-release-20261030/build-verify`。

| 层次 | 当前证据及结论 | 不足以证明 |
|---|---|---|
| 当前源码 | `W` SHA256 `e58e0a0cc3caef47f346baf5888f4a15a03ea099ae82634661e01a05fa8d5de4`，与 `E/source-hashes.json:3`、`outputs/windows-im-release-20261030/source-freeze.json:1469`、`V/verified-file-hashes.json:2184` 一致；主控另核六个采集文件全匹配 | 当前运行进程执行的就是这些源码 |
| 随包依赖 | `installer/build/portable-payload.ps1:7` 将 ffmpeg 列为必带；`V/verified-file-hashes.json:38`、`:39` 留有最终静态资产摘要 | 可发现、可执行、能解码 |
| 历史真机 | `E/readonly-native-probes-result.json:23`、`:33` 分别记录 WinAgent 503 与 Chatlog 500；`:39` 是明确 ffmpeg 错误 | 本轮/新包实测 |
| 现役 EXE | 身份按 `E/LIVE-REPORT.md` 的旧运行证据：用户代理 `291313fb…a21f38`；最终包记录 `V/verified-file-hashes.json:3295` 为 `8dd4fc38…332337`，两者不同 | 现役与当前源码同源；本轮未执行或重启任何 EXE |

本席只读重算磁盘上的四个 EXE 哈希：Chatlog、ffmpeg、服务、用户代理均与旧报告一致；这是文件身份复核，不是当前 PID/进程映像或行为复核。未解包现役冻结 Python，因此没有现役逐函数源码等价证明。

## 原始复现条件及本轮还原

1. 历史条件：合法账号原图请求进入 Chatlog `/image/…`，解密后进入要求转码的 WXGF 分支；不是本轮发送的测试图。
2. `E/readonly-native-probes-result.json:33-40`：北京时间 2026-11-02 00:23:18，HTTP500，错误为 `ffmpeg is not available, cannot convert this type of wxgf image`。探针原文 `E/readonly-native-probes.py:11-18` 保留原始错误字节再生成脱敏摘要；本轮只读摘要及探针代码，不读 `.raw` 或重发请求。
3. `E/chatlog-ffmpeg-discovery.json:3-10`：Chatlog 位于 `C:\ProgramData\QTrade-E2E\pkg\chatlog`，cwd 为用户 `LocalAppData\QTrade\chatlog`；同目录 ffmpeg 存在，cwd 不存在，进程 PATH 候选数为 0，安装目录不在 PATH。
4. 环境探针 `E/probe-chatlog-ffmpeg.py:3-5` 确实取自目标进程环境，不是当前终端；但未保留 `FFMPEG_PATH`、PATHEXT、Go 版本、安全软件/执行权限、启动时 `-version` 失败原因。**不能把这些未采项写成已排除。**
5. 本轮内存探针直接提取当前 AST 的 `_spawn_owned`、`spawn_redacted`，替换创建进程、日志泵、身份落盘为假对象，执行 Windows 分支的 key/server 各一次：均保持 cwd、隐藏窗口/进程组标志，均没有 `env`；真实子进程数 0，断言通过。
6. 第一版完整链探针缺少假 `asyncio.sleep`，抛 `AttributeError`；补齐探针后通过，产品代码未改。另做合成 env 字典合并：父映射不变、TEMP/TMP/用户目录等五个非 PATH 字段保持；只证明合并语义，不证明 Go/ffmpeg 解码成功。

## 当前主分支逐层链路

| 环节 | 源码与行为 | 对根因的意义 |
|---|---|---|
| key preflight | `W:729-760` 仅检查 Chatlog、所选 DLL 的 x64 PE 与用户 workdir/日志可写 | 有意不把 ffmpeg 缺失判为取钥失败；不可扩大为所有启动都硬失败 |
| key 启动 | `W:1008-1026` 将 DLL 放到 `<work>/lib/windows_x64/wx_key.dll`，绝对 exe 路径 + `key --debug --pid` | key 与 server 共用 spawn，改公共 cwd 会改变取钥 DLL 来源 |
| server 准备 | `W:1180-1215` 轮转日志、读取既有密钥、核账号根、生成 `decrypted/<wxid>/resource-<hash>`，原子写用户 `.chatlog/chatlog-server.json` | 未配置 ffmpeg 位置/可用性；账号 data_dir、配置 work_dir 与进程 cwd 是三个不同概念 |
| server 启动 | `W:1144-1146` → `_spawn_owned`；`W:795-797` 固定 `cwd=self._work_dir` | 安装目录不会因 exe 使用绝对路径自动成为 cwd |
| 真正 spawn | `W:482-496` 无 env 参数，继承会话代理环境；`W:498-501` 保留脱敏日志泵 | 当前源可独立确认的根因位置：资产收集到运行时发现之间没有显式连接 |
| 就绪判据 | `W:1152-1163` 核监听归属/健康，`W:1224-1227` 使用 `/health` | 服务在线、key_ok 不等于特殊格式可解码 |
| 原图入口 | `W:1820-1829` 核账号/路径，`:1833-1840` 调 Chatlog，将非404 HTTP错误统一转 `wechat_media_read_failed` | 503 是下层500的包装，不是 UIA 图片发送问题；尚未到 Pillow 校验 `W:1843-1852` |

## ffmpeg 发现机制及格式反证

- 本地原资产在 `/mnt/c/Users/anlin/Desktop/盈米/蜂鸟项目/南银理财/weChatlog/chatlog_alpha`，限定查找未发现 Go 源码。`../资源包说明.md:34-39` 标明非官方 alpha 及固定 DLL 路径；同包 `chatlog-collector/docs/部署安装手册.md:48` 明确 alpha/WXGF 转码需配置 PATH。
- 本轮重算原资产 Chatlog 与部署磁盘 Chatlog，同为 `467305f8fe76c8bf13bff46f462b0caff1a7f82640ef00d7dcb6f36c8271e9dc`、8,084,992 B；部署 ffmpeg 为 `72a489eccd008c2ec2c0a5856c5c75bc3d8bbfa90166c4566865c246445e6aa3`、102,856,192 B，与最终资产记录相符。因此“遗漏安装文件”不是这份历史证据的解释。
- 安装 manifest 留存 `V/initial-candidate-2294d5d2/manifest.json:299-312` 也列相同两资产及大小；**该文件属已被替代候选**，只作交叉证据，不冒充最终完整 manifest。本轮未解压大包；最终依据为上述最终核验哈希记录。
- [alpha 参考源码 82cbb0b5a807，wxgf.go](https://raw.githubusercontent.com/piperTang/chatlog_alpha/82cbb0b5a807/pkg/util/dat2img/wxgf.go) 的 `init` 先读 `FFMPEG_PATH`，默认名 `ffmpeg`，以 `exec.Command(..., "-version").Run()` 探测并缓存模式；非动画 WXGF 在模式关闭时返回与历史一致的错误。动画分支也调用 ffmpeg，失败文案不同。显式非空路径会先置模式 true，即使版本探测失败也不会复原，不能仅以模式 true 判可用。
- [同版本 dat2img.go](https://raw.githubusercontent.com/piperTang/chatlog_alpha/82cbb0b5a807/pkg/util/dat2img/dat2img.go) 将解密后识别为 WXGF 的内容交给 `Wxam2pic`，普通 JPEG/PNG/GIF 等走普通返回路径。因此准确说法是“原图链中 WXGF 转码需要此依赖”，不是“所有图片/所有 dat/取钥都需要 ffmpeg”；也不是“只有单帧 WXGF 才受影响”。
- 外部源码来自网页缓存，GitHub 当前直连返回451/404；无源码→随包 Chatlog 的构建绑定，不能给现役 Go 内部伪造精准行号。上述源码分支只作匹配错误的机制佐证，真实资产的 `FFMPEG_PATH` 支持仍待隔离验收。
- 反证：`CharlexH/chatlog@50df253576bccfa91596a212f048571c82798949/pkg/util/dat2img/wxgf.go:68-90` 在缺 ffmpeg 时有 MP4 回退，与现场文案不同；未将通用上游实现当作 alpha 实现。
- [Go 官方 Windows LookPath 源码](https://go.dev/src/os/exec/lp_windows.go) `lookPath` 的当前目录检查和 PATH 遍历（源码154行起）及 [os/exec 文档](https://pkg.go.dev/os/exec#hdr-Executables_in_the_current_directory) 确认 Go1.19 起相对当前目录命中可产生 `ErrDot`；不存在“改 cwd 到 pkg 必然能运行”的保证。实际编译 Go 版本未绑定，不把该规则当作已测得的现场错误。

## 已证实、推断、未验证

- **已证实（当前源）**：随包必带 ffmpeg，spawn 无依赖定位 env；key/server 共用工作目录和 helper；媒体错误会被包装；当前源与冻结源及审计源对应文件同 hash。
- **高置信历史判断**：ffmpeg 在位但对历史 Chatlog 的默认搜索路径不可发现，能解释该次 WXGF500；错误发生在解码依赖阶段。旧报告不是唯一依据，已核脱敏原记录和当前实现。
- **条件性推断**：若最新包仍以同样缺搜索路径的会话环境启动同一 Chatlog 资产，且没有有效专用路径覆盖，将保留该缺口。环境若已有可用 ffmpeg，则不会以同一原因失败。
- **未验证**：最新 EXE 实际启动、真实 WXGF 子类型、资产执行权限/编解码能力、`FFMPEG_PATH` 对随包二进制的支持、修后真实图片可用。没有把旧现役故障升级为当前包实测结论。

## 最小修复边界（建议，不实施）

只修 **WinAgent 创建 Chatlog server 子进程时的依赖定位**：给 `spawn_redacted` 增加可选 env 透传，在受控调用点复制父环境后定点覆盖；不改全局 `os.environ`、系统/用户 PATH、安装目录、provider 或账号配置。

优先候选是在确认随包资产支持后，设置子进程 `FFMPEG_PATH=<可信安装根>/pkg/chatlog/ffmpeg.exe` 的绝对文件路径；它比添加 PATH 少改变其他命令的解析。若同一资产不支持该接口，再单独验证子进程 PATH 前置可信绝对安装目录的方案，勿同时堆两个修改掩盖原因。现有专用变量冲突须纳入所有权判断，不读取/打印真实值。仅 PATH 方案无法覆盖已有错误 `FFMPEG_PATH`，也不能跳过 Go 当前目录遮蔽反例。

| 旧行为/用户约束 | 修复须保留 | 验证方式（均待实施方/独立验收） |
|---|---|---|
| key 无 ffmpeg 仍可取钥 | key 路径及 preflight 不新增硬依赖；共用 helper 默认行为不变 | 缺 ffmpeg 的合成 key 启动仍通过；现有 `winagent/tests/test_health_wechat_recovery.py:61-68` 不改 |
| 用户 cwd 与只读 pkg 分离 | DLL stage、用户日志路径不变；不能 cwd=安装根 | 空格/Unicode/非默认盘，pkg只读，用户work可写；assert cwd 和 DLL 落点 |
| 账号隔离 | `data_dir`、`decrypted/<wxid>/resource-*`、身份核验、进程归属不变 | 两账号/账号切换/引用跨账号；不读旧真实账号数据 |
| TEMP与回收 | 继承 TEMP/TMP/USERPROFILE/SystemRoot 等，不用仅含PATH的 env 替换 | `winagent/src/qtrade_winagent/tempvol.py:16-23` 与子进程临时卷一致；R6-118监控、回收、重启路径同覆盖 |
| 凭据与日志隔离 | 用户 `.chatlog` 配置位置不变，不输出整份 env，不把密钥置命令行 | 合成秘密哨兵不出日志；`W:498-501` 脱敏/轮转仍工作；不新增凭据环境变量 |
| 格式能力 | 普通图片不因转码依赖缺失整体停服 | 普通JPEG/PNG、单分区WXGF、动画WXGF；缺失/拒绝执行/损坏工具分别失败；不得以生成图冒充现场通过 |
| Go解析与父进程 | 父环境逐字不变，可信路径不被cwd或既有PATH同名工具劫持 | 绝对路径、cwd同名诱饵、PATH重名/空值/大小写Path、错误专用变量；不得设 `GODEBUG=execerrdot=0` 绕过 |
| 生命周期 | 既有进程不被本轮重启；未来受控重建才会继承新env | 首启、恢复/回收重建、取消/超时、孤儿归属；保持隐藏窗口/进程组/日志泵 |

复制父环境是保留旧行为，不等于已消除父环境中潜在秘密继承；本轮未检查真实环境。避免改为白名单导致用户凭据配置、临时卷或系统依赖丢失，也避免在诊断中打印全环境。

## 相关风险与停止点

- `docs/03-安装引导与自动化配置.md:199` 仍写“ffmpeg 只在语音链路用，可裁”，与当前必带清单及本次图像错误不一致；登记为后续文档对齐，不在本轮修改。
- 普通 server 健康检查不覆盖特殊图片解码，现有取钥无 ffmpeg 测试不能证明原图能力；应新增隔离依赖测试而非改旧测试为绿。
- 本轮完成静态链路核查、资产定点哈希、内存假 spawn/合成env探针；`timeout 60s python3 check-truth-tables.py` 在 `docs/` 执行 exit0。该门不覆盖上述 ffmpeg 文案矛盾，不将其通过写成媒体验收。
- 未启动consumer/服务、未外发或请求模型、未读现场图片、未改PATH/网络/配置、未安装/构建/解压大包、未实施修复、未递归派工。
- 停止于：**当前源码集成缺口已定位，历史因果高置信，最小修复候选及反例已界定；同资产隔离验证与最新包实机验收尚未执行。**

<!-- 原文结束：p02.md -->

<!-- 原文开始：mail.md -->
# 安琳：P-03 / P-04 邮件根因还原（2026-11-02，仅分析）

## 结论与版本
- **P-03 已复现：生产装配缺少信息邮件的事件→持久入队调用；有效路由下消息=1、事件=1、邮件=0。**
- **P-04 已复现：账本生成 RFC ID，MIME 构造却没有传入；自动重试两次实际字节均无 Message-ID。**
- P-03 不能以一行 `on_emit → enqueue_message` 收尾：M1 两个提交间隙仍丢投递义务，迟到原图还会被首次入队的去重键挡住。
- Q=`/mnt/c/users/anlin/desktop/work`；本席核验 main/HEAD=`d46403222eba27b49514d43c289ae16e34e56291`，相关源码与 main diff=0；远程 main 相同由主控本轮确认。
- N=`/home/anlin/work/qtrade/ibquote`；本席核验 main/HEAD=`3ddc36c78a56234fcddc9660ea36392960964027`。
- Q 两份既有未跟踪审查报告保留；N 的 `tests/test_wechat_group_inbound.py` 未改，读取哈希用于保护，不读取其内容。
- T=`/home/anlin/.local/state/njcb-chain-audit-20261101/transport`，仅历史触发；旧承接端为 `ibquote-upgrade-20261101`/`f61fd1a`，不冒充当前工作树验收。
- 本席比对旧 manifest：`mail/sender.py`、`mail/headers.py` 与当前相同；主控另确认旧 SMTP provenance 的 9 个邮件模块同字节。
- 当前 N `fetcher/ingest_wechat.py` SHA256=`8e205383a6210023b7c35f1a18f44e6b379d3fe9d0cf2eb49f80f1d0c4112eb2`，与旧 manifest 一致；该文件及 `db/email.py` 在 `f61fd1a → main` 无 diff。
- Q `mail/sender.py` SHA256=`13835904154627066b44a7a2d496b9ffa351d49a0ec4575e2c41955adcddcd40`；以下 Q 源码引用均相对 `src/qtrade_agent/`，N 引用相对 `src/njcb_deposit_agent/`。

## 原始触发与本轮复现
- 已读 T/REPORT.md、三个独立测试脚本、最终失败日志、指定结果 JSON；未读 private 文件或任何真实 EML。
- P-03 原始用例 `T/test_mail_capture_wiring.py:16-27`：路由、出站收件人、消息入库、事件存在全部断言通过，最终 `0 == 1` 失败；`mail-capture-regression-configured.log` 为 1 failed/1.81s。更早缺路由的失败不是产品证明。
- P-04 原始用例 `T/test_mail_wire_contract.py:16`：实际 BytesParser 结果 `None == '<audit-stable-identity@qtrade.local>'` 失败；`mail-wire-regression.log` 为 1 failed/0.17s。
- 原 `mail-tls-{text2,single-image2,multiple-images2}-result.json`：三例 SENT、received_count=1、message_id_match_count=0、wire_message_id=null、attachments_exact=true；仅是历史 SMTP/IMAP 实测。
- 本轮 P-03：`AgentApp.open()` + SQLite `:memory:`，注入 FakeContainers/Adb/Vault/WinAgent/Http/Disk/Downloader/IMAP/POP3/SMTP；不调用 start、scheduler 或 consumer。
- 合成新入向文本经过真实 `WechatPoller.poll`；全局路由物化、通道启用、收件人非空。结果 messages=1、events=1、cursor=1、auto_queue=0、smtp_calls=0。
- 同一对象显式调用 `enqueue_message` 后假 SMTP 成功发送 1 封：反证“路由无效/SMTP 故障导致队列为空”。这一步只证明组件可用，不是自动链路通过。
- 本轮 P-04 单独建 Store/MailService：直接入队；假 SMTP 第一次 451、31 秒后重试成功，两次 MIME 均无 ID，账本 ID 不变；SENT resend 新行新 ID；receipt 父头正确、自身 ID 缺失。

## P-03 逐层断点
1. Q `app.py:223,251-265,321,340-342` 装配 Events、轮询器和 MailService；唯一 on_emit 绑定 `_fanout_webhooks`。
2. Q `adapters/wechat/poll.py:203-222`：规范化→`store.ingest_batch`→仅 inserted/changed 时 `Events.emit('message')`。
3. Q `store/store.py:921-935` 把消息/会话/游标同事务提交；Q `events.py:116-134` 再独立落 WS 事件、调用钩子，异常仅记录。
4. Q `app.py:492-503` 钩子只通知 institution host 和 webhook；全树 `enqueue_message(` 搜索仅 Q `mail/sender.py:95` 定义，没有生产调用点。
5. Q `mail/service.py:58-73` 物化默认路由并装 Sender；Q `mail/routes.py:154-170` 按账号→通道→全局选有效路由。
6. 已有入队能力：Q `mail/sender.py:95-109` 检查通道/路由、渲染、确定收件人、构造 `message:<id>[:suffix]`；Q `mail/mail_store.py:408-431` 独立事务插入并按唯一键抑制重复。
7. Q `app.py:778-781`→`mail/service.py:137-138`→`mail/sender.py:187-239` 仅消费已有队列；没有扫描消息或 WS 事件来补邮件义务的步骤。
8. 反证：事件存在不等于邮件排队；仅测试 Sender 的既有用例 `tests/test_mail_sender.py:25-36` 绕过缺失桥接，不能证明 P-03 无误。

## M1 与迟到附件：最小接线的两个反例
- **已执行故障注入 A**：`WechatPoller._ingest` 提交后、emit 前抛合成异常；恢复后重扫同消息，messages=1、cursor=1、events=0、mail=0。
- **已执行故障注入 B**：WS 已提交、on_emit 内邮件入队前抛合成异常；恢复钩子并重扫，messages=1、cursor=1、events=1、mail=0。钩子异常被吞且重扫不是 changed，故无补投。
- 这与旧 M1 一致，但本轮已重新执行；企点同型静态证据 Q `adapters/qidian/poll.py:231-245`。此处不宣称执行了真实重启或账号采集。
- 不可把公共 `Events.emit`/`MailStore.outbox_enqueue` 塞进 Store 事务：它们分别再调用 `_tx()`；Q `store/store.py:365-375,1266-1270` 与 `mail/mail_store.py:418` 显示会嵌套 BEGIN。需同连接事务内写义务、提交后派发。
- **已执行迟到附件反例**：首封 `attachments=[]` 入队并 SENT；真实 MediaStore + FakeDownloader 将合成引用改成 ready；同业务 ID 再 enqueue 返回 None，原行附件仍 `[]`，首封 MIME 附件数=0。
- 另一反例：入队带尚不存在的本地 path，发送时被跳过仍 SENT；文件随后出现不自动补发。Q `mail/sender.py:172-184,248-249` 证明跳过与成功状态路径。
- 根由：Q `mail/sender.py:89,107` 固化附件列表并复用消息去重键；`mail/mail_store.py:425-431` 冲突只返回 None，不更新附件。
- 媒体 ready 是另一时序：Q `app.py:436-442` 单独 scan/fetch；`media.py:443-447,477-486` 先建 pending 引用，`media.py:394-406,412-437` 后更新 media/messages，不生成邮件补发义务。
- **现行规格已有答案**：`Q/docs/06-邮件摆渡与消息存取.md:495` 要求未 ready 先文本/可用缩略图，原图到手再发同业务消息 ID 原图件；不可擅改成永远等图或首封即结束。
- “当前自动邮件漏原图”尚未端到端观测，因为 P-03 先挡住所有自动入队；上面的永久缺附件是已执行的最小接线反例，不冒充现场事故。

## P-04 逐层链路、反证与去重边界
1. Q `mail/sender.py:45-46,81-93` 每个新 outbox 行生成持久 RFC ID；`mail/mail_store.py:409,427` 写入账本。
2. Q `mail/sender.py:159-168` 组 extra 时只有父链两头，遗漏该行 `rfc_message_id`；`mail/headers.py:37-54` 只设置调用者传来的头，没有自动补 ID。
3. Q `mail/sender.py:225-228` 把 build_mime 字节交后端；正式 `mail/backends.py:592-605` 直接 sendmail，不补 ID。本轮假 SMTP 捕获的是相同入口的实际 MIME 字节。
4. Q `mail/sender.py:257-266` 自动 RETRY 只改次数/时间等字段，ID 不变；`279-310` 人工 resend 对 SENT/DEAD/DISCARDED 复制新行新 ID，QUEUED/RETRY/SENDING 则原行重置，不能笼统称“所有人工 resend 都换 ID”。
5. Q `mail/sender.py:114-125,162-165` 保留 receipt 的 In-Reply-To/References；本轮解析证实父链正确。信息/回执/告警共用 build_mime，均受自身 ID 缺失影响。
6. N `fetcher/ingest_wechat.py:115-119` 首先用 RFC ID，缺失则整封 raw SHA256。当前函数 AST 隔离执行证明：同一行两次 multipart 构造的 raw hash 可不同，缺头时取得不同 RFC fallback 键。
7. N `fetcher/ingest_wechat.py:197-237`、`db/email.py:27-71` 后续还有业务 ID+正文/主图/撤回态以及群名+消息时间+内容指纹去重；RFC 层失效不等于所有业务去重失效。
8. 原 `mail-redelivery-result.json` 三例各 2 封/2 个 raw hash；`dedup-impact-*.json` 各 emails=1、messages=1、dup=1。历史 SQLite 样例未重复产任务，不证明现场 DWD，也不证明任意邮件均无重复风险。
9. 本轮未重读原 EML、未运行其读取 EML 的测试；当前接收代码字节一致仅支持路径解释，不把旧数据库测试计为本轮通过。
10. **原图/撤回更新须新邮件 RFC ID、同业务 ID**：N `ingest_wechat.py:117-119` 的 RFC 命中在附件解析 `:121-128` 之前；复用首封 RFC ID 会直接返回 dup，绕过 `:202-213` 的更新/顶替。当前 AST+假 DB 探针已验证早返回，不是完整 ODS 验收。
11. 修 P-04 后不能用“每次发送重新生成 ID”掩盖问题，也不能把原图件当作旧行自动重试；同一封重试与业务内容更新是两种身份生命周期。

## 最小修复边界（建议，未实施）
- P-04 可独立局部修：在 `MailSender.build_mime` 的现有 extra 中传该行持久 ID，通过 `build_headers` 唯一入口消毒；不改模板、收件人、SMTP 配置、重试/人工重发语义，不在 MIME 阶段新造 ID。
- P-03 与 M1 配合：消息/游标提交时原子记录应投递的邮件义务，提交后由可恢复处理器转换为 mail_outbox；转换与已处理标记也须幂等/原子，不靠可丢的内存回调。
- 初始件、原图补发、撤回件分稳定业务版本去重键；既有 `dedup_suffix` 可承接部分区分，但不能按每次收到事件随机造 suffix。保持同业务 ID，版本新增邮件行/RFC ID；同版本恢复不重复入队。
- 原图 ready 需要持久可恢复的补发触发/对账，附件解析在 ready 后取得真实可读文件/内容指纹；只依赖先前路径或首到 payload 不能完成补图。
- 等图/过期/不可读失败须明确状态和有界恢复；pending 与真正超限不混同，不扩大文件路径读取权限，不改原图获取/provider/真实队列。
- 保留 `Q/docs/06-邮件摆渡与消息存取.md:495,1106-1109`：方向、out 仅 DELIVERED、include_self、正文留痕、撤回独立件、路由白名单及头消毒。
- 原事件 payload 不能直接当邮件 ctx：Q `events.py:78-84` 为嵌套消息形，Sender 模板为平面 ctx；`store/store.py:957` 隐私只写 stored_text，不保证内存 msg.text 已清空；`mail/sender.py:100-109` 不实现方向/状态/隐私门。这些是补桥时必须验证的边界，未声称已发生邮件隐私外泄。
- 配置所有权遵循 Q `.codex/CONFIG_CHANGE_GUARD.md`；不以修接线为由 seed/覆盖对端配置、扩大账号/收件人或补消费 wx07。

## 实际命令与结果
工作目录 Q；P=`/tmp/qtrade-mail-analysis-20261102`，脚本仅在临时目录。以下命令本轮均已执行并 exit 0；0 表示“缺陷/反例断言成立”，不是修复通过。
```bash
timeout 60s /home/anlin/.venvs/qtrade/bin/python -B /tmp/qtrade-mail-analysis-20261102/probe.py p03
timeout 60s /home/anlin/.venvs/qtrade/bin/python -B /tmp/qtrade-mail-analysis-20261102/probe.py p04
timeout 60s /home/anlin/.venvs/qtrade/bin/python -B /tmp/qtrade-mail-analysis-20261102/edge_probe.py
timeout 60s /home/anlin/.venvs/qtrade/bin/python -B /tmp/qtrade-mail-analysis-20261102/id_probe.py
```
- 最终冻结重跑由 Python subprocess 逐个执行同一解释器/参数，每项 timeout=30s，外层 60s；结果 `P/results.json`，完整输出 `P/{p03,p04,edge,rfc}.log`。
- P03：1 message/1 event/1 cursor、auto_queue=0，显式入队假 SMTP=1；P04：2 attempts/wire_ids=[null,null]、retry_db_id_stable=true、terminal_resend_new_id=true、receipt_parent_intact=true。
- edge：emit 前/钩子内两故障窗口分别 events=0/1，重扫后 mail 都=0；late_media ready=true、补发被拒=true、缺路径首封仍成功=true。
- rfc：multipart raw hash 不同、fallback RFC 键不同、既存 RFC 在解析附件前返回 dup，均 true；只执行当前函数 AST+假 DB，未连数据库。
- 初次探针夹具曾因 frozen AgentConfig 赋值、合成行缺 time、调用漏 raw 参数失败；已只修临时夹具后重跑，不计产品失败。P03 的只读机型档案缺文件回落警告与历史相同，不影响已通过的路由/入库前置条件。
- 所有 Python 探针禁用字节码并拦截 socket connect/create_connection；未启动真实服务/consumer，未外发、请求模型、改 PATH/配置、构建安装或读取秘密。
- 收尾：在 Q/docs 执行 `timeout 60s python3 -B check-truth-tables.py`，exit 0、真值表全部一致（P/docs-check.log）；两仓最终 status 与开始一致，受保护测试 SHA256 仍为 `a61a932cf7f548a6e445715b46f8cb220f8c71168809bafee2a9a8db15bda6d9`。未跑全量测试、无待执行步骤。

## 后续独立验证矩阵（本轮未实施修复，均为待验收目标）
| 场景 | 要求 |
|---|---|
| 新入向/三通道；重复事件与重扫 | 合格事件恰好一个初始邮件义务，恢复不漏不重 |
| 全局/通道/账号/会话选路；关闭/无路由 | 命中正确配置；无授权不发送，不覆盖对端配置 |
| out 四状态、include_self 关闭 | 仅允许状态入队，SENDING/UNCONFIRMED/FAILED 不误报已发 |
| capture_text=false、占位符/头注入 | 正文/summary 等不泄漏；路由收件人不受正文影响 |
| 事务/事件/入队各边界故障与恢复 | 邮件义务与消息游标不分裂，无嵌套事务，无网络进事务 |
| metadata→pending→ready、重复 ready、重启 | 初始件与原图件各一次；同业务 ID、新邮件 RFC ID；哈希正确 |
| 缺路径/超限/过期/撤回与原图竞态 | 明确状态、可追溯；不得静默漏图或晚到原图复活撤回报价 |
| 自动重试、终态/非终态人工 resend | wire ID=持久 ID；重试同 ID、终态复制新 ID、原行留痕 |
| 信息/回执/告警三种 MIME | 恰一 Message-ID；父链不变；重复头/控制字符负例拒绝或安全处理 |
| njcb RFC/业务 ID/指纹逐层去重 | 重试不新增任务；原图/撤回新版本能触发既有顶替，不被 RFC 提前吞掉 |

停止点：根因与接线反例已定位；只交分析报告及临时合成证据。真实 SMTP/IMAP、ODS/DWD、真实图片/账号与修复后的独立验收均未在本轮执行；微信发送图片/UIA、wx07 旧下行保持范围外。

<!-- 原文结束：mail.md -->

<!-- 原文开始：njcb.md -->
# 安琳：njcb 当前 main 问题核查（2026-11-02，只读）
结论：**P-05 在当前 main 的原故障条件下不复现；仅候选分支复现。不得把候选 r2 修复方案迁到 main。**
T-01 的测试清理缺口在 main 仍有同源代码；T-02 的 r2 合同不匹配不能套用 main；B-01 主图选择仍存在，待业务裁决；E-01 仅历史证据，E-03 未验。

## 1. 基线、权限与快照
- 产品唯一基线 M=/home/anlin/work/qtrade/ibquote，main，HEAD=3ddc36c78a56234fcddc9660ea36392960964027。
- 历史对照 C=/home/anlin/work/qtrade/ibquote-upgrade-20261101，HEAD=f61fd1a80fcd7e66ee787c9d90fd778fbc55d26a；非本轮修复对象。
- QTrade=/mnt/c/users/anlin/desktop/work，main，HEAD=d46403222eba27b49514d43c289ae16e34e56291；原两份未跟踪审查报告保留。
- M 唯一 dirty：tests/test_wechat_group_inbound.py；未执行、未改写；git blob=775a368a3e7c875babb2b48a2e28f05dea325434。
- C 当前有 deploy/hotfix-20261101/、docs/implementation/、docs/superpowers/及四份 test_hotfix_20261101_* 未跟踪项，全部保留。
- 查过 M/C 根及相关目录：未发现 AGENTS.md；QTrade 遵守已给 AGENTS、续接入口和 .codex/CONFIG_CHANGE_GUARD.md。
- 对端源码/配置零写入；仅指定报告与 /tmp 合成探针落盘。没有启动服务、consumer、模型、DB、SMTP、网络诊断、安装或构建。
- 主控本轮已核实 origin/main=3ddc36c78a56234fcddc9660ea36392960964027，与本地main一致；本席未重复联网，当前main为唯一产品结论基线。
- 原证据根 E=/home/anlin/.local/state/njcb-chain-audit-20261101；仅读取元数据、源码、脱敏失败与报告，未打开 private.env/mail-private.json。

| peer 文件（SHA256） | M | C |
|---|---|---|
| src/njcb_deposit_agent/chain_trace.py | 312185d50cef0db174e44aa5944ee1ed97616b2e845a441cbb348d8012124fa1 | a567d91c86a899661bca364a03c64e47accfcab7cb76405564ccad6b3d98109a |
| src/njcb_deposit_agent/fetcher/ingest_wechat.py | 8e205383a6210023b7c35f1a18f44e6b379d3fe9d0cf2eb49f80f1d0c4112eb2 | 同 M |
| src/njcb_deposit_agent/routers/spa_anomaly.py | 97c841cb2a362ba9b806c3001949244bb45b905547f310ce1f67ad855ce3de7b | 同 M |
| tests/test_anomaly_fault_injection.py | 31b821f90a1c482cae17cf39e21c8bf8683afa4691520be5dbfe62761b5a57ac | 同 M |
| M 的受保护 dirty 测试 | a61a932cf7f548a6e445715b46f8cb220f8c71168809bafee2a9a8db15bda6d9 | 不作候选比较/执行 |

## 2. 原两项失败属于谁
- E/run.json:3-4 明确 source_root=C、source_head=f61fd1a；E/business/full-command.json:16 的 cwd 同 C。
- E/business/source-manifest.json:162 与 E/source-before.json 的 chain_trace.py 均为 a567d91c…，本轮 C 原字节匹配；M 不匹配。
- E/business/activated-command.json:17 记录独立13306库由 r2 fixtures 初始化；不是“边界未初始化”那批失败。
- 原 activated-failure.xml 两项完整失败均为断言缺少“断在段②”，实际为“当前无对应的有效DWD报价……”。
- 对应 tests/test_anomaly_fault_injection.py:715-734、767-799；失败行730、794。两仓测试同 SHA，不代表两仓实现同版。
- 两项共同注入 fake_dify(http_502)，随后调用 spa_anomaly._chain_steps；不是两种不同产品故障。
- 本轮未复跑原 pytest：fixtures 可初始化真实 BI；未连接原隔离库验证其现状。
- git 文件历史表明 C 的入口切换来自 hotfix 提交链（3a84c66、698366e），M 的 trace 文件仍为旧实现；历史失败不证明 M 有回归。

## 3. 当前 main 的最小复现与逐层链路
- 单一假设：旧报告的误归因由 C 新增结论分支造成；M 仍调用上游优先 verdict，应不复现。
- 方法：AST 抽取当前文件中的 trace/各段纯逻辑和 verdict；不导入应用包、pytest、配置或 conftest。
- runner 只返回合成邮件行，其他查询为空；输入 message_id=101、FAILED、parse_error='HTTP 502 synthetic'。
- Oracle/overlay 以无副作用替身隔离；毛坯解码抽取当前 engine._extraction_quotes。未验证真实映射、SQL执行、权限或 UI。
- M 路由入口 routers/spa_anomaly.py:52 保持 require_user；:150 定位消息，:162 调 trace，:171-174 输出段与结论。
- M chain_trace.py:187-214：FAILED→message.pending，保留 parse_error；:225-229：无解析行→parse.broken。
- M :701-706：parsed_ok=False 传给 seg_dwd/seg_project；:298-305、406-413、427-429 保证下游缺行→na。
- M :433-461：plans=[]→BI.na；:714-716 调 verdict；:674-676 第一分支返回“断在段②”。
- 实测 email=ok/message=pending/parse=broken/dwd=na/project=na/bi=na，结论正确定位段②，原 P-05 不复现。
- C :720-729 仍产生同样上游段；:733-747 读固定边界与DWD；:768-770 只按 error/plans/空分支选结论，未使用上游状态。
- 对照给 C 合法固定边界100、消息101、无映射错误且无DWD投影，稳定返回旧失败文案；这才是旧 P-05 的直接成因。
- 反证：原两项在730/794才失败，且第二项789-792的“仅parse红、dwd/project为na”已越过；不能宣称其下游再次全部标红。
- 因此“恢复下游未到达”并非这两项证据证明的缺失；问题集中在候选最终结论丢失上游优先级。

## 4. 合成验证矩阵与证据界限
| 输入/分支 | M 本轮结果 | 判读 |
|---|---|---|
| FAILED、502、无解析/DWD | 段②；下游na | 原P-05不复现 |
| DEAD、无解析/DWD | message.broken；段② | 不与FAILED的pending混色 |
| PENDING/PARSING、无解析 | message.pending；段②；parse.broken | 等待与故障的一句话仍共用，属于现有语义风险 |
| SKIPPED_NOISE、无解析 | message.broken；段② | 噪声与故障区分不足；不冒称本轮新回归 |
| PARSED、成功返回无quotes | 段③初筛/口径；dwd/project.broken | 与提取失败结论不同；无报价红色仍须另行确认产品语义 |
| verdict：parsed=False，同时给有效DWD/完整plan | 仍段② | M 的上游优先分支存在；不能改为r2取源语义 |
| verdict：parsed=True、kept+有效DWD+完整plan | “前七段都通” | 只验证结论分支，非DWD映射/BI落库验收 |
| verdict：parsed=True、kept有值而plan空 | 段⑥ | 投影失败与上游失败可区分 |
| C：固定边界有效且新消息FAILED、无DWD | “无有效DWD” | 仅解释旧报告 |
| 认证/SQL权限、真实BI/Oracle、历史边界执行 | 未实测 | 不绕过权限、不作线上结论 |

- 探针共运行两版本×六状态，加四项 main verdict 反例和三个主图/附件断言，最终 exit 0；不计作原pytest通过数。
- 最终可重放命令：timeout 30s python3 /tmp/njcb-p05-main-readonly-20261102-1793584787987.py
- 合成输出：/tmp/njcb-p05-main-readonly-20261102-1793584787987.py.log；只含合成状态，无真实正文/账号/凭据。
- 初次内存探针因新增AST节点缺lineno失败，修正探针 ast.fix_missing_locations 后重跑；未修改产品以消除失败。
- 同类检查：M seg_dwd/seg_project 均保留 upstream_ok，verdict 仍被 trace 调用；C 遗留 verdict 未被新 trace 使用。
- M 的等待/噪声结论问题以 :199-208、:225-229、:674-678 为依据；仅登记相关风险，不扩大当前修改范围。

## 5. 固定边界与最小修复边界
- **M 无 P-05 代码修复建议**：保留现行源集合与上游判据；不得引入 C 的 bi_incremental/bi_dwd 或固定边界方案。
- M sync/bi_engine.py:242-260 仍从 ODS 毛坯取源；C 的 bi_incremental.py、bi_dwd.py 在 M 中均不存在。
- 仅解释历史：C bi_incremental.py:23-42 校验固定边界；chain_trace.py:734 用 message_id<=boundary 判断历史。
- C :740 历史不取新映射，:764-772 保持历史BI不重对账的文案；bi_dwd.py:189-205限定有效DWD和启用后消息。
- 若未来另行批准处理 C，最小边界是诊断结论分类，不能改报价计算/数据库/同步删除/历史拥有范围/认证。
- 不可直接恢复旧 verdict：其“BI读毛坯”解释不适用 C；不可将所有 non-PARSED 都说成抽取失败。
- 不可无条件上游优先盖过已证实历史冻结、边界损坏或查询权限故障；“未知/无权限”不等于“没有DWD”。
- C 历史分支可能遮住随后溯源查询 error（:737-749 后被 :764-772 覆盖），仅静态相关风险，未在本轮深化/修复。
- 权限验收须独立覆盖未登录拒绝、主库/边界/DWD查询拒绝与正常空结果；本轮不更改 router/DB权限。

## 6. T-01/T-02 归属与证据充分性
- T-01 属测试夹具所有者，不属采集/报价产品修复。
- M tests/test_bi_dual_write_matrix_0905.py:221-225、test_bi_superseded_0907.py:151-155：手建MonkeyPatch后先调用 W.patch_env，再进try。
- M tests/_bi_w_env.py:164-168 先改环境/settings再ensure_sandbox；初始化抛错可跳过finally中的mp.undo（两测试:245-247、195-197）。
- 两仓上述测试同字节；E/business/fixture-leak-proof.json 记录旧独立进程 audit_suite→deposit_w→显式cleanup恢复，足以支持清理缺口。
- 本轮仅静态确认 main 同形态，未运行任何初始化/清库fixtures，不声称真实BI故障本轮复现。
- 最小维护边界（未实施）：测试初始化与失败清理归入同一受保护生命周期，由独立测试负责人验证；不得改产品或弱化断言。
- T-02 只在 C+r2/指定产物前提成立：E/business/REPORT.md:36-37 的旧ODS断言/fake边界及候选包状态不匹配。
- M tests/test_bi_sync_reconcile.py:47-61种ODS，:140-145期待旧src_key；与M bi_engine.py:242-260的毛坯合同一致，不能凭C失败改掉。
- tests/test_sync_e2e.py 两仓同字节，但 M 未引入固定边界；原五项失败不能迁为main问题，未重新执行。
- C 未跟踪 tests/test_hotfix_20261101_rehearsal.py:74 期待候选状态；M 无该文件。正式包是否应供此用例由测试/产物角色对齐。
- T-02 证据支持“旧审计输入合同冲突”，不足以宣布main测试失败或主分支包不合格。

## 7. B-01/E-01/E-03
- B-01：M/C ingest_wechat.py同SHA。:17-30收集所有图片附件，:34-62校验完整性，不等于逐图建任务。
- :65-85优先声明列表第一项，未命中退到首个MIME附件；:197-200只取主图hash，:239-242只保存主图。
- :271-277记录全部附件计数及单个image_path；:310-313仅一次insert_message。
- main合成验证：两附件完整性OK；声明b优先则主图b，未声明则主图a；不执行落盘/摄取函数。
- E/REPORT.md:53所述“两图在中转和EML保留”是历史传输层结果，不能推出main逐图解析能力。
- 同一邮件两个附件也不能证明两个独立native消息的身份/去重/任务都保留；本轮未读真实正文/原图。
- 保留主图还是逐张原图拆任务须安琳裁决；不替用户决定，不扩展到微信发送图片/UIA发送。
- E-01仅历史范围：E/business/REPORT.md:26-29记先上游TCP不可达、随后SHIM_BUSY；不能反推当前网络仍坏或先有并发缺陷。
- 未新做DNS/TCP/容器/model探针，未修改PATH、网络、provider或账户；不消费/下载/清理wx07旧下行。
- E-03仍未验：E/REPORT.md:54、business/REPORT.md:38的BI/Oracle/授信PG/JDBC/完整浏览器链路缺口不因本轮合成结果关闭。
- 只读停止点已达到：main原P-05不复现、候选差异有同源证据；T/B/E限定版本与证据边界，不实施修复或发布。


<!-- 原文结束：njcb.md -->


## 汇编阶段验证记录

- 执行位置：仓库 `docs/`。
- 实际执行命令：`timeout 120s python3 check-truth-tables.py`。
- 退出码：`0`；以下完整保留该次检查输出（含警告），不将文档检查视为产品或现场验收。
- 四份正文逐字节比对：4/4 完整；下表 SHA256 针对嵌入的原文，不包括分隔标记。
- 总览（含四项判定表）共 32 行，不超过 70 行。
- 原文件及受保护文件前后哈希相同；未重跑原文中的业务命令或示例。

| 原正文 | 字节数 | SHA256 |
|---|---:|---|
| main.md | 6800 | `24a7f5a7577b88b309c8c1b9e9bd0c784f0e2b650ac263f2d17332fd1273f8fa` |
| p02.md | 13083 | `027efbc6fd56e5daea9d888a15496609ab206250cbcc7a0adda60e2e4480e97d` |
| mail.md | 14383 | `b0f0ba02aee60b1f071b341eef61e25b55e0716cadabed4d4b871e70b2605ac3` |
| njcb.md | 11550 | `3e409cc69c5fc7479a740899672c676675e888efc963ed760477293c87973089` |

文档检查完整输出：

```text

==============================================================================
⑧ COPYABLE —— 可抄的句子(动作表/标题/DTO/循环/依赖顺序)
==============================================================================
  ✅ 06 磁盘 warn 行不得引用删远端的那一节
  ✅ 02 能力目录标题不得写「邮件触发须 confirm:true」
  ✅ 04 metrics DTO 不得按四分区取最坏
==============================================================================
① FORBIDDEN —— 真值表里不该再出现的旧语义
==============================================================================
  ✅ allow_ops 旧语义「全能力目录/全开」
  ✅ 微信新增流的 account_id=""
  ✅ 事件码 ENDPOINT_CHANGED(应为 NET_PUBLIC_ENDPOINT_CHANGED)
  ✅ 随包微信安装包 sha256 未钉真值
  ✅ 会话代理 exe 误名 -agent.exe
  ✅ 删账号仍带 keep_data 参数
  ✅ 邮件 HMAC 钥路径缺 cmd/ 段(单钥旧写法)
  ✅ 邮件 HMAC 钥路径:光杆 hmac/cmd(缺短名)或 hmac/<具体名>(缺 cmd/ 段)
  ✅ 企点会话原生 ID 写成 docid / 带 ZzZ 后缀
  ✅ 企点去重键写成索引库 qdidx:{docid}(R6-36 正线已改主库 qd:{uniseq})
  ✅ 企点 native_id/kind/会话来源写成索引库 c4ext1(R6-36 正线已改主库 frienduin+istroop)
  ✅ 企点字段映射写成索引库列 c0type/c13exts/c5ext2(主库正线 = msgtype/time/issend)
  ✅ 企点读库正线的发送确认仍写「会话历史 / history」
  ✅ 崩溃转储 L2 仍写「A|D 二选一」(只认方案 D)
  ✅ manifest coredump_l2 仍允许 "A"
  ✅ 企点主库正线仍写先 .backup 整库副本再读
  ✅ 企点 XOR 密钥写成 6 字节循环(实为 ASCII 字符串 17 字节循环)
  ✅ Adapter.poll 仍是无参签名(企点确认窗加速轮无法实现)
  ✅ ingest 仍是两元组返回(承不起 inserted or changed 的发事件规则)
  ✅ 企点文本 msgtype 仍写成只认 -1000/-1051 两种(漏 -1049 含@文本)
  ✅ 引用了不存在的字段 Message.origin_json
  ✅ confirm_expires_ms 写成过期即清空
  ✅ 全量清理端点不带 /run
  ✅ 旧审计动作名 confirm:approve
  ✅ 提权恢复序列里出现 kill-server(06/05/02)
  ✅ last_cleanup 嵌套形状
  ✅ 引用不存在的节号 02 §retention
  ✅ 07 使用他册行号锚(NN:行号)
  ✅ 确认钥写成 v1 用于算确认签名
  ✅ danger 清单写成九项
  ✅ 邮件清理判据只排除 OUT_OF_SCOPE(漏 OVERSIZE)
  ✅ metrics `1h` 仍回 90d
  ✅ docker 选段仍挂 DISTRO_IMPORTED 之后
  ✅ HDRSAN 旧锚点(§11.17 ④/⑤)
  ✅ confirm_nonce/confirm_via 写成「有列恒 NULL」
  ✅ 控制台直调 WinAgent 微信 login 端点
  ✅ 备份后缀 bak.<ts>(应为 bak-<ts>)
  ✅ hosts BEGIN/END 围栏写法
  ✅ 自校准端点仍写 run_id(应为 job_id)
  ✅ QQ 游标旧写法 onebot_seq:<session>
  ✅ 实测采样出参旧形状 candidates:[{channel
  ✅ 画面流健康旧判据「最近 N s 收到过帧 / 无帧 10 s」(R6-69 作废)

==============================================================================
② PAIRED —— 声明方有、消费方也必须有
==============================================================================
  ✅ ACCOUNT_OFFLINE:05 §2.5.4 产生 → 02 §3.7 必须登记
  ✅ error.alternatives:02 §3.4.1 #2/#9 引用 → 02 §2.2.5 必须定 alternatives[].kind 形态
  ✅ accounts_dir:02 §7.1 [runtime] 登记 → 07 配置总表必须镜像
  ✅ norm():02 §2.8.1 引用 → 06 §2.9.2 必须有可抄函数体
  ✅ norm():06 §2.12/§2.9.2 引用 → 06 §2.9.2 必须有可抄函数体
  ✅ text_has_control_chars:06 §2.12 定名 → 02 §3.10 bus 校验段必须承接
  ✅ text_has_control_chars:02 §3.10 → 01 §2.10 INVALID_ARGS 文案必须承接
  ✅ lag_s/late:00 §7.4 事件专属字段 → 01 P-MSG 必须有 qt-msg-row-{id}-late
  ✅ origin=external:00 §7.4 → 01 P-MSG 必须有 qt-msg-row-{id}-origin-external
  ✅ qidian.rebootstrap:06 §2.9.5 ③ 产生 → 02 §3.1 audit_log 必须登记
  ✅ qidian.rebootstrap:06 产生 → 05 §2.1.1 ⑪a 必须同名引用
  ✅ QIDIAN_TABLE_DECODE_STUCK:02 §3.7 登记 → 01 §2.10 必须写承接方式
  ✅ QIDIAN_MSG_GAP:02 §3.7 登记 → 01 §2.10 必须写承接方式
  ✅ QIDIAN_TABLE_DECODE_STUCK:06 产生 → 02 §3.7 必须登记
  ✅ reason=clock_unsynced:06 产生 → 02 §3.7 reason 枚举必须收录
  ✅ QIDIAN_MSG_GAP:06 产生 → 02 §3.7 必须登记
  ✅ late_after_s:06 引用 → 02 §7.1 [messages] 必须登记
  ✅ 群缺口三键:06 引用 → 02 §7.1 [adapters.qidian] 必须登记
  ✅ 企点 self_uid 口径:06 拿它拼 {uin}.db → 05 §2.1.1 必须定义
  ✅ 企点主库分表 → 06 必须有 sqlite_master 表发现
  ✅ 企点 qidian_bootstrap 游标:06 定义 → 02 §2.8.3 必须登记
  ✅ 企点确认窗加速键:06 引用 → 02 §7.1 必须登记
  ✅ 基线 §10 列的端点,02 端点表必须有对应行
  ✅ login/cancel 端点
  ✅ winagent.db 的 settings 表
  ✅ 取钥两码 WAIT_KEY_*
  ✅ 04 的告警码 DOCKER_POOL_ALL_CONFLICT,01 必须能渲染
  ✅ 04 新增码 WECHAT_DISK_LOW,02 必须登记
  ✅ 04 新增码 WECHAT_DISK_LOW,01 必须能渲染
  ✅ 06 新增码 MAIL_MSG_OVERSIZE,02 必须登记
  ✅ #48 PUT /wa/v1/probes/adopt:02 §3.6 声明 → 04 §2.8.4 必须点名
  ✅ 结果码 CONFIRM_REQUIRED:06 回执使用 → 00 §8.3 必须登记
  ✅ #79b GET /system/selftest(最近一轮):02 登记 → 01 必须承接
  ✅ #76b 入参 observed_ids:02 定名 → 01 必须回改
  ✅ #76b 出参 hosts_by_channel:02 定形 → 04 §2.8.4 必须承接
  ✅ (cw) paused/cancelled 不推事件:00 §7.5 声明 → 01 必须有轮询 #45 的承接句
  ✅ screenshot 的 result_schema:02 §2.2.2 定序列化出口 → §3.10 必须给形状

==============================================================================
④ ENUM —— 基线枚举值,消费方必须逐个收录
==============================================================================
  ✅ 01 收录完整(26/26)
  ✅ 05 收录完整(26/26)
  ✅ 01 收录完整(2/2)
  ✅ 02 收录完整(2/2)
  ✅ 05 收录完整(2/2)
  ✅ 06 收录完整(2/2)
  ✅ 07 收录完整(2/2)

==============================================================================
⑥ STATUS —— 06 的 mail_inbox 失败终态,02 的 CHECK 必须逐值镜像
==============================================================================
  06 失败终态共 17 个
  ✅ 02 已逐值镜像(17/17)

==============================================================================
⑦ KEYNAME —— 同一设置的废弃拼写(grep 对不上,最隐蔽)
==============================================================================
  ✅ holder_fault_takeover_s      已全改为 slot_error_takeover_s
  ✅ dll_candidates               已全改为 wxkey_dlls
  ✅ events_ws_hours              已全改为 ws_retention_hours
  ✅ dead_after_attempts          已全改为 webhook_max_attempts
  ✅ calibration_source           已全改为 source
  ✅ calibrated_at_ms             已全改为 calibrated_ms
  ✅ bind_wsl_adapter             已全改为 listen_wsl_adapter
  ✅ bind_loopback                已全改为 listen_loopback

==============================================================================
⑤ MIRROR —— 02 配置总表的镜像值 vs owner 分册的值(R3-39)
==============================================================================
  ✅ keep_awake_mode              两侧一致 = 'powercfg'
  ⚠️  narrator_min_seconds         取不到值(02='300' / 05=None),需人工核
  ⚠️  chatlog_port                 取不到值(02='5030' / 05=None),需人工核
  ⚠️  processed_folder             取不到值(02=None / 06='QTrade/processed'),需人工核
  ⚠️  h1_retention_d               取不到值(02=None / 04='30'),需人工核
  ⚠️  public_ip_check_interval_s   取不到值(02='0' / 04=None),需人工核

  (⚠️ 5 项取不到值——保守起见不判红,请人工核;宁可漏报也不误报)

==============================================================================
⑨ DYNAMIC —— 值集合从 owner 册现读,消费方必须逐个收录
==============================================================================
  ✅ 02 收录完整(14/14) —— 邮件告警码 MAIL_*(owner 06 §2.7 表 → 02 
  ✅ 01 收录完整(14/14) —— 邮件告警码 MAIL_*(owner 06 §2.7 表 → 02 
  ✅ 02 收录完整(7/7) —— 邮件告警 subject 前缀(owner 06 §2.7 表第 2
  ✅ 01 收录完整(7/7) —— 邮件告警 subject 前缀(owner 06 §2.7 表第 2
  ✅ 07 收录完整(7/7) —— 邮件告警 subject 前缀(owner 06 §2.7 表第 2
  ✅ 02 trigger CHECK 五值齐全 —— mail_cleanup_log.trigger 取值(ow

==============================================================================
⑩ VALUE —— 企点发送确认窗必须盖住主库落库滞后(R6-38)
==============================================================================
  ✅ late_after_s   02 = 07 = 120
  ✅ gap 三键         02 = 07 = 60/3/5
  ✅ 共 7 处取值,全部 ≥ 15000

==============================================================================
⑪ NORM —— norm() 的唯一可抄定义(06 §2.9.2,R6-47)
==============================================================================
  ✅ 06:766  `def norm(s: str | None) -> str:` 唯一;函数体 = NFKC + 折叠空白 + strip,不碰 U+0014/[表情]

==============================================================================
⑫ LITERAL —— 出向合并窗不得写死「|ts 差| ≤ 60s」(唯一出处 02 §7.1 [bus] out_merge_window_s,R6-51)
==============================================================================
  ✅ 现行册无字面 60s 合并窗,全部引用 [bus] out_merge_window_s

==============================================================================
⑬ LITERAL2 —— 窄字面旧写法(**不走行级 NEGATION**,专治「验收行自带否定词」那类空规则)
==============================================================================
  ✅ #76b 旧入参 settings/probe {targets
  ✅ 实测采样出参旧键 candidates(应为 rows)
  ✅ winagent.toml [api] 作废键 bind_loopback 被当现行键赋值
  ✅ winagent.toml [api] 作废键 bind_wsl_adapter 被当现行键赋值
  ✅ device_profiles 旧字段名 template_key(应为 profile_key)
  ✅ SFX 空间判据写死单阈值 6 GB(应按首选/回退两条路径分写)
  ✅ workflow 的 paused/cancelled 被写进「事件序列」栏(它不推事件,只能轮询读)
  ✅ 废弃键名 holder_fault_takeover_s 被当现行键赋值(应为 slot_error_takeover_s)
  ✅ 废弃键名 dll_candidates 被当现行键赋值(应为 wxkey_dlls)
  ✅ 废弃键名 events_ws_hours 被当现行键赋值(应为 ws_retention_hours)
  ✅ 废弃键名 dead_after_attempts 被当现行键赋值(应为 webhook_max_attempts)
  ✅ 废弃键名 calibration_source 被当现行键赋值(应为 source)
  ✅ 废弃键名 calibrated_at_ms 被当现行键赋值(应为 calibrated_ms)
  ✅ --init-db 的幂等写成「库已存在即跳过」(照字面实现会跳过迁移)
  ✅ 幂等键被写成请求头 X-Idempotency-Key(实为 body 的 idempotency_key)
  ✅ 首启失败写成 R6-61 初稿新造的那个原因码(03 §2.3 / §3.4 / run-step.ps1 三处零落点)
  ✅ WS 鉴权失败写成「accept 前关闭」(客户端只会拿到 1006,4401 恒不触发)
  ✅ 把 #36 广播并进「指令端点」闭集 / 说它自带 CommandResult 的 trace(实为请求级 trace)
  ✅ /system/health 的审计例外被写窄成「只有免鉴权摘要不记」(实为整路径两种形态都不记)

==============================================================================
⑭ DYNAMIC2 —— 00 §8.3 结果码全集(现读)→ 01 §2.10 中文对照表必须逐个收录
==============================================================================
  ✅ 01 收录完整(21/21) —— CAPTCHA_REQUIRED, CONFIRM_EXPIRED, CONFIRM_REQUIRED, DELIVERED, DISK_FULL, FORBIDDEN, GATE_BLOCKED, IDEMPOTENT_REPLAY, INTERNAL, INVALID_ARGS, LOGIN_REQUIRED, NOT_APPLICABLE, NOT_READY, RATE_LIMITED, RESOURCE_EXHAUSTED, SEND_CALLED_BUT_UNCONFIRMED, SEND_FAILED, TARGET_NOT_FOUND, TIMEOUT, UNAUTHORIZED, UNSUPPORTED

==============================================================================
⑮ CROSS —— R6-69~R6-77 守卫(跨册同现 / 跨出 docs 读实物比值)
==============================================================================
  ✅ R6-73:03 §3.4 有 `11 E_INSTALL_CANCELLED`
  ✅ 03 §3.4 ↔ QTrade.Exit.psm1:49 个同名退出码值一致
  ✅ R6-74:`4408` 在 02 §3.4.7 与 01 §5.1 同现
  ✅ R6-72:`4403` 在 02 §3.4.7 与 01 §5.1 同现
  ✅ R6-72:01 §4 有只读模式两元素(承接 `4403`)
  ✅ R6-72:02 §3.4.7 无「没有 `4403`」残句
  ✅ R6-72:#34 级别列 'R(观看)/ **W**(注入控制帧,R6-72)' 含 W,#35 = W
  ✅ R6-77:01 无画面工具条 rotate testid
  ✅ R6-71:R6-58 (ai) 已标被 R6-71 覆盖
  ✅ R6-71:02 #101 行已承接
  ✅ R6-76:config.py 的 6 个 scrcpy_* 键在 02 §7.1 与 07 均已登记
  ✅ R6-70:01 背压阈值不再是 3 帧

==============================================================================
③ 版本与依据行
==============================================================================
  ✅ 01  基线v1.3=True  主文档已降级=True
  ✅ 02  基线v1.3=True  主文档已降级=True
  ✅ 03  基线v1.3=True  主文档已降级=True
  ✅ 04  基线v1.3=True  主文档已降级=True
  ✅ 05  基线v1.3=True  主文档已降级=True
  ✅ 06  基线v1.3=True  主文档已降级=True

==============================================================================
总判定:✅ 真值表全部一致
==============================================================================
```
