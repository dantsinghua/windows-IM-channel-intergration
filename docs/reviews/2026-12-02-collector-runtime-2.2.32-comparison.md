# 采集端运行包 2.2.22 → 2.2.32 对比与上下游消费影响

- 日期：2026-12-02
- 对象：`xunjia-collector-runtime`（下称「运行包」），relay（采集侧）+ server（账本/传输侧）双包
- 方法：两版 wheel 全量解包逐文件对 diff（2,416 行）、AST 顶层符号与字面量级差集、QTrade 全部 93 处 relay/server import 打点核对、6 组下游子类覆盖与构造调用逐行核对
- 结论性质：静态对比结论。**本轮未跑任何回归**；文末列出切换前必须过的门，不得以本文代替绿灯。

## 0. 一页结论

1. 2.2.32 不是功能平移，是同模块集上的一次**协议与校验全面收紧 + 若干私有符号公开化改名**：无新增/删除模块，无新增依赖，无新增顶层包。
2. 对 QTrade 直接换 wheel **有 2 处确定 ImportError**（私有符号改名），工作树已修（见 §5.1）；另有 1 处确定行为不兼容（企点 `_poll_pending` 绕开新 `_admit`，见 §5.2）与若干「新错误码/新状态无人映射」（§5.3）。
3. 协议层有 3 项**对上游生产者构成硬约束**：`mail` 通道退役、command 字段由「可缺省」变「必填」、信封寿命上限 7 天+1 秒。旧生产者 + 新采集端的组合会被拒收/隔离，**升级顺序必须是生产者先行或同批切换，禁止只先升采集端**（§6 互通矩阵）。
4. 制品与钉版的替换工作树已做大半（vendor + 四处钉版已换、验收测试已改钉），仍差 `tests/test_windows_compat_20261030.py` 等收口项（§5.4）。**现役 1.0.10 是基于 2.2.22 的包，换 wheel 必须重出包，不可热替换现役。**
5. 信封线格式（AES-GCM 封包、`envelope`/canonical 口径、微信 `wxpeer-` 编码）未变；同一主机的三类 SQLite 状态库由 2.2.32 单向扩展（新表/索引/旁路锁文件），旧版可读新库，但**回滚不是无损的**（§4.5）。

## 1. 制品身份

| 项 | 2.2.22 | 2.2.32 |
|---|---|---|
| 文件名 | `xunjia_collector_runtime-2.2.22-py3-none-any.whl` | `xunjia_collector_runtime-2.2.32-py3-none-any.whl` |
| 字节 | 81,788 | 85,932 |
| SHA-256 | `885372086ab4cd643c56f7cf397aa955e107be3bf6049fb70bb2e807cbeec508` | `cfda669badef1499e0bfde5246016de97c8b3095b2a81f08fa0b7c6f0506b125` |
| 成员 | 19 个 `.py`（relay 12、server 7）+ dist-info 四件 | 相同集合，仅版本目录名不同 |
| `Requires-Python` | `>=3.11` | `>=3.11`（不变） |
| `Requires-Dist` | `cryptography>=50.0.2`、`PyYAML>=6` | 相同（不变） |
| top_level | `relay`、`server` | 相同（不变） |

2.2.32 实物在本机三处交付位置字节一致（`njcb-settings-page-20261202`、`xunjia-1900-20261202`、`xunjia-page-release-20261202`），与验收测试钉的 `WHEEL_SHA256` 逐份核对一致。工作树 `vendor/` 已换为此件（未提交）。

文件级：除 `relay/__init__.py`、`server/__init__.py` 两文件字节不变外，其余 17 个源文件哈希全变；其中 5 个文件的变化含「去除 UTF-8 BOM」成分（见 §4.6），不构成运行语义变化。

## 2. 逐模块变化（按兼容性定级）

定级口径：**破坏** = 不改下游代码即出错或拒收；**收紧** = 原先放行的数据/调用现在被拒或改义，下游须自查；**兼容** = 签名与语义保持，仅内部重构或纯增益。

