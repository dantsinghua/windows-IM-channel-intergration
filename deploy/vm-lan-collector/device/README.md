# 外部 Android 设备适配

`external_device_options(cfg, accounts_dir=...)` 返回配置以及冻结 `AgentApp` 的 `containers`、`adb`、`fs` 三个注入参数。只识别 `qd01` 和 VM 已登记的完整容器 ID。检查每次向 Docker 读取运行状态、镜像、真实名称、标签、回环端口和可写 `/data` 的真实挂载。原生 `RuntimeInfo.container` 是逻辑槽名；`containers.inspect("qtrade-qd01").name` 返回物理容器名。

| 对象 | 实际值 |
|---|---|
| 逻辑槽 / 物理容器 | `qd01` / `qtrade-vmlan-qd01` |
| 物理数据 | `/var/lib/qtrade-vmlan-qd01/data` |
| 逻辑数据路径 | `<accounts_dir>/qd01/data` 指向上述源路径的绝对符号链接 |
| 回环设备 | 现有 ADB server 位于 `127.0.0.1:16000`，唯一目标 `127.0.0.1:16001` |
| 设备生命周期 | 由 VM 既有 systemd 单元管理 |

运行服务用户无需加入 Docker 组。生产落地时，管理员应将固定无参脚本 `qtrade-vmlan-qd01-inspect` 安装在 root 独占写权限的 `/usr/local/libexec` 下，以 root:root、0755 安装；相应 sudoers 样本按 0440 安装前先用 `visudo -cf` 检查。不要授权可由其他用户改写的副本。helper 固定使用本机 Docker socket，只查询预先登记的不可变 ID，不返回容器环境变量。Python 的 `inspect_command` 为独立验证注入点，正式配置沿用固定默认值。

冻结 Runtime 的数据目录总带 `/qd01/data` 后缀。正式数据根为 `/var/lib/qtrade` 时，部署方要确保 `/var/lib/qtrade/accounts/qd01/data` 是指向已核原卷的绝对链接，站点父目录与链接由受信部署方管理。适配仅核链接及 Docker 所见源路径，没有遍历 Android 数据或授予业务用户访问整个设备卷的权限。镜像、ID、链接、挂载或端口变化均需重新验明；本适配会拒绝未登记的对象。

## 可核验能力

设备元数据走现有回环 ADB 的 smart socket，选择固定设备，仅接受指定系统属性和企点 6907 的软件包状态查询。原生 Docker 创建、启动、停止、删除、exec、日志，以及账号目录创建和清理均被拒绝。不会启动新的 ADB server。只读操作不能代替目标账号、会话、消息和回执的业务证据。

站点预检已在冻结 2.2.32 的实际 Runtime 下认出真实容器；开发测试涵盖物理对象与槽位不符、缺少身份和拒绝破坏动作。另在全新私有 SQLite 库走原账号服务的常规创建和启动，能够分配 qd01；启动试图清理外部设备，进入 error，未产生 self_uid，原容器代次保持一致。

`attach_existing_slot(agent, expected_uid=...)` 在缺少可验证的当前应用会话时返回 `ATTACH_NATIVE_IDENTITY_UNVERIFIED`。冻结登录观察回调会取整份私有登录偏好与前台控件树，不能满足本站的最小读取要求。公开 Android AccountManager 未发现该 APK 注册的账号认证器，官方“我的 → 帐号安全”页也未提供可精确关联该员工号的可见字段。未验证身份时停止账号消费、发送和有账号的目录发布。首次核号使用同一已登记容器和 OS 实际安装包 UID 的两个独立进程，通过进入官方“我的 → 帐号安全”形成的新 `StatSvc.GetDevLoginInfo`，在设备端盲核 app 请求、MSF 成功回执与 app 成功回执，同一操作、ssoSeq、期望员工号、成功码与请求次序都须一致。控制端只接收结构化匹配事实；不查询凭据、设备列表或业务消息。保存的是经完整验证的首核代次及实际原生回执时间。进程、设备、前台身份和撤销信息复查通过，且未到原回执 60 秒期限时，日志轮转不会抹掉这个验证结果；任何复读都不延长原期限。[腾讯企点管理员工](https://cloud.tencent.com/document/product/1177/113705)

`observed_at` 是 Android 回执发生时间，`checked_at` 是本次核验时间。有效期为回执时间起 60 秒。首核后，在相同容器启动、软件包 UID、app 和 MSF 的 PID/启动时钟内，普通 `qidianservice.130`、`qidianservice.255` 的新成功回执可续证。后继候选也允许 `.104` 与 `.241` 经完全相同的双端校验；前者另外得到过实机配对计数，后者有历史脱敏双端核对摘要，其原始逐角色时间不在本次证据内。两进程的 FromServiceMsg 必须指向同一操作与序号，当前身份只读取信封头的 uin 字段。错号、识别到登出、异代、超时或证据不足均停止发布可用状态；设备不会为维持在线而自动导航。私有持久登记位于 `<accounts_dir>/../external-device-session.json`，仅保留代次摘要、已完整验证事件的原生时刻和序号等有限结构化信息。实机已有 4 组普通配对回执，也观测过超过 7 分钟的空闲期；不能保证任意空闲时段都能取得足够新鲜的双端回执。

消息收取、对手会话定位、输入、原生提交与回执尚未在这个适配上开放或验证。即便启动器已装配 QidianUi.send，受限 ADB 也不会放行通用 shell 或任意设备操作。原生应用的数据库读取另有自己的构造入口；正式启动器需在身份未验证时维持账号轮询关闭。

运行开发测试使用冻结源码与对应依赖的 Python，将 `source` 及本目录加入 PYTHONPATH 后执行 `python -m unittest discover -s . -p 'test_*.py' -v`。测试只使用本机临时目录与合成元数据。
