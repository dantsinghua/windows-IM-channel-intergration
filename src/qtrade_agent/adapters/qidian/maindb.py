"""企点主库 ``{uin}.db`` 的只读访问 —— 规格:docs/06 §2.9.5(两条只读铁律:``mode=ro`` 只查增量、不做 ``.backup``、不碰进程)。

两个后端同一接口:
- ``LocalSqliteMainDb``:宿主能直接打开的库文件(单测 / 将来把容器数据卷挂到宿主时用)
- ``AdbMainDb``:产品口径——设备上 ``sqlite3 'file:…?mode=ro'``,经 ``adb -P 16000 -s 127.0.0.1:160NN shell`` 一次调用查完一批表(不逐表起 shell)
调用方(poll.py)只依赖 ``MainDb`` 协议;任何 sqlite 报错统一抛 ``MainDbError(reason)``,``reason ∈ {open_failed, schema_mismatch}``。
"""
from __future__ import annotations
import itertools
import logging
import os
import shlex
import sqlite3
import subprocess
import tempfile
from dataclasses import dataclass
from typing import Optional, Protocol

from ...runtime.runtime import ADB_SERVER_PORT
from .contacts import CONTACT_SQL
from .msgdata import MainDbRow

log = logging.getLogger("qtrade.adapters.qidian.maindb")

MESSAGE_TABLE_GLOBS = ("mr_friend_*_New", "mr_troop_*_New")
QIDIAN_DB_DIR = "/data/data/com.tencent.qidian/databases/"


def db_path_for(self_uid: str) -> str:
    return QIDIAN_DB_DIR + self_uid + ".db"


class MainDbError(RuntimeError):
    OS_ERRORS = frozenset({"EACCES", "EPERM", "ENOTDIR", "ETIMEDOUT", "NOT_REGULAR", "ADB_TRANSPORT", "STAT_FAILED"})

    def __init__(self, reason: str, detail: str = "", *, os_error: str | None = None):
        self.os_error = os_error if os_error in self.OS_ERRORS else None
        detail = self.os_error or detail
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason


@dataclass(frozen=True)
class GapStats:
    mn: int
    mx: int
    cnt: int
    first_ts: int
    last_ts: int


class MainDb(Protocol):
    def exists(self) -> bool: ...
    def list_message_tables(self) -> list[str]: ...
    def last_row_peer(self, table: str) -> Optional[tuple[str, int]]: ...          # (hex(frienduin), istroop) of ORDER BY _id DESC LIMIT 1
    def last_id_uniseq(self, table: str) -> Optional[tuple[int, int]]: ...        # (_id, uniseq) of ORDER BY _id DESC LIMIT 1
    def uniseq_at(self, table: str, row_id: int) -> Optional[int]: ...
    def rows_after(self, table: str, last: int) -> list[MainDbRow]: ...
    def reply_source_uniseqs(self, table: str, shmsgseq: int, msg_uid: int) -> list[int]: ...   # ≤ 2 个 uniseq(R6-116 确定性关联)
    def group_gap_stats(self, table: str, since_s: int) -> Optional[GapStats]: ...
    def list_contact_source_rows(self) -> list[tuple[str, str, str, str]]: ...


def _q(table: str) -> str:
    if '"' in table:
        raise MainDbError("schema_mismatch", f"bad table name {table!r}")
    return f'"{table}"'


ROW_COLS_7 = "_id, issend, time, msgtype, uniseq, hex(senderuin), hex(msgData)"
ROW_COLS = ROW_COLS_7 + ", hex(extStr)"      # 第 8 列 = R6-116 引用对象来源

_no_extstr_warned = False


def _missing_extstr(e: MainDbError) -> bool:
    """只认「表里没有 extStr 列」这一种报错:引用是附加信息,缺列不得拖垮正文读取(其余 schema 问题照常上抛)。"""
    global _no_extstr_warned
    s = str(e)
    if e.reason != "schema_mismatch" or "no such column" not in s or "extStr" not in s:
        return False
    if not _no_extstr_warned:
        _no_extstr_warned = True
        log.warning("qidian 主库会话表缺 extStr 列:本表按无引用读取正文(每进程只告警一次)")
    return True


def _reply_uniseq_sql(table: str, shmsgseq: int, msg_uid: int) -> str:
    return f"SELECT uniseq FROM {_q(table)} WHERE shmsgseq={int(shmsgseq)} AND msgUid={int(msg_uid)} LIMIT 2"


