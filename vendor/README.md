# Collector runtime

## 2026-12-13 机构采集协议 2.2.33

当前构建使用 `xunjia_collector_runtime-2.2.33-py3-none-any.whl`，SHA-256 为 `60b949b31a08134815ce97a9b6a270f782c1f0d987c9efff9fb6404752ea2f98`。只读待领计数可以复用连接，上传和消费式下载各用新连接。离线安装输入、依赖锁和 wheel 清单按同一摘要核验。

## 2026-12-02 机构采集协议 2.2.32

该版构建钉住 `xunjia_collector_runtime-2.2.32-py3-none-any.whl`，SHA-256 为 `cfda669badef1499e0bfde5246016de97c8b3095b2a81f08fa0b7c6f0506b125`。版本、wheel 实物、requirements.in、requirements.lock 与 wheels.expected 共同核验。维护方交付的 18 份模块摘要及 wheel RECORD 已复核；下文为历史版本记录。

## 2026-11-19本地定稿：atomic-v4 2.2.22已集成并切换，158待验

安琳，正式SDK为 `xunjia_collector_runtime-2.2.22-py3-none-any.whl`，**81,788 bytes**，SHA256 **`885372086ab4cd643c56f7cf397aa955e107be3bf6049fb70bb2e807cbeec508`**，本席本次重算一致。atomic-v4源码/新包/独立runtime门已PASS；独立compat外36/内131、backlog48、host/retention/lifecycle53分别PASS，原131安全断言未改；主仓集成后31回归通过，不累计重叠用例。

精确集成26路径加此前Windows1文件，已由owner同字节集成的tests不双计。独立runtime-v4为193源，实际切换记录绑定API PID802、recovery2-atomic-v4-20261119及7模块hashes_verified=true；v3 API50059及其撤销门仅为历史。证据根 `/home/anlin/.local/state/qtrade-recovery2-20261119` 下acceptance/V4-REVIEW.md、runtime-v4-cutover-identity.json、integrated-recovery.log。旧77c3…/ec161…两个2.2.22候选失效实物和原失败保留，不复用旧包或旧PASS。

本地修复报告现已定稿：微信持续读取，QQ经一次明确授权重启原容器及用户新扫码恢复，原生在线/绑定一致三次30秒间隔样本通过；登录收尾代码未改。**158.188.1.200外部业务及上传恢复仍待验证**，不能把本地STORED降0或账号running当作已上传。itsrelay重点企点的持续监测另报告，不阻塞本地定稿；主控最后综合采样另附。

详见[本地修复定稿](../outputs/collector-recovery2-20261119/REPORT.md)与[交接](../.codex/collector-recovery2-20261119.md)。下方旧章节逐字保留，其中“待运行gate”“API50059”“仍为初稿”等只代表当时时点，当前以本节及报告边界为准。

## 2026-11-19最新：atomic-v4新2.2.22已集成，运行切换待验

安琳，正式vendor现为 `xunjia_collector_runtime-2.2.22-py3-none-any.whl`，**81,788 bytes**，SHA256 **`885372086ab4cd643c56f7cf397aa955e107be3bf6049fb70bb2e807cbeec508`**；本席已重算。来源 `/home/anlin/.local/state/qtrade-recovery2-20261119/wheel222-atomic/`，atomic-v4源码及新实物门已通过：独立compat外层36/内层131、backlog48、host/retention/lifecycle53全PASS，131原安全断言未改；原子4门及readiness/UNKNOWN/manifest31门另由独验签收，各组不累计。依据acceptance/V4-REVIEW.md与compat-owner-evidence/TEST-REPORT-v4.md。

主控integration-manifest.json complete=true，精确集成26路径加此前Windows1文件；文档席核26条源/目标hash均无漂移，已由owner同字节集成的tests不双计。主仓31回归正在跑。runtime-v4独立193源副本已备，仍待最后运行gate后替换当前API50059，**v3不能当v4最终验收，不声称全部完成**。