| 文件 | 增/删行 | 主要变化 | 定级 |
|---|---|---|---|
| `relay/protocol.py` | +83/−50 | 通道集合收敛为 `TRANSPORTS=("oss",)`；信封寿命上限；command 必填项；微信 peer 口径常量化；校验顺序调整；`_validate*` 拆分 | 收紧（局部破坏，见 §3） |
| `relay/collector_bridge.py` | +122/−116 | 构造签名删 `primary_transport`/`object_store`；adapters 必须恰为 `{'oss'}`；`readiness_guard` 默认由 None 改为恒 False；下行排序常量化；`ledger.control_gate` 注入；过期结算与 `local-control-awaiting-application` 不 ack | 破坏（构造）+ 行为收紧 |
| `relay/qtrade_native_port.py` | +26/−25 | `identity_epoch` 变为必填 int；`store.native_identity()` 变为硬依赖；native 守卫对所有命令无条件生效；`binding.channel` 变为硬依赖 | 破坏（构造/宿主契约） |
| `relay/wechat_capture.py` | +113/−69 | 校验拆分为 `_validate_ready/_validate_attribution/_validate_chunk` 等；授权文件读取加固（fstat 身份核对、owner-only、大小上限，`CONFIG_*` 码族）；peer 编码改用 `wechat_peer()` | 收紧（授权文件权限） |
| `relay/institution_directory.py` | +89/−63 | 目录写入校验整体加硬（`DIRECTORY_*`/`FRIENDS_*`/`ORGANIZATION_*` 码族）；账号条目须含与 `account_paths()` 一致的 paths、禁止重复 `(channel, account_uid)`；`collector_status` 字段容错降级透传；组织错误落 `ip_directory_error` | 收紧（生产者数据） |
| `relay/institution_archive.py` | +32/−16 | 打开旧 archive 时一次性回建媒体索引（`ip_archive_media`、`ip_archive_meta`）；媒体引用查询与剪枝改走索引；db 连接改走共享 `state_db` | 兼容（含数据面单向扩展，见 §4.4） |
| `relay/gateway_paths.py` | +16/−1 | 新增共享 `state_db()` 事务助手 | 兼容 |
| `relay/site_egress.py` | +36/−6 | `_PORTS` 改名公开为 `PASSTHROUGH_PORTS`（值不变）；新增 `client_gateway()` ContextVar 覆盖（优先于环境变量）；新增 `redirect_tcp()` | 兼容（引用私有 `_PORTS` 者破坏） |
| `relay/file_gateway.py` | +5/−5 | `timing_event` 增加 `level` 参数，http 起止日志降为 DEBUG；去 BOM | 兼容（日志面收紧，见 §4.7） |
| `relay/file_gateway_connection.py` | +3/−7 | 连接重定向改走 `redirect_tcp()`，行为等价 | 兼容 |
| `relay/institution_codec.py` | +1/−1 | 仅去 BOM，语义零变化 | 兼容 |
| `server/file_gateway_transport.py` | +65/−26 | collector 角色 `readiness_guard`/`publication_guard` 默认恒 False；新增 `_admit()` 逐条复验（坏行隔离、过期结算准入）；时间超前信封置 `ENVELOPE_TIME_AHEAD` 并对有序类形成屏障、event/receipt 可越序（`REORDERABLE`）；新增公开 `ack(source_token, *, reason=, db=)`；`background_errors` 由基类统一初始化 | 收紧（宿主须接就绪门） |
| `server/institution_transport.py` | +72/−15 | 新增 wire key 代次管理（`ip_wire_key` 表、键变更冻结旧尝试、`INSTITUTION_WIRE_KEY_CHANGED`）；`queue_event(event, *, routes=, control=)` 增 `control` 参数；manifest 准入改走 `_admit` | 收紧（键轮换语义，见 §4.3） |
| `server/receiver_ledger.py` | +74/−45 | 私有类改名公开：`_ReplicaBodies→ReplicaBodies`、`_ReplicaIdentity→ReplicaIdentity`、`_replica_locked→replica_locked`；新增 `ledger_transaction()`；新增 `_execution_gate()` 与 `control_gate` 钩子，未决控制时 execute 返回 `pending/local-control-awaiting-application`、permission 为 False | 破坏（私有 import）+ 行为新增 |
| `server/transports.py` | +142/−135 | 上行路由集合收敛为 `TRANSPORTS`，退役路由抛 `TRANSPORT_ROUTE_RETIRED`；`tx_packet` 打包前记媒体来源；新增 `_Store.control_lock()`/`execution_gate()` 与 `.controls` 旁路锁；`tx_message`/`tx_source` 新增待决控制索引；历史 query 旧桶不再收养，返回 `unknown/previous-query-requires-reconciliation` | 收紧/破坏（mail 路由、query 旧桶语义、旁路文件） |
| `server/wechat_capture_transport.py` | +2/−2 | 仅改名跟随 `replica_locked` | 破坏（同上改名传导） |
| `server/_collector_build.py` | 2 行 | `VERSION` 与 18 项 `SOURCE_HASHES` 更新（16 项换新哈希，`relay/__init__.py`、`server/__init__.py` 不变） | 元数据 |