class LocalSqliteMainDb:
    """本地文件后端。每次调用都 ``mode=ro`` 打开、用完即关(WAL 读事务自带一致快照)。"""

    def __init__(self, path: str):
        self.path = path

    def exists(self) -> bool:
        return os.path.exists(self.path)

    def _conn(self) -> sqlite3.Connection:
        try:
            return sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)
        except sqlite3.Error as e:
            raise MainDbError("open_failed", str(e)) from e

    def _run(self, sql: str, params=()):
        con = self._conn()
        try:
            return con.execute(sql, params).fetchall()
        except sqlite3.OperationalError as e:
            raise MainDbError("schema_mismatch", str(e)) from e
        except sqlite3.Error as e:
            raise MainDbError("open_failed", str(e)) from e
        finally:
            con.close()

    def list_message_tables(self) -> list[str]:
        rows = self._run(
            "SELECT name FROM sqlite_master WHERE type='table' AND (name GLOB ? OR name GLOB ?)", MESSAGE_TABLE_GLOBS)
        return [r[0] for r in rows]

    def last_row_peer(self, table: str) -> Optional[tuple[str, int]]:
        rows = self._run(f"SELECT hex(frienduin), istroop FROM {_q(table)} ORDER BY _id DESC LIMIT 1")
        return (rows[0][0], int(rows[0][1])) if rows else None

    def last_id_uniseq(self, table: str) -> Optional[tuple[int, int]]:
        rows = self._run(f"SELECT _id, uniseq FROM {_q(table)} ORDER BY _id DESC LIMIT 1")
        return (int(rows[0][0]), int(rows[0][1])) if rows else None

    def uniseq_at(self, table: str, row_id: int) -> Optional[int]:
        rows = self._run(f"SELECT uniseq FROM {_q(table)} WHERE _id = ?", (row_id,))
        return int(rows[0][0]) if rows else None

    def rows_after(self, table: str, last: int) -> list[MainDbRow]:
        tail = f" FROM {_q(table)} WHERE _id > ? ORDER BY _id LIMIT 500"
        try:
            rows = self._run(f"SELECT {ROW_COLS}" + tail, (last,))
        except MainDbError as e:
            if not _missing_extstr(e):
                raise
            rows = [tuple(r) + ("",) for r in self._run(f"SELECT {ROW_COLS_7}" + tail, (last,))]
        return [MainDbRow(int(r[0]), int(r[1]), int(r[2]), int(r[3]), int(r[4]), r[5] or "", r[6] or "", r[7] or "") for r in rows]

    def reply_source_uniseqs(self, table: str, shmsgseq: int, msg_uid: int) -> list[int]:
        return [int(r[0]) for r in self._run(_reply_uniseq_sql(table, shmsgseq, msg_uid))]

    def group_gap_stats(self, table: str, since_s: int) -> Optional[GapStats]:
        rows = self._run(
            f"SELECT MIN(shmsgseq), MAX(shmsgseq), COUNT(DISTINCT shmsgseq), MIN(time), MAX(time) FROM {_q(table)} "
            f"WHERE shmsgseq > 0 AND time >= ?", (since_s,))
        if not rows or rows[0][2] in (0, None):
            return None
        mn, mx, cnt, f, l = rows[0]
        return GapStats(int(mn), int(mx), int(cnt), int(f), int(l))

    def list_contact_source_rows(self) -> list[tuple[str, str, str, str]]:
        rows = self._run(CONTACT_SQL)
        return [(str(r[0]), r[1] or "", r[2] or "", r[3] or "") for r in rows if len(r) >= 4]