旧2.2.22候选 `77c3de621824adc66db7e91a25f7d876c104a14e62c42a883e47ed9d651b1875` 与 `ec161b34aed63575468b120e80e4d51ea1e5fe44c663c0e2f8e230b73144078c` 均失效保留；它们的原PASS/FAIL不赋给新包，同版本按完整SHA选取。

UI已切换且Electron实际显示wx降级/下行处理/NATIVE_PUBLICATION_PENDING、qd有进展两卡片，authok/eventsopen。本地STORED9753→0仅证明下载后处理进展，**上行仍待158.188.1.200 consumer，未证明上传恢复**。详见[最新报告](../outputs/collector-recovery2-20261119/REPORT.md)与[交接](../.codex/collector-recovery2-20261119.md)，继续保留初稿等待运行门及切后采样。

下方所有旧章节逐字保留，其“最新”“当前”“待源包门”“vendor仍2.2.21”仅指各自时点；当前以本节新SHA及分门结论为准。

## 2026-11-19最新：ec161候选失效，等待atomic-v4最终源包门

安琳，补充旧131门得到130 PASS/1 FAIL：ACK提交ABORT时隔离reason先提交，违反隔离/消费同事务回滚合同。独验已撤销v3后端/包放行；**SHA `ec161b34aed63575468b120e80e4d51ea1e5fe44c663c0e2f8e230b73144078c` 的2.2.22候选现已失效**，wheel222-final目录的81,792字节实物及原PASS/FAIL保留。更早77c3…候选也保持失效，不使用旧包、旧缓存或同版本号宣称最终交付。

证据根 `/home/anlin/.local/state/qtrade-recovery2-20261119`：acceptance/ATOMIC-QUARANTINE-BLOCKER.md、compat-owner-evidence/PRODUCT-BLOCKER-ATOMIC-QUARANTINE.md、channel-owner-evidence/SDK-2.2.22-CANDIDATE-INVALIDATED-v4.json。atomic-v4正在修复；局部源码门通过不替代最终冻结、新包及独验。本次正式vendor仍为2.2.21，**暂不定稿，等待v4最终源包门**。

主控已按当时live193门切后端API50059，7DB停机一致备份458,944,512 bytes，独立runtime副本及加载7模块hash已核对；STORED9753→1、旧包正常校验隔离并保留原包，命令UNKNOWN11保持。UI已切collector-recovery2-20261119-ui/5314并reload，Electron authok/eventsopen、bundle index-DRvJEdRW.js。Windows持续running及游标推进；上行仍待158.188.1.200 consumer，不启动本机Nanyin。这些运行进展不消除原子隔离阻断，不等于现役已应用v4。

详见[本轮报告最新更新](../outputs/collector-recovery2-20261119/REPORT.md)及[交接](../.codex/collector-recovery2-20261119.md)。下方v3及更早内容逐字保留，仅为历史快照；其中“新候选独验通过”“live受控切换门PASS”“正式集成/切换pending”不作为当前状态或执行指令。

## 2026-11-19 二次恢复：2.2.22 新候选独验通过，正式集成/切换 pending

安琳，截至本轮文档核对，正式 vendor 仍为下方历史记录所述 2.2.21；新 2.2.22 位于 `/home/anlin/.local/state/qtrade-recovery2-20261119/wheel222-final/xunjia_collector_runtime-2.2.22-py3-none-any.whl`，81,792 bytes，SHA256 **`ec161b34aed63575468b120e80e4d51ea1e5fe44c663c0e2f8e230b73144078c`**。本席已重算大小/SHA并核对 manifest；独立验收方随后在 `acceptance/V3-FINAL-REVIEW.md` 签收新包18源/23成员与双host动态门。正式 pins 更新及现役切换仍待主控证据。