## 3. 协议层三项硬收紧（上游生产者必读）

### 3.1 `mail` 通道正式退役

- `relay/protocol.py` 新增 `TRANSPORTS = ("oss",)`（注释：mail channel is retired）；`validate_session_reset`、`validate_command` 不再接受 `transport='mail'`；`server/transports.py` 的 `queue_event`、重放路由集合必须 ⊆ `TRANSPORTS`，`_Router` 对退役路由抛 `TransportUnavailable('TRANSPORT_ROUTE_RETIRED')`。
- 影响：任何仍以 `transport='mail'` 构造 session_reset/command、或以 mail 为上行 route 的生产者，信封会被拒（隔离 `FILE_QUEUE_ENVELOPE_REJECTED` 或直接抛错）。
- 澄清：QTrade 的 SMTP/IMAP 邮件指令链是独立系统（`origin transport='email'`），与此处采集通道 `mail` 不是一回事，**不受影响，不要误改**。

### 3.2 command 必填项与默认值的取消

`validate_command`（`relay/protocol.py`）：

| 字段 | 2.2.22 | 2.2.32 |
|---|---|---|
| `kind` / `op` | 缺失时默认当 `send_text` 放行 | 必须显式，且 `kind ∈ {send_text, manual_send}`、`op == 'send_text'`，否则直接拒 |
| `account_epoch` | 缺失时默认 0 | 必须显式为 int（`type(...) is int`），缺失或非 int 拒 `COMMAND_ACCOUNT_EPOCH_INVALID` |
| `business_version` | 存在时才校验 | 必须 `== '2.2'`，缺失即拒 |
| `source_watermark` | 无要求 | 必须为非负 int，缺失即拒（与上一行同报文「Unsupported business version or missing source watermark」） |

连带影响：

- 凡是构造 command/cancel/query 载荷的生产者（服务侧命令模板、重放工具、合成/联调脚本）都必须补齐上述五项；缺一项整封被拒，下行侧落隔离、回执侧落 `COMMAND_VALIDATION_REJECTED`。
- `Codec._validate` 的判定顺序变了：身份与固定字段、载荷校验全部通过后才判时钟（`ENVELOPE_TIME_AHEAD`/`ENVELOPE_EXPIRED`）。同一个坏信封，2.2.32 先报身份/载荷错而不是过期——按错误码分流重试的消费方要按新优先级复核，别把「不再报过期」误读成「信封变好了」。

### 3.3 信封寿命上限（新增）