class AdbMainDb:
    """产品后端:``adb -P 16000 -s 127.0.0.1:160NN shell sqlite3 -separator '|' 'file:…?mode=ro' "<sql>"``。

    前置 = ``ensure_root`` 已通过(06 §2.9.5;非 root 读不到 /data/data)。本类不做提权。
    """

    def __init__(self, serial: str, self_uid: str, *, adb: str = "adb", timeout_s: float = 10.0,
                 server_port: int = ADB_SERVER_PORT):
        self.serial = serial
        self.path = db_path_for(self_uid)
        self.adb = adb
        self.server_port = server_port
        self.timeout_s = timeout_s

    def _shell(self, cmd: str, *, stdin: str | None = None, stdout=None) -> str:
        try:
            options = {"input": stdin} if stdin is not None else {}
            options.update({"capture_output": True} if stdout is None else {"stdout": stdout, "stderr": subprocess.PIPE})
            p = subprocess.run([self.adb, "-P", str(self.server_port), "-s", self.serial, "shell", cmd], text=True,
                               timeout=self.timeout_s, check=False, **options)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise MainDbError("open_failed", str(e)) from e
        if p.returncode != 0:
            err = (p.stderr or p.stdout or "").strip()
            reason = "schema_mismatch" if ("no such" in err or "syntax error" in err) else "open_failed"
            raise MainDbError(reason, err)
        return p.stdout or ""

    def _sql(self, sql: str) -> list[list[str]]:
        out = self._shell(f"sqlite3 -separator '|' 'file:{self.path}?mode=ro' {shlex.quote(sql)}")
        return [line.split("|") for line in out.splitlines() if line]

    def _batch_command(self, statements: list[str]) -> tuple[str, str]:
        uri = shlex.quote(f"file:{self.path}?mode=ro")
        script = "BEGIN;\n" + ";\n".join(statements) + ";\nCOMMIT;\n"
        return f"sqlite3 -batch -bail -separator '|' {uri}", script

    def _sql_batch(self, statements: list[str]) -> list[list[str]]:
        command, script = self._batch_command(statements)
        out = self._shell(command, stdin=script)
        return [line.split("|") for line in out.splitlines() if line]

    def _batch_rows(self, statements: list[str]):
        command, script = self._batch_command(statements)
        # Local spool keeps one read-only native invocation without keeping
        # every session's messages resident in the polling worker.
        with tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as output:
            self._shell(command, stdin=script, stdout=output)
            output.seek(0)
            for line in output:
                if line.strip():
                    yield line.rstrip("\r\n").split("|")

    def rows_for_poll(self, requests: dict[str, tuple[int, int | None]]):
        """Read all known tables with cursor verification in one native snapshot."""
        if not requests:
            return
        tables = list(requests)
        without_extstr = set()

        def statements():
            for index, table in enumerate(tables):
                ident = _q(table)
                last, expected = requests[table]
                where = (f"CASE WHEN (SELECT uniseq FROM {ident} WHERE _id={int(last)})={int(expected)} "
                         f"THEN {int(last)} ELSE 0 END") if last > 0 and expected is not None else "0"
                cols = ROW_COLS_7 + ", ''" if table in without_extstr else ROW_COLS
                yield f"SELECT {index}, {cols} FROM {ident} WHERE _id > {where} ORDER BY _id LIMIT 500"

        rows = self._batch_rows(list(statements()))
        try:
            first = next(rows, None)
        except MainDbError as error:
            if not _missing_extstr(error):
                raise
            names = [table.replace("'", "''") for table in tables]
            columns = self._sql_batch([f"SELECT {i}, EXISTS(SELECT 1 FROM pragma_table_info('{name}') "
                                       "WHERE lower(name)='extstr')" for i, name in enumerate(names)])
            without_extstr.update(tables[int(i)] for i, exists in columns if exists == "0")
            rows = self._batch_rows(list(statements()))
            first = next(rows, None)
        source = itertools.chain((first,), rows) if first is not None else ()
        tagged = itertools.groupby(source, key=lambda row: int(row[0]))
        current = next(tagged, None)
        for index, table in enumerate(tables):
            result = []
            if current is not None and current[0] == index:
                result = [MainDbRow(*(int(v) for v in r[1:6]), *r[6:]) for r in current[1] if len(r) == 9]
                current = next(tagged, None)
            yield table, result

    def gap_stats_for_tables(self, tables: list[str], since_s: int):
        if not tables:
            return
        rows = self._sql_batch([
            f"SELECT {i}, MIN(shmsgseq), MAX(shmsgseq), COUNT(DISTINCT shmsgseq), MIN(time), MAX(time) "
            f"FROM {_q(table)} WHERE shmsgseq>0 AND time>={int(since_s)}" for i, table in enumerate(tables)
        ])
        for index, mn, mx, count, first, last in rows:
            if count not in ("", "0"):
                yield tables[int(index)], GapStats(int(mn), int(mx), int(count), int(first), int(last))

    def exists(self) -> bool:
        # stat follows links like -f, but retains failures that a shell predicate hides.
        # Map its C-locale diagnostics on-device; never forward the diagnostic or path.
        command = (
            f"if mode=$(LC_ALL=C stat -L -c %f {shlex.quote(self.path)} 2>&1); then "
            'case "$mode" in '
            '8[[:xdigit:]][[:xdigit:]][[:xdigit:]]) echo 1;; '
            '[1246aAcC][[:xdigit:]][[:xdigit:]][[:xdigit:]]) echo NOT_REGULAR;; '
            '*) echo STAT_FAILED;; esac; else rc=$?; case "$rc:$mode" in '
            '1:*": No such file or directory") echo 0;; 1:*": Not a directory") echo ENOTDIR;; '
            '1:*": Permission denied") echo EACCES;; 1:*": Operation not permitted") echo EPERM;; '
            '1:*": Connection timed out"|1:*": Operation timed out") echo ETIMEDOUT;; '
            '*) echo STAT_FAILED;; esac; fi'
        )
        try:
            status = self._shell(command).strip()
        except MainDbError as error:
            timeout = isinstance(error.__cause__, (subprocess.TimeoutExpired, TimeoutError))
            raise MainDbError("open_failed", os_error="ETIMEDOUT" if timeout else "ADB_TRANSPORT") from None
        if status in ("0", "1"):
            return status == "1"
        raise MainDbError("open_failed", os_error=status if status in MainDbError.OS_ERRORS else "STAT_FAILED")

    def list_message_tables(self) -> list[str]:
        rows = self._sql("SELECT name FROM sqlite_master WHERE type='table' AND "
                         "(name GLOB 'mr_friend_*_New' OR name GLOB 'mr_troop_*_New')")
        return [r[0] for r in rows]

    def last_row_peer(self, table: str) -> Optional[tuple[str, int]]:
        rows = self._sql(f"SELECT hex(frienduin), istroop FROM {_q(table)} ORDER BY _id DESC LIMIT 1")
        return (rows[0][0], int(rows[0][1])) if rows else None

    def last_id_uniseq(self, table: str) -> Optional[tuple[int, int]]:
        rows = self._sql(f"SELECT _id, uniseq FROM {_q(table)} ORDER BY _id DESC LIMIT 1")
        return (int(rows[0][0]), int(rows[0][1])) if rows else None

    def uniseq_at(self, table: str, row_id: int) -> Optional[int]:
        rows = self._sql(f"SELECT uniseq FROM {_q(table)} WHERE _id = {int(row_id)}")
        return int(rows[0][0]) if rows else None

    def rows_after(self, table: str, last: int) -> list[MainDbRow]:
        tail = f" FROM {_q(table)} WHERE _id > {int(last)} ORDER BY _id LIMIT 500"
        try:
            rows = self._sql(f"SELECT {ROW_COLS}" + tail)
        except MainDbError as e:
            if not _missing_extstr(e):
                raise
            rows = [r + [""] for r in self._sql(f"SELECT {ROW_COLS_7}" + tail) if len(r) == 7]
        return [MainDbRow(int(r[0]), int(r[1]), int(r[2]), int(r[3]), int(r[4]), r[5], r[6], r[7]) for r in rows if len(r) == 8]

    def reply_source_uniseqs(self, table: str, shmsgseq: int, msg_uid: int) -> list[int]:
        return [int(r[0]) for r in self._sql(_reply_uniseq_sql(table, shmsgseq, msg_uid)) if r and r[0] != ""]

    def group_gap_stats(self, table: str, since_s: int) -> Optional[GapStats]:
        rows = self._sql(f"SELECT MIN(shmsgseq), MAX(shmsgseq), COUNT(DISTINCT shmsgseq), MIN(time), MAX(time) "
                         f"FROM {_q(table)} WHERE shmsgseq > 0 AND time >= {int(since_s)}")
        if not rows or rows[0][2] in ("", "0"):
            return None
        mn, mx, cnt, f, l = rows[0]
        return GapStats(int(mn), int(mx), int(cnt), int(f), int(l))

    def list_contact_source_rows(self) -> list[tuple[str, str, str, str]]:
        rows = self._sql(CONTACT_SQL)
        return [(r[0], r[1] if len(r) > 1 else "", r[2] if len(r) > 2 else "", r[3] if len(r) > 3 else "") for r in rows if r]
