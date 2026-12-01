"""store 模块(02 §2.2.8)—— 唯一读写 ``agent.db`` 的地方;其它模块经本模块的方法,不互相读对方的表。

硬约束(逐字来自 02 §2.2.8 / §2.8.1 / 06 §2.9.2 / §2.12):
- ``ingest(msg) -> (inserted, changed, id)``;``changed`` = 撤回标记翻转 / 并进我方出向行 二者之一;
  撞上去重键、内容无变化的已存在行 ``(False, False)`` ⇒ 调用方不发事件(重扫不重放)。
- ``ingest_batch(msgs, cursor_update)`` 在**一个** ``BEGIN IMMEDIATE … COMMIT`` 里先 upsert ``sessions``、再写 ``messages``、再推 ``cursors``;
  ``msgs`` 为空而 ``cursor_update`` 非空时只推游标、不得早退。
- 出向(``dir='out'``)与入向共用本入口;``bus`` 不得绕过 store 直插 ``messages``。
- 入向轮询撞到自己发的:同账号 ``dir='out' AND state IN ('SENDING','UNCONFIRMED')`` 且(``fingerprint`` 相同 或 同 ``session_id`` + ``norm(text)`` 相等 + 两侧非空 + ``|ts 差| ≤ out_merge_window_s``)→ 合并进那一行;
  多候选取 ``|读到的行 ts − 出向行 ts|`` 最小、并列取更早写入;一条读到的行只合并一次。
- QQ ``message_id`` 复用:同键且 ``|ts 差| > 1h`` 判新消息,``ext_msg_id`` 追加 ``#n``。
- 并发:单写连接;事务整体互斥(``_tx_lock``)。只读查询可以使用独立的 WAL 快照。
"""
from __future__ import annotations
import asyncio
import hashlib
import os
import sqlite3
import threading
import time
import urllib.parse
from contextlib import closing, contextmanager, nullcontext, suppress
from typing import Any, Callable, Iterator, Optional
from ..ids import message_id, ulid
from ..models import Message
from .locking import LockedConnection
from .message_merging import IngestResult, compute_fingerprint
from .message_batches import CursorUpdate, Cursor, MessageBatches
from .account_lifecycle import SeqExhausted, AccountLifecycle
from .activity import EventRecords, JobRecords
from .commands import CommandRecords

SCHEMA_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "schema_agent.sql")

#: 02 §3.3:``migrations/NNNN_name.sql`` 顺序脚本;``0001_baseline`` 即 ``schema_agent.sql`` 全文,不单独放文件。
MIGRATIONS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "migrations")
BASELINE_VERSION = 1
BASELINE_NAME = "0001_baseline_docs02_v0.4.6"


def migration_scripts() -> list[tuple[int, str, str]]:
    """``migrations/NNNN_name.sql`` 升序 ``[(version, name, path)]``(02 §3.3);基线及以下的编号不算迁移。"""
    if not os.path.isdir(MIGRATIONS_DIR):
        return []
    # 0001 = 基线,由 schema_agent.sql 建
    return sorted((number, name[:-4], os.path.join(MIGRATIONS_DIR, name))
                  for name in os.listdir(MIGRATIONS_DIR)
                  if name.endswith(".sql") and name[:4].isdigit() and (number := int(name[:4])) > BASELINE_VERSION)


def code_schema_version() -> int:
    """本版代码能把库迁到的最高版本(= 02 §3.8 的 ``SUPPORTED_SCHEMA.max``)。"""
    scripts = migration_scripts()
    return scripts[-1][0] if scripts else BASELINE_VERSION

#: 02 §2.8.4:库开 auto_vacuum=INCREMENTAL(**建库时设定,之后改不了**)⇒ 必须排在建表之前、journal_mode 之前。
#: 🔴 D-05:这条 PRAGMA 即使值不变也会提交一次写(库头偏移 24/92 变更计数 +1)⇒ 已是 2 的库**不再执行**,
#: 否则 ``--init-db`` 重跑时主库 sha256 会变(03 §8b.3 M1-12b ①「幂等 = 一条语句都不写」)。见 ``Store.open``。
AUTO_VACUUM_PRAGMA = "PRAGMA auto_vacuum=INCREMENTAL"
AUTO_VACUUM_INCREMENTAL = 2