- 新增 `MAX_LIFETIME_SECONDS = 7*86400+1`（604,801 秒，`relay/protocol.py:281`）：`expires_at - created_at > 604801` 直接 `EnvelopeRejected("ENVELOPE_LIFETIME_TOO_LONG")`，这是新错误码，此前协议层没有寿命概念。
- 本仓现状安全：`HISTORY_SECONDS = 7*86400`（604,800）恰在上限内，`ossbox/institution_snapshots.py` 以它作 `expires` 不会触线。
- 上游若有给 snapshot/receipt/catalog 发长 TTL（>7 天）的生产者，切换后会被整批拒收，必须先砍到 ≤604,801 秒再升采集端。
## 4. 行为与数据面变化

### 4.1 下行逐条准入与过期结算（语义升级，消费方要接得住）

新版把 2.2.22「暂存行整批复验、一坏堵全队」改为逐条准入（`server/file_gateway_transport.py`）：

- `_admit(rows, *, expired_kinds=)` 逐条复验：坏信封单行进 `QUARANTINED` + `FILE_QUEUE_ENVELOPE_REJECTED` 并 ack 掉，不再阻塞后续行；过期行按种类分流。
- `EXPIRED_SETTLEMENT = {command, cancel, query}`：这三类在 collector 侧即使已过期，也以 `allow_expired=True` 验过后交 Bridge 进账本，由账本凭持久证据落**终结回执**（过期命令永不执行，但上游能收到终态，不再是沉默）。`session_reset` 不在此列。
- `REORDERABLE = {event, receipt}`：时钟超前（`ENVELOPE_TIME_AHEAD`）的信封，event/receipt 可越序先行，command/cancel/session_reset 等有序类在它后面形成屏障等待；下载行 code 列会留下 `ENVELOPE_TIME_AHEAD`，`delivery_diagnostics` 也开始上报这类 STORED 行。
- Bridge 相应改造：`_handle_input` 对 command/query/cancel 用 `allow_expired` 进账本；处理顺序常量化为 `DOWNLINK_ORDER`（session_reset → cancel → query → command）；校验失败走 `_reject_input` 隔离且不授予回复通道。

消费要点：上游从此**应当**收到过期 command/query/cancel 的终结回执；若某个下游覆盖层仍按旧语义把过期行本地 ack 吞掉，就会出现「2.2.32 本应给回执、下游却吞了」的悬挂（本仓正有一处，见 §5.2）。

### 4.2 本地控制门：新状态 `local-control-awaiting-application`

- `server/transports.py` 的 `_Store` 新增 `control_lock()`（在 publication 库旁开 `<publication.sqlite3>.controls` 锁文件）与 `execution_gate(command)`：当同 scope 下存在未 ack 的 session_reset，或同 peer、同 context、account_epoch 相同且 `control_version >=` 当前命令的未决 cancel 时，判定本地控制待落定。
- `CollectorBridge.__init__` 把 `adapter.store.execution_gate` 注入为 `ledger.control_gate`；`ReceiverLedger.execute()`/`permission()` 先过这道门：未落定时 execute 返回 `pending / local-control-awaiting-application`，Bridge **不 ack 原始信封、不排回执**，等控制落定后由原信封重试；permission 直接为 False。
- 这是跨进程、跨两库（publication + receiver）的排序机制。消费要点：下游所有把 execute/permission 结果映射为状态的地方，必须把 `pending/local-control-awaiting-application` 识别为「等待重试」，**绝不能落 failed/unknown 终账**；运维上 `.controls` 旁路文件必须可写、不得在运行时清理。
### 4.3 wire key 代次：签名密钥轮换的冻结语义（新增）

`server/institution_transport.py` 在 collector 角色构造时按当前签名密钥算 `_wire_key_tag = sha256(b'institution-wire-v1' + sign_key)`，并在 publication 库建 `ip_wire_key(scope, tag, event_floor)`：