候选绑定 `channel-owner-evidence/FINAL-13-FILES-v3.json` 及 `wheel222-final/collector-runtime-manifest.json` 的18源。readiness-v3覆盖下载后真实身份、manifest/ACK及业务处理边界，UI候选限制固定错误码；独验通道各31、UI各11及新wheel配两版host各31门通过，193源live受控切换门PASS。原真实identity变化门及UI token回显FAIL历史保留，旧host兼容门、正式后端/前端集成和真实运行切换/renderer部署验收仍 **pending**。

旧2.2.22候选 SHA256 `77c3de621824adc66db7e91a25f7d876c104a14e62c42a883e47ed9d651b1875` 已失效，80,945 bytes实物及原静态PASS/动态FAIL保留。主控授权未发布候选在新目录重建，不沿用旧包验收；同版本必须以完整SHA区分。

WinAgent R2两EXE已由主控部署，微信读取/游标持续推进已有采样；这不证明SDK、通道/UI或对端业务已恢复。consumer由安琳指定为 `158.188.1.200`，本机直连三次HTTP超时，上行2571仍待消费，不启动本机Nanyin。QQ仍待正常登录流程。详见[本轮初稿报告](../outputs/collector-recovery2-20261119/REPORT.md)和[交接/保护矩阵](../.codex/collector-recovery2-20261119.md)；最终状态等待主控运行采样。

下方所有旧章节原样保留，其中“当前”“已集成”仅绑定其原阶段及产物，不代表新2.2.22已放行。

## 2026-11-19：2.2.21 已精确集成，本地限定验证通过

安琳，本轮积压修复已由主控精确集成，当前 vendor 为 `xunjia_collector_runtime-2.2.21-py3-none-any.whl`，80,243 bytes；SHA256 `bf62adf88585d85ef632ae33aa49070def2e5158ec8ebd81b9b86fe2ccaf98f1`。四处 pin 已核对，旧 2.2.20 原字节保留于受保护备份；跨卷迁移曾遇 `EXDEV`，经复制、SHA 核验及精确原路径删除完成，没有丢失原文件。

独立实物审计 PASS、合成 wheel 矩阵 48 PASS；主仓集成后 48 PASS、共享传输 44 PASS、SDK 实物外层 36 PASS，独验内层 131 PASS 分列。各门按版本与证据分别记录，不累加。旧 live 本地服务使用六模块定点修复，不代表将整版 2.2.21 替入旧环境。

Nanyin 独立使用 `2.2.12.post1` 最小回补，仅两份运行源码变化、原 18 份中 16 份保持不变；已安装 venv，但未升级完整新 runtime 行为、未启动服务。详见[本轮报告与配置保护矩阵](../outputs/backlog-fix-20261119/REPORT.md)及[本轮交接](../.codex/backlog-fix-20261119.md)。指定末样 pending 30993→30843，历史队列未清空、后台继续处理。本轮没有新增 Electron 前端进度组件，不改变旧整改 18/20 状态，不宣称 EXE、现场包、成交发送或积压清空。

下方 2026-11-03 及更早内容均为原样保留的历史快照，其中“当前”仅指记录当时。


## 当前：2.2.20 已集成，独立实物验收 pending（2026-11-03）

唯一vendor为 `xunjia_collector_runtime-2.2.20-py3-none-any.whl`，79,658 bytes；SHA256 `10032bed0c0a28e0dd26ab050c12c0ffa8c6e69b96b9e9e1ba04d522d4ce7522`。四pins及18个ZIP源/manifest由[主控集成记录](../.codex/implementation-20261102/main-B6-wheel220-integration.json)绑定一致。Planck新实物独验正在执行，本次尚无实际PASS，保持 **pending**，不以源码或旧包测试代验。

SDK candidate02 [联合131、runtime2631](../.codex/implementation-20261102/B6-media-sdk-review-candidate02-final.json)通过，152文件13批、2631唯一用例，零失败/错误/跳过，416输入无漂移；这是约定runtime范围，非整站tests。[review2](../.codex/implementation-20261102/B6-media-sdk-review2.md)为限定APPROVE：candidate01原七探针与candidate02增量retry单门动态证据分列，不累计、不外推host/包或最终验收。