PRAGMAS = (
    "PRAGMA journal_mode=WAL", "PRAGMA synchronous=NORMAL", "PRAGMA busy_timeout=5000",
    "PRAGMA foreign_keys=ON", "PRAGMA temp_store=MEMORY", "PRAGMA cache_size=-65536", "PRAGMA wal_autocheckpoint=2000",
)

QQ_ID_REUSE_MS = 3600 * 1000


def _now_ms() -> int:
    return int(time.time() * 1000)


class StoreCorrupt(Exception):
    """``agent.db`` 打不开 / 不是 SQLite / ``PRAGMA quick_check`` 不过(02 §2.6:拒绝启动,指向最近备份)。"""


class SchemaTooNew(Exception):
    """库 ``schema_version`` 高于本版代码支持上限(02 §3.8:拒绝启动指向备份;降级不支持)。"""


class Store(AccountLifecycle, MessageBatches, EventRecords, CommandRecords, JobRecords):
    def __init__(self, path: str = ":memory:", *, clock: Callable[[], int] = _now_ms,
                 out_merge_window_s: int = 60, capture_text: bool = True):
        self.path = path
        self._clock = clock
        self.out_merge_window_ms = out_merge_window_s * 1000
        self.capture_text = capture_text
        self.capture_retention_days = self.command_retention_days = 30
        self.media_retention_days = 7
        self.retention_critical_cap = None
        self._con: Optional[sqlite3.Connection] = None
        self._tx_lock = threading.RLock()
        self._read_local = threading.local()
        self._read_lock = threading.Lock()
        self._read_slots = threading.BoundedSemaphore(4)
        self._read_pool: list[sqlite3.Connection] = []
        #: `jobs.expires_ms` 的保留期(天)。缺省 = `[retention] export_jobs_days` 的已登记缺省值 7
        #: (docs/07 [retention];R4-13「jobs 随产物 7 天」),装配方按配置覆盖(见 `api/app.py` 的 `create_api`)。
        #: 🔴 此前 `expires_ms` **全程没有写点** ⇒ #52 `GET /exports/{job_id}` 的 `expires_at` 恒 null。
        self.job_retention_days = 7

    @staticmethod
    def _record_error_since(c: sqlite3.Connection, id: str, state: str, now: int) -> None:
        if state == "error":
            # ① 进 error(迁入 error 时写当前 epoch ms);已在 error 的重复迁入不覆盖原时刻
            c.execute("UPDATE account_runtime SET error_since_ms = ?, updated_ms = ? WHERE account_id = ? AND error_since_ms IS NULL", (now, now, id))
        else:
            # ② 离 error(迁出到任一非 error 态时清 NULL)
            c.execute("UPDATE account_runtime SET error_since_ms = NULL, updated_ms = ? WHERE account_id = ? AND error_since_ms IS NOT NULL", (now, id))

    def pool_used_mb(self, *, exclude_id: Optional[str] = None) -> int:
        """R6-55:``exclude_id`` = start/restart 时排除自身(created 已计入 used,不排除则预算恰好只够一个时自己起不来)。"""
        if exclude_id is None:
            return int(self.con.execute(self.POOL_USED_SQL).fetchone()[0])
        return int(self.con.execute(self.POOL_USED_SQL + " AND id<>?", (exclude_id,)).fetchone()[0])

    # ------------------------------------------------------------------ 打开 / 迁移
    def open(self) -> "Store":
        # 02 §2.6:已有库先 `PRAGMA quick_check` —— 损坏/不是 SQLite ⇒ 拒绝启动并指向最近备份,**不动该文件**。
        # 新建库(文件不存在或零字节)与 :memory: 跳过:没有内容可校验。
        preexisting = self.path != ":memory:" and os.path.exists(self.path) and os.path.getsize(self.path) > 0
        probed = preexisting and self._probe_readonly()
        con = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None, factory=LockedConnection)
        con.guard = self._tx_lock
        con.row_factory = sqlite3.Row
        if preexisting and not probed:      # 只读探测开不了(极少:目录不可写等)⇒ 退回原读写连接上判
            self._quick_check(con)
            self._check_supported(con)      # 02 §3.8:库比代码新 ⇒ 在动 PRAGMA/写任何一页之前就拒绝,库文件一字不改
        # 读 ``PRAGMA auto_vacuum`` 不写库;只有不是 INCREMENTAL(新建库读回 0)时才设,已是 2 的库字节不动(D-05)
        pragmas = PRAGMAS
        if con.execute("PRAGMA auto_vacuum").fetchone()[0] != AUTO_VACUUM_INCREMENTAL:
            pragmas = (AUTO_VACUUM_PRAGMA,) + PRAGMAS
        for p in pragmas:
            with suppress(sqlite3.OperationalError):    # :memory: 下 WAL 不适用
                con.execute(p)
        self._con = con
        self._migrate()
        self._ensure_native_capture_source()
        self._seed()
        return self

    def close(self) -> None:
        if self._con is not None:
            with suppress(sqlite3.Error):
                self._con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self._con.close()
            self._con = None
        with self._read_lock:
            for reader in self._read_pool:
                reader.close()
            self._read_pool.clear()

    @property
    def con(self) -> sqlite3.Connection:
        assert self._con is not None, "store not opened"
        return getattr(self._read_local, "connection", self._con)

    def _read_connection(self) -> sqlite3.Connection:
        uri = "file:" + urllib.parse.quote(os.path.abspath(self.path)) + "?mode=ro"
        source = sqlite3.connect(uri, uri=True, check_same_thread=False, isolation_level=None)
        source.row_factory = sqlite3.Row
        return source

    def read_snapshot(self, fn: Callable, /, *args, **kwargs):
        """Run a synchronous read on a bounded, separate WAL connection."""
        if self.path == ":memory:" or hasattr(self._read_local, "connection"):
            return fn(*args, **kwargs)
        with self._read_slots:
            with self._read_lock:
                assert self._con is not None, "store not opened"
                reader = self._read_pool.pop() if self._read_pool else self._read_connection()
            self._read_local.connection = reader
            try:
                reader.execute("BEGIN")
                return fn(*args, **kwargs)
            finally:
                del self._read_local.connection
                reader.rollback()
                with self._read_lock:
                    if self._con is not None:
                        self._read_pool.append(reader)
                    else:
                        reader.close()

    def backup_to(self, target: sqlite3.Connection) -> None:
        if self.path == ":memory:":
            self.con.backup(target)
        else:
            # A writer's transaction guard must never cover the online copy.
            with closing(self._read_connection()) as source:
                source.backup(target, pages=256)

    def _quick_check(self, con: sqlite3.Connection) -> None:
        """02 §2.6:损坏 ⇒ 拒绝启动、日志指向最近备份。``quick_check(1)`` 见到第一处错误即停(不做全量 integrity_check)。"""
        recovery_hint = "请按 02 §3.3 用 /var/lib/qtrade/backup 下最近一份备份替换后重试"
        try:
            row = con.execute("PRAGMA quick_check(1)").fetchone()
        except sqlite3.DatabaseError as e:
            con.close()
            raise StoreCorrupt(f"{self.path} 打不开或不是 SQLite 数据库文件({e});已停止,该文件一字未改。{recovery_hint}") from e
        got = str(row[0]).lower() if row else "(空)"
        if got != "ok":
            con.close()
            raise StoreCorrupt(f"{self.path} 完整性校验未通过(PRAGMA quick_check = {got});已停止,该文件一字未改。{recovery_hint}")

    def _probe_readonly(self) -> bool:
        """损坏 / 过新判定用**只读**连接做(e2e-rootfs-2 O-1)。

        读写连接关闭时若库旁有未检查点的非空 ``-wal``,SQLite 会把它**检查点并回主库**并删掉 ``-wal/-shm``
        ⇒ 拒绝路径(退 3/4)也改了主库字节。``mode=ro`` 连接不写主库、不写 ``-wal``、关闭时不做检查点,
        且**会读到 WAL 里尚未合并的数据**(不用 ``immutable=1``:它无视 WAL,会漏看 WAL 里的 ``schema_version`` 行)。
        只读连接可能新建空 ``-wal`` / ``-shm``(索引文件),探测完把**本次新建的**删掉,目录恢复原状。
        开不了只读连接(``SQLITE_CANTOPEN``)⇒ 回 False,由调用方退回读写连接上判。
        """
        side = [self.path + "-wal", self.path + "-shm"]
        existed = {f: os.path.exists(f) for f in side}
        uri = "file:" + urllib.parse.quote(os.path.abspath(self.path)) + "?mode=ro"
        try:
            try:
                ro = sqlite3.connect(uri, uri=True, check_same_thread=False, isolation_level=None)
            except sqlite3.OperationalError:
                return False
            with closing(ro):
                try:
                    ro.execute("PRAGMA schema_version").fetchone()      # 触发真正打开文件
                except sqlite3.DatabaseError as e:
                    if (getattr(e, "sqlite_errorcode", 0) & 0xFF) == sqlite3.SQLITE_CANTOPEN:
                        return False
                self._quick_check(ro)
                self._check_supported(ro)
            return True
        finally:
            for f in side:
                if not existed[f] and os.path.exists(f) and (not f.endswith("-wal") or os.path.getsize(f) == 0):
                    with suppress(OSError):
                        os.remove(f)

    def _too_new(self, cur: int, code_v: int) -> "SchemaTooNew":
        return SchemaTooNew(f"{self.path} 的 schema_version={cur} 高于本版 Agent 支持的上限 {code_v}:"
                            f"这个库是更高版本的 Agent 建的,拒绝启动(02 §3.8,降级不支持)。"
                            f"请换回对应版本的 Agent,或按 02 §3.3 用备份回滚;该文件一字未改")

    @staticmethod
    def _existing_schema_version(con):
        if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_version'").fetchone():
            return con.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] or 0
        return None

    def _check_supported(self, con: sqlite3.Connection) -> None:
        """只读判一次库版本上限(02 §3.8);没有 ``schema_version`` 表的库交给 ``_migrate`` 建基线。"""
        cur = self._existing_schema_version(con)
        if cur is None:
            return
        code_v = code_schema_version()
        if cur > code_v:
            con.close()
            raise self._too_new(cur, code_v)
        # Additive migrations retain the baseline mail-column requirements.
        if cur >= BASELINE_VERSION:
            for table, columns in {"mail_inbox": {"effective_protocol", "idempotency_key"}, "mail_outbox": {"render_notes"}}.items():
                found = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
                if found and not columns.issubset(found):
                    raise StoreCorrupt(f"Database version matches but {table} lacks required columns; use its matching software or an explicitly reviewed migration")

    def _apply_script(self, version: int, name: str, sql: str) -> None:
        """一个脚本 = 一个事务 + 一行 ``schema_version``(02 §3.3;含脚本 sha256)。"""
        with self._tx_lock:
            # executescript 会先隐式 COMMIT 再逐条执行,不能包在 _tx() 里;DDL 失败即抛(拒绝启动)
            checksum = hashlib.sha256(sql.encode("utf-8")).hexdigest()   # 脚本 sha256,防被改过的脚本重跑(02 §3.1)
            if self.con.in_transaction:
                raise RuntimeError("migration requires an idle connection")
            try:
                self.con.executescript("BEGIN IMMEDIATE;\n" + sql)
                self.con.execute("INSERT INTO schema_version(version, name, applied_ms, checksum) VALUES (?, ?, ?, ?)",
                                 (version, name, self._clock(), checksum))
                self.con.commit()
            except BaseException:
                self.con.rollback()
                raise

    def _migrate(self) -> None:
        """基线 DDL + ``migrations/NNNN_name.sql`` 顺序迁移(02 §3.3;§2.1 步 4:迁移失败拒绝启动)。

        幂等:库已是最新 ⇒ 一条语句都不写。库版本高于本版代码上限 ⇒ 拒绝启动(02 §3.8,降级不支持),库文件不动。
        """
        code_v = code_schema_version()
        cur = self._existing_schema_version(self.con)
        if cur is None:
            with open(SCHEMA_PATH, encoding="utf-8") as f:
                self._apply_script(BASELINE_VERSION, BASELINE_NAME, f.read())
            cur = BASELINE_VERSION
        if cur > code_v:                                # 兜底(``open()`` 已对已有库提前判过一次)
            raise self._too_new(cur, code_v)
        for version, name, path in migration_scripts():
            if version <= cur:
                continue
            with open(path, encoding="utf-8") as f:
                self._apply_script(version, name, f.read())

    def db_size_mb(self) -> tuple[float, float]:
        if self.path == ":memory:":
            return 0.0, 0.0
        def size_mb(path):
            return round(os.path.getsize(path) / 1048576, 2) if os.path.exists(path) else 0.0
        return size_mb(self.path), size_mb(self.path + "-wal")

    def schema_version(self) -> int:
        """库当前 schema 版本(``schema_version`` 最后一行);空表回 0。"""
        return self.con.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] or 0

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._tx_lock:
            self.con.execute("BEGIN IMMEDIATE")
            try:
                yield self.con
            except BaseException:
                if self.con.in_transaction:
                    self.con.execute("ROLLBACK")
                raise
            else:
                self.con.execute("COMMIT")
    # ------------------------------------------------------------------ 账号生命周期(02 §3.4.1 / §2.6;00 §8.1)
    RUNTIME_KIND = {"qidian": "redroid", "qq": "napcat", "wechat": "wechat_pc"}
    ID_PREFIX = {"qidian": "qd", "qq": "qq", "wechat": "wx"}
    STATES = ("created", "provisioning", "starting", "login_required", "logging_in", "running", "degraded", "stopping", "stopped", "error", "disabled")

    ACCOUNT_PATCHABLE = ("label", "quota_mb", "capture_text", "retention_days", "media_policy_json", "remember", "credential_ref", "auto_recover", "settings_json")
    # ------------------------------------------------------------------ 资源池(02 §2.2.5;00 §7.6)
    POOL_USED_SQL = "SELECT COALESCE(SUM(quota_mb), 0) FROM accounts WHERE host='wsl' AND enabled=1 AND state NOT IN ('stopped','disabled','error')"
    # ------------------------------------------------------------------ ingest
    #: 02 §2.8.8「写入报错先判磁盘满」:装配方(``app.py``)把 ``maintenance.guard_write`` 挂上来。
    #: 缺省是空壳上下文 ⇒ 未装配 maintenance 时行为与从前逐字相同。
    write_guard: Callable[[str], Any] = staticmethod(lambda what: nullcontext())