- 已有库首次接入：先拿现钥验存量 `tx_packet` 能否认证；验不过或已有外发尝试且不可信 → 判定轮换：11 张 wire 相关表的旧 scope 行整体改名归档为 `scope:retired:<uuid>` 冻结，`tx_event_route` 未传行置 `uploaded=2`，`event_floor` 保留原生事件最大 seq。
- `queue_event` 对 `event_floor` 之内的旧事件返回其原始 seq 且不重传（崩溃重投不会双发）；后续任何一步发现 tag 与库中记录不符，抛 `INSTITUTION_WIRE_KEY_CHANGED`。
- 消费要点：**禁止手改/删除 `ip_wire_key`，禁止清库重建 publication 库来「解决」钥不符**；轮换过钥之后，2.2.22 看不见 retired scope 的在途尝试，回滚到旧版不是无损操作（见 §4.5）。

### 4.4 archive 媒体索引：老库首开单向迁移

`relay/institution_archive.py` 打开时执行 `_index_existing_media()`：在既有 archive.db 中新建 `ip_archive_media`、`ip_archive_meta` 两表，用一条原子 SQL 从 `ip_archive.body` 的 `$.media` 回填历史引用，打 `media_index` 标记，之后新写入由 `_index_media` 增量维护；媒体引用查询与剪枝从此走索引，不再全表 `json_each` 扫描（性能正向）。

消费要点：大 archive 首开要付出一次回填耗时，且写事务要求库可写——以只读方式打开旧 archive 的工具会直接失败；任何直读 archive.db 的外部程序必须容忍多出两张表。

### 4.5 本地状态库扩展与回滚警告（汇总）

| 位置 | 2.2.32 新增 |
|---|---|
| publication 库 | `ip_wire_key` 表；`tx_pending_control`、`tx_pending_source` 索引 |
| archive 库 | `ip_archive_media`、`ip_archive_meta` 表 |
| publication 库旁 | `<publication.sqlite3>.controls` 锁文件 |

旧版读新库无碍（多余表/索引被忽略），但**回滚到 2.2.22 不是无损的**：retired scope 的在途发布对旧版不可见、wire key 冻结语义丢失、`.controls` 排序不再生效。切换前必须备份 publication/receiver/archive 三库，且把「回滚」预期改成「恢复备份回滚」，不是换回旧 wheel 就能续跑。

### 4.6 BOM 去除：只影响逐字节门，不影响运行

2.2.22 有 5 个文件带 UTF-8 BOM（`relay/file_gateway.py`、`relay/gateway_paths.py`、`relay/institution_archive.py`、`relay/institution_codec.py`、`relay/institution_directory.py`），2.2.32 全部去除。其中 `relay/institution_codec.py` 的整文件 diff 仅此一项，语义零变化。凡是按源码逐字节哈希做验收的门（本仓 `SOURCE_HASHES`、对端冻结门）都必须换基线，不能把哈希全变误判成「18 个文件全改了行为」。

### 4.7 日志与出口细节

- `timing_event` 增加 `level` 参数，`http_started`/`http_completed` 降到 DEBUG：按 INFO 抓 `xunjia.timing` 的监控/告警要同步改级别，否则会「看起来没流量了」。
- `relay/site_egress.py`：透传端口表由私有 `_PORTS` 改名公开 `PASSTHROUGH_PORTS`（值不变）；`gateway_ip()` 先读 `client_gateway()` 的 ContextVar 再回落环境变量，允许多租户同进程分流；引用过私有 `_PORTS` 的外部代码要改名。
## 5. 下游 QTrade 的消费影响与改造单

核对方法：全仓枚举 `from relay…/import server…` 共 93 个符号，逐个与两版 AST 顶层符号对照；6 组子类（`QidianTransport`、`WechatAccountTransport`、`WechatCaptureTransport`、`QidianReceiverLedger`、`QidianCollectorBridge`、`InstitutionNativePort`）的覆盖方法与构造调用逐行核。以下工作树状态以 2026-12-02 本次核查为准，均为**未提交**改动。