2.2.19原字节保留于before-wheel-b6-220，旧[禁止交付标记](../.codex/implementation-20261102/wheel-b6-219/DO-NOT-DELIVER.txt)和历史绿/阻断不改；没有同版本换内容。host四文件草稿仍未完成，待新包PASS恢复；整体仍18/20，I3/M2及最终全量/终审/EXE待，见[最新进度](../docs/implementation/2026-11-02-remediation-progress.md)。

## 2.2.19 历史快照（下文“当前”仅指当时，不代表当前vendor）

当前唯一vendor为 `xunjia_collector_runtime-2.2.19-py3-none-any.whl`（78,462 bytes），pyproject/rootfs三输入固定此版；仅含共享协议、接收和传输runtime，不含Web应用、客户配置或账号数据。

SHA256: `d3f97257277187370c6a11468a958a3d08b939d2f77124f7145d6f2086bcb511`。

既有实物门：[Planck 2.2.19独验](../.codex/implementation-20261102/B6-wheel219-tests.md)外41/实际zip内123通过，原业务spawn父/子18模块前后路径/hash同包；主控ZIP18/源manifest及freeze02逐字节一致。源码SDK11/联合123/runtime2623（150文件13批，非整站tests）分别记录，不相加或混用后续源。

**当前不能放行。** 在上述门之后，Descartes只读真实探针[results.json](../.codex/implementation-20261102/B6-media-sdk-review-evidence/results.json)暴露新SDK缺口，主控判5类阻断，待独立RED与修复；host后续已通知安全冻结。保留既有实物通过事实，但不写2.2.19质量总PASS，不以其覆盖新反例或宣称全M2/host/现场/EXE通过。旧.17/.18及失败候选.16的历史结果保持。

继续保留精确wheel与来源证据，不依赖外部checkout的PYTHONPATH；后续修复须新冻结、按版本规则构建并独立验货，不同版本不混数、不用同版本替换内容。[当前进度](../docs/implementation/2026-11-02-remediation-progress.md)为18/20，I3/M2待；本文不触发安装或发布。

# Twofish: QTrade CPython 3.12 compatibility repack

`twofish-0.3.0-1qtrade1-cp312-cp312-linux_x86_64.whl` is a QTrade compatibility repack, **not an unmodified upstream artifact**. Upstream version remains `0.3.0`; the PEP 427 build tag and WHEEL Build field are `1qtrade1`.

SHA256: `cfec53851d499629d7db06b218db5d3c085d051696427d7cfe47406fd519557f`.

The only runtime change replaces `imp.find_module('_twofish')[1]` with `importlib.util.find_spec('_twofish').origin` and the corresponding import. No global `imp` shim is installed. The native C extension, upstream 128/192/256-bit self-test vectors, METADATA, and BSD 3-Clause license are retained byte-for-byte. WHEEL and RECORD are regenerated as appropriate; the highest required GLIBC symbol version remains 2.4.

`twofish-source.json` preserves the upstream PyPI source URL/hash, original cached wheel hash, patch hash, repack script hash, and unchanged-member hashes. `twofish-cpython312.patch` contains the complete Python source change. Reproduce from the original wheel with:

```sh
python3 vendor/twofish-repack.py /path/to/original/twofish-0.3.0-cp312-cp312-linux_x86_64.whl /path/to/output
```

The script rejects any original wheel whose SHA256 is not `a39acd6fa6480232d159c29eb4d03025a10a794d60797250f1156c6121c66a0d`. Keep the original wheel in the release evidence archive, outside vendor and the active wheelhouse. The upstream source archive SHA256 is `b09d8bb50d33b23ff34cafb1f9209f858f752935c6a5c901efb92a41acb830fa`.

Isolated CPython 3.12.3 import and the unmodified built-in vectors passed on 2026-10-30; see `outputs/windows-im-release-20261030/twofish-remediation.md`. This does not replace independent acceptance or target-rootfs validation. Retain binary-only installation, exact filename checking, and the new wheel hash pin.