class AsyncStore:
    """02 §2.2.8 并发:写锁按账号分片(``dict[account_id → asyncio.Lock]``),同号串行、异号不阻塞;阻塞 I/O 经 ``to_thread`` 离开事件循环。"""

    def __init__(self, store: Store):
        self.sync = store
        self._locks: dict[str, asyncio.Lock] = {}

    def lock_for(self, account_id: str) -> asyncio.Lock:
        lk = self._locks.get(account_id)
        if lk is None:
            lk = self._locks[account_id] = asyncio.Lock()
        return lk

    async def ingest(self, msg: Message, **kw) -> IngestResult:
        async with self.lock_for(msg.account_id):
            return await asyncio.to_thread(self.sync.ingest, msg, **kw)

    async def ingest_batch(self, account_id: str, msgs: list[Message], cursor_update: Optional[CursorUpdate] = None, **kw):
        async with self.lock_for(account_id):
            return await asyncio.to_thread(self.sync.ingest_batch, msgs, cursor_update, **kw)

    async def run(self, account_id: Optional[str], fn: Callable, *args, **kw):
        """其它写操作:有账号维度的走该账号的分片锁;无账号维度直接进线程池。"""
        if account_id is None:
            return await asyncio.to_thread(fn, *args, **kw)
        async with self.lock_for(account_id):
            return await asyncio.to_thread(fn, *args, **kw)