### 5.1 确定破坏点（2 处）——工作树已修

| 位置 | 旧写法 | 2.2.32 | 状态 |
|---|---|---|---|
| `src/qtrade_agent/ossbox/retention.py:12,102` | `from server.receiver_ledger import _ReplicaIdentity` 并构造 | 改名 `ReplicaIdentity`（dataclass 字段顺序不变，位置传参可直接平移） | 工作树已改 |
| `src/qtrade_agent/ossbox/wechat_transport.py:10,51` | `from server.receiver_ledger import _replica_locked` 作装饰器 | 改名 `replica_locked`（语义不变） | 工作树已改 |

原样只换 wheel，这两处会在 import 时直接炸（`retention` 是采集宿主装配路径，`wechat_transport` 是微信通道装配路径），所以「先改名、再换轮」顺序不可颠倒。除此之外 93 个符号在两版都在，**没有第三处符号级断裂**。

### 5.2 企点下行覆盖层未对齐新准入语义（确定行为不兼容，未改）

`src/qtrade_agent/ossbox/institution_receiver.py` 本轮未动（文件头还自称 pinned 2.2.22）。其中 `QidianTransport._poll_pending(limit, control_intake)` 在 control_intake 路径上是自己复刻的一套准入：只对 `kind == 'command'` 用 `allow_expired`，过期的 query/cancel 走 `ack(reason='ENVELOPE_EXPIRED')` 就地吞掉；`poll()` 又直调 `FileGatewayTransport.poll`，把基类新版 `_admit`（§4.1）整条绕开。

后果与 §4.1 的新合同正面冲突：经企点路径进来的过期 query/cancel 收不到账本终结回执，上游会悬挂或重复发 query；时间超前行的屏障/越序语义在企点路径上也不成立。

他们应该改造：让该覆盖复用基类 `_admit` 语义（`expired_kinds` 含 command/cancel/query）后再叠加自己的 peer 公平排序与 `CONTEXT_IDENTITY_CONFLICT` 过滤；补两条定向用例（过期 query、过期 cancel 各一），断言落终结回执且不执行、不是 ack 后消失。
### 5.3 新状态/错误码在 QTrade 零映射（未改，切换前必须定性）

全仓检索确认：下列 2.2.32 新引入的状态与错误码，在 QTrade 中无任何映射、文案或告警处理。切换后它们会以陌生字符串出现在回执、progress errors 与投递诊断里，按旧语义猜测会出事——逐条定性如下，也是改造清单：

| 新码/状态 | 定性（下游应这样处理） |
|---|---|
| `local-control-awaiting-application`（status=`pending`） | 等待重试，不是失败：不得落 failed/unknown 终账，不得据此告警 |
| `previous-query-requires-reconciliation`（status=`unknown`） | 进对账流程：禁止把旧 query 自动重试成新命令 |
| `ENVELOPE_TIME_AHEAD` | 时钟超前等待：延迟重试 + 观察时钟漂移，不要按坏件隔离 |
| `ENVELOPE_LIFETIME_TOO_LONG` | 生产者缺陷终态：回生产者改 TTL，不要在消费侧放行 |
| `FILE_QUEUE_ENVELOPE_REJECTED` | 隔离终态：保留隔离区证据供查，不自动重投 |
| `TRANSPORT_ROUTE_RETIRED` | 配置缺陷终态：查生产者为何还在发 mail 路由 |
| `COMMAND_REPLY_TRANSPORT_UNAVAILABLE` | 配置缺陷终态：查命令 `transport` 字段与路由表 |
| `INSTITUTION_WIRE_KEY_CHANGED` | 停机核钥：停采集、核对 sign_key 与 `ip_wire_key`，禁止清库绕过 |
| `EGRESS_OPENER_CONFLICT` | 出口配置冲突：查 egress opener 注册，先修配置再放行 |

另需同步更新的运维面：`xunjia.timing` 的 http 起止日志已降 DEBUG（§4.7），抓取规则不改会误判无流量。

### 5.4 钉版与制品链：已做大半，剩三处收口

已完成（工作树未提交）：

- `vendor/` 已换 2.2.32 实物（旧件删除），SHA 与 §1 一致；`pyproject.toml`、`installer/rootfs/requirements.in`、`installer/rootfs/requirements.lock`、`installer/rootfs/wheels.expected` 四处钉版已同改。
- `tests/acceptance/test_spec_runtime_wheel_20261102.py` 已改钉 `VERSION="2.2.32"`、`WHEEL_SHA256=cfda…` 与 16 条新 `SOURCE_HASHES`；新增 `tests/fixtures/runtime-2.2.32-acceptance.md/.zip`（131 项冻结行为回归继续跑，归档名沿革已在夹具说明标注）。
- 宿主接线已跟上新契约：`ossbox/institution.py` 构造 NativePort 已显式传 `identity_epoch`；`ossbox/capture_coordination.py` 已给微信采集适配器接 `readiness_guard`/`publication_guard`（否则新默认恒 False 会让采集 I/O 一直 COLLECTOR_NOT_READY）；`tests/conftest.py` 新增 `leased_collector`/`registered_host` 夹具；`tests/test_xunjia_file_gateway_host.py` 已按 `object_store` 收到 `TypeError` 的新现实改断言。

还差：

1. `tests/test_windows_compat_20261030.py:180-181` 仍断言 `==2.2.22` 与旧 wheel 文件名——**切换后确定红，必须同批改**。
2. `vendor/README.md` 仍以 2.2.22 为「正式 SDK」：按既有惯例只追加 2.2.32 新节，不改旧节。
3. `institution_receiver.py:1` 的 docstring 仍写 pinned 2.2.22：随 §5.2 改造一并更新，避免后人按旧口径读代码。

### 5.5 不用改（已核对）

- 桥的现行构造（`institution.py` 只传 `{'oss': adapter}` 与必填参数）与新签名兼容；`QidianCollectorBridge(**kwargs)` 透传也兼容。
- `HISTORY_SECONDS=604,800` 在信封寿命上限内，snapshot 有效期不用动。
- 微信 `wxpeer-` 编码字节两版完全一致，现有自拼逻辑可继续跑；建议（非强制）改调公共 `wechat_peer()` 收口径，防止将来再漂移。
- 邮件指令链（`origin transport='email'`）与被退役的采集 `mail` 通道无关，不用动（§3.1）。
## 6. 互通矩阵、升级顺序与各方改造单

### 6.1 混版互通（静态推定，未经动态联调）

| 生产者（发信封） | 消费者（采集端） | 结论 |
|---|---|---|
| 2.2.32 | 2.2.32 | 目标态 |
| 2.2.32 | 2.2.22 | 大体可收（新信封是旧校验的子集）；但过期结算语义不同：旧侧会把过期 query/cancel 本地 ack 吞掉，新服务若等终结回执将悬挂；控制门与 wire key 语义旧侧没有。仅可作短时过渡 |
| 2.2.22 | 2.2.32 | **高危**：缺 command 必填项、走 mail 通道、TTL>7 天的信封会被拒或隔离； session_reset 走 mail 直接被拒。禁止以此组合长期运行 |

**升级顺序钉死：生产者先行**（先补齐 §3.2 五项字段、停 mail、砍 TTL，观察拒收清零）→ 再同批升采集端运行包与 QTrade 宿主改造；或者全系统同窗口切换。**禁止只先升采集端。**

### 6.2 上游（服务侧生产者 / 工作台目录生产方）应改造

1. 命令模板补齐 `kind`、`op`、`account_epoch`、`business_version='2.2'`、`source_watermark` 五项（§3.2），重放/联调脚本同样纳入，不要只改主路径。
2. 全面停用 `transport='mail'` 与含 mail 的 route 集合，只留 `oss`；路由层对 `TRANSPORT_ROUTE_RETIRED` 出告警，别让它静默堆积。
3. 信封 TTL 审计：所有种类的 `expires_at - created_at` 砍到 ≤604,801 秒（§3.3）。
4. 目录快照生产对齐新校验：accounts 的 paths 必须等于 `account_paths()` 的结果、`(channel, account_uid)` 不得重复、`online` 必须是布尔、capabilities 为 ≤80 字符的字符串列表、revision 为 ≥1 的 int、stamp 不得超前本机时钟 60 秒；组织错误码保持 `ORG_*` 规范。
5. 微信采集授权发放：grants 文件保持属主-only 权限与大小上限；ready/attribution/chunk 生产方按新校验自查（校验拆分了但字段合同不变，原样合格的不用改格式）。
6. 监控侧跟上：`xunjia.timing` 改 DEBUG 抓取；§5.3 的新码族纳入告警映射；`ENVELOPE_TIME_AHEAD` 出现时先查时钟漂移而不是隔离信封。

### 6.3 对端（xunjia-agent 运行包维护方）应配合

1. 为 2.2.32 源码打 tag/冻结提交，交付与 wheel 内 18 项 `SOURCE_HASHES` 一一对应的源码基线——2.2.22 那次「vendor wheel 对不上任何已提交快照」的欠账不要在 2.2.32 重演。
2. 确认其它消费方（如 NJCB 线）同步处理两处改名与协议收紧，并给出混版窗口的明确起止与回滚口径（注意 §4.5：回滚须配备份恢复）。
3. 确认内部收窄的变化无外部依赖：如 `wechat_capture._backfill` 返回值由元组改单值（本仓未 import 它），其它仓若有引用需同步。
## 7. 迁移顺序与回归门（本轮均未执行）

1. 先落 §5.2（企点 `_poll_pending` 对齐）、§5.3（新码映射）、§5.4（windows_compat 钉版等三处收口），每个改造配对应定向用例，测试先行。
2. 跑 wheel 冻结验收（`tests/acceptance/test_spec_runtime_wheel_20261102.py`：版本、整包 SHA、源码哈希、131 项行为回归对新夹具全绿）。
3. 跑 ossbox 定向面：institution 装配、retention、微信传输与采集就绪门、过期 query/cancel 终结回执新用例。
4. 按既有纪律全量：Agent 用项目解释器、无外部 `PYTHONPATH` 单进程全量；WinAgent（WSL + Windows 原生）、控制台（Vitest/类型检查/构建/e2e）、安装器（pytest + Pester）各自全量。只认本轮实测，不搬历史绿灯。
5. 重出候选包并解包复核 rootfs 内嵌 wheel 与四处钉版一致；**现役 1.0.10（基于 2.2.22）不可热替换**。切换窗口按 §6.1 顺序执行，切换前备份 publication/receiver/archive 三库。
6. 回滚预案按「恢复备份 + 换回旧 wheel」制定，不要按「只换 wheel」预期（§4.5）。

## 8. 置信与未核

- 已逐行读 diff 的部分：protocol、collector_bridge、file_gateway 系、gateway_paths、institution_archive、institution_directory、qtrade_native_port、site_egress、wechat_capture 的校验拆分，以及 file_gateway_transport、institution_transport、receiver_ledger、transports 的关键段。符号层用静态 AST 对 93 个 import 与 6 组子类覆盖做了双版差集。
- 未动态验证：本轮未在 2.2.32 上跑任何 QTrade 测试；§6.1 互通结论是静态推定；大 archive 首开回填耗时未测；工作树中与本报告无关的在途改动（企点发送等待 60 秒等）不在背书范围。
- 需对端确认：2.2.32 源码 tag/冻结基线、其它消费方的同步状态、混版窗口安排（§6.3）。
- 本文为对比与改造清单，不构成可交付结论；是否切换、何时切换，等安琳裁决。